"""Atomic, resumable publication of generated QA records for streaming Verify."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from scripts.qa_runtime import write_json, write_jsonl


PART_PATTERN = re.compile(r"part-(\d{6})\.jsonl$")


def generated_record_identity(record: dict[str, Any]) -> tuple[int, str]:
    rank = int(record["sample_rank"])
    sample_id = str((record.get("qa_plan") or {}).get("sample_id") or "").strip()
    if not sample_id:
        raise ValueError(f"generated QA rank {rank} has no qa_plan.sample_id")
    return rank, sample_id


class GeneratedQaPartWriter:
    def __init__(self, directory: Path, *, part_size: int) -> None:
        if part_size < 1:
            raise ValueError("part_size must be positive")
        self.directory = directory
        self.part_size = part_size
        self.directory.mkdir(parents=True, exist_ok=True)
        self._published_ranks: set[int] = set()
        self._published_sample_ids: set[str] = set()
        self._buffer: list[dict[str, Any]] = []
        self._buffer_ranks: set[int] = set()
        self._buffer_sample_ids: set[str] = set()
        self._parts = self._load_existing_parts()
        self._next_part_number = len(self._parts) + 1
        self._write_manifest(complete=False)

    @property
    def published_count(self) -> int:
        return len(self._published_ranks)

    @property
    def part_count(self) -> int:
        return len(self._parts)

    def contains_rank(self, rank: int) -> bool:
        return rank in self._published_ranks or rank in self._buffer_ranks

    def _load_existing_parts(self) -> list[dict[str, Any]]:
        matched: list[tuple[int, Path]] = []
        for path in self.directory.glob("part-*.jsonl"):
            match = PART_PATTERN.fullmatch(path.name)
            if match:
                matched.append((int(match.group(1)), path))
        matched.sort()
        if [number for number, _path in matched] != list(
            range(1, len(matched) + 1)
        ):
            raise ValueError("generated QA part numbers must be contiguous from 1")

        parts = []
        for number, path in matched:
            ranks = []
            sample_ids = []
            with path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ValueError(
                            f"invalid JSON in {path}:{line_number}: {exc}"
                        ) from exc
                    rank, sample_id = generated_record_identity(record)
                    if rank in self._published_ranks:
                        raise ValueError(f"duplicate sample_rank across parts: {rank}")
                    if sample_id in self._published_sample_ids:
                        raise ValueError(
                            f"duplicate sample_id across parts: {sample_id}"
                        )
                    self._published_ranks.add(rank)
                    self._published_sample_ids.add(sample_id)
                    ranks.append(rank)
                    sample_ids.append(sample_id)
            if not ranks:
                raise ValueError(f"generated QA part is empty: {path}")
            parts.append(
                {
                    "part_number": number,
                    "file": path.name,
                    "count": len(ranks),
                    "first_sample_rank": ranks[0],
                    "last_sample_rank": ranks[-1],
                    "first_sample_id": sample_ids[0],
                    "last_sample_id": sample_ids[-1],
                }
            )
        return parts

    def add(self, record: dict[str, Any]) -> bool:
        rank, sample_id = generated_record_identity(record)
        if (
            rank in self._published_ranks
            or rank in self._buffer_ranks
            or sample_id in self._published_sample_ids
            or sample_id in self._buffer_sample_ids
        ):
            return False
        self._buffer.append(record)
        self._buffer_ranks.add(rank)
        self._buffer_sample_ids.add(sample_id)
        while len(self._buffer) >= self.part_size:
            self._publish(self.part_size)
        return True

    def close(self) -> None:
        if self._buffer:
            self._publish(len(self._buffer))
        self._write_manifest(complete=True)

    def _publish(self, count: int) -> None:
        records = self._buffer[:count]
        del self._buffer[:count]
        identities = [generated_record_identity(record) for record in records]
        ranks = [rank for rank, _sample_id in identities]
        sample_ids = [sample_id for _rank, sample_id in identities]
        for rank, sample_id in identities:
            self._buffer_ranks.remove(rank)
            self._buffer_sample_ids.remove(sample_id)
        part_number = self._next_part_number
        path = self.directory / f"part-{part_number:06d}.jsonl"
        if path.exists():
            raise FileExistsError(f"refusing to overwrite immutable part: {path}")
        write_jsonl(path, records)
        self._published_ranks.update(ranks)
        self._published_sample_ids.update(sample_ids)
        self._parts.append(
            {
                "part_number": part_number,
                "file": path.name,
                "count": len(records),
                "first_sample_rank": ranks[0],
                "last_sample_rank": ranks[-1],
                "first_sample_id": sample_ids[0],
                "last_sample_id": sample_ids[-1],
            }
        )
        self._next_part_number += 1
        self._write_manifest(complete=False)

    def _write_manifest(self, *, complete: bool) -> None:
        write_json(
            self.directory / "manifest.json",
            {
                "schema_version": "generated-qa-parts-v1",
                "part_size": self.part_size,
                "complete": complete,
                "part_count": len(self._parts),
                "published_record_count": len(self._published_ranks),
                "buffered_record_count": len(self._buffer),
                "parts": self._parts,
            },
        )
