from __future__ import annotations

import pytest

from foundry.contracts.atoms import (
    Chunk,
    EvidenceAtom,
    MinedAtom,
    MinerOutput,
    atom_identity,
    bind_atoms,
)
from foundry.contracts.ledger import CoverageLedger


def _atom(**overrides) -> MinedAtom:
    payload = {
        "kind": "option",
        "text": "--std=STD selects the VHDL standard",
        "evidence_quote": "The --std=STD option selects the VHDL standard.",
        "verifiability": "compile_judgable",
        "route_affinity": "ghdl-vunit",
    }
    payload.update(overrides)
    return MinedAtom.model_validate(payload)


def _evidence(**overrides) -> EvidenceAtom:
    mined = _atom(**overrides)
    return EvidenceAtom(
        **mined.model_dump(),
        atom_id=atom_identity("chunk::1", mined.kind, mined.text),
        chunk_id="chunk::1",
        software="ghdl",
        page="ghdl/analysis.html",
    )


def test_atom_identity_ignores_whitespace_and_case():
    assert atom_identity("c", "option", "--std  selects\nthe standard") == atom_identity(
        "c", "option", "--STD selects the standard"
    )


def test_atom_identity_separates_kind_and_chunk():
    assert atom_identity("c1", "option", "x") != atom_identity("c2", "option", "x")
    assert atom_identity("c1", "option", "x") != atom_identity("c1", "api", "x")


def test_bind_atoms_drops_within_chunk_duplicates(chunk: Chunk):
    output = MinerOutput(atoms=[_atom(), _atom(text="--std=STD  selects the VHDL   standard")])
    bound = bind_atoms(chunk, output)
    assert len(bound) == 1
    assert bound[0].chunk_id == chunk.chunk_id
    assert bound[0].section_path == chunk.section_path


def test_ledger_registration_is_idempotent():
    ledger = CoverageLedger(run_id="t")
    atoms = [_evidence()]
    assert ledger.register(atoms) == 1
    assert ledger.register(atoms) == 0
    assert ledger.metrics()["atoms_total"] == 1


def test_unjudgable_atoms_are_unusable_and_excluded_from_coverage_rate():
    ledger = CoverageLedger(run_id="t")
    ledger.register(
        [
            _evidence(),
            _evidence(text="how to build GHDL from source", verifiability="unjudgable"),
        ]
    )
    metrics = ledger.metrics()
    assert metrics["by_state"] == {"unusable": 1, "uncovered": 1}
    assert metrics["composable_atoms"] == 1

    usable = next(e for e in ledger.entries.values() if e.state == "uncovered")
    ledger.mark_covered(usable.atom_id, "task-1")
    # 1/1, not 1/2: the prose atom was never composable.
    assert ledger.metrics()["coverage_rate"] == 1.0

    unusable = next(e for e in ledger.entries.values() if e.state == "unusable")
    with pytest.raises(ValueError):
        ledger.mark_covered(unusable.atom_id, "task-2")


def test_blocked_does_not_downgrade_covered():
    ledger = CoverageLedger(run_id="t")
    ledger.register([_evidence()])
    atom_id = next(iter(ledger.entries))
    ledger.mark_covered(atom_id, "task-1")
    ledger.mark_blocked(atom_id, "no route")
    assert ledger.entries[atom_id].state == "covered"


def test_ledger_round_trips(tmp_path):
    ledger = CoverageLedger(run_id="t")
    ledger.register([_evidence()])
    path = tmp_path / "ledger.json"
    ledger.save(path)
    assert CoverageLedger.load(path).entries == ledger.entries
