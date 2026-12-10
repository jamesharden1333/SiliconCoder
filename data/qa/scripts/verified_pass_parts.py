"""Atomic, resumable publication of verified-pass V13 contract parts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from contracts import build_contract_record, validate_contract_record
from scripts.qa_runtime import write_json, write_jsonl


PART_PATTERN = re.compile(r"part-(\d{6})\.jsonl$")


class VerifiedPassPartWriter:
    def __init__(self, directory: Path, *, part_size: int) -> None:
        if part_size < 1:
            raise ValueError("part_size must be positive")
        self.directory = directory
        self.part_size = part_size
        self.directory.mkdir(parents=True, exist_ok=True)
        self._published_sample_ids: set[str] = set()
        self._buffer: list[dict[str, Any]] = []
        self._parts = self._load_existing_parts()
        self._next_part_number = len(self._parts) + 1
        self._write_manifest(complete=False)

    @property
    def published_count(self) -> int:
        return len(self._published_sample_ids)

    @property
    def part_count(self) -> int:
        return len(self._parts)

    def _load_existing_parts(self) -> list[dict[str, Any]]:
        matched: list[tuple[int, Path]] = []
        for path in self.directory.glob("part-*.jsonl"):
            match = PART_PATTERN.fullmatch(path.name)
            if match:
                matched.append((int(match.group(1)), path))
        matched.sort()
        expected_numbers = list(range(1, len(matched) + 1))
        actual_numbers = [number for number, _path in matched]
        if actual_numbers != expected_numbers:
            raise ValueError("verified-pass part numbers must be contiguous from 1")

        parts = []
        for number, path in matched:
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
                    validate_contract_record(record)
                    sample_id = record["sample_id"]
                    if sample_id in self._published_sample_ids:
                        raise ValueError(
                            f"duplicate published sample_id across parts: {sample_id}"
                        )
                    self._published_sample_ids.add(sample_id)
                    sample_ids.append(sample_id)
            if not sample_ids:
                raise ValueError(f"verified-pass part is empty: {path}")
            parts.append(
                {
                    "part_number": number,
                    "file": path.name,
                    "count": len(sample_ids),
                    "first_sample_id": sample_ids[0],
                    "last_sample_id": sample_ids[-1],
                }
            )
        return parts

    def add(self, verified_record: dict[str, Any]) -> bool:
        verification = verified_record.get("semantic_verification") or {}
        if verification.get("status") != "pass":
            return False
        contract = build_contract_record(verified_record)
        sample_id = contract["sample_id"]
        if sample_id in self._published_sample_ids or any(
            row["sample_id"] == sample_id for row in self._buffer
        ):
            return False
        self._buffer.append(contract)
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
        part_number = self._next_part_number
        path = self.directory / f"part-{part_number:06d}.jsonl"
        if path.exists():
            raise FileExistsError(f"refusing to overwrite immutable part: {path}")
        write_jsonl(path, records)
        sample_ids = [record["sample_id"] for record in records]
        self._published_sample_ids.update(sample_ids)
        self._parts.append(
            {
                "part_number": part_number,
                "file": path.name,
                "count": len(records),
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
                "schema_version": "verified-pass-parts-v1",
                "part_size": self.part_size,
                "complete": complete,
                "part_count": len(self._parts),
                "published_record_count": len(self._published_sample_ids),
                "buffered_record_count": len(self._buffer),
                "parts": self._parts,
            },
        )
