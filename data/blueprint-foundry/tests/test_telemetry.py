"""Tracing is the platform's reason to exist, so it is asserted, not assumed.

These tests install a tracer provider and instrument every agent, so each one
tears its own instrumentation down again.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from foundry.agents.miner import build_miner_agent, mine_chunk
from foundry.contracts.atoms import Chunk
from foundry.settings import FoundrySettings
from foundry.telemetry import (
    ATTR_AGENT_ROLE,
    ATTR_ATOM_COUNT,
    ATTR_CHUNK_ID,
    ATTR_OUTCOME,
    ATTR_SKIP_REASON,
    ATTR_STAGE,
    TelemetryConfig,
    setup_telemetry,
    shutdown_telemetry,
    stage_span,
)

ATOM = {
    "kind": "option",
    "text": "--std defaults to 93",
    "evidence_quote": "the default is 93",
    "verifiability": "compile_judgable",
    "route_affinity": "ghdl-vunit",
    "pitfall": False,
}


def _model(payload: dict) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, json.dumps(payload))]
        )

    return FunctionModel(respond)


@contextmanager
def traced(run_dir: Path) -> Iterator[None]:
    run_dir.mkdir(parents=True, exist_ok=True)
    setup_telemetry(TelemetryConfig(run_id=run_dir.name, run_dir=run_dir))
    try:
        yield
    finally:
        shutdown_telemetry()
        Agent.instrument_all(False)


def read_spans(run_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (run_dir / "spans.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def test_spans_carry_business_attributes_and_nest(
    tmp_path, settings: FoundrySettings, chunk: Chunk
):
    run_dir = tmp_path / "trace-run"
    with traced(run_dir):
        with stage_span("mine", software="ghdl"):
            agent = build_miner_agent(settings)
            with agent.override(model=_model({"atoms": [ATOM]})):
                await mine_chunk(agent, chunk)
            agent2 = build_miner_agent(settings)
            with agent2.override(model=_model({"atoms": [], "skip_reason": "安装说明"})):
                await mine_chunk(agent2, chunk)

    rows = read_spans(run_dir)
    by_name = {row["name"] for row in rows}
    assert "foundry.stage.mine" in by_name
    stage = next(row for row in rows if row["name"] == "foundry.stage.mine")
    assert stage["attributes"][ATTR_STAGE] == "mine"

    miner_spans = [row for row in rows if row["name"] == "foundry.agent.miner"]
    assert len(miner_spans) == 2
    assert all(row["parent_span_id"] == stage["span_id"] for row in miner_spans)

    ok = next(row for row in miner_spans if row["attributes"][ATTR_OUTCOME] == "ok")
    assert ok["attributes"][ATTR_AGENT_ROLE] == "miner"
    assert ok["attributes"][ATTR_CHUNK_ID] == chunk.chunk_id
    assert ok["attributes"][ATTR_ATOM_COUNT] == 1
    assert ok["duration_ms"] is not None

    # A skip is a successful call with an empty result; it must stay
    # distinguishable from an endpoint failure.
    skip = next(row for row in miner_spans if row["attributes"][ATTR_OUTCOME] == "skip")
    assert skip["status"] != "ERROR"
    assert skip["attributes"][ATTR_SKIP_REASON] == "安装说明"

    # Pydantic AI's own agent/model spans must land under the miner span,
    # otherwise latency and token spend cannot be attributed to a chunk.
    nested = [row for row in rows if row["parent_span_id"] == ok["span_id"]]
    assert nested, "instrument_all did not nest the agent run under foundry.agent.miner"
    assert all(row["trace_id"] == ok["trace_id"] for row in nested)


async def test_failed_call_is_marked_error(tmp_path, settings: FoundrySettings, chunk: Chunk):
    def explode(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("endpoint refused the connection")

    run_dir = tmp_path / "error-run"
    with traced(run_dir):
        agent = build_miner_agent(settings)
        with agent.override(model=FunctionModel(explode)):
            try:
                await mine_chunk(agent, chunk)
            except RuntimeError:
                pass

    span = next(row for row in read_spans(run_dir) if row["name"] == "foundry.agent.miner")
    assert span["attributes"][ATTR_OUTCOME] == "error"
    assert span["status"] == "ERROR"
    assert any(event["name"] == "exception" for event in span["events"])


async def test_second_run_in_the_same_process_gets_its_own_span_file(
    tmp_path, settings: FoundrySettings, chunk: Chunk
):
    first, second = tmp_path / "run-a", tmp_path / "run-b"
    for run_dir in (first, second):
        with traced(run_dir):
            agent = build_miner_agent(settings)
            with agent.override(model=_model({"atoms": [ATOM]})):
                await mine_chunk(agent, chunk)

    assert len(read_spans(first)) > 0
    assert len(read_spans(second)) > 0, "the second run's spans went to the first run's file"


async def test_content_is_not_traced_by_default(
    tmp_path, settings: FoundrySettings, chunk: Chunk
):
    run_dir = tmp_path / "no-content"
    with traced(run_dir):
        agent = build_miner_agent(settings)
        with agent.override(model=_model({"atoms": [ATOM]})):
            await mine_chunk(agent, chunk)

    raw = (run_dir / "spans.jsonl").read_text(encoding="utf-8")
    assert "cannot find design unit" not in raw, "guide text leaked into spans"
    assert "证据抽取器" not in raw, "instructions leaked into spans"
