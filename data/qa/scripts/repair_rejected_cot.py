#!/usr/bin/env python3
"""Repair rejected Q-only CoT records and re-review them before training use.

The source routing artifacts are never modified.  Repaired outputs are written to
``<run-dir>/repaired`` by default, and only candidates that pass the same
claim/evidence reviewer are merged into the trainable exports.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from openai import OpenAI

from cot import cot_repair, qonly
from cot.routing import (
    ROUTE_Q_ONLY,
    base_v13_record,
    build_mixed_train_record,
    canonical_hash,
    validate_enriched_record,
    validate_mixed_train_record,
)
from scripts.run_cot_routing import (
    DEFAULT_REVIEW_USER_AGENT,
    create_json_exclusive,
    ensure_manifest,
    read_json_object,
    sample_cache_directory,
    source_file_sha256,
    write_json_atomic,
    write_jsonl_atomic,
)


REPAIR_POLICY_VERSION = "v13_qonly_rejected_repair_v3"
REPAIR_PROMPT_VERSION = "kimi_k3_minimal_local_semantic_edit_v1"
REPAIR_MODULE_PATH = PROJECT_ROOT / "cot" / "cot_repair.py"
REPAIR_MAX_TOKENS = 32768
THINK_RE = re.compile(r"^<think>\s*(.*?)\s*</think>\s*(.*)$", re.DOTALL)
THINK_TAG_PATTERN = re.compile(r"<\s*/?\s*think\b", flags=re.IGNORECASE)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-dir",
        type=Path,
        required=True,
        help="CoT routing directory containing v13_cot_enriched.jsonl.",
    )
    parser.add_argument(
        "--input-jsonl",
        type=Path,
        help="Override the default <run-dir>/v13_cot_enriched.jsonl input.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Default: <run-dir>/repaired. The source artifacts are not overwritten.",
    )
    parser.add_argument("--env-file", type=Path, default=PROJECT_ROOT / ".env")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-attempts", type=int, default=1)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-partial", action="store_true")

    parser.add_argument("--repair-base-url")
    parser.add_argument("--repair-model")
    parser.add_argument("--repair-api-key-env", default="KIMI_API_KEY")

    parser.add_argument("--review-base-url")
    parser.add_argument("--review-model")
    parser.add_argument("--review-api-key-env")
    parser.add_argument("--review-max-output-tokens", type=int)
    parser.add_argument("--review-attempts", type=int)
    parser.add_argument("--review-user-agent")

    args = parser.parse_args()
    for name in ("workers", "max_attempts"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.review_max_output_tokens is not None and args.review_max_output_tokens < 1:
        parser.error("--review-max-output-tokens must be positive")
    if args.review_attempts is not None and args.review_attempts < 1:
        parser.error("--review-attempts must be positive")
    if args.max_attempts != 1:
        parser.error("the attached one-shot repair contract requires --max-attempts=1")
    return args


def load_env_file(path: Path) -> None:
    """Load a simple KEY=VALUE file without replacing exported variables."""

    if not path.is_file():
        return
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        if not separator or not name.strip():
            raise ValueError(f"invalid environment assignment at {path}:{line_number}")
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(name, value)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON at {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number} must contain an object")
            rows.append(value)
    if not rows:
        raise ValueError(f"input JSONL is empty: {path}")
    return rows


def split_content(content: str) -> tuple[str, str]:
    match = THINK_RE.match(content)
    if not match:
        raise ValueError("sft_output must contain <think>...</think>")
    return match.group(1), match.group(2)


def original_cot_answer(record: dict[str, Any]) -> tuple[str, str]:
    thinking = record.get("thinking")
    if not isinstance(thinking, dict):
        raise ValueError("record needs a thinking object")
    formatted = thinking.get("formatted_output")
    if not isinstance(formatted, str):
        raise ValueError("thinking.formatted_output must be a string")
    cot, answer = split_content(formatted)
    if (
        cot != thinking.get("reasoning_content", "").strip()
        or answer != thinking.get("answer_content", "").strip()
    ):
        raise ValueError("thinking fields disagree with formatted_output")
    return cot, answer


def reject_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, record in enumerate(records, start=1):
        validate_enriched_record(record)
        sample_id = record.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id:
            raise ValueError(f"input record {index} has no sample_id")
        if sample_id in seen:
            raise ValueError(f"duplicate sample_id: {sample_id}")
        seen.add(sample_id)
        thinking = record.get("thinking")
        if (
            record.get("none_CoT") is False
            and record.get("thinking_path") == ROUTE_Q_ONLY
            and isinstance(thinking, dict)
            and thinking.get("status") == "reject"
        ):
            selected.append(record)
    return selected


def compact_references(record: dict[str, Any]) -> list[dict[str, Any]]:
    return qonly.references_from_v13(record)


def ground_truth_claims(record: dict[str, Any]) -> list[str]:
    claims = record.get("supporting_claims")
    if not isinstance(claims, list) or not claims:
        raise ValueError("V13 record needs non-empty supporting_claims")
    values: list[str] = []
    for index, item in enumerate(claims, start=1):
        claim = item.get("claim") if isinstance(item, dict) else None
        if not isinstance(claim, str) or not claim.strip():
            raise ValueError(f"supporting_claims[{index}].claim must be non-empty")
        values.append(claim)
    return values


def repair_facts(record: dict[str, Any]) -> str:
    return "\n".join(f"- {claim}" for claim in ground_truth_claims(record))


def build_repair_messages(
    record: dict[str, Any],
    reasoning_tokens: int,
) -> list[dict[str, str]]:
    """Build the attached repair script's system and user prompts verbatim."""

    if not isinstance(reasoning_tokens, int) or reasoning_tokens <= 0:
        raise ValueError("reasoning_tokens must be a positive integer")
    cot, answer = original_cot_answer(record)
    paragraph_count = len(
        [paragraph for paragraph in cot.split("\n\n") if paragraph.strip()]
    )
    system_prompt = cot_repair.SYSTEM_PROMPT.replace(
        "{facts}", repair_facts(record).strip()
    )
    user_prompt = f"""Question:
{record['question'].strip()}

Original informal working draft ({reasoning_tokens} source-reported reasoning tokens,
{paragraph_count} paragraphs):
{cot}

Original final answer (use as its own style and format template):
{answer}

Return {{"reasoning": "...", "final_answer": "..."}}."""
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def parse_candidate_content(content: str) -> dict[str, str]:
    try:
        value = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Model did not return valid JSON: {content[:200]!r}"
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeError("Model response must be a JSON object")
    missing = {"reasoning", "final_answer"} - value.keys()
    if missing:
        raise RuntimeError(f"Model response is missing fields: {sorted(missing)}")
    reasoning = str(value["reasoning"]).strip()
    final_answer = str(value["final_answer"]).strip()
    if not reasoning or not final_answer:
        raise RuntimeError("Model returned empty reasoning or final_answer")
    return {"cot": reasoning, "answer": final_answer}


def validate_repaired_candidate(
    candidate: dict[str, str],
    record: dict[str, Any],
    *,
    source_reasoning_tokens: int,
    repaired_reasoning_tokens: int,
) -> dict[str, int]:
    reasoning = candidate["cot"]
    answer = candidate["answer"]
    if not reasoning.strip() or not answer.strip():
        raise ValueError("cot and answer must be non-empty")
    if THINK_TAG_PATTERN.search(reasoning) or THINK_TAG_PATTERN.search(answer):
        raise ValueError("cot and answer fields must not contain think tags")
    for name, value in (
        ("source_reasoning_tokens", source_reasoning_tokens),
        ("repaired_reasoning_tokens", repaired_reasoning_tokens),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")

    minimum_tokens = math.ceil(source_reasoning_tokens * 0.97)
    maximum_tokens = math.floor(source_reasoning_tokens * 1.03)

    original_cot, original_answer = original_cot_answer(record)
    return {
        "original_cot_chars": len(original_cot),
        "repaired_cot_chars": len(reasoning),
        "original_answer_chars": len(original_answer),
        "repaired_answer_chars": len(answer),
        "source_reasoning_tokens": source_reasoning_tokens,
        "repaired_reasoning_tokens": repaired_reasoning_tokens,
        "minimum_reasoning_tokens": minimum_tokens,
        "maximum_reasoning_tokens": maximum_tokens,
    }


def extract_chat_content(response: dict[str, Any]) -> str:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("repair response has no choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ValueError("repair response choice must be an object")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError("repair response has no message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("repair response has no message content")
    return content


def request_repair(
    client: OpenAI,
    *,
    model: str,
    messages: list[dict[str, str]],
) -> dict[str, Any]:
    return cot_repair.request_repair_completion(
        client,
        model=model,
        messages=messages,
        max_tokens=REPAIR_MAX_TOKENS,
    )


def qonly_candidate(candidate: dict[str, str]) -> dict[str, str]:
    return {
        "candidate_id": "candidate_1",
        "original_reasoning_content": candidate["cot"],
        "original_answer_content": candidate["answer"],
    }


def review_candidate(
    record: dict[str, Any],
    candidate: dict[str, str],
    *,
    api_key: str,
    base_url: str,
    user_agent: str,
    model: str,
    max_output_tokens: int,
    attempts: int,
) -> dict[str, Any]:
    return qonly.runtime.run_candidate_gate(
        api_key,
        base_url,
        user_agent,
        model,
        max_output_tokens,
        record["question"],
        qonly_candidate(candidate),
        compact_references(record),
        attempts,
        False,
    )


def build_repaired_thinking(
    record: dict[str, Any],
    candidate: dict[str, str],
    verifier: dict[str, Any],
    lengths: dict[str, int],
    *,
    repair_model: str,
    repair_base_url: str,
    attempt_count: int,
) -> dict[str, Any]:
    status = verifier["final"]["verdict"]
    reasoning = candidate["cot"]
    answer = candidate["answer"]
    original = record["thinking"]
    original_hash = original.get("candidate_content_sha256")
    if not isinstance(original_hash, str):
        original_hash = canonical_hash(
            {
                "reasoning": original["reasoning_content"],
                "answer": original["answer_content"],
            }
        )
    return {
        "adapter_version": REPAIR_POLICY_VERSION,
        "route": ROUTE_Q_ONLY,
        "status": status,
        "eligible_for_sft": status == "pass",
        "reasoning_content": reasoning,
        "answer_content": answer,
        "formatted_output": qonly.runtime.format_sft_output(reasoning, answer),
        "candidate_content_sha256": canonical_hash(
            {"reasoning": reasoning, "answer": answer}
        ),
        "verifier": verifier,
        "reference_influence": "repair_with_reference_claims",
        "content_transform": "minimal_local_semantic_edit",
        "answer_polish": False,
        "resampling": False,
        "repair": {
            "policy_version": REPAIR_POLICY_VERSION,
            "prompt_version": REPAIR_PROMPT_VERSION,
            "original_status": original["status"],
            "original_candidate_content_sha256": original_hash,
            "original_verifier_final_sha256": canonical_hash(
                original.get("verifier", {}).get("final")
            ),
            "repair_model": repair_model,
            "repair_base_url": repair_base_url.rstrip("/"),
            "attempt_count": attempt_count,
            "lengths": lengths,
        },
    }


def validate_repaired_thinking(
    thinking: dict[str, Any],
    record: dict[str, Any],
) -> bool:
    try:
        status = thinking.get("status")
        reasoning = thinking.get("reasoning_content")
        answer = thinking.get("answer_content")
        if (
            thinking.get("adapter_version") != REPAIR_POLICY_VERSION
            or thinking.get("route") != ROUTE_Q_ONLY
            or status not in qonly.runtime.VALID_VERDICTS
            or thinking.get("eligible_for_sft") is not (status == "pass")
            or not isinstance(reasoning, str)
            or not isinstance(answer, str)
            or thinking.get("formatted_output")
            != qonly.runtime.format_sft_output(reasoning, answer)
            or thinking.get("candidate_content_sha256")
            != canonical_hash({"reasoning": reasoning, "answer": answer})
        ):
            return False
        candidate = {
            "candidate_id": "candidate_1",
            "original_reasoning_content": reasoning,
            "original_answer_content": answer,
            "verifier": thinking.get("verifier"),
        }
        repair = thinking.get("repair")
        if not isinstance(repair, dict):
            return False
        lengths = repair.get("lengths")
        if not isinstance(lengths, dict):
            return False
        validate_repaired_candidate(
            {
                "cot": reasoning,
                "answer": answer,
            },
            record,
            source_reasoning_tokens=lengths["source_reasoning_tokens"],
            repaired_reasoning_tokens=lengths["repaired_reasoning_tokens"],
        )
        return (
            thinking.get("verifier", {}).get("final", {}).get("verdict") == status
            and thinking.get("reference_influence")
            == "repair_with_reference_claims"
            and thinking.get("content_transform") == "minimal_local_semantic_edit"
            and thinking.get("answer_polish") is False
            and thinking.get("resampling") is False
            and qonly.runtime.validate_stored_verifier(
                candidate,
                compact_references(record),
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


def repair_cache_key(
    record: dict[str, Any],
    execution_config: dict[str, Any],
) -> str:
    return canonical_hash(
        {
            "policy_version": REPAIR_POLICY_VERSION,
            "prompt_version": REPAIR_PROMPT_VERSION,
            "source_sha256": canonical_hash(record),
            "execution_config": execution_config,
        }
    )


def load_cached_repair(
    path: Path,
    *,
    cache_key: str,
    record: dict[str, Any],
) -> dict[str, Any] | None:
    value = read_json_object(path)
    if value is None:
        return None
    thinking = value.get("thinking")
    if not (
        set(value)
        == {
            "cache_key",
            "sample_id",
            "source_sha256",
            "success",
            "attempt_count",
            "thinking",
        }
        and value.get("cache_key") == cache_key
        and value.get("sample_id") == record.get("sample_id")
        and value.get("source_sha256") == canonical_hash(record)
        and isinstance(value.get("success"), bool)
        and isinstance(value.get("attempt_count"), int)
        and isinstance(thinking, dict)
        and validate_repaired_thinking(thinking, record)
        and value.get("success") is (thinking.get("status") == "pass")
    ):
        return None
    return value


def read_or_create_messages(
    path: Path,
    messages: list[dict[str, str]],
) -> None:
    value = {"messages": messages}
    stored = read_json_object(path)
    if stored is not None:
        if stored != value:
            raise ValueError(f"stored messages do not match current repair state: {path}")
        return
    if path.exists():
        raise ValueError(f"stored repair messages are unreadable: {path}")
    write_json_atomic(path, value)


def archive_failed_repair_attempt(attempt_dir: Path) -> None:
    failure_root = attempt_dir.parent / "failed_attempts"
    failure_root.mkdir(parents=True, exist_ok=True)
    existing = [
        path
        for path in failure_root.glob("attempt-*")
        if path.is_dir() and path.name[8:].isdigit()
    ]
    number = max((int(path.name[8:]) for path in existing), default=0) + 1
    attempt_dir.replace(failure_root / f"attempt-{number:04d}")


def tokenizer_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/v1"):
        normalized = normalized[:-3]
    return f"{normalized}/tokenize"


def tokenize_text(
    *,
    api_key: str,
    base_url: str,
    model: str,
    text: str,
) -> int:
    body = json.dumps({"model": model, "prompt": text}, ensure_ascii=False).encode(
        "utf-8"
    )
    request = urllib.request.Request(
        tokenizer_url(base_url),
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60.0) as response:
            value = json.load(response)
    except (OSError, TimeoutError, urllib.error.HTTPError) as exc:
        raise RuntimeError(f"Kimi tokenizer request failed: {exc}") from exc
    count = value.get("count") if isinstance(value, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise RuntimeError("Kimi tokenizer response has no positive count")
    return count


def read_or_count_tokens(
    path: Path,
    *,
    api_key: str,
    base_url: str,
    model: str,
    text: str,
) -> int:
    text_sha256 = canonical_hash(text)
    stored = read_json_object(path)
    if stored is not None:
        count = stored.get("count")
        if (
            stored.get("text_sha256") != text_sha256
            or stored.get("model") != model
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count <= 0
        ):
            raise ValueError(f"stored token count does not match repair input: {path}")
        return count
    if path.exists():
        raise ValueError(f"stored token count is unreadable: {path}")
    count = tokenize_text(
        api_key=api_key,
        base_url=base_url,
        model=model,
        text=text,
    )
    write_json_atomic(
        path,
        {"model": model, "text_sha256": text_sha256, "count": count},
    )
    return count


def process_one(
    record: dict[str, Any],
    *,
    sample_root: Path,
    execution_config: dict[str, Any],
    client: OpenAI,
    repair_api_key: str,
    repair_model: str,
    repair_base_url: str,
    review_api_key: str,
    review_base_url: str,
    review_user_agent: str,
    review_model: str,
    review_max_output_tokens: int,
    review_attempts: int,
    max_attempts: int,
    resume: bool,
) -> dict[str, Any]:
    if max_attempts != 1:
        raise ValueError("the attached repair contract permits exactly one model call")
    sample_id = record["sample_id"]
    directory = sample_cache_directory(sample_root, sample_id)
    directory.mkdir(parents=True, exist_ok=True)
    cache_path = directory / "result.json"
    cache_key = repair_cache_key(record, execution_config)
    if resume:
        cached = load_cached_repair(
            cache_path,
            cache_key=cache_key,
            record=record,
        )
        if cached is not None:
            return {"sample_id": sample_id, "cached": True, "result": cached}
    elif cache_path.exists():
        raise ValueError(f"repair cache already exists for {sample_id}; use --resume")

    original_reasoning, _original_answer = original_cot_answer(record)
    try:
        source_reasoning_tokens = read_or_count_tokens(
            directory / "source_reasoning_tokens.json",
            api_key=repair_api_key,
            base_url=repair_base_url,
            model=repair_model,
            text=original_reasoning,
        )
    except Exception as exc:
        return {
            "sample_id": sample_id,
            "cached": False,
            "technical_error": f"{type(exc).__name__}: {exc}",
        }

    messages = build_repair_messages(record, source_reasoning_tokens)
    attempt = 1
    attempt_dir = directory / "attempt_01"
    if resume and attempt_dir.is_dir():
        response_exists = (attempt_dir / "repair_response.json").is_file()
        retryable_failure = (
            (attempt_dir / "request_error.json").is_file()
            or (attempt_dir / "candidate_error.json").is_file()
            or (
                (attempt_dir / "request_started.json").is_file()
                and not response_exists
            )
        )
        if retryable_failure:
            archive_failed_repair_attempt(attempt_dir)
    attempt_dir.mkdir(parents=True, exist_ok=True)
    read_or_create_messages(attempt_dir / "request_messages.json", messages)
    messages_hash = canonical_hash(messages)
    claim_path = attempt_dir / "request_started.json"
    response_path = attempt_dir / "repair_response.json"
    response = read_json_object(response_path)
    if response_path.exists() and response is None:
        return {
            "sample_id": sample_id,
            "cached": False,
            "technical_error": "stored repair response is unreadable",
        }
    if response is None:
        if claim_path.exists():
            return {
                "sample_id": sample_id,
                "cached": False,
                "technical_error": "one-shot request started without a durable response",
            }
        claim = {
            "policy_version": REPAIR_POLICY_VERSION,
            "sample_id": sample_id,
            "source_sha256": canonical_hash(record),
            "attempt": attempt,
            "messages_sha256": messages_hash,
            "request_policy": "exactly_one_repair_model_call",
        }
        if not create_json_exclusive(claim_path, claim):
            return {
                "sample_id": sample_id,
                "cached": False,
                "technical_error": "another process claimed this repair request",
            }
        started_at = time.perf_counter()
        try:
            response = request_repair(
                client,
                model=repair_model,
                messages=copy.deepcopy(messages),
            )
            write_json_atomic(response_path, response)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            write_json_atomic(
                attempt_dir / "request_error.json",
                {"error": error, "elapsed_seconds": time.perf_counter() - started_at},
            )
            return {"sample_id": sample_id, "cached": False, "technical_error": error}
        write_json_atomic(
            attempt_dir / "request_timing.json",
            {"elapsed_seconds": time.perf_counter() - started_at},
        )

    try:
        candidate = parse_candidate_content(extract_chat_content(response))
        repaired_reasoning_tokens = read_or_count_tokens(
            attempt_dir / "repaired_reasoning_tokens.json",
            api_key=repair_api_key,
            base_url=repair_base_url,
            model=repair_model,
            text=candidate["cot"],
        )
        lengths = validate_repaired_candidate(
            candidate,
            record,
            source_reasoning_tokens=source_reasoning_tokens,
            repaired_reasoning_tokens=repaired_reasoning_tokens,
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        write_json_atomic(attempt_dir / "candidate_error.json", {"error": error})
        return {"sample_id": sample_id, "cached": False, "technical_error": error}
    write_json_atomic(attempt_dir / "candidate.json", {**candidate, "lengths": lengths})

    verifier_path = attempt_dir / "review.json"
    verifier = read_json_object(verifier_path)
    if verifier_path.exists() and verifier is None:
        return {
            "sample_id": sample_id,
            "cached": False,
            "technical_error": "stored repair review is unreadable",
        }
    if verifier is not None:
        stored_candidate = qonly_candidate(candidate)
        stored_candidate["verifier"] = verifier
        if not qonly.runtime.validate_stored_verifier(
            stored_candidate,
            compact_references(record),
        ):
            return {
                "sample_id": sample_id,
                "cached": False,
                "technical_error": "stored repair review failed integrity validation",
            }
    else:
        try:
            verifier = review_candidate(
                record,
                candidate,
                api_key=review_api_key,
                base_url=review_base_url,
                user_agent=review_user_agent,
                model=review_model,
                max_output_tokens=review_max_output_tokens,
                attempts=review_attempts,
            )
            write_json_atomic(verifier_path, verifier)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            write_json_atomic(attempt_dir / "review_error.json", {"error": error})
            return {"sample_id": sample_id, "cached": False, "technical_error": error}

    thinking = build_repaired_thinking(
        record,
        candidate,
        verifier,
        lengths,
        repair_model=repair_model,
        repair_base_url=repair_base_url,
        attempt_count=attempt,
    )
    if not validate_repaired_thinking(thinking, record):
        return {
            "sample_id": sample_id,
            "cached": False,
            "technical_error": "constructed repair result failed integrity validation",
        }
    result = {
        "cache_key": cache_key,
        "sample_id": sample_id,
        "source_sha256": canonical_hash(record),
        "success": thinking["status"] == "pass",
        "attempt_count": attempt,
        "thinking": thinking,
    }
    write_json_atomic(cache_path, result)
    return {"sample_id": sample_id, "cached": False, "result": result}


def apply_successful_repairs(
    records: list[dict[str, Any]],
    results_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for source in records:
        row = copy.deepcopy(source)
        outcome = results_by_id.get(source["sample_id"])
        if outcome and outcome.get("success") is True:
            row["thinking"] = copy.deepcopy(outcome["thinking"])
        validate_enriched_record(row, expected_original=base_v13_record(source))
        merged.append(row)
    return merged


def thinking_train_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for row in records:
        if (
            row["split"] == "train"
            and not row["none_CoT"]
            and row["thinking"]["eligible_for_sft"]
        ):
            rows.append(
                {
                    "sample_id": row["sample_id"],
                    "question": row["question"],
                    "route": row["thinking_path"],
                    "reasoning_content": row["thinking"]["reasoning_content"],
                    "answer_content": row["thinking"]["answer_content"],
                    "formatted_output": row["thinking"]["formatted_output"],
                }
            )
    return rows


def repaired_sample_record(
    source: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    original = source["thinking"]
    repaired = result["thinking"]
    original_content = original["formatted_output"]
    repaired_content = repaired["formatted_output"]
    return {
        "sample_id": source["sample_id"],
        "question": source["question"],
        "cot": repaired["reasoning_content"],
        "answer": repaired["answer_content"],
        "evidence": compact_references(source),
        "original_content": original_content,
        "repaired_content": repaired_content,
        "original_char_count": len(original_content),
        "repaired_char_count": len(repaired_content),
        "char_count_diff": len(repaired_content) - len(original_content),
        "review_status": repaired["status"],
        "eligible_for_sft": repaired["eligible_for_sft"],
        "attempt_count": result["attempt_count"],
    }


def load_qonly_execution_config(run_dir: Path) -> dict[str, Any]:
    manifest = read_json_object(run_dir / "execution_manifest.json")
    if not manifest:
        return {}
    routes = manifest.get("route_configs")
    if not isinstance(routes, dict):
        return {}
    config = routes.get(ROUTE_Q_ONLY)
    return config if isinstance(config, dict) else {}


def env_policy_name(value: Any, fallback: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        return value
    return fallback


def resolve_runtime_config(args: argparse.Namespace) -> dict[str, Any]:
    route_config = load_qonly_execution_config(args.run_dir)
    repair_base_url = args.repair_base_url or os.environ.get("KIMI_BASE_URL")
    if not repair_base_url:
        raise RuntimeError(
            "missing repair base URL; set KIMI_BASE_URL or pass --repair-base-url"
        )
    repair_model = (
        args.repair_model
        or os.environ.get("KIMI_MODEL")
        or route_config.get("teacher_model")
        or "moonshotai/Kimi-K3"
    )
    review_base_url = (
        args.review_base_url
        or route_config.get("review_base_url")
        or os.environ.get("OPENAI_BASE_URL")
        or repair_base_url
    )
    review_model = (
        args.review_model
        or route_config.get("review_model")
        or os.environ.get("OPENAI_MODEL")
        or repair_model
    )
    review_key_env = (
        args.review_api_key_env
        or env_policy_name(route_config.get("review_auth_policy"), "OPENAI_API_KEY")
    )
    return {
        "repair": {
            "base_url": repair_base_url.rstrip("/"),
            "model": repair_model,
            "api_key_env": args.repair_api_key_env,
            "max_tokens": REPAIR_MAX_TOKENS,
            "model_calls_per_sample": 1,
            "tokenizer_url": tokenizer_url(repair_base_url),
        },
        "review": {
            "base_url": str(review_base_url),
            "model": str(review_model),
            "api_key_env": review_key_env,
            "max_output_tokens": (
                args.review_max_output_tokens
                or int(route_config.get("review_max_output_tokens") or 4096)
            ),
            "attempts": (
                args.review_attempts
                or int(route_config.get("review_attempts") or 4)
            ),
            "user_agent": (
                args.review_user_agent
                or route_config.get("review_user_agent")
                or DEFAULT_REVIEW_USER_AGENT
            ),
            "claims_first_evidence_fallback": False,
        },
        "max_repair_attempts": args.max_attempts,
        "reasoning_token_ratio": {
            "minimum": "0.97",
            "maximum": "1.03",
            "enforcement": "prompt_only",
        },
    }


def status_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    return dict(
        Counter(
            "none_CoT" if row["none_CoT"] else row["thinking"]["status"]
            for row in records
        )
    )


def main() -> None:
    args = parse_args()
    load_env_file(args.env_file)
    input_path = args.input_jsonl or args.run_dir / "v13_cot_enriched.jsonl"
    output_dir = args.output_dir or args.run_dir / "repaired"
    records = read_jsonl(input_path)
    all_rejects = reject_rows(records)
    selected = all_rejects[: args.limit] if args.limit is not None else all_rejects
    runtime_config = resolve_runtime_config(args)

    preview = {
        "input_jsonl": str(input_path.resolve()),
        "input_count": len(records),
        "q_only_reject_count": len(all_rejects),
        "selected_repair_count": len(selected),
        "output_dir": str(output_dir.resolve()),
        "repair_model": runtime_config["repair"]["model"],
        "review_model": runtime_config["review"]["model"],
        "source_artifacts_will_be_modified": False,
    }
    if args.dry_run:
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return

    repair_key_env = runtime_config["repair"]["api_key_env"]
    review_key_env = runtime_config["review"]["api_key_env"]
    repair_api_key = os.environ.get(repair_key_env)
    review_api_key = os.environ.get(review_key_env)
    if selected and not repair_api_key:
        raise RuntimeError(f"missing repair API key environment variable: {repair_key_env}")
    if selected and not review_api_key:
        raise RuntimeError(f"missing review API key environment variable: {review_key_env}")

    manifest = {
        "repair_contract_version": REPAIR_POLICY_VERSION,
        "prompt_version": REPAIR_PROMPT_VERSION,
        "system_prompt_sha256": canonical_hash(cot_repair.SYSTEM_PROMPT),
        "repair_module": str(REPAIR_MODULE_PATH.resolve()),
        "repair_module_sha256": source_file_sha256(REPAIR_MODULE_PATH),
        "input_jsonl": str(input_path.resolve()),
        "input_file_sha256": source_file_sha256(input_path),
        "input_records_sha256": canonical_hash(records),
        "input_count": len(records),
        "q_only_reject_sample_ids": [row["sample_id"] for row in all_rejects],
        "selected_sample_ids": [row["sample_id"] for row in selected],
        "execution_config": runtime_config,
        "execution_config_fingerprint": canonical_hash(runtime_config),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    ensure_manifest(output_dir / "repair_manifest.json", manifest, "repair_manifest.json")
    sample_root = output_dir / "samples"
    sample_root.mkdir(parents=True, exist_ok=True)
    if not args.resume and any(sample_root.iterdir()):
        raise ValueError(
            "repair sample cache already exists; use --resume or choose a new output directory"
        )

    client = OpenAI(
        api_key=repair_api_key or "unused-in-empty-run",
        base_url=runtime_config["repair"]["base_url"],
        timeout=7200.0,
    )
    outcomes: dict[str, dict[str, Any]] = {}
    technical_errors: list[dict[str, str]] = []
    progress = Counter()
    print_lock = threading.Lock()

    def invoke(record: dict[str, Any]) -> dict[str, Any]:
        return process_one(
            record,
            sample_root=sample_root,
            execution_config=runtime_config,
            client=client,
            repair_api_key=repair_api_key or "",
            repair_model=runtime_config["repair"]["model"],
            repair_base_url=runtime_config["repair"]["base_url"],
            review_api_key=review_api_key or "",
            review_base_url=runtime_config["review"]["base_url"],
            review_user_agent=runtime_config["review"]["user_agent"],
            review_model=runtime_config["review"]["model"],
            review_max_output_tokens=runtime_config["review"]["max_output_tokens"],
            review_attempts=runtime_config["review"]["attempts"],
            max_attempts=args.max_attempts,
            resume=args.resume,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_map = {executor.submit(invoke, record): record for record in selected}
        for completed, future in enumerate(
            concurrent.futures.as_completed(future_map), start=1
        ):
            record = future_map[future]
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = {
                    "sample_id": record["sample_id"],
                    "technical_error": f"{type(exc).__name__}: {exc}",
                }
            sample_id = outcome["sample_id"]
            result = outcome.get("result")
            if isinstance(result, dict):
                outcomes[sample_id] = result
                label = "pass" if result["success"] else result["thinking"]["status"]
            else:
                label = "error"
                technical_errors.append(
                    {
                        "sample_id": sample_id,
                        "error": str(outcome.get("technical_error", "unknown error")),
                    }
                )
            progress[label] += 1
            with print_lock:
                print(
                    json.dumps(
                        {
                            "completed": completed,
                            "total": len(selected),
                            "sample_id": sample_id,
                            "status": label,
                            "cached": outcome.get("cached", False),
                            "counts": dict(progress),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

    merged = apply_successful_repairs(records, outcomes)
    mixed = [build_mixed_train_record(row) for row in merged]
    for row in mixed:
        validate_mixed_train_record(row)
    mixed_train = [row for row in mixed if row["training"]["eligible"]]
    train_rows = thinking_train_rows(merged)

    enriched_path = output_dir / "v13_cot_enriched.jsonl"
    mixed_path = output_dir / "v13_cot_mixed.jsonl"
    mixed_train_path = output_dir / "mixed_train.jsonl"
    thinking_train_path = output_dir / "thinking_train.jsonl"
    repaired_samples_path = output_dir / "repaired_samples.jsonl"
    failures_path = output_dir / "repair_failures.jsonl"
    write_jsonl_atomic(enriched_path, merged)
    write_jsonl_atomic(mixed_path, mixed)
    write_jsonl_atomic(mixed_train_path, mixed_train)
    write_jsonl_atomic(thinking_train_path, train_rows)

    source_by_id = {row["sample_id"]: row for row in selected}
    repaired_samples = [
        repaired_sample_record(source_by_id[sample_id], outcomes[sample_id])
        for sample_id in source_by_id
        if sample_id in outcomes
    ]
    write_jsonl_atomic(repaired_samples_path, repaired_samples)
    failure_rows = [
        {
            "sample_id": sample_id,
            "status": result["thinking"]["status"],
            "attempt_count": result["attempt_count"],
            "verifier_final": result["thinking"]["verifier"]["final"],
        }
        for sample_id, result in outcomes.items()
        if not result["success"]
    ] + technical_errors
    write_jsonl_atomic(failures_path, failure_rows)

    successful_count = sum(result["success"] for result in outcomes.values())
    complete = (
        len(selected) == len(all_rejects)
        and len(outcomes) == len(selected)
        and not technical_errors
    )
    summary = {
        **preview,
        "policy_version": REPAIR_POLICY_VERSION,
        "before_status_counts": status_counts(records),
        "after_status_counts": status_counts(merged),
        "successful_repairs": successful_count,
        "reviewed_but_not_passed": len(outcomes) - successful_count,
        "technical_errors": len(technical_errors),
        "remaining_q_only_rejects": len(reject_rows(merged)),
        "mixed_train_count": len(mixed_train),
        "thinking_train_count": len(train_rows),
        "complete": complete,
        "outputs": {
            "manifest": str((output_dir / "repair_manifest.json").resolve()),
            "flat_audit": str(enriched_path.resolve()),
            "mixed_audit": str(mixed_path.resolve()),
            "mixed_train": str(mixed_train_path.resolve()),
            "thinking_train": str(thinking_train_path.resolve()),
            "repaired_samples": str(repaired_samples_path.resolve()),
            "failures": str(failures_path.resolve()),
        },
    }
    write_json_atomic(output_dir / "repair_summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if not complete and not args.allow_partial:
        raise SystemExit(
            "one or more selected Q-only rejects had technical repair failures; "
            "business reject/insufficient outcomes were preserved, use --resume "
            "to retry technical failures"
        )


if __name__ == "__main__":
    main()
