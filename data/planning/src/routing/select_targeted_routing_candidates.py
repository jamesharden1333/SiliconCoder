#!/usr/bin/env python3
"""Select unused sources that Codex already marked suitable for a target task."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import json
from pathlib import Path


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--routing", type=Path, required=True)
    parser.add_argument("--accepted", type=Path)
    parser.add_argument("--target-kind", required=True)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    accepted = {
        row["seed_file"] for row in read_jsonl(args.accepted)
    } if args.accepted and args.accepted.exists() else set()
    candidates = [
        row for row in read_jsonl(args.routing)
        if row.get("is_suitable") is True
        and args.target_kind in row.get("suitable_task_types", [])
        and row.get("selected_for_task") != args.target_kind
        and row["file_path"] not in accepted
    ]
    candidates.sort(key=lambda row: (-row.get("task_selection_score", 0), row["file_path"]))
    selected = candidates[:args.limit]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for row in selected:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps({"target_kind": args.target_kind, "eligible": len(candidates), "selected": len(selected), "output": str(args.output)}))


if __name__ == "__main__":
    main()
