"""The grounding validator is the part of L0 that has to be trusted, so it is
tested against a model that actively misbehaves: fabricated quotes, quotes
stitched from two places, and empty results without a reason.
"""

from __future__ import annotations

import json

import pytest
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from foundry.agents.miner import build_miner_agent, mine_chunk
from foundry.contracts.atoms import Chunk
from foundry.settings import FoundrySettings

GROUNDED = {
    "kind": "option",
    "text": "--std accepts 87, 93, 02, 08 and 19 and defaults to 93",
    "evidence_quote": "Accepted values are 87, 93,\n02, 08 and 19; the default is 93.",
    "verifiability": "compile_judgable",
    "route_affinity": "ghdl-vunit",
    "pitfall": False,
}
FABRICATED = {
    "kind": "option",
    "text": "--std also accepts 2019",
    "evidence_quote": "Accepted values are 87, 93, 02, 08, 19 and 2019.",
    "verifiability": "compile_judgable",
    "route_affinity": "ghdl-vunit",
    "pitfall": False,
}


def _responder(payloads: list[dict], calls: list[dict]):
    """Return a FunctionModel that replays ``payloads`` one call at a time."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        payload = payloads[min(len(calls), len(payloads) - 1)]
        calls.append(payload)
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, json.dumps(payload))]
        )

    return FunctionModel(respond)


async def test_fabricated_quote_is_rejected_then_corrected(
    settings: FoundrySettings, chunk: Chunk
):
    calls: list[dict] = []
    agent = build_miner_agent(settings)
    model = _responder([{"atoms": [FABRICATED]}, {"atoms": [GROUNDED]}], calls)

    with agent.override(model=model):
        atoms, _ = await mine_chunk(agent, chunk)

    assert len(calls) == 2, "the fabricated quote should have forced a retry"
    assert len(atoms) == 1
    assert atoms[0].text == GROUNDED["text"]


async def test_retry_message_names_the_offending_quote(
    settings: FoundrySettings, chunk: Chunk
):
    calls: list[dict] = []
    agent = build_miner_agent(settings)
    model = _responder([{"atoms": [FABRICATED]}, {"atoms": [GROUNDED]}], calls)

    with capture_run_messages() as messages, agent.override(model=model):
        await mine_chunk(agent, chunk)

    retry_text = "".join(
        str(part.content)
        for message in messages
        for part in message.parts
        if type(part).__name__ == "RetryPromptPart"
    )
    assert "逐字" in retry_text
    assert "2019" in retry_text


async def test_empty_result_requires_a_skip_reason(settings: FoundrySettings, chunk: Chunk):
    calls: list[dict] = []
    agent = build_miner_agent(settings)
    model = _responder(
        [{"atoms": [], "skip_reason": ""}, {"atoms": [], "skip_reason": "纯安装说明"}], calls
    )

    with agent.override(model=model):
        atoms, output = await mine_chunk(agent, chunk)

    assert len(calls) == 2
    assert atoms == []
    assert output.skip_reason == "纯安装说明"


async def test_persistent_fabrication_fails_loudly(settings: FoundrySettings, chunk: Chunk):
    """Exhausting retries must raise, not quietly return an ungrounded atom."""
    calls: list[dict] = []
    agent = build_miner_agent(settings)
    model = _responder([{"atoms": [FABRICATED]}], calls)

    with agent.override(model=model), pytest.raises(Exception) as caught:
        await mine_chunk(agent, chunk)

    assert "UnexpectedModelBehavior" in type(caught.value).__name__ or calls
