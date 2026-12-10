"""调用面基础类型：ModelRef / CallResult / CallEvidence。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

ONLINE = "online"
BATCH = "batch"
VALID_MODES = {ONLINE, BATCH}


@dataclass(frozen=True)
class ModelRef:
    """业务调用面唯一可见的模型标识：类别名 + 模式。

    没有 base_url / key / 区——这些由 model-catalog 与运行时解析。
    """

    name: str
    mode: str = ONLINE

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("ModelRef.name must be non-empty")
        if self.mode not in VALID_MODES:
            raise ValueError(f"ModelRef.mode must be one of {sorted(VALID_MODES)}")


@dataclass
class CallEvidence:
    """一次模型调用的运行证据（设计 §4.2 观测条款）。

    每次调用（含失败）恰好产出一条；retry_count 记录传输层实际重试次数。
    """

    model: str
    mode: str
    route: str
    latency_seconds: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    retry_count: int = 0
    error_class: str | None = None
    error: str | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    idempotent_key: str | None = None
    finished_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "mode": self.mode,
            "route": self.route,
            "latency_seconds": round(self.latency_seconds, 4),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "retry_count": self.retry_count,
            "error_class": self.error_class,
            "error": self.error,
            "attempts": self.attempts,
            "idempotent_key": self.idempotent_key,
            "finished_at": self.finished_at,
        }


@dataclass
class CallResult:
    """一次成功的模型调用结果。"""

    parsed: Any
    raw: dict[str, Any]
    content: str
    usage: dict[str, Any]
    latency_seconds: float
    evidence: CallEvidence
