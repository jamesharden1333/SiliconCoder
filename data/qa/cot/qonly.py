"""One-shot Kimi K3 Q-only generation with the V13 read-only evidence gate."""

from __future__ import annotations

from typing import Any

from cot.routing import ROUTE_Q_ONLY, canonical_hash
from cot import qonly_runtime as runtime


ADAPTER_VERSION = "v13_qonly_single_sample_v3"
TEACHER_STAGE_VERSION = "v13_qonly_teacher_raw_v3"
TEACHER_RESPONSE_VERSION = "v13_qonly_teacher_http_response_v2"


def _validate_teacher_backend_payload(
    payload: Any,
    stored_base_url: Any,
    question: str,
    configured_base_url: str,
    configured_model: str,
    max_completion_tokens: int,
) -> bool:
    if not isinstance(payload, dict) or not isinstance(stored_base_url, str):
        return False
    actual_model = payload.get("model")
    return (
        isinstance(actual_model, str)
        and runtime.validate_teacher_backend(
            configured_base_url,
            configured_model,
            stored_base_url,
            actual_model,
        )
        and runtime.validate_teacher_payload(
            payload,
            question,
            actual_model,
            max_completion_tokens,
        )
    )


def references_from_v13(record: dict[str, Any]) -> list[dict[str, Any]]:
    supporting_claims = record.get("supporting_claims")
    if not isinstance(supporting_claims, list) or not supporting_claims:
        raise ValueError("V13 record needs non-empty supporting_claims")
    return runtime.normalize_references(
        {"answer_claims": supporting_claims}
    )


def build_teacher_stage_key(
    record: dict[str, Any],
    *,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> str:
    question = record.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("V13 question must be non-empty")
    return canonical_hash(
        {
            "stage_version": TEACHER_STAGE_VERSION,
            "adapter_version": ADAPTER_VERSION,
            "source_sha256": canonical_hash(record),
            "question": question,
            "base_url": teacher_base_url.rstrip("/"),
            "model": teacher_model,
            "reasoning_effort": runtime.TEACHER_REASONING_EFFORT,
            "temperature": runtime.TEACHER_TEMPERATURE,
            "max_completion_tokens": teacher_max_completion_tokens,
            "sampling": "single_request_no_transport_retry",
        }
    )


def build_teacher_attempt(
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> dict[str, Any]:
    question = record["question"]
    payload = runtime.build_teacher_payload(
        question,
        teacher_model,
        teacher_max_completion_tokens,
    )
    return {
        "stage_version": TEACHER_STAGE_VERSION,
        "stage_key": stage_key,
        "sample_id": record["sample_id"],
        "source_sha256": canonical_hash(record),
        "status": "request_started",
        "request_policy": "at_most_once_no_transport_retry",
        "base_url": teacher_base_url.rstrip("/"),
        "payload": payload,
        "payload_sha256": canonical_hash(payload),
    }


def request_teacher_response(
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_api_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> dict[str, Any]:
    """Issue one teacher HTTP request without parsing or retrying it."""

    question = record.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("V13 question must be non-empty")
    payload = runtime.build_teacher_payload(
        question,
        teacher_model,
        teacher_max_completion_tokens,
    )
    # A retry could duplicate a completed stochastic rollout when the response is lost.
    response = runtime.post_chat(
        teacher_api_key,
        teacher_base_url,
        payload,
        retries=1,
    )
    return {
        "response_version": TEACHER_RESPONSE_VERSION,
        "stage_key": stage_key,
        "sample_id": record["sample_id"],
        "source_sha256": canonical_hash(record),
        "request_policy": "at_most_once_no_transport_retry",
        "prompt": question,
        "payload": payload,
        "payload_sha256": canonical_hash(payload),
        "base_url": teacher_base_url.rstrip("/"),
        "raw_response": response,
    }


def validate_teacher_response(
    response_stage: dict[str, Any],
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> bool:
    try:
        stored_payload = response_stage.get("payload")
        return (
            set(response_stage)
            == {
                "response_version",
                "stage_key",
                "sample_id",
                "source_sha256",
                "request_policy",
                "prompt",
                "payload",
                "payload_sha256",
                "base_url",
                "raw_response",
            }
            and response_stage.get("response_version") == TEACHER_RESPONSE_VERSION
            and response_stage.get("stage_key") == stage_key
            and response_stage.get("sample_id") == record.get("sample_id")
            and response_stage.get("source_sha256") == canonical_hash(record)
            and response_stage.get("request_policy")
            == "at_most_once_no_transport_retry"
            and response_stage.get("prompt") == record.get("question")
            and _validate_teacher_backend_payload(
                stored_payload,
                response_stage.get("base_url"),
                record["question"],
                teacher_base_url,
                teacher_model,
                teacher_max_completion_tokens,
            )
            and response_stage.get("payload_sha256")
            == canonical_hash(stored_payload)
            and isinstance(response_stage.get("raw_response"), dict)
        )
    except (KeyError, TypeError, ValueError):
        return False


def parse_teacher_response_stage(
    record: dict[str, Any],
    response_stage: dict[str, Any],
    *,
    stage_key: str,
) -> dict[str, Any]:
    """Parse a previously persisted raw HTTP response into a native candidate."""

    response = response_stage["raw_response"]
    teacher = runtime.parse_chat_response(
        response,
        "V13 Q-only teacher",
        require_reasoning=True,
    )
    reasoning = teacher["reasoning_content"]
    answer = teacher["answer_content"]
    return {
        "stage_version": TEACHER_STAGE_VERSION,
        "stage_key": stage_key,
        "sample_id": record["sample_id"],
        "source_sha256": canonical_hash(record),
        "status": "completed",
        "request_policy": "at_most_once_no_transport_retry",
        "prompt_strategy": "question_only_exact",
        "prompt": record["question"],
        "payload": response_stage["payload"],
        "payload_sha256": response_stage["payload_sha256"],
        "raw_response": response,
        "reasoning_content": reasoning,
        "answer_content": answer,
        "formatted_output": runtime.format_sft_output(reasoning, answer),
        "candidate_content_sha256": canonical_hash(
            {"reasoning": reasoning, "answer": answer}
        ),
        "response_id": teacher["response_id"],
        "response_model": teacher["response_model"],
        "finish_reason": teacher["finish_reason"],
        "usage": teacher["usage"],
        "base_url": response_stage["base_url"],
        "claims_exposed": False,
        "evidence_exposed": False,
        "gold_answer_exposed": False,
    }


def generate_teacher_stage(
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_api_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> dict[str, Any]:
    """Convenience composition used outside the durable batch runner."""

    response_stage = request_teacher_response(
        record,
        stage_key=stage_key,
        teacher_api_key=teacher_api_key,
        teacher_base_url=teacher_base_url,
        teacher_model=teacher_model,
        teacher_max_completion_tokens=teacher_max_completion_tokens,
    )
    return parse_teacher_response_stage(
        record,
        response_stage,
        stage_key=stage_key,
    )


def validate_teacher_stage(
    stage: dict[str, Any],
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> bool:
    try:
        stored_payload = stage.get("payload")
        response = stage.get("raw_response")
        if not isinstance(response, dict):
            return False
        parsed = runtime.parse_chat_response(
            response,
            "cached V13 Q-only teacher",
            require_reasoning=True,
        )
        reasoning = parsed["reasoning_content"]
        answer = parsed["answer_content"]
        expected_hash = canonical_hash({"reasoning": reasoning, "answer": answer})
        return (
            set(stage)
            == {
                "stage_version",
                "stage_key",
                "sample_id",
                "source_sha256",
                "status",
                "request_policy",
                "prompt_strategy",
                "prompt",
                "payload",
                "payload_sha256",
                "raw_response",
                "reasoning_content",
                "answer_content",
                "formatted_output",
                "candidate_content_sha256",
                "response_id",
                "response_model",
                "finish_reason",
                "usage",
                "base_url",
                "claims_exposed",
                "evidence_exposed",
                "gold_answer_exposed",
            }
            and stage.get("stage_version") == TEACHER_STAGE_VERSION
            and stage.get("stage_key") == stage_key
            and stage.get("sample_id") == record.get("sample_id")
            and stage.get("source_sha256") == canonical_hash(record)
            and stage.get("status") == "completed"
            and stage.get("request_policy") == "at_most_once_no_transport_retry"
            and stage.get("prompt_strategy") == "question_only_exact"
            and stage.get("prompt") == record.get("question")
            and _validate_teacher_backend_payload(
                stored_payload,
                stage.get("base_url"),
                record["question"],
                teacher_base_url,
                teacher_model,
                teacher_max_completion_tokens,
            )
            and stage.get("payload_sha256") == canonical_hash(stored_payload)
            and stage.get("reasoning_content") == reasoning
            and stage.get("answer_content") == answer
            and stage.get("formatted_output")
            == runtime.format_sft_output(reasoning, answer)
            and stage.get("candidate_content_sha256") == expected_hash
            and stage.get("response_id") == parsed["response_id"]
            and stage.get("response_model") == parsed["response_model"]
            and stage.get("finish_reason") == parsed["finish_reason"]
            and stage.get("usage") == parsed["usage"]
            and stage.get("claims_exposed") is False
            and stage.get("evidence_exposed") is False
            and stage.get("gold_answer_exposed") is False
        )
    except (KeyError, TypeError, ValueError):
        return False


def validate_teacher_attempt(
    attempt: dict[str, Any],
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> bool:
    payload = attempt.get("payload")
    return (
        set(attempt)
        == {
            "stage_version",
            "stage_key",
            "sample_id",
            "source_sha256",
            "status",
            "request_policy",
            "base_url",
            "payload",
            "payload_sha256",
        }
        and attempt.get("stage_version") == TEACHER_STAGE_VERSION
        and attempt.get("stage_key") == stage_key
        and attempt.get("sample_id") == record.get("sample_id")
        and attempt.get("source_sha256") == canonical_hash(record)
        and attempt.get("status") == "request_started"
        and attempt.get("request_policy") == "at_most_once_no_transport_retry"
        and _validate_teacher_backend_payload(
            payload,
            attempt.get("base_url"),
            record["question"],
            teacher_base_url,
            teacher_model,
            teacher_max_completion_tokens,
        )
        and attempt.get("payload_sha256") == canonical_hash(payload)
    )


def _candidate_from_stage(stage: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": "candidate_1",
        "original_reasoning_content": stage["reasoning_content"],
        "original_answer_content": stage["answer_content"],
    }


def review_teacher_stage(
    record: dict[str, Any],
    stage: dict[str, Any],
    *,
    review_api_key: str,
    review_base_url: str,
    review_user_agent: str,
    review_model: str,
    review_max_output_tokens: int,
    review_attempts: int,
) -> dict[str, Any]:
    references = references_from_v13(record)
    candidate = _candidate_from_stage(stage)
    verifier = runtime.run_candidate_gate(
        review_api_key,
        review_base_url,
        review_user_agent,
        review_model,
        review_max_output_tokens,
        record["question"],
        candidate,
        references,
        review_attempts,
        False,
    )
    status = verifier["final"]["verdict"]
    reasoning = stage["reasoning_content"]
    answer = stage["answer_content"]
    return {
        "adapter_version": ADAPTER_VERSION,
        "route": ROUTE_Q_ONLY,
        "status": status,
        "eligible_for_sft": status == "pass",
        "reasoning_content": reasoning,
        "answer_content": answer,
        "formatted_output": runtime.format_sft_output(reasoning, answer),
        "candidate_content_sha256": canonical_hash(
            {"reasoning": reasoning, "answer": answer}
        ),
        "teacher": stage,
        "verifier": verifier,
        "reference_influence": "filter_only",
        "content_transform": "identity",
        "answer_polish": False,
        "resampling": False,
    }


def _validate_verifier_provenance(verifier: dict[str, Any]) -> bool:
    rounds = verifier.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        return False
    try:
        for round_item in rounds:
            reconstructed = {
                "status": round_item.get("response_status"),
                "output": round_item.get("response_output"),
                "usage": round_item.get("usage"),
                "model": round_item.get("response_model"),
                "id": round_item.get("response_id"),
            }
            parsed = runtime.parse_responses_response(
                reconstructed,
                "cached Q-only reviewer",
            )
            if (
                parsed["answer_content"] != round_item.get("raw_content")
                or parsed["reasoning_summary"]
                != round_item.get("reasoning_summary")
                or parsed["response_status"]
                != round_item.get("response_status")
                or parsed["response_output"]
                != round_item.get("response_output")
                or parsed["usage"] != round_item.get("usage")
                or parsed["response_model"] != round_item.get("response_model")
                or parsed["response_id"] != round_item.get("response_id")
            ):
                return False
    except (TypeError, ValueError):
        return False
    return True


def validate_qonly_result(
    result: dict[str, Any],
    record: dict[str, Any],
    *,
    stage_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
) -> bool:
    required_fields = {
        "adapter_version",
        "route",
        "status",
        "eligible_for_sft",
        "reasoning_content",
        "answer_content",
        "formatted_output",
        "candidate_content_sha256",
        "teacher",
        "verifier",
        "reference_influence",
        "content_transform",
        "answer_polish",
        "resampling",
    }
    try:
        if set(result) != required_fields:
            return False
        status = result.get("status")
        stage = result.get("teacher")
        verifier = result.get("verifier")
        if status not in runtime.VALID_VERDICTS:
            return False
        if not isinstance(stage, dict) or not validate_teacher_stage(
            stage,
            record,
            stage_key=stage_key,
            teacher_base_url=teacher_base_url,
            teacher_model=teacher_model,
            teacher_max_completion_tokens=teacher_max_completion_tokens,
        ):
            return False
        reasoning = stage["reasoning_content"]
        answer = stage["answer_content"]
        candidate = _candidate_from_stage(stage)
        candidate["verifier"] = verifier
        references = references_from_v13(record)
        return (
            result.get("adapter_version") == ADAPTER_VERSION
            and result.get("route") == ROUTE_Q_ONLY
            and result.get("eligible_for_sft") is (status == "pass")
            and result.get("reasoning_content") == reasoning
            and result.get("answer_content") == answer
            and result.get("formatted_output")
            == runtime.format_sft_output(reasoning, answer)
            and result.get("candidate_content_sha256")
            == canonical_hash({"reasoning": reasoning, "answer": answer})
            and isinstance(verifier, dict)
            and verifier.get("final", {}).get("verdict") == status
            and runtime.validate_stored_verifier(candidate, references)
            and _validate_verifier_provenance(verifier)
            and result.get("reference_influence") == "filter_only"
            and result.get("content_transform") == "identity"
            and result.get("answer_polish") is False
            and result.get("resampling") is False
        )
    except (KeyError, TypeError, ValueError):
        return False


def generate_qonly(
    record: dict[str, Any],
    *,
    teacher_api_key: str,
    teacher_base_url: str,
    teacher_model: str,
    teacher_max_completion_tokens: int,
    review_api_key: str,
    review_base_url: str,
    review_user_agent: str,
    review_model: str,
    review_max_output_tokens: int,
    review_attempts: int,
) -> dict[str, Any]:
    """Convenience composition for one teacher request followed by one gate."""

    stage_key = build_teacher_stage_key(
        record,
        teacher_base_url=teacher_base_url,
        teacher_model=teacher_model,
        teacher_max_completion_tokens=teacher_max_completion_tokens,
    )
    stage = generate_teacher_stage(
        record,
        stage_key=stage_key,
        teacher_api_key=teacher_api_key,
        teacher_base_url=teacher_base_url,
        teacher_model=teacher_model,
        teacher_max_completion_tokens=teacher_max_completion_tokens,
    )
    return review_teacher_stage(
        record,
        stage,
        review_api_key=review_api_key,
        review_base_url=review_base_url,
        review_user_agent=review_user_agent,
        review_model=review_model,
        review_max_output_tokens=review_max_output_tokens,
        review_attempts=review_attempts,
    )


def error_result(
    error: BaseException,
    *,
    teacher_stage: dict[str, Any] | None = None,
    error_stage: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "adapter_version": ADAPTER_VERSION,
        "route": ROUTE_Q_ONLY,
        "status": "error",
        "eligible_for_sft": False,
        "error": f"{type(error).__name__}: {error}",
    }
    if error_stage:
        result["error_stage"] = error_stage
    if teacher_stage is not None:
        reasoning = teacher_stage.get("reasoning_content")
        answer = teacher_stage.get("answer_content")
        result["teacher"] = teacher_stage
        if isinstance(reasoning, str) and isinstance(answer, str):
            result.update(
                {
                    "reasoning_content": reasoning,
                    "answer_content": answer,
                    "formatted_output": runtime.format_sft_output(
                        reasoning,
                        answer,
                    ),
                    "candidate_content_sha256": canonical_hash(
                        {"reasoning": reasoning, "answer": answer}
                    ),
                }
            )
    return result
