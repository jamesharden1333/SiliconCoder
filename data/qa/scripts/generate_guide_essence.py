#!/usr/bin/env python3
"""Read a complete chunked User Guide and produce a coding-focused essence.

The map stage summarizes every page from its full ordered chunk bodies. The
reduce stage reads every page summary and writes one chapter-oriented standing
context for prefiltering, Blueprint planning, QA generation, and review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.guide_runtime import (  # noqa: E402
    DEFAULT_SELF_HOSTED_API_ROOT,
    chat_call_options,
    resolve_chat_base_url,
)
from scripts.qa_runtime import openai_json_call  # noqa: E402

PAGE_SYSTEM_PROMPT = (
    "你负责通读一页 EDA 工具官方 User Guide。完整保留与写代码、修代码、命令脚本、"
    "工程文件、语言语义、诊断信息和可执行验证有关的事实。只输出 JSON。"
)
REDUCE_SYSTEM_PROMPT = (
    "你负责把完整 User Guide 的逐页摘要归纳成面向 Coding 数据合成的精要上下文。"
    "内容按原手册章节组织，技术名词、命令和选项保持原文。只输出 JSON。"
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def call_json(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
) -> dict[str, Any]:
    parsed, _raw = openai_json_call(
        api_key=api_key,
        base_url=resolve_chat_base_url(base_url, model),
        model=model,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=max_tokens,
        temperature=0.0,
        **chat_call_options(model, thinking=False),
    )
    return parsed


def page_prompt(software: str, page: str, chunks: list[dict[str, Any]]) -> str:
    payload = [
        {
            "chunk_id": chunk["chunk_id"],
            "section_path": chunk.get("section_path") or [],
            "content": chunk["content"],
        }
        for chunk in sorted(chunks, key=lambda item: item["chunk_sequence"])
    ]
    return (
        f"软件：{software}\n页面：{page}\n\n"
        "阅读下面这页的全部 chunk，输出严格 JSON："
        '{"page":"<原样>","chapter_path":["..."],"summary":"<完整页摘要>",'
        '"coding_points":["..."],"commands_and_apis":["..."],'
        '"validation_points":["..."],"low_value_reason":"<有价值时为空>"}。\n\n'
        "摘要应覆盖本页全部章节，强调可执行流程、关键约束、常见错误和判定方式。\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


def reduce_prompt(software: str, page_summaries: list[dict[str, Any]]) -> str:
    return (
        f"软件：{software}\n\n"
        "以下是按 User Guide 顺序生成的全部逐页摘要。请输出严格 JSON："
        '{"markdown":"<完整 Markdown 精要>"}。\n\n'
        "Markdown 目标长度约 4000-8000 tokens，使用以下结构：\n"
        f"# {software} User Guide 精要（面向 Coding 任务合成）\n"
        "## 工具定位与 coding 精神\n"
        "## 章节摘要（按 guide 目录顺序）\n"
        "## 命令/API/语言规则速览\n"
        "## Coding 出题高价值面\n"
        "## 验证面与常见失败\n\n"
        "每个主要章节提供一份小摘要。保留命令、选项、文件合同、标准版本、诊断名称和"
        "适用条件。目录、版权、新闻和开发者内部细节只在影响 coding 时保留。\n\n"
        + json.dumps(page_summaries, ensure_ascii=False, indent=2)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", required=True, type=Path)
    parser.add_argument("--software", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--base-url", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--model", default="kimi-k3")
    parser.add_argument("--api-key-env", default="K3_API_KEY")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--page-max-tokens", type=int, default=1800)
    parser.add_argument("--final-max-tokens", type=int, default=12000)
    parser.add_argument("--max-pages", type=int, default=0, help="smoke-test prefix; 0 reads all pages")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.output.exists() and not args.force:
        raise SystemExit(f"output exists; pass --force to replace it: {args.output}")
    api_key = os.environ.get(args.api_key_env, "")
    if not api_key and not args.dry_run:
        raise SystemExit(f"missing API key in env {args.api_key_env}")

    chunks = read_jsonl(args.chunks)
    by_page: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk in sorted(chunks, key=lambda item: item["chunk_sequence"]):
        by_page[str(chunk["page"])].append(chunk)
    pages = list(by_page)
    if args.max_pages:
        pages = pages[: args.max_pages]

    page_dir = args.work_dir / "page_summaries"
    prompt_dir = args.work_dir / "prompts"
    page_dir.mkdir(parents=True, exist_ok=True)
    if args.dry_run:
        prompt_dir.mkdir(parents=True, exist_ok=True)

    def summarize(page: str) -> dict[str, Any]:
        page_key = hashlib.sha256(page.encode("utf-8")).hexdigest()[:16]
        result_path = page_dir / f"{page_key}.json"
        if result_path.is_file():
            return json.loads(result_path.read_text(encoding="utf-8"))
        prompt = page_prompt(args.software, page, by_page[page])
        if args.dry_run:
            (prompt_dir / f"{page_key}.txt").write_text(prompt, encoding="utf-8")
            return {"page": page, "status": "dry_run"}
        result = call_json(
            api_key=api_key,
            base_url=args.base_url,
            model=args.model,
            system_prompt=PAGE_SYSTEM_PROMPT,
            user_prompt=prompt,
            max_tokens=args.page_max_tokens,
        )
        result["page"] = page
        result_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return result

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        summaries = list(pool.map(summarize, pages))

    final_prompt = reduce_prompt(args.software, summaries)
    if args.dry_run:
        (prompt_dir / "reduce.txt").write_text(final_prompt, encoding="utf-8")
        markdown = ""
    else:
        result = call_json(
            api_key=api_key,
            base_url=args.base_url,
            model=args.model,
            system_prompt=REDUCE_SYSTEM_PROMPT,
            user_prompt=final_prompt,
            max_tokens=args.final_max_tokens,
        )
        markdown = str(result.get("markdown") or "").strip()
        if not markdown:
            raise ValueError("reduce stage returned an empty markdown essence")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(markdown + "\n", encoding="utf-8")

    source_hash = hashlib.sha256(args.chunks.read_bytes()).hexdigest()
    manifest = {
        "schema": "zhiman.guide-essence/v1",
        "software": args.software,
        "source_chunks": str(args.chunks),
        "source_sha256": source_hash,
        "chunk_count": len(chunks),
        "page_count": len(pages),
        "model": args.model,
        "base_url": resolve_chat_base_url(args.base_url, args.model),
        "output": str(args.output),
        "dry_run": args.dry_run,
    }
    args.work_dir.mkdir(parents=True, exist_ok=True)
    (args.work_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
