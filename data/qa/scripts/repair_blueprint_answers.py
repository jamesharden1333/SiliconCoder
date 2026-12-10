#!/usr/bin/env python3
"""Repair Answers after Code Validation failure. Frozen Questions stay byte-identical."""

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

from generator.blueprint_qa import (
    answer_repair_eligible,
    build_answer_repair_prompt,
    validate_answer_repair_response,
)
from scripts.qa_runtime import load_api_key_pool, openai_json_call, write_json, write_jsonl
from version import POLICY_VERSION as BASE_POLICY_VERSION


POLICY_VERSION = f"{BASE_POLICY_VERSION}_task_blueprint_answer_repair_v2"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validation-run", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=16_384)
    parser.add_argument("--repair-round", type=int, default=1)
    args = parser.parse_args()
    for field in ("workers", "attempts", "max_tokens", "repair_round"):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    return args


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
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


def load_candidates(run_dir: Path) -> list[dict[str, Any]]:
    return read_jsonl(run_dir / "code_validation_failed.jsonl")


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _call_repair(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    record: dict[str, Any],
    sample_dir: Path,
) -> dict[str, Any]:
    prompt = build_answer_repair_prompt(record)
    (sample_dir / "11_answer_repair_prompt.txt").write_text(prompt, encoding="utf-8")
    frozen_question = str(record["qa"]["question"])
    last_error = ""
    for attempt in range(1, args.attempts + 1):
        attempt_prompt = prompt
        if last_error:
            attempt_prompt += (
                "\n\n上一轮修正未通过格式校验："
                + last_error
                + "。Question 仍然冻结；只返回 {\"answer\":\"...\"}。"
            )
        try:
            parsed, raw = openai_json_call(
                api_key=api_keys,
                base_url=args.base_url,
                model=args.model,
                system_prompt=(
                    "你是 Coding QA Answer 修正器。Question 已冻结。根据 Code Validation "
                    "（validate.sh）报错只修 Answer，不读取 source chunks，不返回 Question、"
                    "thinking、思维链、证据或草稿，并输出合法 JSON。"
                ),
                user_prompt=attempt_prompt,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.0,
            )
            write_json(
                sample_dir / f"12_answer_repair_response_attempt{attempt}.json",
                {"parsed": parsed, "raw_api_response": raw},
            )
            return validate_answer_repair_response(
                parsed,
                frozen_question=frozen_question,
            )
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"12_answer_repair_error_attempt{attempt}.json",
                {"error": last_error, "traceback": traceback.format_exc()},
            )
            if attempt < args.attempts:
                time.sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"Answer repair failed: {last_error}")


def process_one(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    record: dict[str, Any],
) -> dict[str, Any]:
    rank = int(record["sample_rank"])
    sample_dir = args.run_dir / "samples" / f"{rank:04d}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    final_path = sample_dir / "13_final_qa.json"
    if final_path.is_file():
        return {"sample_rank": rank, "status": "repaired", "resumed": True}
    eligible, route = answer_repair_eligible(record)
    if not eligible:
        return {
            "sample_rank": rank,
            "status": "qa_regeneration_required",
            "reason": route,
            "record": record,
        }
    try:
        frozen_question = str(record["qa"]["question"])
        old_answer = str(record["qa"]["answer"])
        repaired = _call_repair(
            args=args,
            api_keys=api_keys,
            record=record,
            sample_dir=sample_dir,
        )
        if repaired["question"] != frozen_question:
            raise ValueError("Answer repair changed the frozen Question")
        history = list(record.get("answer_revision_history") or [])
        history.append(
            {
                "repair_round": args.repair_round,
                "previous_answer_sha256": _sha256(old_answer),
                "code_validation": record.get("code_validation"),
            }
        )
        output = dict(record)
        qa = dict(record["qa"])
        qa.update({"question": frozen_question, "answer": repaired["answer"]})
        output.update(
            {
                "policy_version": POLICY_VERSION,
                "model": args.model,
                "qa": qa,
                "status": "generated_unverified",
                "answer_revision_history": history,
                "answer_repair_round": args.repair_round,
            }
        )
        output.pop("code_validation", None)
        write_json(
            sample_dir / "00_answer_repair_manifest.json",
            {
                "repair_round": args.repair_round,
                "question_sha256": _sha256(frozen_question),
                "previous_answer_sha256": _sha256(old_answer),
                "repaired_answer_sha256": _sha256(repaired["answer"]),
                "question_changed": False,
                "technical_source": "code_validation",
                "raw_source_chunks_visible_to_repair_model": False,
                "requires_code_revalidation": True,
                "blueprint_answer_verified": False,
                "thinking_enabled": False,
            },
        )
        write_json(final_path, output)
        return {"sample_rank": rank, "status": "repaired", "resumed": False}
    except Exception as exc:
        error = {
            "sample_rank": rank,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        write_json(sample_dir / "error.json", error)
        return error


def rebuild_outputs(run_dir: Path, routed: list[dict[str, Any]]) -> dict[str, Any]:
    repaired = []
    errors = []
    regeneration = [
        item for item in routed if item.get("status") == "qa_regeneration_required"
    ]
    for sample_dir in sorted(
        (path for path in (run_dir / "samples").glob("*") if path.name.isdigit()),
        key=lambda path: int(path.name),
    ):
        if (sample_dir / "13_final_qa.json").is_file():
            repaired.append(read_json(sample_dir / "13_final_qa.json"))
        elif (sample_dir / "error.json").is_file():
            errors.append(read_json(sample_dir / "error.json"))
    write_jsonl(run_dir / "repaired_candidates.jsonl", repaired)
    write_jsonl(
        run_dir / "qa_regeneration_required.jsonl",
        [item["record"] for item in regeneration],
    )
    write_jsonl(run_dir / "repair_errors.jsonl", errors)
    summary = {
        "policy_version": POLICY_VERSION,
        "repaired": len(repaired),
        "qa_regeneration_required": len(regeneration),
        "errors": len(errors),
        "question_mutation_allowed": False,
        "technical_source": "code_validation",
        "thinking_enabled": False,
        "requires_code_revalidation": True,
        "blueprint_answer_verified": False,
    }
    write_json(run_dir / "repair_summary.json", summary)
    return summary


def main() -> None:
    args = parse_args()
    args.run_dir.mkdir(parents=True, exist_ok=True)
    try:
        api_keys = load_api_key_pool(args.api_key_env)
    except ValueError as exc:
        raise SystemExit(f"Missing API key environment variable: {args.api_key_env}") from exc
    candidates = load_candidates(args.validation_run)
    if not candidates:
        write_json(args.run_dir / "repair_summary.json", {"repaired": 0, "reason": "no candidates"})
        print(json.dumps({"repaired": 0, "reason": "no candidates"}))
        return
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(process_one, args=args, api_keys=api_keys, record=record)
            for record in candidates
        ]
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results.append(result)
            print(json.dumps({k: v for k, v in result.items() if k != "record"}, ensure_ascii=False), flush=True)
    print(json.dumps(rebuild_outputs(args.run_dir, results), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
