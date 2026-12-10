from __future__ import annotations

import http.client

import json

import os

import re

import urllib.error

import urllib.request

from pathlib import Path

from typing import Any

class ProviderError(RuntimeError):
    pass

def redact(text: str) -> str:
    return re.sub(r"sk-[A-Za-z0-9_.-]+", "[REDACTED]", text)

def post_responses_stream(config: dict[str, Any], body: dict[str, Any], events_path: Path) -> dict[str, Any]:
    """Receive Sol's terminal Responses object without buffering the entire request upstream."""
    key = os.environ.get(config["api_key_env"])
    if not key:
        raise ProviderError(f"Missing credential environment variable: {config['api_key_env']}")
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if config.get("user_agent"):
        headers["User-Agent"] = config["user_agent"]
    request = urllib.request.Request(config["base_url"].rstrip("/") + "/responses",
        headers=headers, data=json.dumps({**body, "stream": True}, ensure_ascii=False).encode("utf-8"), method="POST")
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=config.get("timeout_seconds", 900)) as response, events_path.open("xb") as events:
            for line in response:
                total += len(line)
                if total > 32 * 1024 * 1024:
                    raise ProviderError("Judge event stream exceeded 32 MiB")
                events.write(line)
                events.flush()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    break
                event = json.loads(data)
                if event.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
                    value = event.get("response")
                    if not isinstance(value, dict):
                        raise ProviderError("Judge terminal event has no response object")
                    return value
                if event.get("type") == "error" or event.get("error"):
                    raise ProviderError("Judge provider emitted an error event")
        raise ProviderError("Judge stream ended without a terminal response")
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode(errors="replace").replace(key, "[REDACTED]")
        raise ProviderError(f"HTTP {exc.code}: {redact(detail)}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ProviderError(redact(str(exc).replace(key, "[REDACTED]"))) from None

def judge_text(response: dict[str, Any], accepted_models: list[str]) -> dict[str, Any]:
    if response.get("model") not in accepted_models:
        raise ProviderError(f"Unexpected Judge model: {response.get('model')!r}")
    if response.get("status") != "completed":
        raise ProviderError(f"Judge response incomplete: {response.get('status')!r}")
    chunks = [c["text"] for item in response.get("output", []) if item.get("type") == "message"
              for c in item.get("content", []) if c.get("type") == "output_text"]
    if not chunks and isinstance(response.get("output_text"), str):
        chunks = [response["output_text"]]
    try:
        value = json.loads("".join(chunks))
    except ValueError as exc:
        raise ProviderError("Judge output is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ProviderError("Judge output is not an object")
    return value
