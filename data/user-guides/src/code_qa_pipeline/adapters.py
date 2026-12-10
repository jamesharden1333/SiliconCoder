from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from .models import PipelineConfig, QASample


# Per-record validation data is not a trusted place for runtime policy.  A sample may
# identify its immutable snapshot and held-out test, while commands, images, mounts,
# resource limits, networking, and host-execution policy must come from reviewed config.
RECORD_VALIDATION_FIELDS = {"base_commit", "profile", "test_patch_path"}


def _repo_name(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("full_name", "name", "repo"):
            if value.get(key):
                return str(value[key])
    return "unknown"


def _question_from_messages(messages: Any) -> str | None:
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
    return None


def _answer_from_messages(messages: Any) -> Any:
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "assistant":
            return message.get("content")
    return None


def _normalize_answer(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"type": "text", "text": value}
    if isinstance(value, dict):
        result = deepcopy(value)
        if "type" not in result:
            if "patch" in result:
                result["type"] = "patch"
            elif "files" in result:
                result["type"] = "files"
            elif "text" in result:
                result["type"] = "text"
        return result
    raise ValueError("QA answer must be a string or object")


def _merge_validator(
    raw_validator: Any,
    repo: str,
    config: PipelineConfig,
    input_path: Path,
) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(config.validation_defaults)
    merged.update(deepcopy(config.repo_overrides.get(repo, {})))
    if isinstance(raw_validator, dict):
        forbidden = sorted(set(raw_validator) - RECORD_VALIDATION_FIELDS)
        if forbidden:
            raise ValueError(
                "Record validation may only set base_commit, profile, and "
                f"test_patch_path; forbidden fields: {', '.join(forbidden)}"
            )
        merged.update(
            {
                key: deepcopy(value)
                for key, value in raw_validator.items()
                if key in RECORD_VALIDATION_FIELDS
            }
        )
    merged.setdefault("input_dir", str(input_path.parent.resolve()))
    return merged


def normalize_record(
    record: dict[str, Any],
    *,
    config: PipelineConfig,
    input_path: Path,
    line_number: int,
) -> QASample:
    """Normalize the established coding_sft schema or a generic QA record."""

    sample_id = record.get("id") or record.get("sample_id") or record.get("source_event_id")
    if not sample_id:
        sample_id = f"{input_path.stem}-line-{line_number}"

    repo = _repo_name(record.get("repo", record.get("repository")))
    question = record.get("question") or record.get("instruction")
    if not question:
        question = _question_from_messages(record.get("messages"))
    if not isinstance(question, str) or not question.strip():
        raise ValueError(f"Record {sample_id!r} has no non-empty question/instruction")

    raw_answer = record.get("answer")
    if raw_answer is None:
        raw_answer = record.get("response")
    if raw_answer is None:
        raw_answer = _answer_from_messages(record.get("messages"))
    if raw_answer is None:
        raise ValueError(f"Record {sample_id!r} has no answer")

    seed_context = record.get("seed_context", record.get("context", {}))
    if isinstance(seed_context, str):
        seed_context = {"text": seed_context}
    if not isinstance(seed_context, dict):
        raise ValueError(f"Record {sample_id!r} context must be an object or string")

    cot = record.get("cot") or record.get("reasoning_summary")
    if cot is not None and not isinstance(cot, str):
        raise ValueError(f"Record {sample_id!r} cot must be a string")

    metadata = record.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {"source_metadata": metadata}

    upstream_validation = record.get("upstream_validation")
    if not isinstance(upstream_validation, dict):
        upstream_validation = {
            "passed": True,
            "mode": "legacy_retained_coding_sft_input",
            "note": "Input was accepted through the legacy Coding SFT contract.",
        }
    if upstream_validation.get("passed") is not True:
        raise ValueError(f"Record {sample_id!r} did not pass upstream validation")

    provenance = record.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {
            "source_event_id": record.get("source_event_id"),
            "base_commit": metadata.get("base_commit"),
            "target_commit": metadata.get("target_commit"),
        }

    return QASample(
        id=str(sample_id),
        repo=repo,
        question=question.strip(),
        answer=_normalize_answer(raw_answer),
        seed_context=deepcopy(seed_context),
        validator=_merge_validator(
            record.get("validation", record.get("validator")),
            repo,
            config,
            input_path,
        ),
        task_type=str(record.get("task_type", "unknown")),
        source_event_id=(
            str(record["source_event_id"]) if record.get("source_event_id") is not None else None
        ),
        cot=cot.strip() if isinstance(cot, str) else None,
        metadata=deepcopy(metadata),
        provenance=deepcopy(provenance),
        upstream_validation=deepcopy(upstream_validation),
        source_record=deepcopy(record),
    )
