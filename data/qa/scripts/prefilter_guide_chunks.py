#!/usr/bin/env python3
"""Pre-filter user-guide chunks with a small LLM call per chunk.

Standing context is the per-software essence summary produced from the full
guide. Verdicts mark chunks that can support executable Coding blueprints
(keep) versus history / navigation / boilerplate surfaces (drop). All chunk
bodies are retained on disk; this stage only writes the verdict ledger.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePath
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.qa_runtime import openai_json_call  # noqa: E402
from scripts.guide_runtime import (  # noqa: E402
    DEFAULT_SELF_HOSTED_API_ROOT,
    chat_call_options,
    resolve_chat_base_url,
)

DROP_CODES = {
    "release_notes": "版本历史 / changelog 条目",
    "navigation": "目录、纯链接列表或页间导航",
    "boilerplate": "版权、许可、贡献者名单、站点元信息",
    "dev_internals": "面向工具自身开发者的内部实现细节，学生用不到",
    "fragmented": "残句或截断片段，语义不完整",
    "duplicate_like": "与其他章节重复的通用描述，无新增技术信息",
    "non_technical": "无具体技术内容的宣传、新闻或背景介绍",
}
KEEP_CODES = {
    "command_reference": "命令、选项、参数、错误信息等参考面",
    "example_code": "示例代码、工程样例、可运行片段",
    "language_semantics": "语言语义、语法规则、标准差异、告警含义",
    "workflow": "工具工作流、步骤组合、文件合同、脚本模式",
    "coding_relevant": "其他对编写/修复代码任务有用的技术内容",
}
ALL_CODES = ", ".join(sorted({*DROP_CODES, *KEEP_CODES}))

SYSTEM_PROMPT = (
    "你是 EDA 工具 User Guide chunk 预筛器。给定整份 guide 的精要总结和单个 chunk，"
    "判断该 chunk 是否可能支持后续的 Coding 任务规划（写代码、修代码、写脚本、配置工程）。"
    "只输出 JSON。"
)


def build_prompt(essence: str, chunk: dict[str, Any]) -> str:
    section = " > ".join(chunk.get("section_path") or []) or "(无标题)"
    return (
        "以下是整份 User Guide 的精要总结（standing context），先读它了解 guide 的结构：\n\n"
        f"<essence>\n{essence}\n</essence>\n\n"
        "现在判断下面这个 chunk。它切自 guide 的某个章节，内容为 markdown 正文。\n\n"
        "判定规则：\n"
        "1. keep：chunk 描述命令/选项/参数参考、示例代码、语言语义与规则、工作流步骤、"
        "文件格式、告警含义、脚本模式，或任何能直接支撑写代码/修代码任务的技术内容。\n"
        "2. drop：版本历史条目、目录/纯导航、版权/许可/贡献者名单、工具自身开发者内部"
        "实现细节、残句截断片段、与其他章节重复的泛泛描述、无技术内容的介绍。\n"
        "3. 拿不准时倾向 keep，但 release notes / changelog 一律 drop。\n\n"
        f"chunk 信息：\n"
        f'- chunk_id: {chunk["chunk_id"]}\n'
        f'- page: {chunk["page"]}\n'
        f"- section_path: {section}\n\n"
        f"<chunk>\n{chunk['content']}\n</chunk>\n\n"
        "输出严格 JSON：\n"
        '{"chunk_id": "<原样返回>", "verdict": "keep|drop", '
        '"reason_code": "<one of: ' + ALL_CODES + '>", "reason": "<不超过40字的中文理由>"}'
    )


def load_verdicts(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    verdicts: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            verdicts[record["chunk_id"]] = record
    return verdicts


def judge_chunk(
    chunk: dict[str, Any],
    *,
    essence: str,
    args: argparse.Namespace,
    api_key: str,
    caller: Any = None,
) -> dict[str, Any]:
    prompt = build_prompt(essence, chunk)
    last_error = ""
    for attempt in range(1, args.attempts + 1):
        try:
            if caller is not None:
                # syn.llm 统一调用面（CORE-79）：template 注入/重试/观测下沉运行时。
                parsed, _raw = caller(
                    api_key=api_key,
                    base_url=args.base_url,
                    model=args.model,
                    system_prompt=SYSTEM_PROMPT,
                    user_prompt=prompt + (f"\n\n上一轮错误：{last_error}" if last_error else ""),
                    max_tokens=400,
                    temperature=0.0,
                    thinking_enabled=False,
                )
            else:
                parsed, _raw = openai_json_call(
                    api_key=api_key,
                    base_url=resolve_chat_base_url(args.base_url, args.model),
                    model=args.model,
                    system_prompt=SYSTEM_PROMPT,
                    user_prompt=prompt + (f"\n\n上一轮错误：{last_error}" if last_error else ""),
                    max_tokens=400,
                    temperature=0.0,
                    **chat_call_options(args.model, thinking=False),
                )
            verdict = str(parsed.get("verdict") or "").lower()
            if verdict not in {"keep", "drop"}:
                raise ValueError(f"verdict must be keep|drop, got {verdict!r}")
            reason_code = str(parsed.get("reason_code") or "").strip()
            allowed_codes = KEEP_CODES if verdict == "keep" else DROP_CODES
            if reason_code not in allowed_codes:
                raise ValueError(
                    f"reason_code {reason_code!r} is incompatible with {verdict!r}"
                )
            if parsed.get("chunk_id") and str(parsed["chunk_id"]) != chunk["chunk_id"]:
                # Models occasionally echo a trimmed id; force the ledger id.
                parsed["chunk_id"] = chunk["chunk_id"]
            return {
                "chunk_id": chunk["chunk_id"],
                "verdict": verdict,
                "reason_code": reason_code,
                "reason": str(parsed.get("reason") or "")[:80],
            }
        except Exception as exc:  # noqa: BLE001 - ledger keeps the failure
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < args.attempts:
                time.sleep(min(2 ** (attempt - 1), 6))
    return {"chunk_id": chunk["chunk_id"], "verdict": "error", "reason_code": "api_error", "reason": last_error[:200]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", required=True, type=PurePath, help="chunk jsonl from chunk_user_guides.py")
    parser.add_argument("--essence", required=True, type=PurePath, help="essence summary markdown for the same software")
    parser.add_argument("--base-url", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--api-key-env", default="QWEN_API_KEY")
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument(
        "--syn-llm",
        action="store_true",
        help="用 syn.llm 统一调用面（重试/限流/观测/template 注入下沉运行时，CORE-79）",
    )
    parser.add_argument("--limit", type=int, default=0, help="only judge the first N pending chunks (0 = all)")
    parser.add_argument("--output-dir", required=True, type=PurePath)
    args = parser.parse_args()

    api_key = os.environ.get(args.api_key_env, "")
    if not api_key:
        raise SystemExit(f"missing API key in env {args.api_key_env}")

    caller = None
    if args.syn_llm:
        from syn.llm.adapter import SynCallAdapter

        adapter = SynCallAdapter()
        caller = adapter.openai_json_call
        print(
            "syn.llm runtime enabled "
            f"(catalog={adapter.catalog.path}, evidence={adapter.evidence.sink_path or 'memory'})",
            flush=True,
        )

    chunks = [
        json.loads(line)
        for line in Path(args.chunks).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    essence = Path(args.essence).read_text(encoding="utf-8")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    verdict_path = output_dir / "verdicts.jsonl"
    done = load_verdicts(verdict_path)
    pending = [c for c in chunks if c["chunk_id"] not in done or done[c["chunk_id"]]["verdict"] == "error"]
    if args.limit:
        pending = pending[: args.limit]
    print(f"{len(chunks)} chunks, {len(done)} already judged, judging {len(pending)}")

    verdict_lock = threading.Lock()

    def run_one(chunk: dict[str, Any]) -> dict[str, Any]:
        record = judge_chunk(chunk, essence=essence, args=args, api_key=api_key, caller=caller)
        with verdict_lock:
            with verdict_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    if pending:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            for i, _ in enumerate(pool.map(run_one, pending), 1):
                if i % 50 == 0:
                    print(f"  {i}/{len(pending)}")

    verdicts = load_verdicts(verdict_path)
    kept_ids = {cid for cid, v in verdicts.items() if v["verdict"] == "keep"}
    dropped_ids = {cid for cid, v in verdicts.items() if v["verdict"] == "drop"}
    error_ids = {cid for cid, v in verdicts.items() if v["verdict"] == "error"}

    kept_path = output_dir / "kept_chunks.jsonl"
    dropped_path = output_dir / "dropped_chunks.jsonl"
    with kept_path.open("w", encoding="utf-8") as fh:
        for chunk in chunks:
            if chunk["chunk_id"] in kept_ids:
                fh.write(json.dumps(chunk, ensure_ascii=False) + "\n")
    with dropped_path.open("w", encoding="utf-8") as fh:
        for chunk in chunks:
            if chunk["chunk_id"] in dropped_ids:
                fh.write(json.dumps(chunk, ensure_ascii=False) + "\n")

    from collections import Counter

    reason_counter = Counter(v["reason_code"] for v in verdicts.values() if v["verdict"] != "error")
    summary = {
        "schema": "zhiman.guide-chunk-prefilter/v1",
        "chunks_file": str(args.chunks),
        "essence_file": str(args.essence),
        "model": args.model,
        "base_url": resolve_chat_base_url(args.base_url, args.model),
        "total": len(chunks),
        "judged": len(verdicts),
        "kept": len(kept_ids),
        "dropped": len(dropped_ids),
        "error": len(error_ids),
        "reason_codes": dict(reason_counter),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
