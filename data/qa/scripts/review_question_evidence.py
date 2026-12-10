#!/usr/bin/env python3
"""存量 question_pass 的 evidence-coverage 复审（CORE-101 验收 #2）。

对每条存量 question_pass 记录，把题面可判定语义点与 source chunk 原文逐点核对：
  - pass          题面可冻结且全部语义点有支撑
  - unverifiable  题面形式合格但存在超出 evidence 覆盖的语义点（出题质量问题，路由题目修复）
  - reject        题面自身缺陷
  - no_evidence_material  记录无法关联 chunk 内容（单独计数，不计入 unverifiable 率）

只读存量数据；结果写入新的 run 目录，不回填任何历史产物。
复核模型：Qwen/Qwen3.8-27B（与 question verifier 同池，只读调用）。
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.chunk_store import ChunkStore, load_guide_chunk_store  # noqa: E402
from generator.blueprint_qa import (  # noqa: E402
    build_blueprint_question_verification_prompt,
    validate_blueprint_question_verification,
)
from scripts.guide_regions import QWEN_BASE_URL, QWEN_MODEL  # noqa: E402
from scripts.run_staged_guide_qa import call_json, qwen_api_key  # noqa: E402

VERIFY_SYSTEM_PROMPT = (
    "你是 Coding QA Question verifier。只判断 Question 与 Blueprint、Evidence 材料"
    "的对齐与证据覆盖，不读取 Answer。一次完成全部检查，只输出一个 JSON。"
)



def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_chunk_store(chunks_dir: Path, software: str) -> ChunkStore | None:
    default_dir = PROJECT_ROOT / "dataset" / "user_guide_chunks"
    # Production QA uses load_guide_chunk_store, which also loads KLayout's
    # consolidated chunks. The default review path must do the same, otherwise
    # consolidated::klayout/... ids become a false no_evidence_material (66/538
    # in the 20260905 stock review).
    if chunks_dir.resolve() == default_dir.resolve():
        try:
            return load_guide_chunk_store(PROJECT_ROOT, software)
        except FileNotFoundError:
            return None
    path = chunks_dir / f"{str(software).casefold()}_guide_chunks.jsonl"
    return ChunkStore(path) if path.is_file() else None


def evidence_chunks_for(record: dict[str, Any], store: ChunkStore | None) -> list[dict[str, Any]]:
    if store is None:
        return []
    blueprint = record.get("blueprint") or {}
    chunk_ids = list(record.get("source_chunk_ids") or blueprint.get("source_chunks") or [])
    return [
        chunk
        for chunk_id in chunk_ids
        if (chunk := store.get(str(chunk_id))) is not None
    ]


def review_one(
    record: dict[str, Any],
    *,
    qwen_key: str,
    chunk_store: ChunkStore | None,
    timeout_seconds: int,
    cache_salt: str,
) -> dict[str, Any]:
    task_id = str(record["task_id"])
    software = str(record["software"])
    blueprint = record.get("blueprint") or {}
    base = {
        "task_id": task_id,
        "software": software,
        "difficulty": blueprint.get("difficulty") or "unknown",
        "task_type": blueprint.get("task_type") or "unknown",
    }
    chunks = evidence_chunks_for(record, chunk_store)
    if not chunks:
        return {**base, "verdict": "no_evidence_material", "issues": []}
    prompt = build_blueprint_question_verification_prompt(
        {
            "task_blueprint": blueprint,
            "qa": record.get("qa") or {},
            "software": software,
        },
        evidence_chunks=chunks,
    )
    last_error = ""
    for attempt in range(3):
        try:
            parsed, _raw = call_json(
                base_url=QWEN_BASE_URL,
                api_key=qwen_key,
                model=QWEN_MODEL,
                system_prompt=VERIFY_SYSTEM_PROMPT,
                user_prompt=prompt,
                max_tokens=2048,
                template={"enable_thinking": False},
                timeout_seconds=timeout_seconds,
                temperature=0.0,
                cache_salt=cache_salt,
            )
            verdict = validate_blueprint_question_verification(parsed)
            return {
                **base,
                "verdict": verdict["status"],
                "summary": verdict["summary"],
                "evidence_coverage": verdict.get("evidence_coverage"),
                "issues": verdict["issues"],
            }
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"[:400]
            time.sleep(min(2**attempt, 8))
    return {**base, "verdict": "review_error", "error": last_error, "issues": []}


def build_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def layer_key(row: dict[str, Any]) -> str:
        return f"{row['software']}|{row['difficulty']}|{row['task_type']}"

    by_software: dict[str, Counter[str]] = {}
    by_layer: dict[str, Counter[str]] = {}
    for row in rows:
        by_software.setdefault(row["software"], Counter())[row["verdict"]] += 1
        by_layer.setdefault(layer_key(row), Counter())[row["verdict"]] += 1

    def rate(counter: Counter[str], denominator: int) -> float:
        return round(counter["unverifiable"] / denominator, 4) if denominator else 0.0

    software_table = {}
    for software, counter in sorted(by_software.items()):
        judged = sum(counter.values())
        software_table[software] = {
            **dict(counter),
            "unverifiable_rate": rate(counter, judged),
        }
    layer_table = {
        layer: {**dict(counter), "unverifiable_rate": rate(counter, sum(counter.values()))}
        for layer, counter in sorted(by_layer.items())
    }
    return {
        "schema_version": "question-evidence-review-v1",
        "total": len(rows),
        "by_software": software_table,
        "by_layer": layer_table,
        "note": (
            "no_evidence_material / review_error 单独计数，不计入 unverifiable 率分母；"
            "unverifiable 路由题目修复而非答案修复。"
        ),
    }


def write_report_md(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# 存量 question_pass evidence-coverage 复审报告",
        "",
        f"- 总记录：{report['total']}",
        "- 口径：unverifiable = 题面可判定语义点超出 evidence 覆盖（出题质量指标，路由题目修复）；"
        "no_evidence_material / review_error 单独计数。",
        "",
        "## 按软件分层",
        "",
        "| 软件 | pass | unverifiable | reject | no_evidence_material | review_error | unverifiable 率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for software, row in sorted(report["by_software"].items()):
        lines.append(
            f"| {software} | {row.get('pass', 0)} | {row.get('unverifiable', 0)} | "
            f"{row.get('reject', 0)} | {row.get('no_evidence_material', 0)} | "
            f"{row.get('review_error', 0)} | {row['unverifiable_rate']:.2%} |"
        )
    lines += ["", "## 按 软件|难度|题型 分层", ""]
    for layer, row in sorted(report["by_layer"].items()):
        lines.append(
            f"- {layer}: total={sum(v for k, v in row.items() if k != 'unverifiable_rate')}, "
            f"unverifiable={row.get('unverifiable', 0)}, rate={row['unverifiable_rate']:.2%}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", action="append", type=Path, required=True, help="Input question-pass JSONL (repeatable)")
    parser.add_argument("--chunks-dir", type=Path, default=PROJECT_ROOT / "dataset" / "user_guide_chunks")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--limit", type=int, default=0, help="每个 pool 最多复审条数（0=全部）")
    parser.add_argument("--timeout-seconds", type=int, default=600)
    args = parser.parse_args()

    pools = args.pool
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    reviewed_path = output_dir / "reviewed.jsonl"

    done: set[str] = set()
    if reviewed_path.is_file():
        done = {str(json.loads(line)["task_id"]) for line in reviewed_path.read_text(encoding="utf-8").splitlines() if line.strip()}
    pending: list[dict[str, Any]] = []
    for pool in pools:
        rows = read_jsonl(pool)
        if args.limit:
            rows = rows[: args.limit]
        pending.extend(row for row in rows if str(row["task_id"]) not in done)
    print(f"pools={len(pools)} done={len(done)} pending={len(pending)}", flush=True)
    if not pending:
        rows = read_jsonl(reviewed_path)
        report = build_report(rows)
        (output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        write_report_md(output_dir / "REPORT.md", report)
        print(json.dumps(report["by_software"], ensure_ascii=False, indent=2))
        return

    qwen_key = qwen_api_key()
    cache_salt = "guide-q-evidence-review:v1"
    stores: dict[str, ChunkStore | None] = {}
    lock = threading.Lock()
    progress = {"done": 0}

    def store_for(software: str) -> ChunkStore | None:
        if software not in stores:
            stores[software] = load_chunk_store(args.chunks_dir, software)
        return stores[software]

    with reviewed_path.open("a", encoding="utf-8") as out:
        with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            future_map = {
                pool.submit(
                    review_one,
                    record,
                    qwen_key=qwen_key,
                    chunk_store=store_for(str(record["software"])),
                    timeout_seconds=args.timeout_seconds,
                    cache_salt=cache_salt,
                ): record
                for record in pending
            }
            for future in futures.as_completed(future_map):
                record = future_map[future]
                try:
                    row = future.result()
                except Exception as exc:  # noqa: BLE001
                    row = {
                        "task_id": str(record["task_id"]),
                        "software": str(record["software"]),
                        "difficulty": "unknown",
                        "task_type": "unknown",
                        "verdict": "review_error",
                        "error": f"{type(exc).__name__}: {exc}"[:400],
                        "issues": [],
                    }
                with lock:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    out.flush()
                    progress["done"] += 1
                    if progress["done"] % 50 == 0:
                        print(f"  {progress['done']}/{len(pending)}", flush=True)

    rows = read_jsonl(reviewed_path)
    report = build_report(rows)
    (output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report_md(output_dir / "REPORT.md", report)
    print(json.dumps(report["by_software"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
