"""Quarantine for gateway responses that are not OpenAI-conformant.

The self-hosted sglang deployment appends a server-side ``metadata`` object to
every chat completion::

    "metadata": {
      "weight_version": "default",
      "weight_versions": [{"version": "default", "start": 0, "end": 8}]
    }

OpenAI's schema types ``ChatCompletion.metadata`` as ``Dict[str, str]``, and
Pydantic AI validates the response in full, so ``weight_versions`` being a list
makes *every* call fail with ``UnexpectedModelBehavior`` — no request gets
through, and the failure looks like a model problem rather than a schema
mismatch.

The repair happens at the transport boundary rather than by subclassing the
model: ``_process_response`` and ``_validate_completion`` are private and would
break on upgrade, while a transport wrapper is public API on both sides. The
non-conformant values are JSON-encoded rather than dropped, so the served
weight version stays visible instead of being silently discarded.
"""

from __future__ import annotations

import json

import httpx2

_JSON_CONTENT_TYPE = "application/json"
# Recomputed by httpx from the new body; forwarding the originals would
# describe the pre-repair bytes.
_DROPPED_HEADERS = {b"content-length", b"content-encoding"}


def repair_body(raw: bytes) -> bytes:
    """Coerce a non-conformant top-level ``metadata`` object into str values."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(payload, dict) or "metadata" not in payload:
        return raw

    metadata = payload["metadata"]
    if metadata is None:
        return raw
    if not isinstance(metadata, dict):
        payload["metadata"] = {"value": json.dumps(metadata, ensure_ascii=False)}
        return json.dumps(payload, ensure_ascii=False).encode()

    coerced = {
        str(key): value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for key, value in metadata.items()
    }
    if coerced == metadata:
        return raw
    payload["metadata"] = coerced
    return json.dumps(payload, ensure_ascii=False).encode()


class SglangCompatTransport(httpx2.AsyncBaseTransport):
    """Wrap a transport and repair JSON chat-completion bodies in flight."""

    def __init__(self, inner: httpx2.AsyncBaseTransport | None = None) -> None:
        self._inner = inner if inner is not None else httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        # Streamed responses (SSE) are passed through untouched: buffering them
        # here would defeat streaming and the quirk only affects the final
        # non-streamed JSON body.
        if _JSON_CONTENT_TYPE not in response.headers.get("content-type", ""):
            return response

        raw = await response.aread()
        await response.aclose()
        repaired = repair_body(raw)
        if repaired is raw:
            headers = response.headers
        else:
            headers = [
                (key, value)
                for key, value in response.headers.raw
                if key.lower() not in _DROPPED_HEADERS
            ]
        return httpx2.Response(
            response.status_code,
            headers=headers,
            content=repaired,
            request=request,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()
