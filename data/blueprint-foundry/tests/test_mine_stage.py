"""Run-artifact and resume behaviour of the L0 stage."""

from __future__ import annotations

import json

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from foundry.agents.miner import build_miner_agent
from foundry.cli import _guard_output_dir
from foundry.contracts.atoms import Chunk
from foundry.settings import FoundrySettings
from foundry.stages.mine import record_filename, run_mining

PAYLOAD = {
    "atoms": [
        {
            "kind": "option",
            "text": "--std defaults to 93",
            "evidence_quote": "the default is 93",
            "verifiability": "compile_judgable",
            "route_affinity": "ghdl-vunit",
            "pitfall": False,
        },
        {
            "kind": "failure_mode",
            "text": "missing design unit aborts analysis with a non-zero status",
            "evidence_quote": '"error: cannot find design unit"',
            "verifiability": "run_judgable",
            "route_affinity": "ghdl-vunit",
            "pitfall": True,
        },
    ]
}


def _model(calls: list[str]) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append("call")
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, json.dumps(PAYLOAD))]
        )

    return FunctionModel(respond)


def _chunks(base: Chunk, count: int) -> list[Chunk]:
    """Distinct chunks. The content marker is what lets a test target one of
    them: the miner prompt carries software/page/section but not chunk_id."""
    return [
        base.model_copy(
            update={
                "chunk_id": f"{base.chunk_id}::{i}",
                "chunk_sequence": i,
                "content": f"{base.content}Marker line {i}.\n",
            }
        )
        for i in range(count)
    ]


def test_record_filename_is_safe_and_distinct():
    a = record_filename("guide::ghdl/a.html#1")
    b = record_filename("guide::ghdl/a.html#2")
    assert a != b
    assert not set(a) & set('/\\:*?"<>|')


async def test_run_writes_artifacts_and_resumes(
    settings: FoundrySettings, chunk: Chunk, tmp_path
):
    calls: list[str] = []
    agent = build_miner_agent(settings)
    chunks = _chunks(chunk, 3)
    run_dir = tmp_path / "ghdl-mine-test"

    with agent.override(model=_model(calls)):
        summary = await run_mining(
            agent,
            chunks,
            run_dir=run_dir,
            run_id=run_dir.name,
            concurrency=3,
            resume=False,
            provenance={"software": "ghdl"},
        )

    assert len(calls) == 3
    assert summary["atoms_total"] == 6
    assert summary["chunk_statuses"] == {"mined": 3}
    assert summary["pitfall_atoms"] == 3
    assert summary["by_verifiability"] == {"compile_judgable": 3, "run_judgable": 3}
    assert summary["ledger_metrics"]["composable_atoms"] == 6

    atoms = [
        json.loads(line)
        for line in (run_dir / "atoms.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(atoms) == 6
    assert len({atom["atom_id"] for atom in atoms}) == 6
    assert json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["run_id"] == run_dir.name
    assert len(list((run_dir / "records").glob("*.json"))) == 3

    # Resuming must not re-bill completed chunks, and must reproduce the rollup.
    calls.clear()
    with agent.override(model=_model(calls)):
        again = await run_mining(
            agent,
            chunks,
            run_dir=run_dir,
            run_id=run_dir.name,
            concurrency=3,
            resume=True,
            provenance={"software": "ghdl"},
        )
    assert calls == []
    assert again["chunks_reused_from_resume"] == 3
    assert again["atoms_total"] == 6


async def test_one_failing_chunk_does_not_kill_the_batch(
    settings: FoundrySettings, chunk: Chunk, tmp_path
):
    chunks = _chunks(chunk, 3)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        text = str(messages[-1].parts[-1].content)
        if "Marker line 1." in text:
            raise RuntimeError("endpoint refused the connection")
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, json.dumps(PAYLOAD))]
        )

    agent = build_miner_agent(settings)
    run_dir = tmp_path / "partial"
    with agent.override(model=FunctionModel(respond)):
        summary = await run_mining(
            agent,
            chunks,
            run_dir=run_dir,
            run_id=run_dir.name,
            concurrency=2,
            resume=False,
            provenance={"software": "ghdl"},
        )

    assert summary["chunk_statuses"] == {"error": 1, "mined": 2}
    assert summary["error_count"] == 1
    assert summary["atoms_total"] == 4

    # An error record is not terminal: resuming retries exactly that chunk.
    retried: list[str] = []
    agent2 = build_miner_agent(settings)
    with agent2.override(model=_model(retried)):
        second = await run_mining(
            agent2,
            chunks,
            run_dir=run_dir,
            run_id=run_dir.name,
            concurrency=2,
            resume=True,
            provenance={"software": "ghdl"},
        )
    assert len(retried) == 1
    assert second["chunk_statuses"] == {"mined": 3}
    assert second["atoms_total"] == 6


def test_output_dir_guard_refuses_silent_rerun(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "records").mkdir(parents=True)
    (run_dir / "records" / "a.json").write_text("{}", encoding="utf-8")

    with pytest.raises(SystemExit):
        _guard_output_dir(run_dir, resume=False)
    _guard_output_dir(run_dir, resume=True)
