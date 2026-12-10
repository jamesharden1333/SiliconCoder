"""传输重试策略：指数退避 + full jitter + 尊重 Retry-After。

`at_most_once=True` 显式零重试——CoT teacher 等计费敏感调用的既有语义
（设计 §4.2 与 §10 风险 2）。
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    """单次调用的传输重试策略。

    max_attempts 包含首次尝试（与现状 batch_request 的 attempts 语义一致）。
    at_most_once=True 时 max_attempts 强制为 1，且 retry_after 也被忽略——
    计费语义要求「至多一次 provider 请求」，任何重试都是对账风险。
    """

    max_attempts: int = 5
    base_seconds: float = 1.0
    cap_seconds: float = 30.0
    at_most_once: bool = False
    jitter: str = "full"  # full | none（测试可关）

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_seconds < 0 or self.cap_seconds <= 0:
            raise ValueError("backoff bounds must be non-negative")
        if self.jitter not in {"full", "none"}:
            raise ValueError("jitter must be full or none")
        if self.at_most_once and self.max_attempts != 1:
            object.__setattr__(self, "max_attempts", 1)

    @property
    def retries(self) -> int:
        return self.max_attempts - 1

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        """第 attempt 次失败后的等待秒数（attempt 从 1 开始）。

        有 Retry-After 时取其与指数退避的较大者，再叠 jitter——
        对齐 qonly_runtime 的既有最佳实践（尊重服务端指引，但不短于本地退避）。
        退避/间隔/轮询全部由运行时 async 挂起（设计 §4.2 等待让出）。
        """
        if self.at_most_once:
            return 0.0
        expo = min(self.cap_seconds, self.base_seconds * (2 ** (attempt - 1)))
        if self.jitter == "full":
            expo = random.uniform(0.0, expo)
        if retry_after is None:
            return expo
        return max(expo, retry_after)
