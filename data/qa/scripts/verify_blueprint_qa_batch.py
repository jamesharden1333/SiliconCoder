#!/usr/bin/env python3
"""Verify generated Questions against the Task Blueprint. Do not judge Answers."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from generator.blueprint_qa import (
    build_blueprint_question_verification_prompt,
    validate_blueprint_question_verification,
)
from scripts.qa_runtime import load_api_key_pool, openai_json_call, write_json, write_jsonl


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=8_192)
    args = parser.parse_args()
    for field in ("workers", "attempts", "max_tokens"):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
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


def _call_verifier(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    record: dict[str, Any],
    sample_dir: Path,
) -> dict[str, Any]:
    prompt = build_blueprint_question_verification_prompt(record)
    (sample_dir / "15_question_verification_prompt.txt").write_text(
        prompt, encoding="utf-8"
    )
    last_error = ""
    for attempt in range(1, args.attempts + 1):
        attempt_prompt = prompt
        if last_error:
            attempt_prompt += (
                "\n\n上一轮 verifier JSON 未通过契约校验："
                + last_error
                + "。请只判断 Question，不要评价 Answer，重新输出完整 JSON。"
            )
        try:
            parsed, raw = openai_json_call(
                api_key=api_keys,
                base_url=args.base_url,
                model=args.model,
                system_prompt=(
                    "你是 Coding QA Question verifier。Task Blueprint 是唯一技术规范。"
                    "只判断 Question 能否冻结为题面；不评价 Answer，不代写修正，不读取 "
                    "source chunks，不输出 thinking，并返回合法 JSON。"
                ),
                user_prompt=attempt_prompt,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.0,
            )
            write_json(
                sample_dir / f"16_question_verification_response_attempt{attempt}.json",
                {"parsed": parsed, "raw_api_response": raw},
            )
            return validate_blueprint_question_verification(parsed)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"16_question_verification_error_attempt{attempt}.json",
                {"error": last_error, "traceback": traceback.format_exc()},
            )
            if attempt < args.attempts:
                time.sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"Blueprint Question verification failed: {last_error}")


def process_one(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    record: dict[str, Any],
) -> dict[str, Any]:
    rank = int(record["sample_rank"])
    sample_dir = args.run_dir / "samples" / f"{rank:04d}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    output_path = sample_dir / "17_verified_question.json"
    if output_path.is_file():
        return {"sample_rank": rank, "status": "resumed"}
    try:
        verification = _call_verifier(
            args=args,
            api_keys=api_keys,
            record=record,
            sample_dir=sample_dir,
        )
        output = dict(record)
        output["blueprint_question_verification"] = {
            **verification,
            "model": args.model,
            "thinking_enabled": False,
        }
        output["status"] = {
            "pass": "question_frozen",
            "reject": "qa_regeneration_required",
        }[verification["status"]]
        write_json(output_path, output)
        return {"sample_rank": rank, "status": verification["status"]}
    except Exception as exc:
        error = {
            "sample_rank": rank,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        write_json(sample_dir / "error.json", error)
        return error


def rebuild_outputs(run_dir: Path) -> dict[str, Any]:
    by_status = {"pass": [], "reject": []}
    errors = []
    for sample_dir in sorted(
        (path for path in (run_dir / "samples").glob("*") if path.name.isdigit()),
        key=lambda path: int(path.name),
    ):
        if (sample_dir / "17_verified_question.json").is_file():
            record = read_json(sample_dir / "17_verified_question.json")
            by_status[record["blueprint_question_verification"]["status"]].append(record)
        elif (sample_dir / "error.json").is_file():
            errors.append(read_json(sample_dir / "error.json"))
    write_jsonl(run_dir / "question_pass.jsonl", by_status["pass"])
    write_jsonl(run_dir / "question_reject.jsonl", by_status["reject"])
    write_jsonl(run_dir / "question_errors.jsonl", errors)
    summary = {
        "schema_version": "blueprint-question-verification-v1",
        "verified": sum(len(value) for value in by_status.values()),
        "pass": len(by_status["pass"]),
        "reject": len(by_status["reject"]),
        "errors": len(errors),
        "technical_source": "task_blueprint_only",
        "verifies": "question",
        "answer_judged": False,
        "raw_source_chunks_visible_to_verifier": False,
        "thinking_enabled": False,
    }
    write_json(run_dir / "verification_summary.json", summary)
    return summary


def main() -> None:
    args = parse_args()
    args.run_dir.mkdir(parents=True, exist_ok=True)
    try:
        api_keys = load_api_key_pool(args.api_key_env)
    except ValueError as exc:
        raise SystemExit(f"Missing API key environment variable: {args.api_key_env}") from exc
    records = read_jsonl(args.input_jsonl)
    if not records:
        raise ValueError("verification input is empty")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(process_one, args=args, api_keys=api_keys, record=record)
            for record in records
        ]
        for future in concurrent.futures.as_completed(futures):
            print(json.dumps(future.result(), ensure_ascii=False), flush=True)
    print(json.dumps(rebuild_outputs(args.run_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
