"""Load a single-software knowledge tree and attach leaf chunks by exact id."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{path}:{line_number}: expected object")
        rows.append(value)
    return rows


def as_chunk_ids(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value] if value else []
    return [str(item) for item in value if item]


def load_chunks(path: Path) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(path):
        chunk_id = str(row.get("chunk_id") or "")
        if not chunk_id:
            raise ValueError(f"{path}: missing chunk_id")
        by_id[chunk_id] = row
    return by_id


def rebuild_tree(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        node_id = str(row.get("node_id") or "")
        if not node_id:
            raise ValueError("tree row missing node_id")
        if node_id in by_id:
            raise ValueError(f"duplicate node_id: {node_id}")
        by_id[node_id] = row
    for row in rows:
        parent_id = row.get("parent_id")
        if parent_id and str(parent_id) not in by_id:
            raise ValueError(f"{row.get('node_id')}: missing parent {parent_id}")
    parents = {str(row.get("parent_id")) for row in rows if row.get("parent_id")}
    leaves = [row for row in rows if str(row.get("node_id")) not in parents]
    internals = [row for row in rows if str(row.get("node_id")) in parents]

    def node_path(node_id: str) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        current = by_id.get(node_id)
        while current and current["node_id"] not in seen:
            seen.add(current["node_id"])
            names.append(str(current.get("name_en") or current.get("name_zh") or current["node_id"]))
            parent = current.get("parent_id")
            current = by_id.get(str(parent)) if parent else None
        if len(seen) != len(names):
            raise ValueError(f"cycle while recovering path for {node_id}")
        return list(reversed(names))

    return {
        "by_id": by_id,
        "rows": rows,
        "leaves": leaves,
        "internals": internals,
        "parents": parents,
        "node_path": node_path,
    }


def attach_leaf_chunks(
    leaf: dict[str, Any],
    chunks: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    requested = as_chunk_ids(leaf.get("chunk_id"))
    found: list[dict[str, Any]] = []
    missing: list[str] = []
    empty: list[str] = []
    for chunk_id in requested:
        row = chunks.get(chunk_id)
        if row is None:
            missing.append(chunk_id)
            continue
        content = str(row.get("content") or "").strip()
        if not content:
            empty.append(chunk_id)
            continue
        found.append(row)
    return {
        "requested": requested,
        "found": found,
        "missing": missing,
        "empty": empty,
        "usable_ids": [str(row["chunk_id"]) for row in found],
        "usable_text": "\n".join(str(row.get("content") or "") for row in found),
    }
