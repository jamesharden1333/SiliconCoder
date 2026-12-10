"""The sglang metadata quirk broke 24/24 calls on the first live run, so the
repair is pinned by tests against the response body that was actually observed.
"""

from __future__ import annotations

import json

import httpx2

from foundry.runtime.compat import SglangCompatTransport, repair_body

# Captured from http://<gateway>/v1/chat/completions on 2026-09-18.
OBSERVED = {
    "id": "2e3925545f90426d8587412da24e9080",
    "object": "chat.completion",
    "created": 1789714782,
    "model": "kimi-k3",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
            "matched_stop": 163586,
        }
    ],
    "usage": {"prompt_tokens": 25, "total_tokens": 33, "completion_tokens": 8},
    "metadata": {
        "weight_version": "default",
        "weight_versions": [{"version": "default", "start": 0, "end": 8}],
    },
}


def test_observed_body_becomes_schema_valid():
    fixed = json.loads(repair_body(json.dumps(OBSERVED).encode()))
    metadata = fixed["metadata"]
    assert all(isinstance(value, str) for value in metadata.values())
    # The served weight version is provenance, so it is encoded, not dropped.
    assert metadata["weight_version"] == "default"
    assert json.loads(metadata["weight_versions"])[0]["end"] == 8
    # Nothing outside metadata may be touched.
    assert fixed["choices"] == OBSERVED["choices"]
    assert fixed["usage"] == OBSERVED["usage"]


def test_conformant_body_is_returned_unchanged():
    raw = json.dumps({"id": "x", "metadata": {"a": "b"}}).encode()
    assert repair_body(raw) is raw
    raw = json.dumps({"id": "x"}).encode()
    assert repair_body(raw) is raw


def test_non_json_and_non_dict_bodies_survive():
    assert repair_body(b"not json at all") == b"not json at all"
    assert repair_body(b"[1, 2, 3]") == b"[1, 2, 3]"
    assert json.loads(repair_body(json.dumps({"metadata": ["a"]}).encode()))["metadata"] == {
        "value": '["a"]'
    }
    assert repair_body(json.dumps({"metadata": None}).encode()) is not None


async def test_transport_repairs_and_keeps_content_length_consistent():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json=OBSERVED, headers={"x-request-id": "abc"}
        )

    transport = SglangCompatTransport(httpx2.MockTransport(handler))
    async with httpx2.AsyncClient(transport=transport) as client:
        response = await client.post("http://gateway.invalid/v1/chat/completions")

    body = response.content
    assert int(response.headers["content-length"]) == len(body)
    assert response.headers["x-request-id"] == "abc"
    assert isinstance(json.loads(body)["metadata"]["weight_versions"], str)


async def test_transport_passes_non_json_through():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="data: [DONE]\n", headers={"content-type": "text/event-stream"})

    transport = SglangCompatTransport(httpx2.MockTransport(handler))
    async with httpx2.AsyncClient(transport=transport) as client:
        response = await client.post("http://gateway.invalid/v1/chat/completions")

    assert response.text == "data: [DONE]\n"
