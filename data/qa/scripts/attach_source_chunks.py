#!/usr/bin/env python3
"""Attach full User Guide chunk bodies onto QA / Blueprint JSONL records."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from clients.chunk_store import (  # noqa: E402
    ChunkStore,
    attach_source_chunks,
    load_guide_chunk_store,
)


LEDGER_NAMES = (
    "question_pass.jsonl",
    "blueprint_feedback.jsonl",
    "qa_regeneration_exhausted.jsonl",
    "contract_pass.jsonl",
    "normalized_verified_blueprints.jsonl",
    "accepted_blueprints.jsonl",
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def enrich_file(path: Path, store: ChunkStore) -> dict[str, int]:
    rows = read_jsonl(path)
    missing = 0
    attached = 0
    for row in rows:
        attach_source_chunks(row, store)
        sources = row.get("source_chunks") or []
        if sources:
            attached += 1
        if any(isinstance(item, dict) and not item.get("found", True) for item in sources):
            missing += 1
    write_jsonl(path, rows)
    return {"rows": len(rows), "with_source_chunks": attached, "missing_chunk": missing}


def infer_software(path: Path) -> str:
    for part in reversed(path.parts):
        name = part.casefold()
        if name in {"verilator", "yosys", "klayout", "ghdl"}:
            return name
    return ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", default=[])
    parser.add_argument("--stage-dir", type=Path, help="software subdirs with QA/blueprint ledgers")
    parser.add_argument("--chunks", type=Path)
    parser.add_argument("--software")
    args = parser.parse_args()

    targets: list[tuple[Path, str]] = []
    if args.stage_dir:
        for child in sorted(args.stage_dir.iterdir()):
            if not child.is_dir():
                continue
            software = infer_software(child)
            if not software:
                continue
            for name in LEDGER_NAMES:
                path = child / name
                if path.is_file():
                    targets.append((path, software))
    for path in args.input:
        targets.append((path, infer_software(path) or args.software or ""))

    if not targets:
        raise SystemExit("no jsonl files to enrich")

    stores: dict[str, ChunkStore] = {}
    summary: list[dict[str, Any]] = []
    for path, software in targets:
        if software not in stores:
            if args.chunks:
                if not args.chunks.is_file():
                    raise SystemExit(f"missing chunk file: {args.chunks}")
                stores[software] = ChunkStore(args.chunks)
            else:
                stores[software] = load_guide_chunk_store(PROJECT, software)
        stats = enrich_file(path, stores[software])
        summary.append({"path": str(path), "software": software, **stats})
        print(json.dumps(summary[-1], ensure_ascii=False))
    print(json.dumps({"files": len(summary), "files_detail": summary}, ensure_ascii=False))


if __name__ == "__main__":
    main()
