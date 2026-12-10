"""L0 stage orchestration: mine a whole guide into atoms.

Run artifacts follow the data-syn convention — one durable record per unit of
work plus rolled-up outputs — so a run can be resumed, audited and counted
after the fact:

    <run_dir>/
      records/<chunk>.json   one record per chunk, the resume unit
      atoms.jsonl            all bound atoms
      ledger.json            atom-level coverage account
      summary.json           counts, throughput, provenance
      spans.jsonl            OTel spans for this run
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic_ai import Agent

from foundry.agents.miner import MinerDeps, mine_chunk
from foundry.contracts.atoms import Chunk, EvidenceAtom, MinerOutput
from foundry.contracts.ledger import CoverageLedger
from foundry.telemetry import ATTR_SOFTWARE, stage_span

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

# Terminal statuses are kept on resume; transient ones are retried. Mirrors the
# data-syn rule that an error record is cheap to re-run while a completed one
# must never be silently regenerated.
TERMINAL_STATUSES = {"mined", "skipped"}


def record_filename(chunk_id: str) -> str:
    """Filesystem-safe, collision-free name for a chunk id.

    Chunk ids carry ``/`` and ``#``, so they cannot be used directly. The hash
    suffix keeps two chunks that sanitize to the same string apart.
    """
    digest = hashlib.sha256(chunk_id.encode()).hexdigest()[:10]
    stem = _UNSAFE.sub("_", chunk_id).strip("_")[-100:]
    return f"{stem}.{digest}.json"


async def run_mining(
    agent: Agent[MinerDeps, MinerOutput],
    chunks: list[Chunk],
    *,
    run_dir: Path,
    run_id: str,
    concurrency: int,
    resume: bool,
    provenance: dict[str, Any],
) -> dict[str, Any]:
    records_dir = run_dir / "records"
    records_dir.mkdir(parents=True, exist_ok=True)

    pending: list[Chunk] = []
    reused = 0
    for chunk in chunks:
        path = records_dir / record_filename(chunk.chunk_id)
        if resume and path.is_file():
            try:
                if json.loads(path.read_text(encoding="utf-8")).get("status") in TERMINAL_STATUSES:
                    reused += 1
                    continue
            except (OSError, json.JSONDecodeError):
                pass
        pending.append(chunk)

    print(f"{len(chunks)} chunks, {reused} reused, running {len(pending)} (concurrency={concurrency})")

    semaphore = asyncio.Semaphore(concurrency)
    progress = {"done": 0}
    started = time.monotonic()

    async def worker(chunk: Chunk) -> None:
        async with semaphore:
            record: dict[str, Any]
            try:
                atoms, output = await mine_chunk(agent, chunk)
                record = {
                    "chunk_id": chunk.chunk_id,
                    "software": chunk.software,
                    "page": chunk.page,
                    "status": "mined" if atoms else "skipped",
                    "skip_reason": output.skip_reason,
                    "atoms": [atom.model_dump() for atom in atoms],
                }
            except Exception as exc:  # noqa: BLE001 - one bad chunk must not kill the batch
                record = {
                    "chunk_id": chunk.chunk_id,
                    "software": chunk.software,
                    "page": chunk.page,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}"[:400],
                    "atoms": [],
                }
            (records_dir / record_filename(chunk.chunk_id)).write_text(
                json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            progress["done"] += 1
            if progress["done"] % 10 == 0 or progress["done"] == len(pending):
                elapsed = time.monotonic() - started
                print(f"  {progress['done']}/{len(pending)}  {elapsed:.0f}s")

    with stage_span("mine", **{ATTR_SOFTWARE: provenance.get("software", "")}):
        if pending:
            await asyncio.gather(*(worker(chunk) for chunk in pending))

    duration = time.monotonic() - started
    return _consolidate(
        chunks,
        records_dir=records_dir,
        run_dir=run_dir,
        run_id=run_id,
        duration_seconds=duration,
        mined_now=len(pending),
        reused=reused,
        provenance=provenance,
    )


def _consolidate(
    chunks: list[Chunk],
    *,
    records_dir: Path,
    run_dir: Path,
    run_id: str,
    duration_seconds: float,
    mined_now: int,
    reused: int,
    provenance: dict[str, Any],
) -> dict[str, Any]:
    """Roll records up into atoms.jsonl, the ledger and summary.json."""
    atoms: list[EvidenceAtom] = []
    statuses: Counter[str] = Counter()
    skip_reasons: Counter[str] = Counter()
    errors: list[dict[str, str]] = []

    for chunk in chunks:
        path = records_dir / record_filename(chunk.chunk_id)
        if not path.is_file():
            statuses["missing"] += 1
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        statuses[str(record.get("status") or "unknown")] += 1
        if record.get("status") == "error":
            errors.append({"chunk_id": chunk.chunk_id, "error": str(record.get("error") or "")})
        if record.get("status") == "skipped":
            skip_reasons[str(record.get("skip_reason") or "")[:80]] += 1
        for payload in record.get("atoms") or []:
            atoms.append(EvidenceAtom.model_validate(payload))

    with (run_dir / "atoms.jsonl").open("w", encoding="utf-8") as handle:
        for atom in atoms:
            handle.write(json.dumps(atom.model_dump(), ensure_ascii=False) + "\n")

    ledger = CoverageLedger(run_id=run_id)
    ledger.register(atoms)
    ledger.save(run_dir / "ledger.json")

    chunks_with_atoms = len({atom.chunk_id for atom in atoms})
    summary = {
        "schema": "zhiman.foundry-mine/v1",
        "run_id": run_id,
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "provenance": provenance,
        "chunks_total": len(chunks),
        "chunks_mined_this_run": mined_now,
        "chunks_reused_from_resume": reused,
        "chunk_statuses": dict(sorted(statuses.items())),
        "chunks_with_atoms": chunks_with_atoms,
        "atoms_total": len(atoms),
        # The number that decides whether atom-level coverage is worth scaling:
        # how much task-bearing evidence one chunk actually holds.
        "atoms_per_mined_chunk": (len(atoms) / chunks_with_atoms) if chunks_with_atoms else 0.0,
        "by_kind": dict(sorted(Counter(atom.kind for atom in atoms).items())),
        "by_verifiability": dict(sorted(Counter(atom.verifiability for atom in atoms).items())),
        "by_route_affinity": dict(sorted(Counter(atom.route_affinity for atom in atoms).items())),
        "pitfall_atoms": sum(1 for atom in atoms if atom.pitfall),
        "ledger_metrics": ledger.metrics(),
        "top_skip_reasons": dict(skip_reasons.most_common(10)),
        "errors": errors[:20],
        "error_count": len(errors),
        "duration_seconds": round(duration_seconds, 1),
        "chunks_per_minute": round(mined_now / (duration_seconds / 60), 2) if duration_seconds > 0 else 0.0,
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary
