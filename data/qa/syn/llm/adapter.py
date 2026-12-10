"""脚本切换适配器：把 syn.llm 调用面接到 openai_json_call 形状的调用点。

P0 双轨期：代表脚本加 --syn-llm 后，调用内核（重试/限流/观测/template
注入）换成 syn.llm，prompt 与外围流程零改动。验收通过后旧内核退役。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from syn.llm.catalog import ModelCatalog
from syn.llm.evidence import EvidenceLog
from syn.llm.runtime import LLMRuntime
from syn.llm.sync import run_coro
from syn.llm.types import ONLINE, ModelRef


class SynCallAdapter:
    """openai_json_call 同签名的同步适配器（线程池内安全）。"""

    def __init__(
        self,
        runtime: LLMRuntime | None = None,
        *,
        catalog: ModelCatalog | None = None,
        catalog_path: str | Path | None = None,
        evidence_sink: str | Path | None = None,
        global_concurrency: int | None = None,
        requests_per_minute: float | None = None,
    ) -> None:
        if runtime is None:
            sink = evidence_sink or os.environ.get("SYN_LLM_EVIDENCE", "") or None
            runtime = LLMRuntime(
                catalog or (ModelCatalog.load(catalog_path) if catalog_path else None),
                evidence=EvidenceLog(sink) if sink else None,
                global_concurrency=global_concurrency
                or int(os.environ.get("SYN_LLM_GLOBAL_CONCURRENCY", "0") or 0)
                or None,
                requests_per_minute=requests_per_minute
                or float(os.environ.get("SYN_LLM_RPM", "0") or 0)
                or None,
            )
        self.runtime = runtime
        self.catalog = runtime.catalog
        self.evidence = runtime.evidence

    def openai_json_call(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
        thinking_enabled: bool = True,
        temperature: float | None = None,
        provider_extra_body: Mapping[str, Any] | None = None,
        include_thinking_control: bool = True,
        idempotent_key: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """与 scripts.qa_runtime.openai_json_call 同签名、同返回形状。

        差异：model 按 catalog 解析类别名；base_url/api_key 只是注入值
        （不再决定行为）；thinking 控制由 catalog template 注入。
        """
        ref = ModelRef(self.catalog.resolve_name(model), mode=ONLINE)
        thinking = thinking_enabled if include_thinking_control else None
        return run_coro(
            self.runtime.call_json(
                ref,
                system=system_prompt,
                user=user_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
                extra_body=provider_extra_body,
                base_url=base_url or None,
                api_keys=[api_key] if api_key else None,
                idempotent_key=idempotent_key,
            )
        )
