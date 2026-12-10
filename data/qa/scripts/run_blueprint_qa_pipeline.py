#!/usr/bin/env python3
"""Generate Blueprint QA, freeze Questions, repair Answers, then run QA judges."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.validation_adapter import load_code_validation_config
from generator.qa_judges import enabled_judges, load_qa_judges_config
from scripts.qa_runtime import write_json, write_jsonl

STAGES = ("generate", "leakage", "verify_question", "code_validate", "qa_judges")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprints-jsonl", type=Path, required=True)
    parser.add_argument("--skills-jsonl", type=Path, required=True)
    parser.add_argument(
        "--validation-catalog",
        type=Path,
        default=PROJECT_ROOT / "configs" / "blueprint_validation_catalog.json",
    )
    parser.add_argument(
        "--code-validation-config",
        type=Path,
        default=PROJECT_ROOT / "configs" / "code_validation.json",
    )
    parser.add_argument("--adapter-config", type=Path)
    parser.add_argument("--adapter")
    parser.add_argument(
        "--qa-judges-config",
        type=Path,
        default=PROJECT_ROOT / "configs" / "qa_judges.json",
    )
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--generate-workers", type=int, default=8)
    parser.add_argument("--verify-workers", type=int, default=8)
    parser.add_argument("--repair-workers", type=int, default=8)
    parser.add_argument("--validate-workers", type=int, default=4)
    parser.add_argument("--judge-workers", type=int, default=8)
    parser.add_argument("--max-code-repairs", type=int)
    parser.add_argument(
        "--stop-after",
        choices=STAGES,
        default="qa_judges",
        help=(
            "Stop after generate, leakage, Question verify, Code Validation, "
            "or post-compile QA judges."
        ),
    )
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    for field in (
        "generate_workers",
        "verify_workers",
        "repair_workers",
        "validate_workers",
        "judge_workers",
    ):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    if args.max_code_repairs is not None and args.max_code_repairs < 0:
        parser.error("--max-code-repairs cannot be negative")
    return args


def _run(stage: str, argv: list[str]) -> None:
    print(json.dumps({"stage": stage, "argv": argv}, ensure_ascii=False), flush=True)
    subprocess.run(argv, cwd=PROJECT_ROOT, check=True)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    output = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    output.append(value)
    return output


def _line_count(path: Path) -> int:
    return len(_read_jsonl(path))


def _judge_argv(
    python: str,
    args: argparse.Namespace,
    *,
    input_jsonl: Path,
    run_dir: Path,
    when: str,
) -> list[str]:
    return [
        python,
        "scripts/judge_blueprint_qa_batch.py",
        "--input-jsonl",
        str(input_jsonl),
        "--run-dir",
        str(run_dir),
        "--qa-judges-config",
        str(args.qa_judges_config),
        "--when",
        when,
        "--base-url",
        args.base_url,
        "--model",
        args.model,
        "--api-key-env",
        args.api_key_env,
        "--workers",
        str(args.judge_workers),
    ]


def _sft_projection(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "sample_id": record["sample_id"],
        "task_id": record["task_id"],
        "status": "qa_judges_pass" if record.get("qa_judges") else "code_validation_pass",
        "messages": [
            {"role": "user", "content": record["qa"]["question"]},
            {"role": "assistant", "content": record["qa"]["answer"]},
        ],
        "metadata": {
            "software": record["software"],
            "version": record["version"],
            "node_ids": record["node_ids"],
            "task_type": record["task_blueprint"]["task_type"],
            "difficulty": record.get("judged_difficulty")
            or record["task_blueprint"]["difficulty"],
            "blueprint_difficulty": record["task_blueprint"]["difficulty"],
            "judged_difficulty": record.get("judged_difficulty"),
            "source_chunk_ids": record["source_chunk_ids"],
            "question_verification": record.get("blueprint_question_verification"),
            "qa_judge_route": record.get("qa_judge_route"),
            "qa_judges": {
                judge_id: {
                    "verdict": (payload or {}).get("verdict"),
                    "summary": (payload or {}).get("summary"),
                }
                for judge_id, payload in dict(record.get("qa_judges") or {}).items()
            },
            "code_validation": {
                key: value
                for key, value in dict(record.get("code_validation") or {}).items()
                if key != "details"
            },
        },
    }


def main() -> None:
    args = parse_args()
    for key, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, key, value.resolve())
    args.run_dir.mkdir(parents=True, exist_ok=True)
    generated = args.run_dir / "01_generated"
    python = sys.executable
    policy = load_code_validation_config(args.code_validation_config)
    max_repairs = args.max_code_repairs
    if max_repairs is None:
        max_repairs = int((policy.get("repair") or {}).get("max_rounds") or 3)

    generate_argv = [
        python,
        "scripts/generate_blueprint_qa_batch.py",
        "--blueprints-jsonl",
        str(args.blueprints_jsonl),
        "--skills-jsonl",
        str(args.skills_jsonl),
        "--validation-catalog",
        str(args.validation_catalog),
        "--run-dir",
        str(generated),
        "--base-url",
        args.base_url,
        "--model",
        args.model,
        "--api-key-env",
        args.api_key_env,
        "--workers",
        str(args.generate_workers),
    ]
    if args.limit is not None:
        generate_argv.extend(["--limit", str(args.limit)])
    _run("generate_blueprint_qa", generate_argv)

    generated_path = generated / "blueprint_qa_generated.jsonl"
    if _line_count(generated_path) == 0:
        raise RuntimeError("Blueprint generation produced no QA candidates")

    if args.stop_after == "generate":
        return

    judges_config = load_qa_judges_config(args.qa_judges_config)
    leakage_dir: Path | None = None
    question_input = generated_path
    if enabled_judges(judges_config, when="after_generate"):
        leakage_dir = args.run_dir / "02_leakage"
        _run(
            "leakage",
            _judge_argv(
                python,
                args,
                input_jsonl=generated_path,
                run_dir=leakage_dir,
                when="after_generate",
            ),
        )
        question_input = leakage_dir / "judges_pass.jsonl"
    if args.stop_after == "leakage":
        return

    question_dir = args.run_dir / "02_question_verify"
    if _line_count(question_input) == 0:
        _write_final(
            args.run_dir,
            generated_path,
            question_dir,
            [],
            leakage_dir=leakage_dir,
            judges_dir=None,
            compile_passed=[],
            sft_records=[],
            judge_rejected=[],
            unresolved=[],
            max_repairs=max_repairs,
        )
        return

    _run(
        "verify_question",
        [
            python,
            "scripts/verify_blueprint_qa_batch.py",
            "--input-jsonl",
            str(question_input),
            "--run-dir",
            str(question_dir),
            "--base-url",
            args.base_url,
            "--model",
            args.model,
            "--api-key-env",
            args.api_key_env,
            "--workers",
            str(args.verify_workers),
        ],
    )
    if args.stop_after == "verify_question":
        return

    current_candidates = question_dir / "question_pass.jsonl"
    validate_dirs: list[Path] = []
    if _line_count(current_candidates) == 0:
        _write_final(
            args.run_dir,
            generated_path,
            question_dir,
            validate_dirs,
            leakage_dir=leakage_dir,
            judges_dir=None,
            compile_passed=[],
            sft_records=[],
            judge_rejected=[],
            unresolved=[],
            max_repairs=max_repairs,
        )
        return

    for round_index in range(0, max_repairs + 1):
        validate_dir = args.run_dir / f"03_code_validate_round_{round_index}"
        validate_dirs.append(validate_dir)
        validate_argv = [
            python,
            "scripts/validate_blueprint_answers.py",
            "--input-jsonl",
            str(current_candidates),
            "--run-dir",
            str(validate_dir),
            "--code-validation-config",
            str(args.code_validation_config),
            "--workers",
            str(args.validate_workers),
            "--validate-round",
            str(round_index),
        ]
        if args.adapter_config is not None:
            validate_argv.extend(["--adapter-config", str(args.adapter_config)])
        if args.adapter:
            validate_argv.extend(["--adapter", args.adapter])
        _run(f"code_validate_round_{round_index}", validate_argv)
        failed_path = validate_dir / "code_validation_failed.jsonl"
        if round_index >= max_repairs or _line_count(failed_path) == 0:
            break
        repair_dir = args.run_dir / f"03_code_repair_round_{round_index + 1}"
        _run(
            f"code_repair_round_{round_index + 1}",
            [
                python,
                "scripts/repair_blueprint_answers.py",
                "--validation-run",
                str(validate_dir),
                "--run-dir",
                str(repair_dir),
                "--base-url",
                args.base_url,
                "--model",
                args.model,
                "--api-key-env",
                args.api_key_env,
                "--workers",
                str(args.repair_workers),
                "--repair-round",
                str(round_index + 1),
            ],
        )
        repaired_path = repair_dir / "repaired_candidates.jsonl"
        if _line_count(repaired_path) == 0:
            break
        current_candidates = repaired_path

    passed_by_rank: dict[int, dict[str, Any]] = {}
    unresolved_by_rank: dict[int, dict[str, Any]] = {}
    for validate_dir in validate_dirs:
        for record in _read_jsonl(validate_dir / "code_validation_pass.jsonl"):
            passed_by_rank[int(record["sample_rank"])] = record
        for record in _read_jsonl(validate_dir / "code_validation_failed.jsonl"):
            unresolved_by_rank[int(record["sample_rank"])] = record
        for record in _read_jsonl(validate_dir / "code_validation_errors.jsonl"):
            unresolved_by_rank[int(record.get("sample_rank") or -1)] = record
    for rank in passed_by_rank:
        unresolved_by_rank.pop(rank, None)
    compile_passed = [passed_by_rank[key] for key in sorted(passed_by_rank)]
    unresolved = [
        unresolved_by_rank[key]
        for key in sorted(key for key in unresolved_by_rank if key >= 0)
    ]
    sft_records = compile_passed
    judge_rejected: list[dict[str, Any]] = []
    judges_dir: Path | None = args.run_dir / "03_qa_judges"
    post_judges = enabled_judges(judges_config, when="after_code_validation")
    if args.stop_after != "code_validate" and post_judges and compile_passed:
        judges_dir.mkdir(parents=True, exist_ok=True)
        write_jsonl(judges_dir / "input.jsonl", compile_passed)
        _run(
            "qa_judges",
            _judge_argv(
                python,
                args,
                input_jsonl=judges_dir / "input.jsonl",
                run_dir=judges_dir,
                when="after_code_validation",
            ),
        )
        sft_records = _read_jsonl(judges_dir / "judges_pass.jsonl")
        judge_rejected = _read_jsonl(judges_dir / "judges_rejected.jsonl")
    else:
        judges_dir = None
    _write_final(
        args.run_dir,
        generated_path,
        question_dir,
        validate_dirs,
        leakage_dir=leakage_dir,
        judges_dir=judges_dir,
        compile_passed=compile_passed,
        sft_records=sft_records,
        judge_rejected=judge_rejected,
        unresolved=unresolved,
        max_repairs=max_repairs,
    )


def _write_final(
    run_dir: Path,
    generated_path: Path,
    question_dir: Path,
    validate_dirs: list[Path],
    *,
    leakage_dir: Path | None,
    judges_dir: Path | None,
    compile_passed: list[dict[str, Any]],
    sft_records: list[dict[str, Any]],
    judge_rejected: list[dict[str, Any]],
    unresolved: list[dict[str, Any]],
    max_repairs: int,
) -> None:
    regeneration = []
    if leakage_dir is not None:
        regeneration.extend(_read_jsonl(leakage_dir / "qa_regeneration_required.jsonl"))
    question_reject = _read_jsonl(question_dir / "question_reject.jsonl")
    regeneration.extend(question_reject)
    for path in sorted(run_dir.glob("03_code_repair_round_*/qa_regeneration_required.jsonl")):
        regeneration.extend(_read_jsonl(path))
    if judges_dir is not None:
        regeneration.extend(_read_jsonl(judges_dir / "qa_regeneration_required.jsonl"))
    final_dir = run_dir / "04_final"
    final_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(final_dir / "verified_qa.jsonl", sft_records)
    write_jsonl(
        final_dir / "final_sft_verified.jsonl",
        [_sft_projection(record) for record in sft_records],
    )
    write_jsonl(final_dir / "code_validation_pass.jsonl", compile_passed)
    write_jsonl(final_dir / "judges_rejected.jsonl", judge_rejected)
    write_jsonl(final_dir / "qa_regeneration_required.jsonl", regeneration)
    write_jsonl(final_dir / "unresolved_after_code_repairs.jsonl", unresolved)
    summary = {
        "generated": _line_count(generated_path),
        "leakage_pass": (
            _line_count(leakage_dir / "judges_pass.jsonl")
            if leakage_dir is not None
            else _line_count(generated_path)
        ),
        "leakage_regeneration": (
            _line_count(leakage_dir / "qa_regeneration_required.jsonl")
            if leakage_dir is not None
            else 0
        ),
        "question_pass": _line_count(question_dir / "question_pass.jsonl"),
        "question_reject": len(question_reject),
        "code_validation_pass": len(compile_passed),
        "sft": len(sft_records),
        "qa_judges_pass": len(sft_records) if judges_dir is not None else 0,
        "qa_judges_rejected": len(judge_rejected),
        "qa_judges_ran": judges_dir is not None,
        "qa_regeneration_required": len(regeneration),
        "unresolved_after_code_repairs": len(unresolved),
        "code_validate_rounds_run": len(validate_dirs),
        "max_code_repairs": max_repairs,
        "qa_generation_source": "task_blueprint_only",
        "raw_source_chunks_visible_downstream": False,
        "question_answer_generated_together": True,
        "blueprint_verifies_question_only": True,
        "answer_validated_by": "code_validation_then_qa_judges",
        "question_frozen_during_answer_repair": True,
        "thinking_enabled": False,
    }
    write_json(final_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
