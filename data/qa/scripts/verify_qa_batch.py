#!/usr/bin/env python3
"""Run claim-level semantic verification on an existing QA batch only."""

from __future__ import annotations

import os
import argparse
import hashlib
import json
import shutil
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from verifier.claim_semantic import (  # noqa: E402
    SCHEMA_VERSION,
    build_semantic_verification_prompt,
    build_verified_record,
    call_semantic_verifier,
    current_verification_reference_date,
    load_json,
    refresh_verified_record_decision,
    validate_semantic_verification_response,
)
from contracts import (  # noqa: E402
    ContractError,
    build_contract_record,
    export_contract_records,
)
from scripts.qa_runtime import (  # noqa: E402
    ApiKeyPool,
    ApiKeySource,
    load_api_key_pool,
)
from scripts.verified_pass_parts import VerifiedPassPartWriter  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--input-jsonl", type=Path)
    parser.add_argument(
        "--bundle-run-dir",
        type=Path,
        help=(
            "Optional source run containing samples/NNNN generation bundles. "
            "Use this to write a new verification version without overwriting "
            "the source run."
        ),
    )
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "http://localhost:8000/v1"))
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--max-tokens", type=int, default=12_288)
    parser.add_argument(
        "--reference-date",
        help="Freeze the verifier knowledge reference date as YYYY-MM-DD.",
    )
    parser.add_argument(
        "--pass-parts-dir",
        type=Path,
        help="Publish immutable V13 contract parts here as Verify passes accumulate.",
    )
    parser.add_argument("--pass-part-size", type=int, default=100)
    thinking_group = parser.add_mutually_exclusive_group()
    thinking_group.add_argument(
        "--enable-thinking",
        action="store_true",
        help="Explicitly enable model thinking; Verify defaults to disabled.",
    )
    thinking_group.add_argument(
        "--disable-thinking",
        action="store_true",
        help="Compatibility flag; model thinking is already disabled by default.",
    )
    parser.add_argument(
        "--ranks",
        help="Optional comma-separated sample ranks; omitted means every input row.",
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.attempts < 1:
        parser.error("--attempts must be positive")
    if args.pass_part_size < 1:
        parser.error("--pass-part-size must be positive")
    return args


def write_json(path: Path, value: Any, *, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")
    temporary.replace(path)


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
    temporary.replace(path)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number} is not a JSON object")
            rows.append(value)
    return rows


def prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def default_pass_parts_dir(run_dir: Path) -> Path:
    if run_dir.name == "03_verified":
        return run_dir.parent / "04_final" / "parts"
    return run_dir / "v13_parts"


def can_reuse_verified_record(
    record: dict[str, Any],
    *,
    model: str,
    thinking_enabled: bool,
    reference_date: str,
    expected_prompt_sha256: str,
) -> bool:
    meta = record.get("semantic_verification") or {}
    temporal = meta.get("temporal_check") or {}
    return (
        meta.get("schema_version") == SCHEMA_VERSION
        and meta.get("model") == model
        and meta.get("thinking_enabled") == thinking_enabled
        and temporal.get("reference_date") == reference_date
        and meta.get("verification_prompt_sha256") == expected_prompt_sha256
    )


def contract_export_candidates(
    records: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep contract-valid audit rows without letting rejects break aggregation."""

    valid = []
    excluded = []
    for record in records:
        if not isinstance(record.get("qa_plan"), dict):
            continue
        try:
            build_contract_record(record)
        except ContractError as exc:
            excluded.append(
                {
                    "sample_rank": record.get("sample_rank"),
                    "verification_status": (
                        record.get("semantic_verification") or {}
                    ).get("status"),
                    "reason": str(exc),
                }
            )
            continue
        valid.append(record)
    return valid, excluded


def verify_one(
    *,
    record: dict[str, Any],
    run_dir: Path,
    bundle_run_dir: Path | None,
    api_key: ApiKeySource,
    base_url: str,
    model: str,
    attempts: int,
    max_tokens: int,
    thinking_enabled: bool,
    reference_date: str,
    force: bool,
) -> dict[str, Any]:
    rank = int(record["sample_rank"])
    sample_dir = run_dir / "samples" / f"{rank:04d}"
    bundle_sample_dir = (bundle_run_dir or run_dir) / "samples" / f"{rank:04d}"
    bundle_path = bundle_sample_dir / "10_generation_bundle_auto.json"
    if not bundle_path.is_file():
        bundle_path = bundle_sample_dir / "10_generation_bundle_1_plus_15.json"
    verified_path = sample_dir / "16_verified_qa.json"
    error_path = sample_dir / "16_verify_error.json"
    if not bundle_path.is_file():
        raise FileNotFoundError(f"missing evidence bundle: {bundle_path}")
    bundle = load_json(bundle_path)
    sample_dir.mkdir(parents=True, exist_ok=True)
    if bundle_path.parent != sample_dir:
        shutil.copy2(bundle_path, sample_dir / bundle_path.name)

    prompt = build_semantic_verification_prompt(
        record,
        bundle,
        reference_date=reference_date,
    )
    expected_prompt_sha256 = prompt_sha256(prompt)
    if verified_path.is_file() and not force:
        existing = load_json(verified_path)
        if can_reuse_verified_record(
            existing,
            model=model,
            thinking_enabled=thinking_enabled,
            reference_date=reference_date,
            expected_prompt_sha256=expected_prompt_sha256,
        ):
            return refresh_verified_record_decision(existing)

    (sample_dir / "14_semantic_verify_prompt.txt").write_text(prompt, encoding="utf-8")
    error_path.unlink(missing_ok=True)
    last_error = ""
    prior_attempts = len(list(sample_dir.glob("15_semantic_verify_response_attempt*.json")))
    for offset in range(1, attempts + 1):
        attempt = prior_attempts + offset
        attempt_prompt = prompt
        if last_error:
            attempt_prompt += (
                "\n\n上一次输出没有通过结构校验："
                + last_error
                + "。请重新输出完整且严格符合 schema 的 JSON。"
            )
        selected_api_key: str | None = None
        request_started_at = time.monotonic()
        api_result_recorded = False
        try:
            selected_api_key = (
                api_key.acquire_key()
                if isinstance(api_key, ApiKeyPool)
                else api_key
            )
            request_started_at = time.monotonic()
            parsed, raw = call_semantic_verifier(
                api_key=selected_api_key,
                base_url=base_url,
                model=model,
                prompt=attempt_prompt,
                max_tokens=max_tokens,
                thinking_enabled=thinking_enabled,
            )
            if isinstance(api_key, ApiKeyPool):
                api_key.record_result(
                    selected_api_key,
                    success=True,
                    latency_seconds=time.monotonic() - request_started_at,
                )
                api_result_recorded = True
            write_json(
                sample_dir / f"15_semantic_verify_response_attempt{attempt}.json",
                {"parsed": parsed, "raw_api_response": raw},
            )
            normalized = validate_semantic_verification_response(
                parsed,
                record=record,
                bundle=bundle,
                expected_reference_date=reference_date,
            )
            verified = build_verified_record(
                record=record,
                verification=normalized,
                model=model,
                thinking_enabled=thinking_enabled,
                verification_prompt_sha256=expected_prompt_sha256,
            )
            write_json(verified_path, verified)
            return verified
        except Exception as exc:
            if (
                isinstance(api_key, ApiKeyPool)
                and selected_api_key is not None
                and not api_result_recorded
            ):
                api_key.record_result(
                    selected_api_key,
                    success=False,
                    latency_seconds=time.monotonic() - request_started_at,
                    error=exc,
                )
            last_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"15_semantic_verify_error_attempt{attempt}.json",
                {"error": last_error, "traceback": traceback.format_exc()},
            )
    raise RuntimeError(f"semantic verification failed after retries: {last_error}")


def aggregate(
    *,
    run_dir: Path,
    records: list[dict[str, Any]],
    failures: list[dict[str, Any]],
    model: str,
) -> dict[str, Any]:
    records.sort(key=lambda item: int(item["sample_rank"]))
    failures.sort(key=lambda item: int(item["sample_rank"]))
    by_status: dict[str, list[dict[str, Any]]] = {
        "pass": [],
        "repair": [],
        "reject": [],
    }
    answer_verdicts: Counter[str] = Counter()
    question_verdicts: Counter[str] = Counter()
    scientific_verdicts: Counter[str] = Counter()
    scientific_issue_types: Counter[str] = Counter()
    temporal_verdicts: Counter[str] = Counter()
    temporal_scopes: Counter[str] = Counter()
    claim_verdicts: Counter[str] = Counter()
    answer_issue_types: Counter[str] = Counter()
    question_issue_types: Counter[str] = Counter()
    method_reference_statuses: Counter[str] = Counter()
    method_names_by_status: dict[str, Counter[str]] = {}
    one_off_method_dependency_count = 0
    for record in records:
        verification = record["semantic_verification"]
        by_status[verification["status"]].append(record)
        question_verdicts[verification["question_verdict"]] += 1
        answer_verdicts[verification["answer_verdict"]] += 1
        scientific = verification.get("scientific_check") or {}
        scientific_verdicts[
            str(scientific.get("verdict") or "not_checked")
        ] += 1
        for issue in scientific.get("issues") or []:
            scientific_issue_types[str(issue.get("issue_type") or "other")] += 1
        temporal = verification.get("temporal_check") or {}
        temporal_verdicts[str(temporal.get("verdict") or "not_checked")] += 1
        temporal_scopes[str(temporal.get("knowledge_scope") or "not_checked")] += 1
        for check in verification["claim_checks"]:
            claim_verdicts[check["verdict"]] += 1
        for issue in verification["answer_check"]["issues"]:
            answer_issue_types[issue["issue_type"]] += 1
        for issue in verification["question_check"]["issues"]:
            question_issue_types[issue["issue_type"]] += 1
        method_reference = verification["question_check"].get(
            "method_reference"
        ) or {}
        method_status = str(method_reference.get("status") or "not_checked")
        method_reference_statuses[method_status] += 1
        status_names = method_names_by_status.setdefault(method_status, Counter())
        for method_name in method_reference.get("method_names") or []:
            status_names[str(method_name)] += 1
        one_off_method_dependency_count += bool(
            method_reference.get("one_off_result_dependency")
        )

    write_jsonl(run_dir / "verified_qa_100.jsonl", records)
    write_jsonl(run_dir / "verification_pass.jsonl", by_status["pass"])
    write_jsonl(run_dir / "verification_repair.jsonl", by_status["repair"])
    write_jsonl(run_dir / "verification_reject.jsonl", by_status["reject"])
    write_json(run_dir / "verification_failures.json", failures)
    contract_candidate_count = sum(
        1 for record in records if isinstance(record.get("qa_plan"), dict)
    )
    contract_records, contract_exclusions = contract_export_candidates(records)
    contract_outputs: dict[str, str] = {}
    if contract_records:
        contract_record_ids = {id(record) for record in contract_records}
        paths = {
            "all": run_dir / "final_sft_verified.jsonl",
            "pass": run_dir / "final_sft_pass.jsonl",
            "repair": run_dir / "final_sft_repair.jsonl",
            "reject": run_dir / "final_sft_reject.jsonl",
        }
        export_contract_records(paths["all"], contract_records)
        for status in ("pass", "repair", "reject"):
            export_contract_records(
                paths[status],
                [
                    record
                    for record in by_status[status]
                    if id(record) in contract_record_ids
                ],
            )
        contract_outputs = {key: str(path.resolve()) for key, path in paths.items()}
    summary = {
        "schema_version": SCHEMA_VERSION,
        "model": model,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested": len(records) + len(failures),
        "verified": len(records),
        "failed": len(failures),
        "status_counts": {key: len(value) for key, value in by_status.items()},
        "claim_verdict_counts": dict(claim_verdicts),
        "question_verdict_counts": dict(question_verdicts),
        "answer_verdict_counts": dict(answer_verdicts),
        "scientific_verdict_counts": dict(scientific_verdicts),
        "scientific_issue_type_counts": dict(scientific_issue_types),
        "temporal_verdict_counts": dict(temporal_verdicts),
        "temporal_knowledge_scope_counts": dict(temporal_scopes),
        "temporal_current_conflict_count": sum(
            bool((record["semantic_verification"].get("temporal_check") or {}).get(
                "conflicts_with_current_knowledge"
            ))
            and bool((record["semantic_verification"].get("temporal_check") or {}).get(
                "presented_as_current"
            ))
            for record in records
        ),
        "temporal_currentness_uncertain_count": sum(
            bool((record["semantic_verification"].get("temporal_check") or {}).get(
                "currentness_uncertain"
            ))
            for record in records
        ),
        "reasoning_evaluation": "not_performed",
        "method_reference_status_counts": dict(method_reference_statuses),
        "method_names_by_status": {
            status: dict(names.most_common())
            for status, names in sorted(method_names_by_status.items())
            if names
        },
        "one_off_method_dependency_count": one_off_method_dependency_count,
        "question_issue_type_counts": dict(question_issue_types),
        "answer_issue_type_counts": dict(answer_issue_types),
        "contract_candidate_count": contract_candidate_count,
        "contract_record_count": len(contract_records),
        "contract_exclusion_count": len(contract_exclusions),
        "contract_exclusions": contract_exclusions,
        "outputs": {
            "all": str((run_dir / "verified_qa_100.jsonl").resolve()),
            "pass": str((run_dir / "verification_pass.jsonl").resolve()),
            "repair": str((run_dir / "verification_repair.jsonl").resolve()),
            "reject": str((run_dir / "verification_reject.jsonl").resolve()),
            "failures": str((run_dir / "verification_failures.json").resolve()),
            "sft_contract": contract_outputs,
        },
    }
    write_json(run_dir / "verification_summary.json", summary)
    return summary


def verify_batch(
    *,
    run_dir: Path,
    input_jsonl: Path,
    api_key: ApiKeySource,
    base_url: str,
    model: str,
    workers: int,
    attempts: int,
    max_tokens: int,
    thinking_enabled: bool,
    force: bool = False,
    ranks: set[int] | None = None,
    bundle_run_dir: Path | None = None,
    pass_parts_dir: Path | None = None,
    pass_part_size: int = 100,
    reference_date: str | None = None,
) -> dict[str, Any]:
    reference_date = reference_date or current_verification_reference_date()
    write_json(
        run_dir / "verification_config.json",
        {
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "schema_version": SCHEMA_VERSION,
            "verification_reference_date": reference_date,
            "input_jsonl": str(input_jsonl.resolve()),
            "bundle_run_dir": (
                str(bundle_run_dir.resolve()) if bundle_run_dir is not None else None
            ),
            "model": model,
            "base_url": base_url,
            "api_key_account_count": (
                api_key.size if hasattr(api_key, "size") else 1
            ),
            "workers": workers,
            "attempts": attempts,
            "max_tokens": max_tokens,
            "thinking_enabled": thinking_enabled,
            "force": force,
            "selected_ranks": sorted(ranks) if ranks is not None else None,
            "pass_parts_dir": (
                str(pass_parts_dir.resolve()) if pass_parts_dir is not None else None
            ),
            "pass_part_size": pass_part_size,
        },
    )
    all_input_records = read_jsonl(input_jsonl)
    input_records = all_input_records
    if ranks is not None:
        input_records = [
            record for record in input_records if int(record["sample_rank"]) in ranks
        ]
        missing = ranks - {int(record["sample_rank"]) for record in input_records}
        if missing:
            raise ValueError(f"input JSONL does not contain ranks: {sorted(missing)}")

    verified: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    part_writer = (
        VerifiedPassPartWriter(pass_parts_dir, part_size=pass_part_size)
        if pass_parts_dir is not None
        else None
    )
    if force and part_writer is not None and part_writer.published_count:
        raise ValueError(
            "--force cannot reuse immutable pass parts; choose a new parts directory"
        )
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                verify_one,
                record=record,
                run_dir=run_dir,
                bundle_run_dir=bundle_run_dir,
                api_key=api_key,
                base_url=base_url,
                model=model,
                attempts=attempts,
                max_tokens=max_tokens,
                thinking_enabled=thinking_enabled,
                reference_date=reference_date,
                force=force,
            ): int(record["sample_rank"])
            for record in input_records
        }
        complete = 0
        for future in as_completed(futures):
            rank = futures[future]
            complete += 1
            try:
                record = future.result()
                if part_writer is not None:
                    part_writer.add(record)
                verified.append(record)
                status = record["semantic_verification"]["status"]
                event = {"rank": rank, "status": status}
            except Exception as exc:
                failure = {
                    "sample_rank": rank,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
                failures.append(failure)
                event = {"rank": rank, "status": "failed", "error": str(exc)}
            print(
                json.dumps(
                    {
                        "stage": "semantic_verify",
                        "progress": f"{complete}/{len(input_records)}",
                        **event,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    if part_writer is not None:
        part_writer.close()
    successful_by_rank = {int(record["sample_rank"]): record for record in verified}
    failed_ranks = {int(failure["sample_rank"]) for failure in failures}
    merged = []
    for source_record in all_input_records:
        rank = int(source_record["sample_rank"])
        if rank in successful_by_rank:
            merged.append(successful_by_rank[rank])
            continue
        if rank in failed_ranks:
            continue
        verified_path = run_dir / "samples" / f"{rank:04d}" / "16_verified_qa.json"
        if not verified_path.is_file():
            continue
        existing = load_json(verified_path)
        bundle_sample_dir = (bundle_run_dir or run_dir) / "samples" / f"{rank:04d}"
        bundle_path = bundle_sample_dir / "10_generation_bundle_auto.json"
        if not bundle_path.is_file():
            bundle_path = bundle_sample_dir / "10_generation_bundle_1_plus_15.json"
        if not bundle_path.is_file():
            continue
        bundle = load_json(bundle_path)
        prompt = build_semantic_verification_prompt(
            source_record,
            bundle,
            reference_date=reference_date,
        )
        if can_reuse_verified_record(
            existing,
            model=model,
            thinking_enabled=thinking_enabled,
            reference_date=reference_date,
            expected_prompt_sha256=prompt_sha256(prompt),
        ):
            merged.append(refresh_verified_record_decision(existing))
    return aggregate(
        run_dir=run_dir,
        records=merged,
        failures=failures,
        model=model,
    )


def main() -> None:
    args = parse_args()
    input_jsonl = args.input_jsonl or args.run_dir / "final_qa_100.jsonl"
    try:
        api_keys = load_api_key_pool(args.api_key_env)
    except ValueError:
        raise RuntimeError(f"environment variable {args.api_key_env} is required")
    ranks = None
    if args.ranks:
        ranks = {int(value.strip()) for value in args.ranks.split(",") if value.strip()}
    summary = verify_batch(
        run_dir=args.run_dir,
        input_jsonl=input_jsonl,
        api_key=api_keys,
        base_url=args.base_url,
        model=args.model,
        workers=args.workers,
        attempts=args.attempts,
        max_tokens=args.max_tokens,
        thinking_enabled=args.enable_thinking,
        force=args.force,
        ranks=ranks,
        bundle_run_dir=args.bundle_run_dir,
        pass_parts_dir=(
            args.pass_parts_dir or default_pass_parts_dir(args.run_dir)
        ),
        pass_part_size=args.pass_part_size,
        reference_date=args.reference_date,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
