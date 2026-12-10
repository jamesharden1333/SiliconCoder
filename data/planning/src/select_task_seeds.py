#!/usr/bin/env python3
"""Apply broad task routing and emit one balanced seed file per task type.

Debug-specific role, suitability, and Bug selection are intentionally deferred
to the single Debug planning prompt.
"""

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
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from file_context import default_test_intent, normalize_file_role


TASK_TYPES = (
    "debug",
    "code_completion",
    "module_implementation",
    "feature_implementation",
)
QUALITY = {"high": 3, "medium": 2, "low": 1}
ROUTING_OVERRIDES = (
    "language",
    "file_role",
    "test_intent",
    "role_origin",
    "role_confidence",
    "role_evidence",
    "dependencies",
    "build_context",
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def balanced(rows: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    by_cluster: dict[str, deque[dict[str, Any]]] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row.get("cluster_id", ""))].append(row)
    for cluster_id, items in grouped.items():
        items.sort(
            key=lambda row: (
                float(row.get("task_selection_score", 0)),
                QUALITY.get(str(row.get("quality", "medium")), 0),
                str(row["file_path"]),
            ),
            reverse=True,
        )
        by_cluster[cluster_id] = deque(items)

    result: list[dict[str, Any]] = []
    while by_cluster and (limit is None or len(result) < limit):
        for cluster_id in sorted(list(by_cluster)):
            result.append(by_cluster[cluster_id].popleft())
            if not by_cluster[cluster_id]:
                del by_cluster[cluster_id]
            if limit is not None and len(result) == limit:
                break
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--routing", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--per-task", type=int, help="maximum seeds per task; omit for all"
    )
    args = parser.parse_args()
    if args.per_task is not None and args.per_task < 1:
        raise ValueError("--per-task must be positive")
    candidates = {row["file_path"]: row for row in read_jsonl(args.candidates)}
    routed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[str] = set()
    for decision in read_jsonl(args.routing):
        file_path = decision.get("file_path")
        task_type = decision.get("selected_for_task")
        if file_path in seen:
            raise ValueError(f"duplicate routing decision for {file_path}")
        seen.add(str(file_path))
        if decision.get("is_suitable", True) is False:
            continue
        if task_type not in TASK_TYPES:
            raise ValueError(f"invalid selected_for_task for {file_path}: {task_type}")
        candidate = candidates.get(file_path)
        if candidate is None:
            raise ValueError(f"routing references unknown candidate: {file_path}")
        row = dict(candidate)
        row.update(
            {field: decision[field] for field in ROUTING_OVERRIDES if field in decision}
        )
        if "file_role" in decision:
            row["file_role"] = normalize_file_role(str(decision["file_role"]))
            row["role_origin"] = decision.get("role_origin", "provided")
            row["role_confidence"] = decision.get("role_confidence", "high")
            row["role_evidence"] = decision.get(
                "role_evidence", ["file role supplied by routing decision"]
            )
            row["test_intent"] = decision.get(
                "test_intent", default_test_intent(row["file_role"])
            )
        row.update(
            {
                "seed_id": "seed_"
                + hashlib.sha256(str(file_path).encode()).hexdigest()[:16],
                "selected_for_task": task_type,
                "quality": decision.get("quality", "medium"),
                "task_selection_score": decision.get("task_selection_score", 0),
                "selection_reason": decision.get("selection_reason", ""),
                "task_opportunities": decision.get("task_opportunities", []),
                "repository": str(file_path).split("/", 1)[0],
            }
        )
        routed[task_type].append(row)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for task_type in TASK_TYPES:
        rows = balanced(routed.get(task_type, []), args.per_task)
        path = args.output_dir / f"{task_type}_seeds.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"{task_type}: wrote {len(rows)} seeds to {path}")


if __name__ == "__main__":
    main()
