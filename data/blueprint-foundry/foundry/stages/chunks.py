"""Read guide chunks produced by data-syn.

The foundry consumes ``dataset/user_guide_chunks/<sw>_guide_chunks.jsonl`` and
the prefilter's kept-chunk files as-is. Chunking and prefiltering stay in
data-syn; duplicating them here would fork the provenance of every atom.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from foundry.contracts.atoms import Chunk


def load_chunks(
    path: Path,
    *,
    software: str | None = None,
    page_include: str | None = None,
    page_exclude: str | None = None,
    min_chars: int = 0,
) -> list[Chunk]:
    rows: list[Chunk] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(Chunk.model_validate(json.loads(line)))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"{path}:{line_number} is not a valid chunk: {exc}") from exc

    if software:
        rows = [row for row in rows if row.software.casefold() == software.casefold()]
    if page_include:
        include = re.compile(page_include)
        rows = [row for row in rows if include.search(row.page)]
    if page_exclude:
        exclude = re.compile(page_exclude)
        rows = [row for row in rows if not exclude.search(row.page)]
    if min_chars:
        rows = [row for row in rows if len(row.content) >= min_chars]

    rows.sort(key=lambda row: (row.chunk_sequence, row.chunk_id))
    return rows
