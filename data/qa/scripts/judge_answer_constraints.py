#!/usr/bin/env python3
"""Answer 显式约束遵循检查（CORE-101）：qa_consistency fail 类的出题侧对照工具。

对每条 question_pass 记录，让 verifier（Qwen/Qwen3.8-27B）只判断一件事：
Answer 是否违反题面显式约束（禁止事项、仅限、不超过、必须保持、版本/格式限制、
交付物清单），或添加了题面未要求的文件/声明/行为。不判断 compile/lint。

用于：
  - A/B 对照：v2 arm vs v3 arm 的约束违反率（v3 生成 prompt 含显式约束自查步骤）；
  - 存量回归：question_pass 池的约束违反清单（consistency fail 类回归集素材）。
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

from generator.blueprint_qa import question_explicit_constraints  # noqa: E402
from scripts.guide_regions import QWEN_BASE_URL, QWEN_MODEL  # noqa: E402
from scripts.run_staged_guide_qa import call_json, qwen_api_key  # noqa: E402

JUDGE_SYSTEM_PROMPT = (
    "你是 Coding QA 约束裁判。只判断 Answer 是否违反题面显式约束，不判断代码能否编译运行，"
    "不评估答案优劣。一次完成检查，只输出一个 JSON。"
)


def build_judge_prompt(record: dict[str, Any]) -> str:
    question = str(record["qa"]["question"])
    answer = str(record["qa"]["answer"])
    constraints = question_explicit_constraints(question, limit=16)
    return (
        "逐条核对 Answer 是否满足题面全部显式约束。显式约束包括：禁止事项（不得/禁止/must not/"
        "do not）、仅限（只能/仅/only）、数量上限（不超过/no more than/at most）、必须保持"
        "（保持/keep/必须）、版本/格式限制、交付物清单（只能交付题面声明的文件，不得多交付）。\n"
        "Answer 不得添加题面未要求的文件、声明、命令或行为；题面限定“只加/仅做”某事时，"
        "任何额外内容都算违反。\n"
        "判定标准：存在任一违反 → verdict=violation；全部满足 → verdict=pass。\n\n"
        "输出严格 JSON：{\"verdict\":\"pass|violation\",\"violations\":[{\"constraint\":\"...\","
        "\"evidence_in_answer\":\"...\",\"reason\":\"...\"}]}（pass 时 violations 为空数组）。\n\n"
        "题面显式约束候选（从题面抽取，须逐条核对并补充题面中其它约束）：\n"
        + json.dumps(constraints, ensure_ascii=False, indent=2)
        + "\n\nFrozen Question：\n"
        + question
        + "\n\nAnswer：\n"
        + answer
    )


def judge_one(
    record: dict[str, Any],
    *,
    qwen_key: str,
    tag: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    task_id = str(record["task_id"])
    base = {
        "task_id": task_id,
        "software": str(record.get("software") or ""),
        "source": tag,
    }
    prompt = build_judge_prompt(record)
    last_error = ""
    for attempt in range(3):
        try:
            parsed, _raw = call_json(
                base_url=QWEN_BASE_URL,
                api_key=qwen_key,
                model=QWEN_MODEL,
                system_prompt=JUDGE_SYSTEM_PROMPT,
                user_prompt=prompt,
                max_tokens=2048,
                template={"enable_thinking": False},
                timeout_seconds=timeout_seconds,
                temperature=0.0,
                cache_salt=f"guide-q-constraint-judge:v1",
            )
            verdict = str(parsed.get("verdict") or "").strip().casefold()
            violations = parsed.get("violations")
            if verdict not in {"pass", "violation"}:
                raise ValueError(f"unexpected verdict {verdict!r}")
            if verdict == "pass" and violations:
                raise ValueError("pass conflicts with non-empty violations")
            if verdict == "violation" and not violations:
                raise ValueError("violation requires violations list")
            return {**base, "verdict": verdict, "violations": violations or []}
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"[:400]
            time.sleep(min(2**attempt, 8))
    return {**base, "verdict": "judge_error", "error": last_error}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        action="append",
        nargs=2,
        metavar=("TAG", "PATH"),
        required=True,
        help="判一个 question_pass jsonl；TAG 标识来源（如 arm_a_v2），可重复",
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout-seconds", type=int, default=600)
    args = parser.parse_args()

    args.output_dir.mkdir(parents=True, exist_ok=True)
    qwen_key = qwen_api_key()
    lock = threading.Lock()
    rows: list[dict[str, Any]] = []

    jobs: list[tuple[str, dict[str, Any]]] = []
    for tag, path in args.input:
        for record in read_jsonl(Path(path)):
            jobs.append((tag, record))
    print(f"judge jobs: {len(jobs)}", flush=True)

    with futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        future_map = {
            pool.submit(
                judge_one,
                record,
                qwen_key=qwen_key,
                tag=tag,
                timeout_seconds=args.timeout_seconds,
            ): (tag, str(record["task_id"]))
            for tag, record in jobs
        }
        done = 0
        for future in futures.as_completed(future_map):
            tag, task_id = future_map[future]
            try:
                row = future.result()
            except Exception as exc:  # noqa: BLE001
                row = {"task_id": task_id, "software": "", "source": tag,
                       "verdict": "judge_error", "error": f"{type(exc).__name__}: {exc}"[:400]}
            with lock:
                rows.append(row)
                done += 1
                if done % 20 == 0:
                    print(f"  {done}/{len(jobs)}", flush=True)

    out_jsonl = args.output_dir / "constraint_judgements.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    summary: dict[str, dict[str, Any]] = {}
    for tag in {tag for tag, _ in jobs}:
        subset = [r for r in rows if r["source"] == tag]
        counter = Counter(r["verdict"] for r in subset)
        judged = counter["pass"] + counter["violation"]
        summary[tag] = {
            **dict(counter),
            "violation_rate": round(counter["violation"] / judged, 4) if judged else None,
        }
    report = {"schema_version": "answer-constraint-judge-v1", "by_source": summary}
    (args.output_dir / "constraint_judge_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
