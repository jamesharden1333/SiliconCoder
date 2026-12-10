"""Load anchor chunk IDs that must be excluded from a new sample."""

from __future__ import annotations

import json
from pathlib import Path


def load_excluded_anchor_ids(
    paths: list[Path],
    run_dirs: list[Path] | None = None,
) -> set[str]:
    excluded: set[str] = set()
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"anchor exclusion JSONL not found: {path}")
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"invalid JSON in {path}:{line_number}: {exc}"
                    ) from exc
                if not isinstance(row, dict):
                    raise ValueError(f"expected object in {path}:{line_number}")
                chunk_id = row.get("current_chunk_id") or row.get("source_chunk_id")
                if not isinstance(chunk_id, str) or not chunk_id.strip():
                    raise ValueError(
                        f"missing current_chunk_id/source_chunk_id in "
                        f"{path}:{line_number}"
                    )
                excluded.add(chunk_id)
    for run_dir in run_dirs or []:
        target_paths = sorted((run_dir / "samples").glob("*/03_target.json"))
        if not target_paths:
            raise FileNotFoundError(
                f"no samples/*/03_target.json files found under: {run_dir}"
            )
        for target_path in target_paths:
            with target_path.open("r", encoding="utf-8") as handle:
                target = json.load(handle)
            chunk_id = target.get("current_chunk_id")
            if not isinstance(chunk_id, str) or not chunk_id.strip():
                raise ValueError(f"missing current_chunk_id in {target_path}")
            excluded.add(chunk_id)
    return excluded
