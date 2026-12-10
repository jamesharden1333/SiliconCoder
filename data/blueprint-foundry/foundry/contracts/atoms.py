"""L0 evidence contracts: guide chunks in, mined evidence atoms out.

An *atom* is the smallest piece of a User Guide chunk that can carry a task
requirement on its own: one option, one API, one semantic rule, one failure
mode, one artifact, one workflow step, one boundary condition.

Coverage is accounted at atom granularity rather than chunk granularity. A
chunk holding five options and three failure modes is not "covered" by one
task built from it.
"""

from __future__ import annotations

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, Field

# Kinds are deliberately closed. A free-text kind would make the coverage
# ledger unaggregatable.
AtomKind = Literal[
    "option",
    "api",
    "semantic_rule",
    "failure_mode",
    "artifact",
    "workflow_step",
    "boundary",
]

# How a requirement built on this atom could be judged by a validator. Atoms
# marked ``unjudgable`` are recorded for accounting but never composed into
# jobs — that is what stops the pipeline from discovering un-verifiable tasks
# only after generation has already been paid for.
Verifiability = Literal[
    "compile_judgable",
    "run_judgable",
    "static_judgable",
    "unjudgable",
]

# Existing validator routes in software-validation / configs/code_validation.json.
# ``none`` means the atom carries no route affinity of its own.
RouteAffinity = Literal[
    "yosys",
    "yosys-script",
    "verilator",
    "ghdl-vunit",
    "klayout-runset",
    "none",
]

_WHITESPACE = re.compile(r"\s+")


class Chunk(BaseModel):
    """One record of ``dataset/user_guide_chunks/<sw>_guide_chunks.jsonl``."""

    chunk_id: str
    chunk_sequence: int
    software: str
    page: str
    section_path: list[str] = Field(default_factory=list)
    content: str
    content_chars: int = 0


class MinedAtom(BaseModel):
    """One atom as returned by the miner agent.

    Carries no identity: ``atom_id`` is derived deterministically downstream so
    that re-mining the same chunk yields the same ids and the coverage ledger
    stays comparable across runs.
    """

    kind: AtomKind
    text: str = Field(
        description="Self-contained statement of the single fact, in the guide's own terms."
    )
    evidence_quote: str = Field(
        description="Verbatim span copied from the chunk that supports this atom."
    )
    verifiability: Verifiability
    route_affinity: RouteAffinity = "none"
    pitfall: bool = Field(
        default=False,
        description="True when the atom describes an error, constraint violation or easily-missed requirement.",
    )


class MinerOutput(BaseModel):
    """Agent output contract for L0.

    An empty ``atoms`` list is a legitimate answer: release notes, install
    instructions and prose-only pages carry no task-bearing evidence. Forcing a
    quota here is how a pipeline ends up fabricating requirements.
    """

    atoms: list[MinedAtom] = Field(default_factory=list)
    skip_reason: str = Field(
        default="",
        description="Why the chunk yielded nothing. Required when atoms is empty.",
    )


class EvidenceAtom(MinedAtom):
    """A mined atom bound to its source chunk with a deterministic identity."""

    atom_id: str
    chunk_id: str
    software: str
    page: str
    section_path: list[str] = Field(default_factory=list)


def atom_identity(chunk_id: str, kind: str, text: str) -> str:
    """Stable atom id.

    Keyed on (chunk, kind, normalized text) so that whitespace and casing drift
    between mining runs does not fork the identity. Model-generated ids were
    rejected on purpose: they are neither stable nor collision-free.
    """
    normalized = _WHITESPACE.sub(" ", text).strip().casefold()
    digest = hashlib.sha256(
        f"{chunk_id}\x00{kind}\x00{normalized}".encode()
    ).hexdigest()
    return f"atom::{digest[:16]}"


def bind_atoms(chunk: Chunk, output: MinerOutput) -> list[EvidenceAtom]:
    """Attach identity and provenance, dropping within-chunk duplicates."""
    bound: list[EvidenceAtom] = []
    seen: set[str] = set()
    for atom in output.atoms:
        atom_id = atom_identity(chunk.chunk_id, atom.kind, atom.text)
        if atom_id in seen:
            continue
        seen.add(atom_id)
        bound.append(
            EvidenceAtom(
                **atom.model_dump(),
                atom_id=atom_id,
                chunk_id=chunk.chunk_id,
                software=chunk.software,
                page=chunk.page,
                section_path=list(chunk.section_path),
            )
        )
    return bound
