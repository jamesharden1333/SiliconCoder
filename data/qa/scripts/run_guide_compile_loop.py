#!/usr/bin/env python3
"""Run validate.sh compile/repair on guide-native question-pass QA.

Question stays frozen. Failed Answers are repaired from validator logs until
the student files compile (Yosys synth / Verilator lint-build) or retries end.
"""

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

from clients.validation_adapter import load_code_validation_config  # noqa: E402
from scripts.guide_runtime import DEFAULT_SELF_HOSTED_API_ROOT  # noqa: E402


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validator_software(record: dict[str, Any]) -> str:
    blueprint = record.get("task_blueprint")
    if not isinstance(blueprint, dict):
        blueprint = record.get("blueprint") if isinstance(record.get("blueprint"), dict) else {}
    contract = blueprint.get("project_contract") if isinstance(blueprint, dict) else None
    if isinstance(contract, dict) and contract.get("validator_route"):
        return str(contract["validator_route"])
    return str(record.get("software") or "")


def normalize_question_pass(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        blueprint = row.get("task_blueprint")
        if not isinstance(blueprint, dict):
            blueprint = row.get("blueprint") if isinstance(row.get("blueprint"), dict) else {}
        qa = row.get("qa") if isinstance(row.get("qa"), dict) else {}
        if not qa.get("answer"):
            continue
        sample_id = str(row.get("sample_id") or row.get("task_id") or f"rank-{index}")
        output.append(
            {
                **row,
                "sample_rank": index,
                "sample_id": sample_id,
                "task_id": str(row.get("task_id") or sample_id),
                "software": validator_software(row),
                "task_blueprint": blueprint,
                "blueprint": blueprint,
                "qa": qa,
            }
        )
    return output


def run_stage(stage: str, argv: list[str]) -> None:
    print(json.dumps({"stage": stage, "argv": argv}, ensure_ascii=False), flush=True)
    subprocess.run(argv, cwd=PROJECT_ROOT, check=True)


def collect_pass_fail(validate_dirs: list[Path]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    passed_by_rank: dict[int, dict[str, Any]] = {}
    failed_by_rank: dict[int, dict[str, Any]] = {}
    for directory in validate_dirs:
        for row in read_jsonl(directory / "code_validation_pass.jsonl"):
            passed_by_rank[int(row["sample_rank"])] = row
        for row in read_jsonl(directory / "code_validation_failed.jsonl"):
            failed_by_rank[int(row["sample_rank"])] = row
        for row in read_jsonl(directory / "code_validation_errors.jsonl"):
            rank = int(row.get("sample_rank") or -1)
            failed_by_rank[rank] = row
    for rank in passed_by_rank:
        failed_by_rank.pop(rank, None)
    passed = [passed_by_rank[key] for key in sorted(passed_by_rank)]
    failed = [failed_by_rank[key] for key in sorted(k for k in failed_by_rank if k >= 0)]
    return passed, failed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument(
        "--code-validation-config",
        type=Path,
        default=PROJECT_ROOT / "configs" / "code_validation.json",
    )
    parser.add_argument("--adapter-config", type=Path)
    parser.add_argument("--adapter")
    parser.add_argument("--base-url", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--model", default="kimi-k3")
    parser.add_argument("--api-key-env", default="K3_API_KEY")
    parser.add_argument("--validate-workers", type=int, default=4)
    parser.add_argument("--repair-workers", type=int, default=8)
    parser.add_argument("--max-code-repairs", type=int, default=3)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    if args.validate_workers < 1 or args.repair_workers < 1:
        raise SystemExit("workers must be positive")
    if args.max_code_repairs < 0:
        raise SystemExit("--max-code-repairs cannot be negative")

    load_code_validation_config(args.code_validation_config)
    rows = normalize_question_pass(read_jsonl(args.input_jsonl))
    if args.limit:
        rows = rows[: args.limit]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    candidates = args.output_dir / "00_candidates.jsonl"
    write_jsonl(candidates, rows)
    if not rows:
        summary = {"schema": "zhiman.guide-compile-loop/v1", "validated": 0, "pass": 0}
        write_json(args.output_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        return

    python = sys.executable
    current = candidates
    validate_dirs: list[Path] = []
    for round_index in range(0, args.max_code_repairs + 1):
        validate_dir = args.output_dir / f"validate_round_{round_index}"
        validate_dirs.append(validate_dir)
        validate_argv = [
            python,
            "scripts/validate_blueprint_answers.py",
            "--input-jsonl",
            str(current),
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
        run_stage(f"validate_{round_index}", validate_argv)
        failed_path = validate_dir / "code_validation_failed.jsonl"
        if round_index >= args.max_code_repairs or not read_jsonl(failed_path):
            break
        repair_dir = args.output_dir / f"repair_round_{round_index + 1}"
        run_stage(
            f"repair_{round_index + 1}",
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
        repaired = repair_dir / "repaired_candidates.jsonl"
        if not read_jsonl(repaired):
            break
        current = repaired

    passed, failed = collect_pass_fail(validate_dirs)
    write_jsonl(args.output_dir / "code_validation_pass.jsonl", passed)
    write_jsonl(args.output_dir / "code_validation_failed.jsonl", failed)
    summary = {
        "schema": "zhiman.guide-compile-loop/v1",
        "candidates": len(rows),
        "pass": len(passed),
        "failed": len(failed),
        "max_code_repairs": args.max_code_repairs,
        "question_frozen": True,
        "answer_judged_by": "validate.sh",
    }
    write_json(args.output_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
