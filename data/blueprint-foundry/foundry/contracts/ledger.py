"""L4 coverage ledger.

The ledger is the control loop's state. Every atom mined from a guide gets one
entry, and every downstream stage may only move an entry between states —
never delete one. That invariant is what makes "how much of this User Guide did
we actually turn into tasks, and why not the rest" an answerable question
instead of an estimate.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from foundry.contracts.atoms import EvidenceAtom

AtomState = Literal[
    # Mined, judgable, not yet consumed by an accepted blueprint.
    "uncovered",
    # At least one accepted blueprint draws an attested requirement from it.
    "covered",
    # Judgable in principle, but no validator route can currently host it.
    # These are the ones worth a new fixture — not silent losses.
    "blocked_by_route",
    # Mined as unjudgable: recorded for accounting, never composed.
    "unusable",
]


class LedgerEntry(BaseModel):
    atom_id: str
    chunk_id: str
    software: str
    kind: str
    route_affinity: str
    state: AtomState
    # task_ids of accepted blueprints whose attestation survived review.
    covered_by: list[str] = Field(default_factory=list)
    note: str = ""


class CoverageLedger(BaseModel):
    """Atom-level coverage account for one or more guides."""

    run_id: str = ""
    entries: dict[str, LedgerEntry] = Field(default_factory=dict)

    def register(self, atoms: list[EvidenceAtom]) -> int:
        """Add atoms that are not yet tracked. Returns the number added.

        Re-registering an existing atom is a no-op: mining is idempotent by
        atom identity, so a re-run must not reset coverage already earned.
        """
        added = 0
        for atom in atoms:
            if atom.atom_id in self.entries:
                continue
            self.entries[atom.atom_id] = LedgerEntry(
                atom_id=atom.atom_id,
                chunk_id=atom.chunk_id,
                software=atom.software,
                kind=atom.kind,
                route_affinity=atom.route_affinity,
                state="unusable" if atom.verifiability == "unjudgable" else "uncovered",
                note="" if atom.verifiability != "unjudgable" else "mined as unjudgable",
            )
            added += 1
        return added

    def mark_covered(self, atom_id: str, task_id: str) -> None:
        entry = self.entries.get(atom_id)
        if entry is None:
            raise KeyError(f"unknown atom {atom_id}")
        if entry.state == "unusable":
            raise ValueError(f"{atom_id} is unusable and cannot be covered")
        if task_id not in entry.covered_by:
            entry.covered_by.append(task_id)
        entry.state = "covered"

    def mark_blocked(self, atom_id: str, note: str) -> None:
        entry = self.entries.get(atom_id)
        if entry is None:
            raise KeyError(f"unknown atom {atom_id}")
        if entry.state == "covered":
            return
        entry.state = "blocked_by_route"
        entry.note = note

    def metrics(self) -> dict[str, object]:
        """Deterministic indicators the controller thresholds against."""
        states = Counter(entry.state for entry in self.entries.values())
        composable = states["uncovered"] + states["covered"] + states["blocked_by_route"]
        return {
            "atoms_total": len(self.entries),
            "by_state": dict(sorted(states.items())),
            "by_kind": dict(sorted(Counter(e.kind for e in self.entries.values()).items())),
            "by_route_affinity": dict(
                sorted(Counter(e.route_affinity for e in self.entries.values()).items())
            ),
            "by_software": dict(
                sorted(Counter(e.software for e in self.entries.values()).items())
            ),
            # Share of composable atoms actually turned into accepted tasks.
            # Denominator excludes unusable atoms so the rate is not flattered
            # by prose pages that were never composable to begin with.
            "coverage_rate": (states["covered"] / composable) if composable else 0.0,
            "composable_atoms": composable,
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.model_dump(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Path) -> CoverageLedger:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))
