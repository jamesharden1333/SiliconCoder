#!/usr/bin/env python3
"""Continuously verify generated QA parts and publish verified-pass parts."""

from __future__ import annotations

import os
import argparse
import collections
import json
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path
from typing import Any

try:
    from scripts.file_lock import acquire_nonblocking
except ModuleNotFoundError:  # direct `python scripts/watch_generated_parts_verify.py`
    from file_lock import acquire_nonblocking

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.generated_qa_parts import PART_PATTERN
from scripts.qa_runtime import load_api_key_pool
from scripts.verified_pass_parts import VerifiedPassPartWriter
from scripts.verify_qa_batch import read_jsonl, verify_one, write_json, write_jsonl
from verifier.claim_semantic import current_verification_reference_date


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generated-parts-dir", type=Path, required=True)
    parser.add_argument("--generation-run-dir", type=Path, required=True)
    parser.add_argument("--verify-run-dir", type=Path, required=True)
    parser.add_argument("--verified-parts-dir", type=Path, required=True)
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", "http://localhost:8000/v1"))
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--api-key-env", default="VERIFY_API_KEY")
    parser.add_argument(
        "--post-source-api-key-env",
        help=(
            "After generation completes, drain active parts and switch to this "
            "API-key pool before verifying the remaining backlog."
        ),
    )
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--parallel-parts", type=int, default=2)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--max-tokens", type=int, default=12_288)
    parser.add_argument("--verified-part-size", type=int, default=100)
    parser.add_argument("--poll-seconds", type=float, default=15.0)
    parser.add_argument("--retry-seconds", type=float, default=60.0)
    parser.add_argument("--reference-date")
    args = parser.parse_args()
    for field in (
        "workers",
        "parallel_parts",
        "attempts",
        "max_tokens",
        "verified_part_size",
    ):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    if args.poll_seconds <= 0 or args.retry_seconds < 0:
        parser.error("poll seconds must be positive and retry seconds non-negative")
    return args


def read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def discover_parts(directory: Path) -> list[Path]:
    matched = []
    for path in directory.glob("part-*.jsonl"):
        match = PART_PATTERN.fullmatch(path.name)
        if match:
            matched.append((int(match.group(1)), path))
    matched.sort()
    if [number for number, _path in matched] != list(
        range(1, len(matched) + 1)
    ):
        raise ValueError("generated QA part numbers must be contiguous from 1")
    return [path for _number, path in matched]


def part_run_dir(verify_run_dir: Path, part_path: Path) -> Path:
    return verify_run_dir / "stream_parts" / part_path.stem


def completed_part_records(
    verify_run_dir: Path, part_path: Path
) -> list[dict[str, Any]] | None:
    directory = part_run_dir(verify_run_dir, part_path)
    summary = read_json_object(directory / "summary.json")
    if not summary or summary.get("complete") is not True:
        return None
    return read_jsonl(directory / "verified_records.jsonl")


def verify_part(
    *,
    args: argparse.Namespace,
    part_path: Path,
    api_keys: Any,
    reference_date: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    records = read_jsonl(part_path)
    verified: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(
                verify_one,
                record=record,
                run_dir=args.verify_run_dir,
                bundle_run_dir=args.generation_run_dir,
                api_key=api_keys,
                base_url=args.base_url,
                model=args.model,
                attempts=args.attempts,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                reference_date=reference_date,
                force=False,
            ): int(record["sample_rank"])
            for record in records
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            rank = futures[future]
            try:
                record = future.result()
                verified.append(record)
                event = {
                    "status": record["semantic_verification"]["status"]
                }
            except Exception as exc:
                failures.append(
                    {
                        "sample_rank": rank,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "traceback": traceback.format_exc(),
                    }
                )
                event = {"status": "failed", "error": str(exc)}
            print(
                json.dumps(
                    {
                        "stage": "stream_verify",
                        "part": part_path.name,
                        "progress": f"{completed}/{len(records)}",
                        "sample_rank": rank,
                        **event,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    verified.sort(key=lambda item: int(item["sample_rank"]))
    failures.sort(key=lambda item: int(item["sample_rank"]))
    directory = part_run_dir(args.verify_run_dir, part_path)
    directory.mkdir(parents=True, exist_ok=True)
    write_jsonl(directory / "verified_records.jsonl", verified)
    write_json(directory / "failures.json", failures)
    status_counts = collections.Counter(
        record["semantic_verification"]["status"] for record in verified
    )
    write_json(
        directory / "summary.json",
        {
            "schema_version": "stream-verify-part-v1",
            "source_part": str(part_path.resolve()),
            "input_count": len(records),
            "verified_count": len(verified),
            "failure_count": len(failures),
            "status_counts": dict(status_counts),
            "reference_date": reference_date,
            "complete": not failures and len(verified) == len(records),
        },
    )
    return verified, failures


def write_state(
    path: Path,
    *,
    parts: list[Path],
    source_complete: bool,
    completed_names: set[str],
    pass_writer: VerifiedPassPartWriter,
    reference_date: str,
    workers: int,
    active_api_key_env: str,
    account_count: int,
    active_parts: list[str],
    complete: bool,
) -> None:
    write_json(
        path,
        {
            "schema_version": "stream-verify-watcher-v1",
            "updated_at_epoch": time.time(),
            "generated_parts_discovered": len(parts),
            "generation_complete": source_complete,
            "verify_parts_complete": len(completed_names),
            "verified_pass_parts_published": pass_writer.part_count,
            "verified_pass_records_published": pass_writer.published_count,
            "reference_date": reference_date,
            "workers": workers,
            "active_api_key_env": active_api_key_env,
            "account_count": account_count,
            "parallel_parts": len(active_parts),
            "thinking_enabled": False,
            "active_part": active_parts[0] if active_parts else None,
            "active_parts": active_parts,
            "complete": complete,
        },
    )


def main() -> None:
    args = parse_args()
    args.verify_run_dir.mkdir(parents=True, exist_ok=True)
    lock_handle = (args.verify_run_dir / "stream_watcher.lock").open("a+")
    try:
        acquire_nonblocking(lock_handle)
    except BlockingIOError as exc:
        raise SystemExit("another stream Verify watcher holds the run lock") from exc

    config_path = args.verify_run_dir / "stream_config.json"
    existing_config = read_json_object(config_path) or {}
    reference_date = (
        args.reference_date
        or str(existing_config.get("reference_date") or "")
        or current_verification_reference_date()
    )
    write_json(
        config_path,
        {
            "schema_version": "stream-verify-config-v1",
            "generated_parts_dir": str(args.generated_parts_dir.resolve()),
            "generation_run_dir": str(args.generation_run_dir.resolve()),
            "verified_parts_dir": str(args.verified_parts_dir.resolve()),
            "base_url": args.base_url,
            "model": args.model,
            "api_key_env": args.api_key_env,
            "post_source_api_key_env": args.post_source_api_key_env,
            "workers": args.workers,
            "parallel_parts": args.parallel_parts,
            "attempts": args.attempts,
            "max_tokens": args.max_tokens,
            "reference_date": reference_date,
            "thinking_enabled": False,
        },
    )
    api_keys = load_api_key_pool(args.api_key_env)
    active_api_key_env = args.api_key_env
    pass_writer = VerifiedPassPartWriter(
        args.verified_parts_dir,
        part_size=args.verified_part_size,
    )
    completed_names: set[str] = set()
    retry_not_before: dict[str, float] = {}
    state_path = args.verify_run_dir / "stream_watcher_state.json"
    with ThreadPoolExecutor(max_workers=args.parallel_parts) as part_executor:
        active: dict[Any, Path] = {}
        while True:
            for future, part_path in list(active.items()):
                if not future.done():
                    continue
                del active[future]
                try:
                    records, failures = future.result()
                except Exception as exc:
                    retry_not_before[part_path.name] = (
                        time.time() + args.retry_seconds
                    )
                    print(
                        json.dumps(
                            {
                                "stage": "stream_verify_part",
                                "part": part_path.name,
                                "status": "failed",
                                "error": f"{type(exc).__name__}: {exc}",
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    continue
                if failures:
                    retry_not_before[part_path.name] = (
                        time.time() + args.retry_seconds
                    )
                    continue
                for record in records:
                    pass_writer.add(record)
                completed_names.add(part_path.name)

            parts = (
                discover_parts(args.generated_parts_dir)
                if args.generated_parts_dir.exists()
                else []
            )
            source_manifest = read_json_object(
                args.generated_parts_dir / "manifest.json"
            ) or {}
            source_complete = source_manifest.get("complete") is True
            active_names = {path.name for path in active.values()}

            waiting_for_pool_switch = bool(
                source_complete
                and args.post_source_api_key_env
                and active_api_key_env != args.post_source_api_key_env
            )
            if waiting_for_pool_switch and not active:
                api_keys = load_api_key_pool(args.post_source_api_key_env)
                active_api_key_env = args.post_source_api_key_env
                waiting_for_pool_switch = False
                print(
                    json.dumps(
                        {
                            "stage": "stream_verify_pool_switch",
                            "status": "complete",
                            "api_key_env": active_api_key_env,
                            "account_count": api_keys.size,
                            "cached_results_reused": True,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

            for part_path in parts:
                if (
                    part_path.name in completed_names
                    or part_path.name in active_names
                ):
                    continue
                records = completed_part_records(args.verify_run_dir, part_path)
                if records is None:
                    continue
                for record in records:
                    pass_writer.add(record)
                completed_names.add(part_path.name)

            available_slots = (
                0
                if waiting_for_pool_switch
                else args.parallel_parts - len(active)
            )
            candidates = [
                part_path
                for part_path in parts
                if part_path.name not in completed_names
                and part_path.name not in active_names
                and time.time()
                >= retry_not_before.get(part_path.name, 0.0)
            ][:available_slots]
            for candidate in candidates:
                future = part_executor.submit(
                    verify_part,
                    args=args,
                    part_path=candidate,
                    api_keys=api_keys,
                    reference_date=reference_date,
                )
                active[future] = candidate

            active_part_names = sorted(path.name for path in active.values())
            complete = bool(
                source_complete
                and parts
                and len(completed_names) == len(parts)
                and not active
            )
            if complete:
                pass_writer.close()
            write_state(
                state_path,
                parts=parts,
                source_complete=source_complete,
                completed_names=completed_names,
                pass_writer=pass_writer,
                reference_date=reference_date,
                workers=args.workers,
                active_api_key_env=active_api_key_env,
                account_count=api_keys.size,
                active_parts=active_part_names,
                complete=complete,
            )
            if complete:
                return
            if active:
                wait(
                    tuple(active),
                    timeout=args.poll_seconds,
                    return_when=FIRST_COMPLETED,
                )
            else:
                time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
