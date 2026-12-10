#!/usr/bin/env python3
"""Shared input and source-packet helpers for the four prompt builders."""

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
import logging
from pathlib import Path
from typing import Any, Iterable

from file_context import file_context
from software_context import (
    SOFTWARE_CONTEXTS,
    normalize_software,
    resolve_software,
    software_preamble,
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON at {path}:{line_number}: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"expected a JSON object at {path}:{line_number}")
            rows.append(row)
    return rows


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
    logging.getLogger(__name__).info("Wrote %d planning prompts to %s", count, path)
    return count


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_file(row: dict[str, Any]) -> str:
    value = row.get("file_path") or row.get("seed_file")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"seed {row.get('seed_id', '<unknown>')} has no file_path/seed_file")
    return value


def check_seed(row: dict[str, Any], expected_task: str) -> None:
    seed_id = row.get("seed_id")
    if not isinstance(seed_id, str) or not seed_id:
        raise ValueError("every seed must contain a non-empty seed_id")
    assigned = row.get("selected_for_task") or row.get("task_type")
    if assigned and assigned != expected_task:
        raise ValueError(
            f"seed {seed_id} is assigned to {assigned!r}, not {expected_task!r}"
        )


def _line_span_for_budget(lines: list[str], start: int, budget: int) -> tuple[int, int]:
    used = 0
    end = start
    while end < len(lines) and (used < budget or end == start):
        used += len(lines[end])
        end += 1
    return start, end


def _source_segments(text: str, max_chars: int) -> dict[str, Any]:
    lines = text.splitlines(keepends=True)
    if not lines:
        lines = [""]
    if len(text) <= max_chars:
        return {
            "truncated": False,
            "total_lines": len(lines),
            "omitted_characters": 0,
            "segments": [{"line_start": 1, "line_end": len(lines), "text": text}],
        }

    # Spread four windows across a large file. Every segment ends on a real line
    # boundary so a model can return auditable one-based source coordinates.
    per_window = max(max_chars // 4, 1)
    anchors = [0, len(lines) // 3, (2 * len(lines)) // 3, max(len(lines) - 1, 0)]
    spans: list[tuple[int, int]] = []
    for index, anchor in enumerate(anchors):
        if index == len(anchors) - 1:
            start = anchor
            used = 0
            while start > 0 and used < per_window:
                start -= 1
                used += len(lines[start])
            span = (start, len(lines))
        else:
            span = _line_span_for_budget(lines, anchor, per_window)
        spans.append(span)

    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    segments = [
        {
            "line_start": start + 1,
            "line_end": end,
            "text": "".join(lines[start:end]),
        }
        for start, end in merged
    ]
    included = sum(len(segment["text"]) for segment in segments)
    return {
        "truncated": True,
        "total_lines": len(lines),
        "omitted_characters": max(len(text) - included, 0),
        "segments": segments,
    }


def source_packet(
    source_root: Path,
    metadata: dict[str, Any],
    max_source_chars: int,
) -> dict[str, Any]:
    relative = seed_file(metadata)
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ValueError(f"source path must be relative to --source-root: {relative}")
    path = source_root / relative_path
    if not path.is_file():
        raise FileNotFoundError(path)
    text = path.read_bytes().decode("utf-8", errors="replace")
    digest = text_sha256(text)
    expected_digest = metadata.get("source_sha256")
    if expected_digest and expected_digest != digest:
        raise ValueError(
            f"source hash mismatch for {relative}: seed={expected_digest}, actual={digest}"
        )
    packet = {
        "file_path": relative,
        "repository": metadata.get("repository"),
        "cluster_id": metadata.get("cluster_id"),
        "cluster_name": metadata.get("cluster_name"),
        "function_summary": metadata.get("function_summary", ""),
        "source_sha256": digest,
        "source_excerpt": _source_segments(text, max_source_chars),
        "task_opportunities": metadata.get("task_opportunities", []),
        **file_context(relative, text, metadata),
    }
    return packet


def add_common_arguments(parser: argparse.ArgumentParser, *, task_name: str) -> None:
    parser.add_argument("--seeds", type=Path, required=True, help=f"{task_name} seed JSONL")
    parser.add_argument("--source-root", type=Path, required=True, help="root used by seed file paths")
    parser.add_argument("--output", type=Path, required=True, help="output prompt JSONL")
    parser.add_argument(
        "--software",
        type=normalize_software,
        choices=sorted(SOFTWARE_CONTEXTS),
        help="software background; inferred from github_repo/<software>/high_quality/code_selected_clean when omitted",
    )
    parser.add_argument(
        "--max-source-chars",
        type=int,
        default=160_000,
        help="maximum source characters placed in each prompt (default: 160000)",
    )
    parser.add_argument("--limit", type=int, help="only build the first N prompts")


def planning_preamble(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    try:
        software = resolve_software(args.software, args.source_root)
    except ValueError as exc:
        parser.error(str(exc))
    log_path = args.output.parent / "logs" / "planning.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info("Planning: software=%s source_root=%s output=%s", software, args.source_root, args.output)
    if software is None:
        logger.warning("Software background omitted: use --software for nonstandard source paths")
    return software_preamble(software)


def selected_rows(rows: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    if limit is not None and limit < 1:
        raise ValueError("--limit must be positive")
    return rows if limit is None else rows[:limit]


def prompt_with_packet(
    instructions: str,
    label: str,
    packet: dict[str, Any],
    *,
    preamble: str = "",
) -> str:
    serialized = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
    body = f"{instructions.rstrip()}\n\n{label}:\n{serialized}"
    return f"{preamble.rstrip()}\n\n{body}" if preamble else body
