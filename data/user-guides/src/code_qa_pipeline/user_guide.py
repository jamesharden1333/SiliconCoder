from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .contracts import ContractError
from .llm import StructuredLLM
from .prompts import COT_SCHEMA, USER_GUIDE_COT_SYSTEM_PROMPT
from .utils import atomic_write_jsonl, iter_jsonl


def _message_value(messages: Any, role: str) -> Any:
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == role:
            return message.get("content")
    return None


def normalize_user_guide_record(
    record: dict[str, Any],
    *,
    input_path: Path,
    line_number: int,
) -> dict[str, Any]:
    sample_id = record.get("id") or record.get("sample_id")
    if not sample_id:
        sample_id = f"{input_path.stem}-line-{line_number}"

    question = record.get("question") or record.get("instruction")
    if question is None:
        question = _message_value(record.get("messages"), "user")
    if not isinstance(question, str) or not question.strip():
        raise ValueError(f"Record {sample_id!r} has no non-empty question")

    answer = record.get("answer")
    if answer is None:
        answer = record.get("response")
    if answer is None:
        answer = _message_value(record.get("messages"), "assistant")
    if answer is None or (isinstance(answer, str) and not answer.strip()):
        raise ValueError(f"Record {sample_id!r} has no non-empty answer")

    context = record.get("context")
    if context is None:
        context = record.get("guide_context", record.get("source_context"))

    cot = record.get("cot")
    if cot is not None and (not isinstance(cot, str) or not cot.strip()):
        raise ValueError(f"Record {sample_id!r} cot must be a non-empty string")

    return {
        "sample_id": str(sample_id),
        "question": question.strip(),
        "answer": answer,
        "context": context,
        "record": deepcopy(record),
        "cot": cot.strip() if isinstance(cot, str) else None,
    }


def _generate_cot(item: dict[str, Any], llm: StructuredLLM) -> str:
    payload = {
        "sample_id": item["sample_id"],
        "question": item["question"],
        "answer": item["answer"],
        "context": item["context"],
    }
    parsed = llm.complete_json(
        system_prompt=USER_GUIDE_COT_SYSTEM_PROMPT,
        payload=payload,
        schema_name="user_guide_cot_v1",
        schema=COT_SCHEMA,
    )
    errors = sorted(
        Draft202012Validator(COT_SCHEMA).iter_errors(parsed),
        key=lambda error: list(error.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ContractError(
            f"user guide cot response violation at {location}: {error.message}"
        )
    cot = parsed["cot"].strip()
    if not cot:
        raise ContractError("user guide cot response is empty after trimming")
    if len(cot) > 100_000:
        raise ContractError("user guide cot response exceeds 100,000 characters")
    return cot


def generate_user_guide_cot(
    input_path: Path,
    output_path: Path,
    llm: StructuredLLM,
    *,
    workers: int = 1,
    force: bool = False,
) -> dict[str, Any]:
    resolved_input = input_path.expanduser().resolve()
    items = [
        normalize_user_guide_record(
            record,
            input_path=resolved_input,
            line_number=line_number,
        )
        for line_number, record in iter_jsonl(resolved_input)
    ]
    if not items:
        raise ValueError(f"Input contains no records: {resolved_input}")

    ids: set[str] = set()
    for item in items:
        if item["sample_id"] in ids:
            raise ValueError(
                f"Duplicate sample id {item['sample_id']!r} in {resolved_input}"
            )
        ids.add(item["sample_id"])

    pending = [item for item in items if force or item["cot"] is None]
    if workers == 1:
        generated = [_generate_cot(item, llm) for item in pending]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            generated = list(executor.map(lambda item: _generate_cot(item, llm), pending))

    generated_by_id = {
        item["sample_id"]: cot for item, cot in zip(pending, generated, strict=True)
    }
    output: list[dict[str, Any]] = []
    for item in items:
        record = item["record"]
        record.setdefault("id", item["sample_id"])
        record["cot"] = generated_by_id.get(item["sample_id"], item["cot"])
        output.append(record)

    resolved_output = output_path.expanduser().resolve()
    atomic_write_jsonl(resolved_output, output)
    return {
        "input_count": len(items),
        "generated_count": len(pending),
        "reused_count": len(items) - len(pending),
        "output": str(resolved_output),
    }
