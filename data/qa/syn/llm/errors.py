"""错误分类：429 / 5xx / 连接 / 超时 → 可重试；4xx(非 429) / 内容校验错 → 直接上浮。"""

from __future__ import annotations

import enum
import json
from typing import Any


class ErrorClass(enum.Enum):
    RATE_LIMITED = "rate_limited"
    SERVER = "server"
    CONNECTION = "connection"
    TIMEOUT = "timeout"
    CLIENT = "client"
    CONTENT = "content"

    def __str__(self) -> str:  # pragma: no cover - repr sugar
        return self.value


class CallFailedError(Exception):
    """分类后的调用失败。retryable=False 时业务必须直接上浮，不得重试。"""

    def __init__(
        self,
        error_class: ErrorClass,
        message: str,
        *,
        retryable: bool,
        retry_after: float | None = None,
        attempt: int = 1,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.retryable = retryable
        self.retry_after = retry_after
        self.attempt = attempt
        self.cause = cause

    def __str__(self) -> str:
        return f"[{self.error_class.value}] {super().__str__()}"


def _status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    # openai<1.40 部分异常把 status 挂在 exc.status
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def classify_exception(
    exc: BaseException, *, attempt: int = 1
) -> CallFailedError:
    """把 openai/httpx/原生异常归类为带重试语义的 CallFailedError。

    分类表（设计 §4.2）：
    - 429            → rate_limited，可重试，尊重 Retry-After
    - 5xx            → server，可重试
    - 连接错 / 超时   → connection / timeout，可重试
    - 4xx（非 429）  → client，不可重试直接上浮
    - 空响应 / JSON 解析失败 → content（内容校验错），不可重试直接上浮
    """

    from openai import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        RateLimitError,
    )

    if isinstance(exc, CallFailedError):
        if exc.attempt == attempt:
            return exc
        return CallFailedError(
            exc.error_class,
            str(exc),
            retryable=exc.retryable,
            retry_after=exc.retry_after,
            attempt=attempt,
            cause=exc.cause,
        )

    status = _status_code(exc)
    retry_after = _retry_after(exc)

    if isinstance(exc, RateLimitError) or status == 429:
        return CallFailedError(
            ErrorClass.RATE_LIMITED,
            f"rate limited (429): {exc}",
            retryable=True,
            retry_after=retry_after,
            attempt=attempt,
            cause=exc,
        )
    if isinstance(exc, APITimeoutError):
        return CallFailedError(
            ErrorClass.TIMEOUT,
            f"request timeout: {exc}",
            retryable=True,
            retry_after=retry_after,
            attempt=attempt,
            cause=exc,
        )
    if isinstance(exc, APIConnectionError):
        return CallFailedError(
            ErrorClass.CONNECTION,
            f"connection error: {exc}",
            retryable=True,
            retry_after=retry_after,
            attempt=attempt,
            cause=exc,
        )
    if status is not None:
        if status >= 500:
            return CallFailedError(
                ErrorClass.SERVER,
                f"server error (HTTP {status}): {exc}",
                retryable=True,
                retry_after=retry_after,
                attempt=attempt,
                cause=exc,
            )
        return CallFailedError(
            ErrorClass.CLIENT,
            f"client error (HTTP {status}): {exc}",
            retryable=False,
            retry_after=None,
            attempt=attempt,
            cause=exc,
        )
    if isinstance(exc, (TimeoutError,)):
        return CallFailedError(
            ErrorClass.TIMEOUT,
            f"timeout: {exc}",
            retryable=True,
            attempt=attempt,
            cause=exc,
        )
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return CallFailedError(
            ErrorClass.CONTENT,
            f"content validation failed: {exc}",
            retryable=False,
            attempt=attempt,
            cause=exc,
        )
    if isinstance(exc, OSError):
        return CallFailedError(
            ErrorClass.CONNECTION,
            f"network error: {exc}",
            retryable=True,
            attempt=attempt,
            cause=exc,
        )
    return CallFailedError(
        ErrorClass.CONTENT,
        f"unclassified failure ({type(exc).__name__}): {exc}",
        retryable=False,
        attempt=attempt,
        cause=exc,
    )


def summarize_attempt(attempt: int, failed: CallFailedError, latency: float) -> dict[str, Any]:
    return {
        "attempt": attempt,
        "error_class": failed.error_class.value,
        "error": str(failed)[:300],
        "retry_after": failed.retry_after,
        "latency_seconds": round(latency, 4),
    }
