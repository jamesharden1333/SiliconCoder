"""Shared V13 QA model call with deterministic evidence validation."""

from __future__ import annotations

import time
import re
from pathlib import Path
from typing import Any

from generator.connected_qa_policy import validate_qa_response
from scripts.qa_runtime import ApiKeySource, openai_json_call, write_json


def _attempt_index(path: Path) -> int:
    match = re.search(r"_attempt(\d+)\.json$", path.name)
    return int(match.group(1)) if match else 0


def call_and_validate_qa(
    *,
    api_key: ApiKeySource,
    base_url: str,
    model: str,
    attempts: int,
    retry_backoff_seconds: float,
    prompt: str,
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
    qa_plan: dict[str, Any],
    relevance_gate: dict[str, Any],
    sample_dir: Path,
) -> dict[str, Any]:
    """Call the V13 generator and enforce the saved evidence contract."""

    validation_error = ""
    prior_attempts = max(
        (
            _attempt_index(path)
            for pattern in (
                "12_qa_response_attempt*.json",
                "12_qa_error_attempt*.json",
            )
            for path in sample_dir.glob(pattern)
        ),
        default=0,
    )
    for offset in range(1, attempts + 1):
        attempt = prior_attempts + offset
        attempt_prompt = prompt
        if validation_error:
            attempt_prompt += (
                "\n\n上一次输出未通过证据校验："
                + validation_error
                + "。请重新生成完整 JSON。所有 quote 必须从对应 content 中连续原样复制。"
            )
        try:
            parsed, raw = openai_json_call(
                api_key=api_key,
                base_url=base_url,
                model=model,
                system_prompt=(
                    "你是半导体领域的证据约束 SFT 数据生成器。只能依据用户给出的材料，"
                    "每个关键结论都必须附带可逐字核验的原文证据。QA 必须脱离原教材仍可理解，"
                    "并且脱离论文、标准、软件和单次实验身份后仍是可迁移的技术知识；不得引用章节、"
                    "图、表或公式编号，不得为增加难度而组合无关主题，并输出合法 JSON。"
                ),
                user_prompt=attempt_prompt,
                max_tokens=16_384,
                thinking_enabled=False,
            )
        except Exception as exc:
            validation_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"12_qa_error_attempt{attempt}.json",
                {"error": validation_error},
            )
            if offset < attempts and retry_backoff_seconds:
                time.sleep(min(retry_backoff_seconds * (2 ** (offset - 1)), 60.0))
            continue
        write_json(
            sample_dir / f"12_qa_response_attempt{attempt}.json",
            {"parsed": parsed, "raw_api_response": raw},
        )
        try:
            return validate_qa_response(
                parsed,
                current=current,
                evidence=evidence,
                qa_plan=qa_plan,
                relevance_gate=relevance_gate,
            )
        except ValueError as exc:
            validation_error = str(exc)
    raise ValueError(f"QA evidence validation failed: {validation_error}")
