#!/usr/bin/env python3
"""Run Code Validation (validate.sh) on frozen-Question Answers. Do not call Blueprint."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.validation_adapter import (
    ValidationRequest,
    build_code_validation_adapter,
    extract_answer_files,
    extra_from_record,
    load_adapter_config,
    load_code_validation_config,
    serialize_validation_result,
)
from scripts.qa_runtime import write_json, write_jsonl


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument(
        "--code-validation-config",
        type=Path,
        default=PROJECT_ROOT / "configs" / "code_validation.json",
    )
    parser.add_argument("--adapter-config", type=Path)
    parser.add_argument("--adapter")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--validate-round", type=int, default=0)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.validate_round < 0:
        parser.error("--validate-round cannot be negative")
    return args


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    output = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    output.append(value)
    return output


def _failed_result(*, adapter: str, error_text: str) -> dict[str, Any]:
    return {
        "passed": False,
        "validate_rc": -1,
        "validate_sh": "",
        "adapter": adapter,
        "error_text": error_text,
        "details": {},
        "stdout_tail": "",
        "stderr_tail": "",
    }


def process_one(
    *,
    args: argparse.Namespace,
    policy: dict[str, Any],
    adapter_config: dict[str, Any],
    record: dict[str, Any],
) -> dict[str, Any]:
    rank = int(record["sample_rank"])
    sample_dir = args.run_dir / "samples" / f"{rank:04d}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    output_path = sample_dir / "18_code_validation.json"
    if output_path.is_file():
        existing = read_json(output_path)
        return {
            "sample_rank": rank,
            "status": "passed" if existing.get("code_validation", {}).get("passed") else "failed",
            "resumed": True,
        }
    adapter = None
    try:
        adapter = build_code_validation_adapter(
            policy,
            adapter_config=adapter_config,
            adapter_name=args.adapter,
            project_root=PROJECT_ROOT,
        )
        files = extract_answer_files(record)
        require_files = bool(policy.get("require_answer_files", True))
        if require_files and not files:
            result = _failed_result(
                adapter=adapter.name,
                error_text=(
                    "no answer files extracted from Answer; emit fenced files "
                    "with filename= so validate.sh can materialize them"
                ),
            )
        else:
            extra = extra_from_record(record)
            contract = extra.get("project_contract")
            route = (
                str(contract.get("validator_route") or "")
                if isinstance(contract, dict)
                else ""
            )
            request = ValidationRequest(
                sample_id=str(record.get("sample_id") or f"rank-{rank}"),
                software=route or str(record.get("software") or ""),
                files=files,
                extra=extra,
            )
            result = serialize_validation_result(adapter.validate(request))
        output = dict(record)
        output["code_validation"] = {
            **result,
            "validate_round": args.validate_round,
        }
        output["status"] = (
            "code_validation_pass" if result["passed"] else "code_validation_failed"
        )
        write_json(output_path, output)
        write_json(
            sample_dir / "00_code_validation_manifest.json",
            {
                "validate_round": args.validate_round,
                "adapter": result["adapter"],
                "validate_sh": result["validate_sh"],
                "passed": result["passed"],
                "question_frozen": True,
                "blueprint_answer_verified": False,
            },
        )
        return {
            "sample_rank": rank,
            "status": "passed" if result["passed"] else "failed",
            "resumed": False,
        }
    except Exception as exc:
        error = {
            "sample_rank": rank,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        write_json(sample_dir / "error.json", error)
        return error
    finally:
        if adapter is not None:
            adapter.close()


def rebuild_outputs(run_dir: Path) -> dict[str, Any]:
    passed = []
    failed = []
    errors = []
    for sample_dir in sorted(
        (path for path in (run_dir / "samples").glob("*") if path.name.isdigit()),
        key=lambda path: int(path.name),
    ):
        if (sample_dir / "18_code_validation.json").is_file():
            record = read_json(sample_dir / "18_code_validation.json")
            if record.get("code_validation", {}).get("passed"):
                passed.append(record)
            else:
                failed.append(record)
        elif (sample_dir / "error.json").is_file():
            errors.append(read_json(sample_dir / "error.json"))
    write_jsonl(run_dir / "code_validation_pass.jsonl", passed)
    write_jsonl(run_dir / "code_validation_failed.jsonl", failed)
    write_jsonl(run_dir / "code_validation_errors.jsonl", errors)
    summary = {
        "schema_version": "code-validation-v1",
        "validated": len(passed) + len(failed),
        "pass": len(passed),
        "failed": len(failed),
        "errors": len(errors),
        "answer_judged_by": "code_validation",
        "blueprint_answer_verified": False,
        "question_frozen": True,
    }
    write_json(run_dir / "code_validation_summary.json", summary)
    return summary


def main() -> None:
    args = parse_args()
    args.run_dir.mkdir(parents=True, exist_ok=True)
    policy = load_code_validation_config(args.code_validation_config)
    adapter_config_path = args.adapter_config
    if adapter_config_path is None:
        relative = policy.get("adapter_config")
        adapter_config_path = Path(str(relative))
        if not adapter_config_path.is_absolute():
            adapter_config_path = PROJECT_ROOT / adapter_config_path
    adapter_config = load_adapter_config(adapter_config_path)
    records = read_jsonl(args.input_jsonl)
    if not records:
        write_json(
            args.run_dir / "code_validation_summary.json",
            {"validated": 0, "reason": "no candidates"},
        )
        print(json.dumps({"validated": 0, "reason": "no candidates"}))
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(
                process_one,
                args=args,
                policy=policy,
                adapter_config=adapter_config,
                record=record,
            )
            for record in records
        ]
        for future in concurrent.futures.as_completed(futures):
            print(json.dumps(future.result(), ensure_ascii=False), flush=True)
    print(json.dumps(rebuild_outputs(args.run_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
