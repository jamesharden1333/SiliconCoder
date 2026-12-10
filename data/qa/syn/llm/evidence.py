"""调用证据：每次调用产出一条 {model, mode, route, latency, tokens,
retry_count, error_class} 运行证据，支持按记录查询（设计 §4.2 观测条款）。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterable

from syn.llm.types import CallEvidence


class EvidenceLog:
    """内存索引 + 可选 jsonl 落盘的证据日志。

    - 每次调用（成功或失败）append 恰好一条；
    - query() 按 model / mode / error_class / idempotent_key 过滤；
    - jsonl 落盘为追加写，供审计与「调用证据可按记录查询」验收。
    """

    def __init__(self, sink_path: str | Path | None = None) -> None:
        self._records: list[CallEvidence] = []
        self._lock = threading.Lock()
        self._sink_path = Path(sink_path) if sink_path else None

    @property
    def sink_path(self) -> Path | None:
        return self._sink_path

    def record(self, evidence: CallEvidence) -> None:
        with self._lock:
            self._records.append(evidence)
        if self._sink_path is not None:
            self._sink_path.parent.mkdir(parents=True, exist_ok=True)
            with self._sink_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(evidence.to_dict(), ensure_ascii=False))
                handle.write("\n")

    def query(
        self,
        *,
        model: str | None = None,
        mode: str | None = None,
        error_class: str | None = None,
        idempotent_key: str | None = None,
    ) -> list[CallEvidence]:
        with self._lock:
            records = list(self._records)
        return [
            record
            for record in records
            if (model is None or record.model == model)
            and (mode is None or record.mode == mode)
            and (error_class is None or record.error_class == error_class)
            and (idempotent_key is None or record.idempotent_key == idempotent_key)
        ]

    def all(self) -> list[CallEvidence]:
        with self._lock:
            return list(self._records)

    def extend(self, records: Iterable[CallEvidence]) -> None:
        for record in records:
            self.record(record)

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)
