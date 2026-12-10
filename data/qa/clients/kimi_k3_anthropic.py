from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

# Official kimi-k3 context is 1M; output ceiling is context minus prompt.
# https://platform.kimi.ai/docs/api/models-overview
# Docs do not publish a smaller hard output cap. Always set max_tokens
# ourselves: too small truncates JSON, too large risks gateway 504.
K3_CONTEXT_TOKENS = 1_000_000
K3_MAX_OUTPUT_TOKENS = 32_768
K3_DEFAULT_MAX_TOKENS = 8_192


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class AnthropicGeneration:
    text: str
    model: str | None
    usage: dict[str, Any]
    latency_ms: int
    stop_reason: str | None
    thinking_text: str = ""
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    content_blocks: tuple[dict[str, Any], ...] = ()


@dataclass
class ToolLoopResult:
    complete: bool
    rounds: int
    state: dict[str, Any]
    generation: AnthropicGeneration
    tool_names: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0


class KimiK3AnthropicClient:
    """Minimal Anthropic Messages client for the Kimi K3 Lux profile.

    Credentials are supplied by the caller and are never logged or serialized by
    this client. Structured outputs should go through ``run_tool_loop`` so the
    schema lives on the tool and repairs happen as ``tool_result`` turns.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str = "k3",
        *,
        system_prompt: str = (
            "Generate evidence-grounded coding training data. "
            "When tools are provided, fill their input_schema instead of writing JSON."
        ),
        temperature: float = 0.2,
        max_tokens: int = K3_DEFAULT_MAX_TOKENS,
        reasoning_effort: str | None = "low",
        timeout: float = 180.0,
        max_retries: int = 2,
    ) -> None:
        if not base_url.strip():
            raise ValueError("base_url must be non-empty")
        if not api_key.strip():
            raise ValueError("api_key must be non-empty")
        if not model.strip():
            raise ValueError("model must be non-empty")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        if reasoning_effort not in {None, "low", "high", "max"}:
            raise ValueError("reasoning_effort must be low, high, max, or None")
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(timeout=timeout)

    async def __aenter__(self) -> "KimiK3AnthropicClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def generate(self, prompt: str) -> str:
        result = await self.generate_with_metadata(prompt)
        return result.text

    async def generate_with_metadata(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: dict[str, Any] | None = None,
    ) -> AnthropicGeneration:
        return await self._complete(
            [{"role": "user", "content": prompt}],
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            tool_choice=tool_choice,
        )

    async def generate_tool(
        self,
        prompt: str,
        tool: dict[str, Any],
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        force: bool = True,
    ) -> AnthropicGeneration:
        name = str(tool.get("name") or "").strip()
        if not name:
            raise ValueError("tool.name must be non-empty")
        return await self.generate_with_metadata(
            prompt,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=[tool],
            tool_choice=_tool_choice(name, force=force, reasoning_effort=self.reasoning_effort),
        )

    async def run_tool_loop(
        self,
        prompt: str,
        tools: list[dict[str, Any]],
        handle: Callable[[list[ToolCall]], tuple[list[ToolResult], bool]],
        *,
        state: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        max_rounds: int = 4,
        force: bool = True,
    ) -> ToolLoopResult:
        if not tools:
            raise ValueError("tools must be non-empty")
        names = [str(tool.get("name") or "") for tool in tools]
        choice = _tool_choice(names[0], force=force, reasoning_effort=self.reasoning_effort)
        if len(tools) > 1:
            choice = {"type": "any"}
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        last: AnthropicGeneration | None = None
        seen_tools: list[str] = []
        errors: list[str] = []
        usage: dict[str, Any] = {}
        latency_ms = 0
        complete = False
        for round_idx in range(1, max_rounds + 1):
            generation = await self._complete(
                messages,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                tools=tools,
                tool_choice=choice,
            )
            last = generation
            latency_ms += generation.latency_ms
            usage = _add_usage(usage, generation.usage)
            if not generation.tool_calls:
                errors.append(f"round {round_idx}: no tool_use")
                messages.append({"role": "assistant", "content": list(generation.content_blocks) or generation.text})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Call one of the provided tools. The schema is on the tool. "
                            "Do not write JSON or a student question in the message."
                        ),
                    }
                )
                continue
            seen_tools.extend(call.name for call in generation.tool_calls)
            results, complete = handle(list(generation.tool_calls))
            messages.append({"role": "assistant", "content": list(generation.content_blocks)})
            messages.append({"role": "user", "content": [_tool_result_block(row) for row in results]})
            if complete:
                return ToolLoopResult(
                    complete=True,
                    rounds=round_idx,
                    state=state or {},
                    generation=generation,
                    tool_names=seen_tools,
                    errors=errors,
                    usage=usage,
                    latency_ms=latency_ms,
                )
            errors.append(f"round {round_idx}: {'; '.join(row.content for row in results if row.is_error) or 'incomplete'}")
        assert last is not None
        return ToolLoopResult(
            complete=False,
            rounds=max_rounds,
            state=state or {},
            generation=last,
            tool_names=seen_tools,
            errors=errors,
            usage=usage,
            latency_ms=latency_ms,
        )

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: dict[str, Any] | None = None,
    ) -> AnthropicGeneration:
        import time

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": self.temperature if temperature is None else temperature,
            "system": self.system_prompt if system_prompt is None else system_prompt,
            "messages": messages,
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or {"type": "any"}
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            started = time.perf_counter()
            try:
                response = await self._client.post(
                    f"{self.base_url}/v1/messages",
                    headers={
                        "content-type": "application/json",
                        "x-api-key": self.api_key,
                        "anthropic-version": "2023-06-01",
                    },
                    json=payload,
                )
                if response.is_error:
                    detail = (response.text or "")[:800]
                    raise httpx.HTTPStatusError(
                        f"{response.status_code} {response.reason_phrase}: {detail}",
                        request=response.request,
                        response=response,
                    )
                value = response.json()
                return _generation_from_response(value, round((time.perf_counter() - started) * 1000))
            except (httpx.HTTPError, ValueError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
        raise RuntimeError(f"Kimi K3 request failed after retries: {last_error}")


def _tool_choice(name: str, *, force: bool, reasoning_effort: str | None) -> dict[str, Any]:
    # K3 rejects tool_choice=specified while thinking/reasoning_effort is on.
    if force and reasoning_effort is None:
        return {"type": "tool", "name": name}
    return {"type": "any"}


def _tool_result_block(row: ToolResult) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": row.tool_use_id,
        "content": row.content,
    }
    if row.is_error:
        block["is_error"] = True
    return block


def _add_usage(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    merged = dict(left)
    for key, value in right.items():
        if isinstance(value, int) and isinstance(merged.get(key), (int, type(None))):
            merged[key] = int(merged.get(key) or 0) + value
        else:
            merged[key] = value
    return merged


def _as_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    return None


def _tool_calls_from_blocks(blocks: list[Any]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        payload = _as_object(block.get("input")) or {}
        calls.append(
            ToolCall(
                id=str(block.get("id") or f"tool_{index}"),
                name=str(block.get("name") or ""),
                input=payload,
            )
        )
    return calls


def _generation_from_response(value: dict[str, Any], latency_ms: int) -> AnthropicGeneration:
    blocks = value.get("content")
    if not isinstance(blocks, list):
        raise ValueError("Anthropic response content must be a list")
    text = "".join(
        str(block.get("text") or "")
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()
    thinking_text = "".join(
        str(block.get("thinking") or block.get("text") or "")
        for block in blocks
        if isinstance(block, dict) and block.get("type") in {"thinking", "reasoning"}
    ).strip()
    tool_calls = _tool_calls_from_blocks(blocks)
    tool_input = tool_calls[0].input if tool_calls else None
    if not text and tool_input is not None:
        text = json.dumps(tool_input, ensure_ascii=False)
    if not text and not tool_calls:
        raise ValueError("Kimi K3 returned no text or tool_use content")
    return AnthropicGeneration(
        text=text,
        model=(str(value["model"]) if value.get("model") else None),
        usage=dict(value.get("usage") or {}),
        latency_ms=latency_ms,
        stop_reason=(str(value["stop_reason"]) if value.get("stop_reason") is not None else None),
        thinking_text=thinking_text,
        tool_name=(tool_calls[0].name if tool_calls else None),
        tool_input=tool_input,
        tool_calls=tuple(tool_calls),
        content_blocks=tuple(block for block in blocks if isinstance(block, dict)),
    )
