"""Headless adapter for the hack_0813_long_thought external scratchpad path."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

from cot.routing import ROUTE_HACK_LONG_THOUGHT, canonical_hash


ADAPTER_VERSION = "hack_0813_long_thought_headless_v1"
PROMPT_CONTRACT_VERSION = "hack_0813_prompts_exact_v1"
TOOL_CONTRACT_VERSION = "external_think_tool_v1"

THINK_TOOL = {
    "type": "function",
    "name": "think",
    "description": (
        "Use this external scratchpad to develop and verify the solution before "
        "answering. Record concrete derivations, intermediate equations, sign and "
        "unit checks, boundary cases, and likely failure modes. Do not merely "
        "restate the task or announce a plan."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "thoughts": {
                "type": "string",
                "description": (
                    "Detailed new reasoning that advances the solution. Avoid "
                    "repeating material from earlier scratchpad calls."
                ),
            }
        },
        "required": ["thoughts"],
        "additionalProperties": False,
    },
}

COT_SYSTEM = """\
Before answering, reason through the problem step by step.

First restate what is actually being asked and list the given constraints.
Break the problem into ordered sub-problems, and solve each one explicitly,
writing out intermediate results rather than jumping to conclusions. When a
step depends on a case split, enumerate the cases and resolve each. After the
derivation, check the work: verify each intermediate claim against the
original constraints, test at least one boundary or degenerate case, and look
specifically for the error you would most plausibly have made. If the check
fails, redo the affected step rather than patching the conclusion.

Only then produce the final answer, in exactly the format the task requires.
"""

ASSISTED_DEVELOPER = """\
Solve the user task exactly and follow its output format. Before answering, use
think as a detailed external scratchpad. Build the derivation there, including
intermediate equations, sign and unit checks, boundary cases, and a check of the
most likely error. Do not use the tool merely to restate the task or announce a
plan. Accumulate at least {min_thought_chars} characters of substantive scratchpad
reasoning before writing the final answer. The scratchpad is not visible to the user.
"""


def normalize_responses_base_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/v1"):
        return normalized
    return f"{normalized}/v1"


@dataclass
class LongThoughtOutcome:
    answer: str
    notes: list[str]
    response_ids: list[str]
    response_models: list[str]
    usage: list[Any]


def _parse_thoughts(arguments: str) -> str:
    try:
        value = json.loads(arguments)
    except json.JSONDecodeError as exc:
        raise ValueError("think call arguments are not valid JSON") from exc
    thoughts = value.get("thoughts") if isinstance(value, dict) else None
    if not isinstance(thoughts, str) or not thoughts.strip():
        raise ValueError("think call did not contain substantive thoughts")
    return thoughts


def _tool_feedback(notes: list[str], minimum: int) -> str:
    total = sum(len(item) for item in notes)
    remaining = max(0, minimum - total)
    next_step = (
        f"Add at least {remaining} more characters of materially new derivation or "
        "verification in another think call. Do not answer yet."
        if remaining
        else "The minimum is satisfied. Check the derivation, then answer."
    )
    return json.dumps(
        {
            "recorded_calls": len(notes),
            "total_chars": total,
            "minimum_chars": minimum,
            "remaining_chars": remaining,
            "next": next_step,
        },
        ensure_ascii=False,
    )


def run_long_thought(
    client: OpenAI,
    *,
    question: str,
    model: str,
    reasoning_effort: str,
    min_thought_chars: int,
    max_turns: int,
) -> LongThoughtOutcome:
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be non-empty")
    if min_thought_chars < 0 or max_turns < 1:
        raise ValueError("invalid long-thought limits")

    history: list[Any] = [
        {"role": "system", "content": COT_SYSTEM},
        {
            "role": "developer",
            "content": ASSISTED_DEVELOPER.format(
                min_thought_chars=min_thought_chars
            ),
        },
        {"role": "user", "content": question},
    ]
    notes: list[str] = []
    response_ids: list[str] = []
    response_models: list[str] = []
    usage: list[Any] = []

    for turn in range(max_turns):
        force_think = turn == 0 or sum(len(item) for item in notes) < min_thought_chars
        response = client.responses.create(
            model=model,
            reasoning={"effort": reasoning_effort},
            input=history,
            tools=[THINK_TOOL],
            tool_choice="required" if force_think else "auto",
        )
        status = getattr(response, "status", None)
        if status not in {None, "completed"}:
            detail = getattr(response, "incomplete_details", None)
            error = getattr(response, "error", None)
            raise RuntimeError(
                f"long-thought response status is {status!r}; "
                f"incomplete_details={detail!r}; error={error!r}"
            )
        response_ids.append(str(getattr(response, "id", "") or ""))
        response_models.append(str(getattr(response, "model", "") or ""))
        response_usage = getattr(response, "usage", None)
        usage.append(
            response_usage.model_dump()
            if hasattr(response_usage, "model_dump")
            else response_usage
        )
        output = list(getattr(response, "output", []) or [])
        calls = [item for item in output if getattr(item, "type", None) == "function_call"]
        if any(
            getattr(item, "status", None) not in {None, "completed"}
            for item in calls
        ):
            raise RuntimeError("long-thought route returned an incomplete function call")
        if not calls:
            total_chars = sum(len(item) for item in notes)
            if total_chars < min_thought_chars:
                raise RuntimeError(
                    "long-thought route answered before satisfying the scratchpad "
                    f"minimum ({total_chars}/{min_thought_chars} chars)"
                )
            answer = str(getattr(response, "output_text", "") or "")
            if not answer.strip():
                raise RuntimeError("long-thought route returned no final answer")
            if not notes:
                raise RuntimeError("long-thought route returned no scratchpad")
            return LongThoughtOutcome(
                answer=answer,
                notes=notes,
                response_ids=response_ids,
                response_models=response_models,
                usage=usage,
            )

        history.extend(output)
        for call in calls:
            if getattr(call, "name", None) != "think":
                raise RuntimeError(f"unexpected tool call: {getattr(call, 'name', None)}")
            thoughts = _parse_thoughts(str(getattr(call, "arguments", "") or ""))
            notes.append(thoughts)
            history.append(
                {
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": _tool_feedback(notes, min_thought_chars),
                }
            )
    raise RuntimeError(
        f"long-thought route exceeded {max_turns} turns "
        f"({sum(len(item) for item in notes)}/{min_thought_chars} chars)"
    )


def generate_long_thought(
    record: dict[str, Any],
    *,
    api_key: str,
    base_url: str,
    model: str,
    reasoning_effort: str,
    min_thought_chars: int,
    max_turns: int,
) -> dict[str, Any]:
    question = record.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("V13 question must be non-empty")
    normalized_base_url = normalize_responses_base_url(base_url)
    with OpenAI(api_key=api_key, base_url=normalized_base_url) as client:
        outcome = run_long_thought(
            client,
            question=question,
            model=model,
            reasoning_effort=reasoning_effort,
            min_thought_chars=min_thought_chars,
            max_turns=max_turns,
        )
    reasoning = "\n\n".join(outcome.notes)
    return {
        "adapter_version": ADAPTER_VERSION,
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "tool_contract_version": TOOL_CONTRACT_VERSION,
        "source_script": "hack_0813_long_thought.py",
        "route": ROUTE_HACK_LONG_THOUGHT,
        "status": "generated",
        "eligible_for_sft": True,
        "reasoning_content": reasoning,
        "answer_content": outcome.answer,
        "formatted_output": f"<think>\n{reasoning}\n</think>\n{outcome.answer}",
        "candidate_content_sha256": canonical_hash(
            {"reasoning": reasoning, "answer": outcome.answer}
        ),
        "thinking_trace": outcome.notes,
        "thinking_calls": len(outcome.notes),
        "thinking_chars": sum(len(item) for item in outcome.notes),
        "response_ids": outcome.response_ids,
        "response_models": outcome.response_models,
        "usage_by_turn": outcome.usage,
        "model": model,
        "base_url": normalized_base_url,
        "reasoning_effort": reasoning_effort,
        "min_thought_chars": min_thought_chars,
        "max_turns": max_turns,
        "question_only": True,
    }


def validate_long_thought_result(
    result: dict[str, Any],
    *,
    base_url: str,
    model: str,
    reasoning_effort: str,
    min_thought_chars: int,
    max_turns: int,
) -> bool:
    required_fields = {
        "adapter_version",
        "prompt_contract_version",
        "tool_contract_version",
        "source_script",
        "route",
        "status",
        "eligible_for_sft",
        "reasoning_content",
        "answer_content",
        "formatted_output",
        "candidate_content_sha256",
        "thinking_trace",
        "thinking_calls",
        "thinking_chars",
        "response_ids",
        "response_models",
        "usage_by_turn",
        "model",
        "base_url",
        "reasoning_effort",
        "min_thought_chars",
        "max_turns",
        "question_only",
    }
    try:
        if not isinstance(result, dict) or set(result) != required_fields:
            return False
        reasoning = result.get("reasoning_content")
        answer = result.get("answer_content")
        notes = result.get("thinking_trace")
        response_ids = result.get("response_ids")
        response_models = result.get("response_models")
        usage = result.get("usage_by_turn")
        if not (
            isinstance(reasoning, str)
            and reasoning.strip()
            and isinstance(answer, str)
            and answer.strip()
            and isinstance(notes, list)
            and notes
            and all(isinstance(item, str) and item.strip() for item in notes)
            and isinstance(response_ids, list)
            and response_ids
            and all(isinstance(item, str) and item for item in response_ids)
            and isinstance(response_models, list)
            and all(isinstance(item, str) and item for item in response_models)
            and isinstance(usage, list)
            and len(response_ids) == len(response_models) == len(usage)
        ):
            return False
        return (
            result.get("adapter_version") == ADAPTER_VERSION
            and result.get("prompt_contract_version") == PROMPT_CONTRACT_VERSION
            and result.get("tool_contract_version") == TOOL_CONTRACT_VERSION
            and result.get("source_script") == "hack_0813_long_thought.py"
            and result.get("route") == ROUTE_HACK_LONG_THOUGHT
            and result.get("status") == "generated"
            and result.get("eligible_for_sft") is True
            and reasoning == "\n\n".join(notes)
            and result.get("formatted_output")
            == f"<think>\n{reasoning}\n</think>\n{answer}"
            and result.get("candidate_content_sha256")
            == canonical_hash({"reasoning": reasoning, "answer": answer})
            and result.get("thinking_calls") == len(notes)
            and 1 <= result.get("thinking_calls") <= max_turns
            and result.get("thinking_chars") == sum(len(item) for item in notes)
            and result.get("thinking_chars") >= min_thought_chars
            and result.get("model") == model
            and result.get("base_url") == normalize_responses_base_url(base_url)
            and result.get("reasoning_effort") == reasoning_effort
            and result.get("min_thought_chars") == min_thought_chars
            and result.get("max_turns") == max_turns
            and result.get("question_only") is True
        )
    except (TypeError, ValueError):
        return False


def error_result(error: BaseException) -> dict[str, Any]:
    return {
        "adapter_version": ADAPTER_VERSION,
        "route": ROUTE_HACK_LONG_THOUGHT,
        "status": "error",
        "eligible_for_sft": False,
        "error": f"{type(error).__name__}: {error}",
    }
