"""Load leaf/chunk multi-label assignments written directly into final trees."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TreeMultilabelMapping:
    leaf_to_chunks: dict[str, list[str]]
    current_chunk_to_selected_leaves: dict[str, tuple[str, ...]]
    tree_file_count: int
    unique_chunk_count: int
    chunk_assignment_count: int


def load_multilabel_tree(
    tree_root: Path,
) -> tuple[dict[str, dict[str, Any]], TreeMultilabelMapping]:
    """Treat leaf ``chunk_id`` arrays as the authoritative multi-label mapping."""

    tree_files = sorted(tree_root.rglob("final_tree.jsonl"))
    if not tree_files:
        raise FileNotFoundError(f"No final_tree.jsonl files under {tree_root}")

    leaves: dict[str, dict[str, Any]] = {}
    leaf_to_chunks: dict[str, list[str]] = {}
    chunk_to_leaves: dict[str, list[str]] = defaultdict(list)
    assignment_count = 0

    for path in tree_files:
        relative_parent = path.relative_to(tree_root).parent.parts
        if "runs" in relative_parent:
            runs_index = relative_parent.index("runs")
            namespace = "/".join(relative_parent[:runs_index])
            run_name = (
                relative_parent[runs_index + 1]
                if runs_index + 1 < len(relative_parent)
                else path.parent.name
            )
            tree_name = "/".join(part for part in (namespace, run_name) if part)
        else:
            tree_name = "/".join(relative_parent) or path.parent.name
        rows: list[dict[str, Any]] = []
        parent_ids: set[str] = set()
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON at {path}:{line_number}") from exc
                rows.append(row)
                parent_id = row.get("parent_id")
                if parent_id not in (None, ""):
                    parent_ids.add(str(parent_id))

        by_id = {str(row["node_id"]): row for row in rows}
        if len(by_id) != len(rows):
            raise ValueError(f"Duplicate node_id in {path}")
        leaf_node_ids = set(by_id) - parent_ids

        def knowledge_path(node_id: str) -> list[str]:
            result: list[str] = []
            seen: set[str] = set()
            cursor = node_id
            while cursor and cursor not in seen:
                seen.add(cursor)
                node = by_id.get(cursor)
                if node is None:
                    break
                result.append(str(node.get("name_zh") or node.get("name_en") or cursor))
                parent_id = node.get("parent_id")
                cursor = str(parent_id) if parent_id not in (None, "") else ""
            return list(reversed(result))

        for node_id in sorted(leaf_node_ids):
            row = by_id[node_id]
            leaf_id = f"{tree_name}::{node_id}"
            chunk_ids = list(dict.fromkeys(map(str, row.get("chunk_id") or [])))
            leaves[leaf_id] = {
                "leaf_id": leaf_id,
                "tree_name": tree_name,
                "node_id": node_id,
                "parent_id": row.get("parent_id"),
                "name_zh": row.get("name_zh"),
                "name_en": row.get("name_en"),
                "level": row.get("level"),
                "knowledge_path": knowledge_path(node_id),
                "current_chunk_count": len(chunk_ids),
                "current_chunk_ids": chunk_ids,
            }
            leaf_to_chunks[leaf_id] = chunk_ids
            assignment_count += len(chunk_ids)
            for chunk_id in chunk_ids:
                chunk_to_leaves[chunk_id].append(leaf_id)

    normalized_chunk_to_leaves = {
        chunk_id: tuple(sorted(dict.fromkeys(leaf_ids)))
        for chunk_id, leaf_ids in chunk_to_leaves.items()
    }
    mapping = TreeMultilabelMapping(
        leaf_to_chunks=leaf_to_chunks,
        current_chunk_to_selected_leaves=normalized_chunk_to_leaves,
        tree_file_count=len(tree_files),
        unique_chunk_count=len(normalized_chunk_to_leaves),
        chunk_assignment_count=assignment_count,
    )
    return leaves, mapping
