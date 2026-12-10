#!/usr/bin/env python3
"""Run config-driven QA judges: leakage, consistency, accuracy, difficulty.

Leakage needs Question and Answer. It does not read source chunks and does not
call validate.sh. Official pipeline: --when after_generate for leakage;
--when after_code_validation for the rest.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from generator.qa_judges import (
    JUDGE_IDS,
    PROMPTS,
    SYSTEM_PROMPTS,
    VALIDATORS,
    enabled_judges,
    load_qa_judges_config,
    merge_judge_results,
    run_judge_sequence,
)
from scripts.qa_runtime import load_api_key_pool, openai_json_call, write_json, write_jsonl


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument(
        "--qa-judges-config",
        type=Path,
        default=PROJECT_ROOT / "configs" / "qa_judges.json",
    )
    parser.add_argument(
        "--when",
        choices=("after_generate", "after_code_validation", "all"),
        default="all",
    )
    parser.add_argument("--judges", nargs="+", choices=JUDGE_IDS)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=8_192)
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write judge prompts only; do not call the model.",
    )
    args = parser.parse_args()
    for field in ("workers", "attempts", "max_tokens"):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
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


def _call_judge(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    judge_id: str,
    prompt: str,
    sample_dir: Path,
) -> dict[str, Any]:
    (sample_dir / f"{judge_id}_prompt.txt").write_text(prompt, encoding="utf-8")
    last_error = ""
    for attempt in range(1, args.attempts + 1):
        attempt_prompt = prompt
        if last_error:
            attempt_prompt += (
                "\n\n上一轮 judge JSON 未通过契约校验："
                + last_error
                + "。请按同一 judge 契约重新输出完整 JSON。"
            )
        try:
            parsed, raw = openai_json_call(
                api_key=api_keys,
                base_url=args.base_url,
                model=args.model,
                system_prompt=SYSTEM_PROMPTS[judge_id],
                user_prompt=attempt_prompt,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.0,
            )
            write_json(
                sample_dir / f"{judge_id}_response_attempt{attempt}.json",
                {"parsed": parsed, "raw_api_response": raw},
            )
            VALIDATORS[judge_id](parsed)
            return parsed
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"{judge_id}_error_attempt{attempt}.json",
                {"error": last_error, "traceback": traceback.format_exc()},
            )
            if attempt < args.attempts:
                time.sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"{judge_id} judge failed: {last_error}")


def process_one(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    record: dict[str, Any],
    judge_ids: list[str],
    config: dict[str, Any],
) -> dict[str, Any]:
    rank = int(record.get("sample_rank") or 0)
    sample_dir = args.run_dir / "samples" / f"{rank:04d}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    output_path = sample_dir / "judged.json"
    if output_path.is_file():
        return {"sample_rank": rank, "status": "resumed"}
    dry_path = sample_dir / "dry_run.json"
    if args.dry_run and dry_path.is_file():
        return {"sample_rank": rank, "status": "resumed_dry_run"}
    try:
        if args.dry_run:
            prompts = []
            for judge_id in judge_ids:
                prompt = PROMPTS[judge_id](record)
                prompt_path = sample_dir / f"{judge_id}_prompt.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                prompts.append(
                    {
                        "judge": judge_id,
                        "prompt_path": str(prompt_path),
                        "sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                    }
                )
            payload = {
                "sample_rank": rank,
                "task_id": record.get("task_id"),
                "when": args.when,
                "judges": judge_ids,
                "prompts": prompts,
            }
            write_json(dry_path, payload)
            return {"sample_rank": rank, "status": "dry_run"}

        def complete(judge_id: str, prompt: str) -> dict[str, Any]:
            return _call_judge(
                args=args,
                api_keys=api_keys,
                judge_id=judge_id,
                prompt=prompt,
                sample_dir=sample_dir,
            )

        results, route = run_judge_sequence(
            record,
            judge_ids,
            config,
            complete=complete,
        )
        output = merge_judge_results(record, results, config, route=route)
        output["qa_judges_meta"] = {
            "model": args.model,
            "when": args.when,
            "judges": judge_ids,
            "thinking_enabled": False,
        }
        write_json(output_path, output)
        return {"sample_rank": rank, "status": route, "judges": list(results)}
    except Exception as exc:
        error = {
            "sample_rank": rank,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        write_json(sample_dir / "error.json", error)
        return error


def rebuild_outputs(run_dir: Path, *, dry_run: bool = False) -> dict[str, Any]:
    passed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    regeneration: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    dry: list[dict[str, Any]] = []
    for sample_dir in sorted(
        (path for path in (run_dir / "samples").glob("*") if path.name.isdigit()),
        key=lambda path: int(path.name),
    ):
        if (sample_dir / "dry_run.json").is_file():
            dry.append(read_json(sample_dir / "dry_run.json"))
            continue
        if (sample_dir / "judged.json").is_file():
            record = read_json(sample_dir / "judged.json")
            route = str(record.get("qa_judge_route") or "pass")
            if route == "qa_regeneration_required":
                regeneration.append(record)
            elif route == "rejected":
                rejected.append(record)
            else:
                passed.append(record)
        elif (sample_dir / "error.json").is_file():
            errors.append(read_json(sample_dir / "error.json"))
    write_jsonl(run_dir / "judges_pass.jsonl", passed)
    write_jsonl(run_dir / "judges_rejected.jsonl", rejected)
    write_jsonl(run_dir / "qa_regeneration_required.jsonl", regeneration)
    write_jsonl(run_dir / "judges_errors.jsonl", errors)
    write_jsonl(run_dir / "dry_run_prompts.jsonl", dry)
    summary = {
        "schema_version": "qa-judges-batch-v1",
        "dry_run": dry_run or bool(dry),
        "passed": len(passed),
        "rejected": len(rejected),
        "qa_regeneration_required": len(regeneration),
        "errors": len(errors),
        "prompts_written": len(dry),
        "raw_source_chunks_visible_to_judges": False,
        "thinking_enabled": False,
    }
    write_json(run_dir / "judges_summary.json", summary)
    return summary


def main() -> None:
    args = parse_args()
    args.run_dir.mkdir(parents=True, exist_ok=True)
    config = load_qa_judges_config(args.qa_judges_config)
    when = None if args.when == "all" else args.when
    judge_ids = enabled_judges(config, when=when, only=args.judges)
    if args.judges and not judge_ids:
        raise SystemExit("no enabled judges match --when / --judges")
    write_json(
        args.run_dir / "judge_selection.json",
        {"when": args.when, "judges": judge_ids, "dry_run": args.dry_run},
    )
    records = read_jsonl(args.input_jsonl)
    if args.limit is not None:
        records = records[: args.limit]
    if not records:
        raise ValueError("judge input is empty")
    if not judge_ids:
        write_jsonl(args.run_dir / "judges_pass.jsonl", records)
        write_jsonl(args.run_dir / "judges_rejected.jsonl", [])
        write_jsonl(args.run_dir / "qa_regeneration_required.jsonl", [])
        write_jsonl(args.run_dir / "judges_errors.jsonl", [])
        summary = {
            "schema_version": "qa-judges-batch-v1",
            "dry_run": args.dry_run,
            "passed": len(records),
            "rejected": 0,
            "qa_regeneration_required": 0,
            "errors": 0,
            "prompts_written": 0,
            "skipped_no_enabled_judges": True,
            "raw_source_chunks_visible_to_judges": False,
            "thinking_enabled": False,
        }
        write_json(args.run_dir / "judges_summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    api_keys = None
    if not args.dry_run:
        try:
            api_keys = load_api_key_pool(args.api_key_env)
        except ValueError as exc:
            raise SystemExit(
                f"Missing API key environment variable: {args.api_key_env}"
            ) from exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(
                process_one,
                args=args,
                api_keys=api_keys,
                record=record,
                judge_ids=judge_ids,
                config=config,
            )
            for record in records
        ]
        for future in concurrent.futures.as_completed(futures):
            print(json.dumps(future.result(), ensure_ascii=False), flush=True)
    print(
        json.dumps(
            rebuild_outputs(args.run_dir, dry_run=args.dry_run),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
