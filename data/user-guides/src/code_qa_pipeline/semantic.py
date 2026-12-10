from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator

from .contracts import ContractError, validate_contract
from .llm import StructuredLLM
from .models import Issue, QASample, VerificationResult
from .prompts import (
    COT_SCHEMA,
    COT_SYSTEM_PROMPT,
    VERIFY_SCHEMA,
    VERIFY_SYSTEM_PROMPT,
)


def _validate_inline(name: str, schema: dict[str, Any], value: Any) -> None:
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.absolute_path))
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ContractError(f"{name} response violation at {location}: {error.message}")


def cot_payload(sample: QASample) -> dict[str, Any]:
    """Return the exact non-secret payload exposed to the CoT model."""

    return {
        "sample_id": sample.id,
        "repo": sample.repo,
        "task_type": sample.task_type,
        "question": sample.question,
        "answer": sample.answer,
        "seed_context": sample.seed_context,
    }


def generate_cot(sample: QASample, llm: StructuredLLM) -> str:
    parsed = llm.complete_json(
        system_prompt=COT_SYSTEM_PROMPT,
        payload=cot_payload(sample),
        schema_name="code_qa_cot_v1",
        schema=COT_SCHEMA,
    )
    _validate_inline("cot", COT_SCHEMA, parsed)
    cot = parsed["cot"].strip()
    if not cot:
        raise ContractError("cot response is empty after trimming")
    if len(cot) > 100_000:
        raise ContractError("cot response exceeds 100,000 characters")
    return cot


def semantic_payload(sample: QASample) -> dict[str, Any]:
    """Return Message1 input without held-out tests or execution credentials."""

    return {
        "sample_id": sample.id,
        "repo": sample.repo,
        "task_type": sample.task_type,
        "question": sample.question,
        "answer": sample.answer,
        "cot": sample.cot,
        "seed_context": sample.seed_context,
    }


def verify_semantics(sample: QASample, llm: StructuredLLM) -> VerificationResult:
    parsed = llm.complete_json(
        system_prompt=VERIFY_SYSTEM_PROMPT,
        payload=semantic_payload(sample),
        schema_name="code_qa_semantic_verify_v1",
        schema=VERIFY_SCHEMA,
    )
    _validate_inline("semantic verification", VERIFY_SCHEMA, parsed)
    passed = bool(parsed["passed"])
    failure_class = parsed.get("failure_class")
    issues = [Issue.from_dict(item) for item in parsed["issues"]]

    if passed:
        if failure_class is not None:
            raise ContractError("passing semantic verification must have failure_class=null")
        if any(issue.severity == "error" for issue in issues):
            raise ContractError("passing semantic verification cannot contain error issues")
    else:
        if not isinstance(failure_class, str):
            raise ContractError("failed semantic verification requires failure_class")
        if not any(issue.severity == "error" for issue in issues):
            raise ContractError("failed semantic verification requires an error issue")

    result = VerificationResult(
        stage="llm_verify",
        passed=passed,
        summary=str(parsed["summary"]),
        failure_class=failure_class,
        issues=issues,
        details={},
        cached=False,
    )
    validate_contract("verification_result", result.to_dict())
    return result
