"""Standalone one-shot CoT repair for an OpenAI-compatible API."""

from __future__ import annotations

import json
import os
from typing import Any


SYSTEM_PROMPT = """把事实作为隐藏指导，对一份现有技术推理草稿进行文字编辑。不要从头重写推理。只做使推理和结论正确所需的**最小局部语义修改**，同时保留原始草稿的风格、结构、长度和推理深度。

1. **保留原始轨迹。** 保持相同的段落、顺序和大致大小。保留假设、计算、分支、疑虑、错误开头、反转和结论的顺序。不要用更清晰的推理路径来替换它。

2. **最小化差异。** 未受影响的措辞逐字照抄。只修改不正确的事实、公式、假设、因果联系、结论以及直接依赖这些内容的文本。优先修改尽可能小的范围。

3. **就地修复。** 在原处替换错误内容。不要附加更正、替代分析、回顾性解释或第二个结论。

4. **保留草稿风格。** 保留片段、简写、重复、不确定性、自我质疑、错误分支和改变主意。不要概括、润色、重新组织，也不要让推理显得更自信或更具教学性。

5. **保留分支和推理深度。** 不要仅仅因为事实揭示答案就删除错误分支。如果它必须以不同方式失败，只修改使其自然失败所需的最早的局部前提、计算、观察或转折点。保持大致相同的中间推理量。

6. **最小限度地传播修改。** 如果上游编辑改变了下游推理，只更新变得逻辑上不一致的文本。不要对原本有效的文本进行风格性编辑。

7. **长度必须尽可能接近原文。** 逐段保持原始 token 数；整篇草稿的 token 数偏离不得超过 ±3%。如果编辑会明显改变长度，应优先改写替换内容，使其 token 数与原句大致相同；恢复被省略的原文措辞而不是添加新文字。除非某处为修正错误所必需，否则不得增删句子；每个替换句应尽量与原句 token 数一致。

8. **保持事实不可见。** 只将其作为事实性和因果性约束，而不是替代推理计划。绝不要提及参考资料、所提供的知识、来源、更正、编辑、提示、指令、JSON 或隐藏上下文。

9. **单独保留最终答案。** 保持其句子数量、顺序、格式、语气和未受影响的措辞。只替换不正确的数值、公式、主张、结论以及直接依赖这些内容的措辞。不要添加解释或草稿式的不确定性。最终答案的长度同样保持接近原文。

将 <facts> 视为潜在领域知识。绝不要提及、引用、讨论该块中的信息，或将其归因于该块。

<facts>
{facts}
</facts>

返回一个有效的 JSON 对象，其中只包含用户要求的字段，不包含其他任何内容。"""


def request_repair_completion(
    client: Any,
    *,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int = 16384,
) -> dict[str, Any]:
    """Collect one OpenAI-compatible SSE repair call into a response object."""

    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        stream=True,
    )
    response_id: str | None = None
    response_model: str | None = None
    finish_reason: str | None = None
    role = "assistant"
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    usage: dict[str, Any] | None = None
    event_seen = False

    for chunk in stream:
        if hasattr(chunk, "model_dump"):
            event = chunk.model_dump(mode="json")
        elif isinstance(chunk, dict):
            event = chunk
        else:
            raise TypeError("repair stream event cannot be serialized")
        if not isinstance(event, dict):
            raise TypeError("repair stream event must serialize to an object")
        event_seen = True
        if isinstance(event.get("id"), str):
            response_id = event["id"]
        if isinstance(event.get("model"), str):
            response_model = event["model"]
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list):
            continue
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            if choice.get("finish_reason") is not None:
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            if isinstance(delta.get("role"), str):
                role = delta["role"]
            reasoning = delta.get("reasoning_content")
            if not isinstance(reasoning, str):
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str):
                reasoning_parts.append(reasoning)
            content = delta.get("content")
            if isinstance(content, str):
                content_parts.append(content)

    if not event_seen:
        raise RuntimeError("repair chat stream returned no SSE events")
    return {
        "id": response_id,
        "model": response_model or model,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {
                    "role": role,
                    "reasoning_content": "".join(reasoning_parts),
                    "content": "".join(content_parts),
                },
            }
        ],
        "usage": usage,
    }


def repair_cot(
    question: str,
    reasoning: str,
    final_answer: str,
    facts: str,
    reasoning_tokens: int,
    *,
    client: Any | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = "k3",
    max_tokens: int = 16384,
    timeout: float = 7200.0,
) -> dict[str, Any]:
    """Repair a complete CoT and its final answer with exactly one model call.

    Pass an existing OpenAI-compatible ``client`` or let this function create
    one from ``KIMI_API_KEY`` and ``KIMI_BASE_URL``. The returned dictionary
    contains ``reasoning``, ``final_answer``, and API metadata.
    """
    if not all(isinstance(value, str) and value.strip() for value in (
        question,
        reasoning,
        final_answer,
        facts,
    )):
        raise ValueError("question, reasoning, final_answer, and facts must be non-empty strings")
    if not isinstance(reasoning_tokens, int) or isinstance(reasoning_tokens, bool) or reasoning_tokens <= 0:
        raise ValueError("reasoning_tokens must be a positive integer")

    if client is None:
        from openai import OpenAI

        resolved_key = api_key or os.getenv("KIMI_API_KEY")
        if not resolved_key:
            raise ValueError("Set KIMI_API_KEY or pass api_key/client")
        resolved_url = base_url or os.getenv(
            "KIMI_BASE_URL", "https://api.kimi.com/coding/v1"
        )
        client = OpenAI(
            api_key=resolved_key,
            base_url=resolved_url,
            timeout=timeout,
        )

    paragraph_count = len(
        [paragraph for paragraph in reasoning.split("\n\n") if paragraph.strip()]
    )
    system_prompt = SYSTEM_PROMPT.replace("{facts}", facts.strip())
    user_prompt = f"""Question:
{question.strip()}

Original informal working draft ({reasoning_tokens} source-reported reasoning tokens,
{paragraph_count} paragraphs):
{reasoning.strip()}

Original final answer (use as its own style and format template):
{final_answer.strip()}

Return {{"reasoning": "...", "final_answer": "..."}}."""

    raw = request_repair_completion(
        client,
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_tokens,
    )
    content = raw["choices"][0]["message"].get("content") or ""
    try:
        response = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Model did not return valid JSON: {content[:200]!r}") from exc

    if not isinstance(response, dict):
        raise RuntimeError("Model response must be a JSON object")
    missing = {"reasoning", "final_answer"} - response.keys()
    if missing:
        raise RuntimeError(f"Model response is missing fields: {sorted(missing)}")

    repaired_reasoning = str(response["reasoning"]).strip()
    repaired_final = str(response["final_answer"]).strip()
    if not repaired_reasoning or not repaired_final:
        raise RuntimeError("Model returned empty reasoning or final_answer")

    return {
        "reasoning": repaired_reasoning,
        "final_answer": repaired_final,
        "model": raw.get("model", model),
        "finish_reason": raw["choices"][0].get("finish_reason"),
        "usage": raw.get("usage"),
    }
