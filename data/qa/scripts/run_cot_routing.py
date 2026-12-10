#!/usr/bin/env python3
"""Route finalized V13 QA records through optional thinking synthesis paths."""

from __future__ import annotations

import argparse
import copy
import concurrent.futures
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cot import long_thought, qonly
from cot.routing import (
    ENRICHMENT_CONTRACT_VERSION,
    ROUTE_HACK_LONG_THOUGHT,
    ROUTE_LEIYU,
    ROUTE_NONE,
    ROUTE_Q_ONLY,
    ROUTING_POLICY_VERSION,
    build_mixed_train_record,
    build_routing_plan,
    canonical_hash,
    enrich_record,
    validate_enriched_record,
    validate_mixed_train_record,
)
from scripts.qa_runtime import ApiKeyPool, ApiKeySource, load_api_key_pool


DEFAULT_ROUTE_RATIOS = "q_only=1,hack_long_thought=0,leiyu=0"
DEFAULT_REVIEW_USER_AGENT = "codex_cli_rs/0.77.0 (external, cli)"


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line_number, line in enumerate(text.splitlines(), start=1):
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


def read_json_object(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
        fsync_directory(path.parent)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create_json_exclusive(path: Path, value: Any) -> bool:
    """Atomically claim a path; return False when another process owns it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        fsync_directory(path.parent)
    except BaseException:
        # Keep even a failed/truncated claim: its existence prevents resampling.
        raise
    return True


def write_jsonl_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
        fsync_directory(path.parent)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def parse_route_ratios(text: str) -> dict[str, str]:
    aliases = {
        "q-only": ROUTE_Q_ONLY,
        "qonly": ROUTE_Q_ONLY,
        "q_only": ROUTE_Q_ONLY,
        "hack": ROUTE_HACK_LONG_THOUGHT,
        "long_thought": ROUTE_HACK_LONG_THOUGHT,
        "hack_long_thought": ROUTE_HACK_LONG_THOUGHT,
        "leiyu": ROUTE_LEIYU,
    }
    parts = [part.strip() for part in text.split(",")]
    if all("=" not in part for part in parts):
        if len(parts) != 3:
            raise ValueError(
                "plain route ratios must be q_only,hack_long_thought,leiyu"
            )
        return dict(
            zip((ROUTE_Q_ONLY, ROUTE_HACK_LONG_THOUGHT, ROUTE_LEIYU), parts)
        )
    values: dict[str, str] = {}
    for part in parts:
        name, separator, raw_ratio = part.partition("=")
        if not separator:
            raise ValueError("route ratios must use name=ratio entries")
        route = aliases.get(name.strip())
        if route is None:
            raise ValueError(f"unknown thinking route: {name.strip()}")
        if route in values:
            raise ValueError(f"duplicate thinking route: {route}")
        values[route] = raw_ratio.strip()
    return values


def source_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def result_cache_key(
    plan: dict[str, Any],
    item: dict[str, Any],
    route_config: dict[str, Any],
) -> str:
    return canonical_hash(
        {
            "policy_version": ROUTING_POLICY_VERSION,
            "enrichment_contract_version": ENRICHMENT_CONTRACT_VERSION,
            "config_fingerprint": plan["config_fingerprint"],
            "sample_id": item["sample_id"],
            "source_sha256": item["source_sha256"],
            "route": item["route"],
            "route_config": route_config,
        }
    )


def sample_cache_directory(root: Path, sample_id: str) -> Path:
    # sample_id remains inside the cache record; only its hash becomes a path.
    return root / canonical_hash(sample_id)


def leiyu_placeholder() -> dict[str, Any]:
    return {
        "adapter_version": "leiyu_placeholder_v1",
        "route": ROUTE_LEIYU,
        "status": "not_implemented",
        "eligible_for_sft": False,
        "detail": "Reserved route; the Leiyu thinking pipeline is not implemented yet.",
    }


def validate_cached_result(
    result: dict[str, Any],
    route: str,
    record: dict[str, Any],
    route_config: dict[str, Any],
) -> bool:
    if result.get("status") == "error":
        return False
    if route == ROUTE_Q_ONLY:
        stage_key = qonly.build_teacher_stage_key(
            record,
            teacher_base_url=route_config["teacher_base_url"],
            teacher_model=route_config["teacher_model"],
            teacher_max_completion_tokens=route_config[
                "teacher_max_completion_tokens"
            ],
        )
        return qonly.validate_qonly_result(
            result,
            record,
            stage_key=stage_key,
            teacher_base_url=route_config["teacher_base_url"],
            teacher_model=route_config["teacher_model"],
            teacher_max_completion_tokens=route_config[
                "teacher_max_completion_tokens"
            ],
        )
    if route == ROUTE_HACK_LONG_THOUGHT:
        return long_thought.validate_long_thought_result(
            result,
            base_url=route_config["base_url"],
            model=route_config["model"],
            reasoning_effort=route_config["reasoning_effort"],
            min_thought_chars=route_config["min_thought_chars"],
            max_turns=route_config["max_turns"],
        )
    return route == ROUTE_LEIYU and result == leiyu_placeholder()


def load_cached_result(
    path: Path,
    *,
    cache_key: str,
    item: dict[str, Any],
    record: dict[str, Any],
    route_config: dict[str, Any],
) -> dict[str, Any] | None:
    value = read_json_object(path)
    if value is None:
        return None
    expected_fields = {
        "cache_key",
        "sample_id",
        "source_sha256",
        "route",
        "route_config",
        "result",
    }
    result = value.get("result")
    if not (
        set(value) == expected_fields
        and value.get("cache_key") == cache_key
        and value.get("sample_id") == item["sample_id"]
        and value.get("source_sha256") == item["source_sha256"]
        and value.get("route") == item["route"]
        and value.get("route_config") == route_config
        and isinstance(result, dict)
        and validate_cached_result(result, item["route"], record, route_config)
    ):
        return None
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--expected-count", type=int, default=100)
    parser.add_argument("--cot-ratio", default="1.0")
    parser.add_argument("--route-ratios", default=DEFAULT_ROUTE_RATIOS)
    parser.add_argument("--routing-seed", default="v13-cot-routing-v1")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--stage",
        choices=("all", "teacher", "review"),
        default="all",
        help=(
            "Run both stages, the durable Kimi teacher queue only, or the Sol "
            "review queue only."
        ),
    )
    parser.add_argument("--teacher-workers", type=int, default=24)
    parser.add_argument("--review-workers", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--allow-partial", action="store_true")

    parser.add_argument("--qonly-base-url", default="https://api.moonshot.cn/v1")
    parser.add_argument("--qonly-model", default="kimi-k3")
    parser.add_argument("--qonly-max-completion-tokens", type=int, default=16384)
    parser.add_argument("--qonly-key-env", default=None)
    parser.add_argument(
        "--review-base-url",
        default=(
            os.environ.get("REVIEW_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://localhost:8000/v1"
        ),
    )
    parser.add_argument(
        "--review-model",
        default=(
            os.environ.get("REVIEW_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or "gpt-5.6-sol"
        ),
    )
    parser.add_argument("--review-max-output-tokens", type=int, default=4096)
    parser.add_argument("--review-attempts", type=int, default=4)
    parser.add_argument("--review-key-env", default=None)
    parser.add_argument(
        "--review-user-agent",
        default=os.environ.get("REVIEW_USER_AGENT", DEFAULT_REVIEW_USER_AGENT),
    )

    parser.add_argument(
        "--long-thought-base-url",
        default=(os.environ.get("OPENAI_BASE_URL") or "http://localhost:8000/v1"),
    )
    parser.add_argument(
        "--long-thought-model",
        default=(os.environ.get("OPENAI_MODEL") or "openai-codex/gpt-5.6-sol"),
    )
    parser.add_argument("--long-thought-key-env", default=None)
    parser.add_argument("--long-thought-effort", default="max")
    parser.add_argument("--long-thought-min-chars", type=int, default=2000)
    parser.add_argument("--long-thought-max-turns", type=int, default=12)
    args = parser.parse_args()
    if args.review_workers is None:
        args.review_workers = args.workers
    for name in (
        "workers",
        "teacher_workers",
        "review_workers",
        "qonly_max_completion_tokens",
        "review_max_output_tokens",
        "review_attempts",
        "long_thought_max_turns",
    ):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    if args.expected_count < 0:
        parser.error("--expected-count cannot be negative; use 0 to disable")
    if args.long_thought_min_chars < 0:
        parser.error("--long-thought-min-chars cannot be negative")
    return args


def resolve_key(explicit_env: str | None, candidates: tuple[str, ...]) -> tuple[str, str]:
    names = (explicit_env,) if explicit_env else candidates
    for name in names:
        if name and os.environ.get(name):
            return os.environ[name], name
    raise RuntimeError(
        "missing API key; checked: " + ", ".join(name for name in names if name)
    )


def resolve_review_key(explicit_env: str | None, base_url: str) -> tuple[str, str]:
    if explicit_env:
        return resolve_key(explicit_env, ())
    key, source = qonly.runtime.resolve_review_api_key(base_url)
    if key and source:
        return key, source
    candidates = ("REVIEW_API_KEY", "OPENAI_API_KEY")
    raise RuntimeError("missing review API key; checked: " + ", ".join(candidates))


def resolve_review_key_pool(
    explicit_env: str | None,
    base_url: str,
) -> ApiKeyPool:
    _key, source = resolve_review_key(explicit_env, base_url)
    return load_api_key_pool(source)


def is_moonshot_endpoint(base_url: str) -> bool:
    parsed = urllib.parse.urlparse(base_url)
    hostname = parsed.hostname or ""
    return hostname == "api.moonshot.cn" or hostname.endswith(".moonshot.cn")


def resolve_qonly_key(explicit_env: str | None, base_url: str) -> tuple[str, str]:
    if explicit_env:
        return resolve_key(explicit_env, ())
    if not is_moonshot_endpoint(base_url):
        raise RuntimeError(
            "a non-Moonshot Q-only endpoint requires an explicit --qonly-key-env"
        )
    return resolve_key(None, ("MOONSHOT_API_KEY",))


def resolve_qonly_key_pool(
    explicit_env: str | None,
    base_url: str,
) -> ApiKeyPool:
    _key, source = resolve_qonly_key(explicit_env, base_url)
    return load_api_key_pool(source)


def resolve_long_thought_key(
    explicit_env: str | None,
    base_url: str,
) -> tuple[str, str]:
    if explicit_env:
        return resolve_key(explicit_env, ())
    candidates = ("OPENAI_API_KEY",)
    return resolve_key(None, candidates)


def build_route_configs(args: argparse.Namespace) -> dict[str, dict[str, Any]]:
    runtime_path = Path(qonly.runtime.__file__).resolve()
    return {
        ROUTE_Q_ONLY: {
            "adapter_version": qonly.ADAPTER_VERSION,
            "teacher_stage_version": qonly.TEACHER_STAGE_VERSION,
            "teacher_response_version": qonly.TEACHER_RESPONSE_VERSION,
            "qonly_runtime_version": qonly.runtime.PIPELINE_VERSION,
            "qonly_runtime_sha256": getattr(
                qonly.runtime,
                "EXECUTION_CONTRACT_SHA256",
                source_file_sha256(runtime_path),
            ),
            "gate_schema_version": qonly.runtime.GATE_SCHEMA_VERSION,
            "gate_prompt_version": qonly.runtime.GATE_PROMPT_VERSION,
            "reference_schema_version": qonly.runtime.REFERENCE_SCHEMA_VERSION,
            "teacher_base_url": args.qonly_base_url.rstrip("/"),
            "teacher_model": args.qonly_model,
            "teacher_reasoning_effort": qonly.runtime.TEACHER_REASONING_EFFORT,
            "teacher_temperature": qonly.runtime.TEACHER_TEMPERATURE,
            "teacher_max_completion_tokens": args.qonly_max_completion_tokens,
            "teacher_stream": True,
            "teacher_request_retries": 1,
            "teacher_auth_policy": args.qonly_key_env or "moonshot_endpoint_bound",
            "review_base_url": qonly.runtime.responses_url(
                args.review_base_url
            ),
            "review_model": args.review_model,
            "review_max_output_tokens": args.review_max_output_tokens,
            "review_attempts": args.review_attempts,
            "review_reasoning_parameter_sent": False,
            "review_user_agent": args.review_user_agent,
            "review_auth_policy": args.review_key_env or "endpoint_bound",
            "claims_first_evidence_fallback": False,
            "resampling": False,
            "answer_polish": False,
        },
        ROUTE_HACK_LONG_THOUGHT: {
            "adapter_version": long_thought.ADAPTER_VERSION,
            "prompt_contract_version": long_thought.PROMPT_CONTRACT_VERSION,
            "tool_contract_version": long_thought.TOOL_CONTRACT_VERSION,
            "prompt_and_tool_sha256": canonical_hash(
                {
                    "system": long_thought.COT_SYSTEM,
                    "developer": long_thought.ASSISTED_DEVELOPER,
                    "tool": long_thought.THINK_TOOL,
                }
            ),
            "base_url": long_thought.normalize_responses_base_url(
                args.long_thought_base_url
            ),
            "model": args.long_thought_model,
            "reasoning_effort": args.long_thought_effort,
            "min_thought_chars": args.long_thought_min_chars,
            "max_turns": args.long_thought_max_turns,
            "auth_policy": args.long_thought_key_env or "endpoint_bound",
            "question_only": True,
        },
        ROUTE_LEIYU: {"adapter_version": "leiyu_placeholder_v1"},
    }


def ensure_manifest(path: Path, value: dict[str, Any], label: str) -> None:
    stored = read_json_object(path)
    if stored is not None:
        if stored != value:
            raise ValueError(
                f"existing {label} does not match current input/config; "
                "use a new run directory"
            )
        return
    if path.exists():
        raise ValueError(f"existing {label} is not a valid JSON object")
    write_json_atomic(path, value)


def ensure_execution_manifest(
    path: Path,
    value: dict[str, Any],
    *,
    active_routes: set[str],
    stage: str = "all",
) -> dict[str, Any]:
    """Allow irrelevant config drift while preserving cached stage contracts."""

    stored = read_json_object(path)
    if stored is None:
        if path.exists():
            raise ValueError("existing execution_manifest.json is not valid JSON")
        write_json_atomic(path, value)
        return value
    if stored == value:
        return stored

    compatible = copy.deepcopy(value)
    current_configs = compatible.get("route_configs")
    stored_configs = stored.get("route_configs")
    if not isinstance(current_configs, dict) or not isinstance(stored_configs, dict):
        raise ValueError(
            "existing execution_manifest.json does not match current input/config; "
            "use a new run directory"
        )
    for route in set(current_configs) | set(stored_configs):
        if route not in active_routes:
            if route in stored_configs:
                current_configs[route] = copy.deepcopy(stored_configs[route])
            else:
                current_configs.pop(route, None)
            continue
        if route != ROUTE_Q_ONLY or stage != "review":
            continue
        current_route = current_configs.get(route)
        stored_route = stored_configs.get(route)
        if not isinstance(current_route, dict) or not isinstance(stored_route, dict):
            continue
        for key in set(current_route) | set(stored_route):
            if not key.startswith("teacher_"):
                continue
            if key in stored_route:
                current_route[key] = copy.deepcopy(stored_route[key])
            else:
                current_route.pop(key, None)
    compatible["execution_config_fingerprint"] = canonical_hash(current_configs)
    if compatible != stored:
        raise ValueError(
            "existing execution_manifest.json does not match current input/config; "
            "use a new run directory"
        )
    return stored


def archive_failed_teacher_attempt(
    cache_directory: Path,
    *,
    attempt_path: Path,
    response_path: Path,
    error: str,
) -> None:
    """Preserve failed transport artifacts while releasing the sample for retry."""

    failure_root = cache_directory / "teacher_failures"
    failure_root.mkdir(parents=True, exist_ok=True)
    existing = [
        path
        for path in failure_root.glob("attempt-*")
        if path.is_dir() and path.name[8:].isdigit()
    ]
    number = max((int(path.name[8:]) for path in existing), default=0) + 1
    failure_dir = failure_root / f"attempt-{number:04d}"
    failure_dir.mkdir()
    if attempt_path.exists():
        attempt_path.replace(failure_dir / attempt_path.name)
    if response_path.exists():
        response_path.replace(failure_dir / response_path.name)
    write_json_atomic(
        failure_dir / "failure.json",
        {"error": error, "retry_released": True},
    )


def run_qonly_item(
    record: dict[str, Any],
    cache_directory: Path,
    route_config: dict[str, Any],
    *,
    teacher_api_key: ApiKeySource,
    review_api_key: str,
    review_base_url: str,
    review_user_agent: str,
    review_model: str,
    review_max_output_tokens: int,
    review_attempts: int,
    review_enabled: bool = True,
    allow_teacher_request: bool = True,
) -> dict[str, Any]:
    stage_key = qonly.build_teacher_stage_key(
        record,
        teacher_base_url=route_config["teacher_base_url"],
        teacher_model=route_config["teacher_model"],
        teacher_max_completion_tokens=route_config["teacher_max_completion_tokens"],
    )
    stage_path = cache_directory / "teacher_raw.json"
    response_path = cache_directory / "teacher_http_response.json"
    attempt_path = cache_directory / "teacher_attempt.json"
    stage = read_json_object(stage_path)
    if stage_path.exists() and stage is None:
        return qonly.error_result(
            RuntimeError("stored teacher raw stage is unreadable"),
            error_stage="teacher_cache_integrity",
        )
    if stage is not None and not qonly.validate_teacher_stage(
        stage,
        record,
        stage_key=stage_key,
        teacher_base_url=route_config["teacher_base_url"],
        teacher_model=route_config["teacher_model"],
        teacher_max_completion_tokens=route_config["teacher_max_completion_tokens"],
    ):
        return qonly.error_result(
            RuntimeError("stored teacher raw stage failed integrity validation"),
            error_stage="teacher_cache_integrity",
        )
    if stage is None:
        attempt = read_json_object(attempt_path)
        if attempt_path.exists() and attempt is None:
            return qonly.error_result(
                RuntimeError("stored teacher attempt is unreadable"),
                error_stage="teacher_cache_integrity",
            )
        if attempt is not None and not qonly.validate_teacher_attempt(
            attempt,
            record,
            stage_key=stage_key,
            teacher_base_url=route_config["teacher_base_url"],
            teacher_model=route_config["teacher_model"],
            teacher_max_completion_tokens=route_config[
                "teacher_max_completion_tokens"
            ],
        ):
            return qonly.error_result(
                RuntimeError("stored teacher attempt failed integrity validation"),
                error_stage="teacher_cache_integrity",
            )

        response_stage = read_json_object(response_path)
        if response_path.exists() and response_stage is None:
            return qonly.error_result(
                RuntimeError("stored teacher HTTP response is unreadable"),
                error_stage="teacher_cache_integrity",
            )
        if response_stage is not None and attempt is None:
            return qonly.error_result(
                RuntimeError("teacher HTTP response exists without an attempt claim"),
                error_stage="teacher_cache_integrity",
            )
        if response_stage is not None:
            if not qonly.validate_teacher_response(
                response_stage,
                record,
                stage_key=stage_key,
                teacher_base_url=route_config["teacher_base_url"],
                teacher_model=route_config["teacher_model"],
                teacher_max_completion_tokens=route_config[
                    "teacher_max_completion_tokens"
                ],
            ):
                if allow_teacher_request:
                    archive_failed_teacher_attempt(
                        cache_directory,
                        attempt_path=attempt_path,
                        response_path=response_path,
                        error="stored teacher HTTP response failed validation",
                    )
                return qonly.error_result(
                    RuntimeError("stored teacher HTTP response failed validation"),
                    error_stage="teacher_cache_integrity",
                )
            try:
                stage = qonly.parse_teacher_response_stage(
                    record,
                    response_stage,
                    stage_key=stage_key,
                )
                write_json_atomic(stage_path, stage)
            except Exception as exc:
                if allow_teacher_request:
                    archive_failed_teacher_attempt(
                        cache_directory,
                        attempt_path=attempt_path,
                        response_path=response_path,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                return qonly.error_result(
                    exc,
                    error_stage="teacher_response_parse",
                )
        elif attempt is not None:
            return qonly.error_result(
                RuntimeError(
                    "a teacher request was already started without a durable response"
                ),
                error_stage="teacher_attempt_ambiguous",
            )
        elif not allow_teacher_request:
            return qonly.error_result(
                RuntimeError(
                    "durable Kimi teacher stage is missing; run --stage teacher first"
                ),
                error_stage="teacher_stage_missing",
            )
        else:
            if isinstance(teacher_api_key, ApiKeyPool):
                selected_teacher_key = teacher_api_key.acquire_key()
                selected_teacher_base_url = teacher_api_key.base_url_for_key(
                    selected_teacher_key,
                    route_config["teacher_base_url"],
                )
                selected_teacher_model = teacher_api_key.model_for_key(
                    selected_teacher_key,
                    route_config["teacher_model"],
                )
            else:
                selected_teacher_key = teacher_api_key
                selected_teacher_base_url = route_config["teacher_base_url"]
                selected_teacher_model = route_config["teacher_model"]
            request_started_at = time.monotonic()
            attempt = qonly.build_teacher_attempt(
                record,
                stage_key=stage_key,
                teacher_base_url=selected_teacher_base_url,
                teacher_model=selected_teacher_model,
                teacher_max_completion_tokens=route_config[
                    "teacher_max_completion_tokens"
                ],
            )
            if not create_json_exclusive(attempt_path, attempt):
                if isinstance(teacher_api_key, ApiKeyPool):
                    teacher_api_key.release_key(selected_teacher_key)
                return qonly.error_result(
                    RuntimeError(
                        "another process claimed this teacher request; refusing "
                        "to issue a second request"
                    ),
                    error_stage="teacher_attempt_ambiguous",
                )
            provider_result_recorded = False
            try:
                response_stage = qonly.request_teacher_response(
                    record,
                    stage_key=stage_key,
                    teacher_api_key=selected_teacher_key,
                    teacher_base_url=selected_teacher_base_url,
                    teacher_model=selected_teacher_model,
                    teacher_max_completion_tokens=route_config[
                        "teacher_max_completion_tokens"
                    ],
                )
                if isinstance(teacher_api_key, ApiKeyPool):
                    teacher_api_key.record_result(
                        selected_teacher_key,
                        success=True,
                        latency_seconds=time.monotonic() - request_started_at,
                    )
                    provider_result_recorded = True
                # Persist the HTTP response before interpreting finish_reason or fields.
                write_json_atomic(response_path, response_stage)
                stage = qonly.parse_teacher_response_stage(
                    record,
                    response_stage,
                    stage_key=stage_key,
                )
                write_json_atomic(stage_path, stage)
            except Exception as exc:
                if (
                    isinstance(teacher_api_key, ApiKeyPool)
                    and not provider_result_recorded
                ):
                    teacher_api_key.record_result(
                        selected_teacher_key,
                        success=False,
                        latency_seconds=time.monotonic() - request_started_at,
                        error=exc,
                    )
                archive_failed_teacher_attempt(
                    cache_directory,
                    attempt_path=attempt_path,
                    response_path=response_path,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return qonly.error_result(exc, error_stage="teacher_request")
    if not review_enabled:
        return {
            "adapter_version": qonly.ADAPTER_VERSION,
            "route": ROUTE_Q_ONLY,
            "status": "teacher_ready",
            "eligible_for_sft": False,
            "sample_id": record["sample_id"],
            "stage_key": stage_key,
            "response_model": stage.get("response_model"),
            "finish_reason": stage.get("finish_reason"),
        }
    try:
        return qonly.review_teacher_stage(
            record,
            stage,
            review_api_key=review_api_key,
            review_base_url=review_base_url,
            review_user_agent=review_user_agent,
            review_model=review_model,
            review_max_output_tokens=review_max_output_tokens,
            review_attempts=review_attempts,
        )
    except Exception as exc:
        return qonly.error_result(
            exc,
            teacher_stage=stage,
            error_stage="review_gate",
        )


def main() -> None:
    args = parse_args()
    records = read_jsonl(args.input_jsonl)
    if args.expected_count and len(records) != args.expected_count:
        raise ValueError(
            f"expected {args.expected_count} V13 rows, found {len(records)}; "
            "pass --expected-count 0 to disable this guard"
        )
    route_ratios = parse_route_ratios(args.route_ratios)
    plan = build_routing_plan(
        records,
        cot_ratio=args.cot_ratio,
        route_ratios=route_ratios,
        seed=args.routing_seed,
    )
    records_by_id = {record["sample_id"]: record for record in records}
    items_by_id = {item["sample_id"]: item for item in plan["items"]}
    route_configs = build_route_configs(args)
    execution_manifest = {
        "execution_contract_version": "v13_cot_execution_v1",
        "routing_config_fingerprint": plan["config_fingerprint"],
        "input_fingerprint": plan["input_fingerprint"],
        "route_configs": route_configs,
        "execution_config_fingerprint": canonical_hash(route_configs),
    }

    args.run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = args.run_dir / "routing_manifest.json"
    execution_manifest_path = args.run_dir / "execution_manifest.json"
    ensure_manifest(manifest_path, plan, "routing_manifest.json")
    active_routes = {
        item["route"]
        for item in plan["items"]
        if item["route"] in route_configs
    }
    execution_manifest = ensure_execution_manifest(
        execution_manifest_path,
        execution_manifest,
        active_routes=active_routes,
        stage=args.stage,
    )
    stored_route_configs = execution_manifest.get("route_configs")
    if not isinstance(stored_route_configs, dict):
        raise ValueError("execution_manifest.json route_configs must be an object")
    route_configs = copy.deepcopy(stored_route_configs)
    if args.dry_run:
        preview = {key: value for key, value in plan.items() if key != "items"}
        preview["execution_config_fingerprint"] = execution_manifest[
            "execution_config_fingerprint"
        ]
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        print(json.dumps(plan["items"], ensure_ascii=False, indent=2))
        return

    sample_root = args.run_dir / "samples"
    sample_root.mkdir(parents=True, exist_ok=True)
    if not args.resume and any(sample_root.iterdir()):
        raise ValueError(
            "sample cache already exists; use --resume or choose a new run directory"
        )

    results: dict[str, dict[str, Any]] = {}
    pending: list[tuple[dict[str, Any], str, Path]] = []
    for item in plan["items"]:
        route = item["route"]
        if route == ROUTE_NONE:
            continue
        cache_key = result_cache_key(plan, item, route_configs[route])
        directory = sample_cache_directory(sample_root, item["sample_id"])
        cache_path = directory / "result.json"
        cached = (
            load_cached_result(
                cache_path,
                cache_key=cache_key,
                item=item,
                record=records_by_id[item["sample_id"]],
                route_config=route_configs[route],
            )
            if args.resume
            else None
        )
        if cached is not None:
            results[item["sample_id"]] = cached
        else:
            pending.append((item, cache_key, cache_path))

    pending_routes = {item["route"] for item, _, _ in pending}
    qonly_pending = [entry for entry in pending if entry[0]["route"] == ROUTE_Q_ONLY]
    teacher_key_needed = False
    for item, _, cache_path in qonly_pending:
        record = records_by_id[item["sample_id"]]
        config = route_configs[ROUTE_Q_ONLY]
        stage_key = qonly.build_teacher_stage_key(
            record,
            teacher_base_url=config["teacher_base_url"],
            teacher_model=config["teacher_model"],
            teacher_max_completion_tokens=config["teacher_max_completion_tokens"],
        )
        stage_path = cache_path.parent / "teacher_raw.json"
        attempt_path = cache_path.parent / "teacher_attempt.json"
        response_path = cache_path.parent / "teacher_http_response.json"
        stage = read_json_object(stage_path)
        attempt = read_json_object(attempt_path)
        response_stage = read_json_object(response_path)
        if any(
            path.exists() and value is None
            for path, value in (
                (stage_path, stage),
                (attempt_path, attempt),
                (response_path, response_stage),
            )
        ):
            continue
        if stage is None and attempt is None and response_stage is None:
            teacher_key_needed = True
        elif stage is not None and not qonly.validate_teacher_stage(
            stage,
            record,
            stage_key=stage_key,
            teacher_base_url=config["teacher_base_url"],
            teacher_model=config["teacher_model"],
            teacher_max_completion_tokens=config["teacher_max_completion_tokens"],
        ):
            continue
    if args.stage in {"all", "teacher"} and teacher_key_needed:
        qonly_keys = resolve_qonly_key_pool(
            args.qonly_key_env,
            args.qonly_base_url,
        )
    else:
        qonly_keys = ""

    if args.stage in {"all", "teacher"}:
        teacher_counts: Counter[str] = Counter()
        teacher_completed = 0

        def run_teacher_item(
            item: dict[str, Any], cache_path: Path
        ) -> dict[str, Any]:
            record = records_by_id[item["sample_id"]]
            try:
                return run_qonly_item(
                    record,
                    cache_path.parent,
                    route_configs[ROUTE_Q_ONLY],
                    teacher_api_key=qonly_keys,
                    review_api_key="",
                    review_base_url=args.review_base_url,
                    review_user_agent=args.review_user_agent,
                    review_model=args.review_model,
                    review_max_output_tokens=args.review_max_output_tokens,
                    review_attempts=args.review_attempts,
                    review_enabled=False,
                    allow_teacher_request=True,
                )
            except Exception as exc:
                return qonly.error_result(exc, error_stage="teacher_queue")

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=args.teacher_workers
        ) as executor:
            future_map = {
                executor.submit(run_teacher_item, item, cache_path): item
                for item, _cache_key, cache_path in qonly_pending
            }
            for future in concurrent.futures.as_completed(future_map):
                item = future_map[future]
                result = future.result()
                teacher_completed += 1
                teacher_counts[result["status"]] += 1
                print(
                    json.dumps(
                        {
                            "stage": "teacher",
                            "completed": teacher_completed,
                            "total": len(future_map),
                            "sample_id": item["sample_id"],
                            "status": result["status"],
                            "counts": dict(teacher_counts),
                            "error": result.get("error"),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

        teacher_summary = {
            "stage": "teacher",
            "teacher_model": args.qonly_model,
            "teacher_workers": args.teacher_workers,
            "max_completion_tokens": args.qonly_max_completion_tokens,
            "total": len(qonly_pending),
            "counts": dict(teacher_counts),
            "complete": teacher_counts.get("error", 0) == 0,
        }
        write_json_atomic(args.run_dir / "teacher_summary.json", teacher_summary)
        print(json.dumps(teacher_summary, ensure_ascii=False, indent=2), flush=True)
        if args.stage == "teacher":
            if teacher_counts.get("error", 0) and not args.allow_partial:
                raise SystemExit(
                    "teacher queue completed with technical errors; durable artifacts "
                    "were preserved, use --resume to retry safe failures"
                )
            return

    if qonly_pending:
        review_keys = resolve_review_key_pool(
            args.review_key_env,
            args.review_base_url,
        )
    else:
        review_keys = None
    if ROUTE_HACK_LONG_THOUGHT in pending_routes:
        long_key, _ = resolve_long_thought_key(
            args.long_thought_key_env,
            args.long_thought_base_url,
        )
    else:
        long_key = ""

    def run_item(item: dict[str, Any], cache_path: Path) -> dict[str, Any]:
        record = records_by_id[item["sample_id"]]
        route = item["route"]
        try:
            if route == ROUTE_Q_ONLY:
                return run_qonly_item(
                    record,
                    cache_path.parent,
                    route_configs[route],
                    teacher_api_key="",
                    review_api_key=(
                        review_keys.next_key() if review_keys is not None else ""
                    ),
                    review_base_url=args.review_base_url,
                    review_user_agent=args.review_user_agent,
                    review_model=args.review_model,
                    review_max_output_tokens=args.review_max_output_tokens,
                    review_attempts=args.review_attempts,
                    review_enabled=True,
                    allow_teacher_request=False,
                )
            if route == ROUTE_HACK_LONG_THOUGHT:
                return long_thought.generate_long_thought(
                    record,
                    api_key=long_key,
                    base_url=args.long_thought_base_url,
                    model=args.long_thought_model,
                    reasoning_effort=args.long_thought_effort,
                    min_thought_chars=args.long_thought_min_chars,
                    max_turns=args.long_thought_max_turns,
                )
            if route == ROUTE_LEIYU:
                return leiyu_placeholder()
            raise ValueError(f"unsupported route: {route}")
        except Exception as exc:
            if route == ROUTE_Q_ONLY:
                return qonly.error_result(exc, error_stage="route_runner")
            if route == ROUTE_HACK_LONG_THOUGHT:
                return long_thought.error_result(exc)
            raise

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=args.review_workers
    ) as executor:
        future_map = {
            executor.submit(run_item, item, cache_path): (item, cache_key, cache_path)
            for item, cache_key, cache_path in pending
        }
        for future in concurrent.futures.as_completed(future_map):
            item, cache_key, cache_path = future_map[future]
            result = future.result()
            cache_record = {
                "cache_key": cache_key,
                "sample_id": item["sample_id"],
                "source_sha256": item["source_sha256"],
                "route": item["route"],
                "route_config": route_configs[item["route"]],
                "result": result,
            }
            write_json_atomic(cache_path, cache_record)
            results[item["sample_id"]] = result

    enriched: list[dict[str, Any]] = []
    for record in records:
        item = items_by_id[record["sample_id"]]
        row = enrich_record(
            record,
            item["route"],
            results.get(record["sample_id"]),
        )
        validate_enriched_record(row, expected_original=record)
        enriched.append(row)
    audit_path = args.run_dir / "v13_cot_enriched.jsonl"
    write_jsonl_atomic(audit_path, enriched)

    mixed = [build_mixed_train_record(row) for row in enriched]
    for row in mixed:
        validate_mixed_train_record(row)
    mixed_path = args.run_dir / "v13_cot_mixed.jsonl"
    write_jsonl_atomic(mixed_path, mixed)
    mixed_train = [row for row in mixed if row["training"]["eligible"]]
    mixed_train_path = args.run_dir / "mixed_train.jsonl"
    write_jsonl_atomic(mixed_train_path, mixed_train)

    status_counts = Counter(
        "none_CoT" if row["none_CoT"] else row["thinking"]["status"]
        for row in enriched
    )
    eligible_thinking = [
        row
        for row in enriched
        if (
            row["split"] == "train"
            and not row["none_CoT"]
            and row["thinking"]["eligible_for_sft"]
        )
    ]
    thinking_train_path = args.run_dir / "thinking_train.jsonl"
    write_jsonl_atomic(
        thinking_train_path,
        [
            {
                "sample_id": row["sample_id"],
                "question": row["question"],
                "route": row["thinking_path"],
                "reasoning_content": row["thinking"]["reasoning_content"],
                "answer_content": row["thinking"]["answer_content"],
                "formatted_output": row["thinking"]["formatted_output"],
            }
            for row in eligible_thinking
        ],
    )
    error_count = status_counts.get("error", 0)
    summary = {
        "policy_version": ROUTING_POLICY_VERSION,
        "enrichment_contract_version": ENRICHMENT_CONTRACT_VERSION,
        "routing_config_fingerprint": plan["config_fingerprint"],
        "execution_config_fingerprint": execution_manifest[
            "execution_config_fingerprint"
        ],
        "input_fingerprint": plan["input_fingerprint"],
        "input_jsonl": str(args.input_jsonl.resolve()),
        "input_file_sha256": source_file_sha256(args.input_jsonl),
        "ordered_records_sha256": canonical_hash(records),
        "expected_input_count": args.expected_count or None,
        "input_count": len(records),
        "route_counts": dict(Counter(item["route"] for item in plan["items"])),
        "status_counts": dict(status_counts),
        "input_split_counts": dict(Counter(row["split"] for row in records)),
        "mixed_train_split_counts": dict(
            Counter(row["base_v13"]["split"] for row in mixed_train)
        ),
        "thinking_train_split_counts": dict(
            Counter(row["split"] for row in eligible_thinking)
        ),
        "thinking_train_count": len(eligible_thinking),
        "mixed_train_count": len(mixed_train),
        "error_count": error_count,
        "complete": error_count == 0,
        "outputs": {
            "routing_manifest": str(manifest_path.resolve()),
            "execution_manifest": str(execution_manifest_path.resolve()),
            "flat_audit": str(audit_path.resolve()),
            "mixed_audit": str(mixed_path.resolve()),
            "mixed_train": str(mixed_train_path.resolve()),
            "thinking_train": str(thinking_train_path.resolve()),
        },
    }
    write_json_atomic(args.run_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if error_count and not args.allow_partial:
        raise SystemExit(
            f"run completed with {error_count} technical error record(s); "
            "artifacts were preserved, use --resume after fixing the cause"
        )


if __name__ == "__main__":
    main()
