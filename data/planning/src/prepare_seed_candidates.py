#!/usr/bin/env python3
"""Join summaries with dialog classifications and choose diverse candidates per class."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from file_context import file_context


CONFIDENCE = {"high": 3, "medium": 2, "low": 1}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def normalized(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def safe_source(root: Path, file_path: Any) -> Path | None:
    relative = Path(str(file_path or ""))
    if relative.is_absolute() or ".." in relative.parts:
        return None
    source = root / relative
    return source if source.is_file() and not source.is_symlink() else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--summaries", type=Path, required=True)
    parser.add_argument("--assignments", type=Path, required=True)
    parser.add_argument(
        "--dependency-report",
        type=Path,
        help="optional JSONL report from check_dependencies.py",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--per-cluster", type=int, default=12)
    args = parser.parse_args()
    if args.per_cluster < 1:
        raise ValueError("--per-cluster must be positive")

    summaries = {row["file_path"]: row for row in read_jsonl(args.summaries)}
    dependency_report = (
        {row["file_path"]: row for row in read_jsonl(args.dependency_report)}
        if args.dependency_report
        else {}
    )
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for assignment in read_jsonl(args.assignments):
        file_path = assignment.get("file_path")
        cluster_id = assignment.get("cluster_id")
        summary = summaries.get(file_path)
        source = safe_source(args.source_root, file_path)
        if not summary or source is None or cluster_id in {None, "", "unassigned"}:
            continue
        dependency = dependency_report.get(str(file_path), {})
        if args.dependency_report and not dependency:
            raise ValueError(f"dependency report has no entry for {file_path}")
        if dependency.get("source_sha256") not in {None, "", summary.get("source_sha256")}:
            raise ValueError(f"dependency report is stale for {file_path}")
        source_text = source.read_bytes().decode("utf-8", errors="replace")
        metadata = {**summary, **assignment}
        if dependency:
            metadata.update(
                {
                    "dependencies": dependency.get("dependencies", []),
                    "dependency_status": dependency.get("dependency_status"),
                }
            )
        row = {
            "candidate_id": "candidate_" + hashlib.sha256(str(file_path).encode()).hexdigest()[:16],
            "file_path": file_path,
            "function_summary": summary["function_summary"],
            "source_sha256": summary.get("source_sha256", ""),
            "source_bytes": source.stat().st_size,
            "cluster_id": cluster_id,
            "cluster_name": assignment.get("cluster_name", ""),
            "classification_confidence": assignment.get("confidence", "medium"),
            "classification_reason": assignment.get("reason", ""),
            "dependency_status": dependency.get("dependency_status", "unknown"),
            **file_context(str(file_path), source_text, metadata),
        }
        grouped[str(cluster_id)].append(row)

    selected: list[dict[str, Any]] = []
    for cluster_id in sorted(grouped):
        rows = sorted(
            grouped[cluster_id],
            key=lambda row: (
                CONFIDENCE.get(str(row["classification_confidence"]), 0),
                1 if 500 <= row["source_bytes"] <= 200_000 else 0,
                row["source_bytes"],
                str(row["file_path"]),
            ),
            reverse=True,
        )
        seen_summaries: set[str] = set()
        chosen: list[dict[str, Any]] = []
        for row in rows:
            key = normalized(row["function_summary"])
            if key in seen_summaries:
                continue
            chosen.append(row)
            seen_summaries.add(key)
            if len(chosen) == args.per_cluster:
                break
        selected.extend(chosen)
        print(f"{cluster_id}: selected {len(chosen)} of {len(rows)}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for row in selected:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(selected)} candidate seeds to {args.output}")


if __name__ == "__main__":
    main()
