"""LLMRuntime：统一调用面运行时（设计 §4.2，全部职责下沉，业务不可见）。

- 错误分类 + 传输重试（指数退避 + full jitter + Retry-After + at_most_once）
- per-key async 池（RPM）+ 全局并发配额
- catalog template 注入（模型族怪癖）
- 每次调用产出运行证据（EvidenceLog）
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Mapping

import httpx

from syn.llm.catalog import ModelCatalog
from syn.llm.errors import (
    CallFailedError,
    classify_exception,
    summarize_attempt,
)
from syn.llm.evidence import EvidenceLog
from syn.llm.limits import AsyncKeyPool, GlobalQuota
from syn.llm.retry import RetryPolicy
from syn.llm.routing import resolve_chat_api
from syn.llm.types import CallEvidence, CallResult, ModelRef

DEFAULT_TIMEOUT_SECONDS = 300.0


def load_key_envs(env_names: list[str] | tuple[str, ...]) -> list[tuple[str, str]]:
    """按 catalog key_envs 从环境读 key（per-namespace Secret 注入点）。

    收敛 env zoo：调用面只见 catalog 声明的 key_envs 列表，K8s 内由
    per-namespace Secret 注入同名环境变量（设计 P0 条款 8）。
    """
    pairs: list[tuple[str, str]] = []
    for env_name in env_names:
        value = os.environ.get(env_name, "").strip()
        if value:
            pairs.append((env_name, value))
    return pairs


class LLMRuntime:
    """业务调用面：await runtime.call(ModelRef("kimi-k3", mode="online"), ...)。"""

    def __init__(
        self,
        catalog: ModelCatalog | None = None,
        *,
        key_pool: AsyncKeyPool | None = None,
        quota: GlobalQuota | None = None,
        evidence: EvidenceLog | None = None,
        retry_policy: RetryPolicy | None = None,
        http_client: httpx.AsyncClient | None = None,
        requests_per_minute: float | None = None,
        global_concurrency: int | None = None,
    ) -> None:
        self.catalog = catalog or ModelCatalog.load()
        self.evidence = evidence if evidence is not None else EvidenceLog()
        self.retry_policy = retry_policy or RetryPolicy(
            max_attempts=int(os.environ.get("SYN_LLM_MAX_ATTEMPTS", "5"))
        )
        self._http_client = http_client
        self._key_pool = key_pool
        self._rpm = requests_per_minute
        self._quota = (
            quota
            if quota is not None
            else (GlobalQuota(global_concurrency) if global_concurrency else None)
        )
        self._pools_by_entry: dict[str, AsyncKeyPool] = {}

    # ------------------------------------------------------------------ keys

    def _pool_for(self, entry_name: str, explicit_keys: list[str]) -> AsyncKeyPool | None:
        """该类别本次调用的 key 池：显式 key 单元素池 > 类别 key_envs 池。"""
        if explicit_keys:
            return AsyncKeyPool(
                [(f"syn-explicit-{index}", value) for index, value in enumerate(explicit_keys)],
                requests_per_minute=self._rpm,
            )
        if self._key_pool is not None:
            return self._key_pool
        entry = self.catalog.entry(entry_name)
        if entry.key_envs:
            cached = self._pools_by_entry.get(entry.name)
            if cached is None:
                pairs = load_key_envs(entry.key_envs)
                if not pairs:
                    raise ValueError(
                        f"catalog entry {entry.name!r} declares key_envs "
                        f"{list(entry.key_envs)} but none are set"
                    )
                cached = AsyncKeyPool(pairs, requests_per_minute=self._rpm)
                self._pools_by_entry[entry.name] = cached
            return cached
        return None

    # ------------------------------------------------------------------ call

    async def call(
        self,
        model: ModelRef,
        *,
        system: str,
        user: str,
        max_tokens: int,
        response_format: str = "json",
        temperature: float | None = None,
        thinking: bool | None = None,
        reasoning_effort: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
        retry: RetryPolicy | None = None,
        timeout: float | None = None,
        base_url: str | None = None,
        api_keys: list[str] | None = None,
        idempotent_key: str | None = None,
    ) -> CallResult:
        """统一调用面。retryable 错误自动退避重试；非可重试错误直接上浮。"""
        entry = self.catalog.entry(model.name)
        route = resolve_chat_api(self.catalog.resolve_base_url(model.name, base_url))
        policy = retry or self.retry_policy
        timeout_value = timeout or entry.timeout_seconds or DEFAULT_TIMEOUT_SECONDS

        keys = [key for key in (api_keys or []) if key]
        pool = self._pool_for(entry.name, keys)
        api_key = await pool.acquire() if pool is not None else (keys[0] if keys else "")
        wire_model = entry.model or model.name
        return await self._call_with_retry(
            model,
            entry_name=entry.name,
            wire_model=wire_model,
            route=route,
            api_key=api_key,
            system=system,
            user=user,
            max_tokens=max_tokens,
            response_format=response_format,
            temperature=temperature,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            extra_body=extra_body,
            policy=policy,
            timeout=timeout_value,
            pool=pool,
            idempotent_key=idempotent_key,
        )

    async def _call_with_retry(
        self,
        model: ModelRef,
        *,
        entry_name: str,
        wire_model: str,
        route: str,
        api_key: str,
        system: str,
        user: str,
        max_tokens: int,
        response_format: str,
        temperature: float | None,
        thinking: bool | None,
        reasoning_effort: str | None,
        extra_body: Mapping[str, Any] | None,
        policy: RetryPolicy,
        timeout: float,
        pool: AsyncKeyPool | None,
        idempotent_key: str | None,
    ) -> CallResult:
        attempts: list[dict[str, Any]] = []
        started_at = time.monotonic()
        quota = self._quota
        last_error: CallFailedError | None = None

        for attempt in range(1, policy.max_attempts + 1):
            if quota is not None:
                await quota.acquire()
            attempt_started = time.monotonic()
            try:
                raw = await self._request(
                    route,
                    api_key,
                    entry_name=entry_name,
                    model_name=wire_model,
                    system=system,
                    user=user,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    temperature=temperature,
                    thinking=thinking,
                    reasoning_effort=reasoning_effort,
                    extra_body=extra_body,
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 - 分类后决定重试或上浮
                latency = time.monotonic() - attempt_started
                if quota is not None:
                    await quota.release()
                failed = classify_exception(exc, attempt=attempt)
                attempts.append(summarize_attempt(attempt, failed, latency))
                last_error = failed
                if pool is not None:
                    pool.record_failure(api_key, failed.error_class.value)
                if not failed.retryable or attempt >= policy.max_attempts:
                    break
                delay = policy.delay_for(attempt, failed.retry_after)
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            # ---- 成功路径 ----
            latency = time.monotonic() - attempt_started
            if quota is not None:
                await quota.release()
            if pool is not None:
                pool.record_success(api_key)
            try:
                content, parsed = self._extract(raw, response_format=response_format)
            except Exception as exc:  # 内容校验错：不可重试，直接上浮（设计 §4.2）
                failed = classify_exception(exc, attempt=attempt)
                attempts.append(
                    summarize_attempt(attempt, failed, time.monotonic() - attempt_started)
                )
                last_error = failed
                if pool is not None:
                    pool.record_failure(api_key, failed.error_class.value)
                break
            evidence = CallEvidence(
                model=model.name,
                mode=model.mode,
                route=route,
                latency_seconds=time.monotonic() - started_at,
                prompt_tokens=(raw.get("usage") or {}).get("prompt_tokens"),
                completion_tokens=(raw.get("usage") or {}).get("completion_tokens"),
                retry_count=attempt - 1,
                attempts=attempts + [{"attempt": attempt, "latency_seconds": round(latency, 4)}],
                idempotent_key=idempotent_key,
            )
            self.evidence.record(evidence)
            return CallResult(
                parsed=parsed,
                raw=raw,
                content=content,
                usage=raw.get("usage") or {},
                latency_seconds=evidence.latency_seconds,
                evidence=evidence,
            )

        assert last_error is not None
        evidence = CallEvidence(
            model=model.name,
            mode=model.mode,
            route=route,
            latency_seconds=time.monotonic() - started_at,
            retry_count=max(0, len(attempts) - 1),
            error_class=last_error.error_class.value,
            error=str(last_error)[:500],
            attempts=attempts,
            idempotent_key=idempotent_key,
        )
        self.evidence.record(evidence)
        raise last_error

    async def _request(
        self,
        route: str,
        api_key: str,
        *,
        entry_name: str,
        model_name: str,
        system: str,
        user: str,
        max_tokens: int,
        response_format: str,
        temperature: float | None,
        thinking: bool | None,
        reasoning_effort: str | None,
        extra_body: Mapping[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        from openai import AsyncOpenAI

        merged_extra = self.catalog.apply_template(
            entry_name, extra_body, thinking=thinking, reasoning_effort=reasoning_effort
        )
        request: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "stream": False,
        }
        if response_format == "json":
            request["response_format"] = {"type": "json_object"}
        if temperature is not None:
            request["temperature"] = temperature
        if merged_extra:
            request["extra_body"] = merged_extra

        owns_client = self._http_client is None
        http_client = self._http_client or httpx.AsyncClient(timeout=timeout)
        client = AsyncOpenAI(
            api_key=api_key or "syn-llm",
            base_url=route,
            timeout=timeout,
            max_retries=0,
            http_client=http_client,
        )
        try:
            response = await client.chat.completions.create(**request)
            return response.model_dump(mode="json")
        finally:
            if owns_client:
                await http_client.aclose()

    @staticmethod
    def _extract(raw: dict[str, Any], *, response_format: str) -> tuple[str, Any]:
        choices = raw.get("choices") or []
        if not choices:
            raise ValueError("model returned no choices")
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if not content.strip():
            raise ValueError("model returned empty content")
        parsed: Any = None
        if response_format == "json":
            parsed = json.loads(content)
        return content, parsed

    # ------------------------------------------------------------- conveniences

    async def call_json(
        self, model: ModelRef, *, system: str, user: str, max_tokens: int, **kwargs: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """兼容 scripts.qa_runtime.openai_json_call 的返回形状 (parsed, raw)。"""
        result = await self.call(
            model,
            system=system,
            user=user,
            max_tokens=max_tokens,
            response_format="json",
            **kwargs,
        )
        return result.parsed, result.raw


def model_ref_for(catalog: ModelCatalog, name: str, mode: str | None = None) -> ModelRef:
    """按 catalog 解析类别名 + 默认模式（prefer-batch 条目默认 batch）。"""
    resolved = catalog.resolve_name(name)
    return ModelRef(resolved, mode=mode or catalog.default_mode(resolved))
