#!/usr/bin/env python3
"""Retrieve two summary-similar materials for every feature seed."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import json
import re
from pathlib import Path
from typing import Any


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def tokens(text: str) -> set[str]:
    lowered = text.casefold()
    words = set(re.findall(r"[a-z_][a-z0-9_]+", lowered))
    chinese = "".join(re.findall(r"[\u4e00-\u9fff]", lowered))
    words.update(chinese[index : index + 2] for index in range(max(len(chinese) - 1, 0)))
    return words


def similarity(left: str, right: str) -> float:
    a, b = tokens(left), tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=Path, required=True)
    parser.add_argument("--summaries", type=Path, required=True)
    parser.add_argument("--assignments", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    assignments = {row["file_path"]: row for row in read_jsonl(args.assignments)}
    corpus: list[dict[str, Any]] = []
    for summary in read_jsonl(args.summaries):
        assignment = assignments.get(summary["file_path"])
        if not assignment or assignment.get("cluster_id") in {None, "", "unassigned"}:
            continue
        corpus.append({**summary, **assignment})

    output_rows = []
    for seed in read_jsonl(args.seeds):
        candidates = []
        for item in corpus:
            if item["file_path"] == seed["file_path"]:
                continue
            score = similarity(seed.get("function_summary", ""), item.get("function_summary", ""))
            relation = "same_class" if item.get("cluster_id") == seed.get("cluster_id") else "cross_class"
            candidates.append((score, relation, item))
        ranked = sorted(
            candidates,
            reverse=True,
            key=lambda row: (row[0], row[2]["file_path"]),
        )
        if len(ranked) < 2:
            raise ValueError(f"fewer than two materials available for {seed['seed_id']}")
        chosen = ranked[:2]

        retrieved = []
        for rank, (score, relation, item) in enumerate(chosen, 1):
            retrieved.append(
                {
                    "rank": rank,
                    "file_path": item["file_path"],
                    "cluster_id": item.get("cluster_id"),
                    "cluster_name": item.get("cluster_name", ""),
                    "relation_to_anchor": relation,
                    "function_summary": item.get("function_summary", ""),
                    "source_sha256": item.get("source_sha256", ""),
                    "retrieval_score": round(score, 6),
                }
            )
        output_rows.append(
            {
                "seed_id": seed["seed_id"],
                "seed_file": seed["file_path"],
                "cluster_id": seed.get("cluster_id"),
                "cross_class_count": sum(item["relation_to_anchor"] == "cross_class" for item in retrieved),
                "retrieved": retrieved,
            }
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for row in output_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(output_rows)} feature material sets to {args.output}")


if __name__ == "__main__":
    main()
