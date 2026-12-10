"""Resolve Skill/Blueprint source_chunk ids to User Guide chunk bodies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def normalize_chunk_id(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("chunk::"):
        return text[len("chunk::") :]
    return text


def unwrap_record(row: dict[str, Any]) -> dict[str, Any]:
    nested = row.get("blueprint")
    if isinstance(nested, dict):
        merged = dict(nested)
        for extra in ("task_id", "node_ids", "source_chunks"):
            if extra in row and extra not in merged:
                merged[extra] = row[extra]
        return merged
    return row


def load_index(path: Path, key: str) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    rows: list[dict[str, Any]] = []
    if path.is_dir():
        for file in sorted(path.glob("*.json")):
            if file.name in {"manifest.json"}:
                continue
            value = json.loads(file.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                rows.append(unwrap_record(value))
        return {str(row.get(key) or ""): row for row in rows if row.get(key)}
    if path.suffix == ".jsonl":
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    rows.append(unwrap_record(value))
    else:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            if value.get(key) or isinstance(value.get("blueprint"), dict):
                rows.append(unwrap_record(value))
            else:
                rows.extend(
                    unwrap_record(row)
                    for row in (value.get("records") or value.get("items") or [])
                    if isinstance(row, dict)
                )
        elif isinstance(value, list):
            rows.extend(unwrap_record(row) for row in value if isinstance(row, dict))
    return {str(row.get(key) or ""): row for row in rows if row.get(key)}


class ChunkStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.by_id: dict[str, dict[str, Any]] = {}
        self.by_suffix: dict[str, dict[str, Any]] = {}
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{line_number}: expected object")
            chunk_id = str(row.get("chunk_id") or "")
            if not chunk_id:
                raise ValueError(f"{path}:{line_number}: missing chunk_id")
            self.by_id[chunk_id] = row
            suffix = chunk_id.rsplit("::", 1)[-1]
            self.by_suffix.setdefault(suffix, row)
            seq = row.get("chunk_sequence")
            if seq is not None:
                self.by_suffix.setdefault(f"chunk_{int(seq):06d}", row)

    def add_file(self, path: Path) -> None:
        extra = ChunkStore(path)
        self.by_id.update(extra.by_id)
        for suffix, row in extra.by_suffix.items():
            self.by_suffix.setdefault(suffix, row)

    @classmethod
    def from_mapping(cls, by_id: dict[str, dict[str, Any]]) -> "ChunkStore":
        store = cls.__new__(cls)
        store.path = Path()
        store.by_id = dict(by_id)
        store.by_suffix = {}
        for chunk_id, row in store.by_id.items():
            suffix = str(chunk_id).rsplit("::", 1)[-1]
            store.by_suffix.setdefault(suffix, row)
        return store

    def get(self, chunk_id: str) -> dict[str, Any] | None:
        key = normalize_chunk_id(chunk_id)
        if key in self.by_id:
            return self.by_id[key]
        suffix = key.rsplit("::", 1)[-1]
        return self.by_suffix.get(suffix)

    def payload(self, chunk_id: str) -> dict[str, Any]:
        """Full chunk body for export. Does not truncate content."""
        key = normalize_chunk_id(chunk_id)
        row = self.get(key)
        if row is None:
            return {"chunk_id": key, "found": False, "content": ""}
        content = str(row.get("content") or "")
        return {
            "chunk_id": str(row.get("chunk_id") or key),
            "found": True,
            "chunk_sequence": row.get("chunk_sequence"),
            "software": row.get("software"),
            "page": row.get("page"),
            "section_path": list(row.get("section_path") or []),
            "content": content,
            "content_chars": int(row.get("content_chars") or len(content)),
        }

    def payloads(self, chunk_ids: list[str]) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in chunk_ids:
            key = normalize_chunk_id(raw)
            if not key or key in seen:
                continue
            seen.add(key)
            resolved.append(self.payload(key))
        return resolved

    def resolve(self, chunk_ids: list[str], *, max_chars: int = 4000) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in chunk_ids:
            key = str(raw)
            if key in seen:
                continue
            seen.add(key)
            row = self.get(key)
            if row is None:
                resolved.append({"chunk_id": key, "found": False, "content": ""})
                continue
            content = str(row.get("content") or "")
            if len(content) > max_chars:
                content = content[:max_chars] + "\n…[truncated]"
            resolved.append(
                {
                    "chunk_id": str(row.get("chunk_id") or key),
                    "found": True,
                    "chunk_sequence": row.get("chunk_sequence"),
                    "content": content,
                }
            )
        return resolved


def _string_ids(values: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(values, list):
        return ids
    for item in values:
        if isinstance(item, str):
            key = normalize_chunk_id(item)
        elif isinstance(item, dict):
            key = normalize_chunk_id(item.get("chunk_id") or item.get("id") or "")
        else:
            key = ""
        if key:
            ids.append(key)
    return ids


def collect_source_chunk_ids(record: dict[str, Any]) -> list[str]:
    ids = _string_ids(record.get("source_chunk_ids")) or _string_ids(
        record.get("source_chunks")
    )
    for nested_key in ("blueprint", "task_blueprint"):
        if ids:
            break
        nested = record.get(nested_key)
        if not isinstance(nested, dict):
            continue
        ids = _string_ids(nested.get("source_chunk_ids")) or _string_ids(
            nested.get("source_chunks")
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def collect_context_chunk_ids(record: dict[str, Any]) -> list[str]:
    ids = _string_ids(record.get("context_chunk_ids"))
    if not ids:
        ids = _string_ids(record.get("context_chunks"))
    nested = record.get("blueprint")
    if isinstance(nested, dict) and not ids:
        ids = _string_ids(nested.get("context_chunk_ids") or nested.get("context_chunks"))
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def attach_source_chunks(
    record: dict[str, Any],
    store: ChunkStore,
    *,
    include_context: bool = True,
) -> dict[str, Any]:
    """Attach full source/context chunk bodies without replacing id lists."""
    source_ids = collect_source_chunk_ids(record)
    if source_ids:
        record["source_chunk_ids"] = source_ids
        record["source_chunks"] = store.payloads(source_ids)
    if include_context:
        context_ids = collect_context_chunk_ids(record)
        if context_ids:
            record["context_chunk_ids"] = context_ids
            record["context_chunks"] = store.payloads(context_ids)
    return record


def default_guide_chunks_path(project_root: Path, software: str) -> Path:
    return (
        project_root
        / "dataset"
        / "user_guide_chunks"
        / f"{software.casefold()}_guide_chunks.jsonl"
    )


def default_guide_chunk_files(project_root: Path, software: str) -> list[Path]:
    files = [default_guide_chunks_path(project_root, software)]
    if software.casefold() == "klayout":
        consolidated = (
            project_root
            / "runs"
            / "guide_prefilter2_klayout_consolidated_260901"
            / "klayout_consolidated_chunks.jsonl"
        )
        if consolidated.is_file():
            files.append(consolidated)
    return files


def load_guide_chunk_store(project_root: Path, software: str) -> ChunkStore:
    files = [path for path in default_guide_chunk_files(project_root, software) if path.is_file()]
    if not files:
        raise FileNotFoundError(f"no guide chunk files for {software}")
    store = ChunkStore(files[0])
    for extra in files[1:]:
        store.add_file(extra)
    return store


def source_chunk_ids(
    question: dict[str, Any],
    skills: dict[str, dict[str, Any]],
    blueprints: dict[str, dict[str, Any]],
) -> list[str]:
    ids: list[str] = []
    ids.extend(str(item) for item in (question.get("source_chunks") or []))
    task_id = str(question.get("task_id") or "")
    blueprint = blueprints.get(task_id) or {}
    ids.extend(str(item) for item in (blueprint.get("source_chunks") or []))
    for node_id in question.get("node_ids") or blueprint.get("node_ids") or []:
        skill = skills.get(str(node_id)) or {}
        ids.extend(str(item) for item in (skill.get("source_chunks") or []))
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered
