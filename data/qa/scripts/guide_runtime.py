"""Shared model and endpoint handling for the guide-native pipeline."""

from __future__ import annotations

from urllib.parse import urlparse, urlunparse


DEFAULT_SELF_HOSTED_API_ROOT = "http://localhost:8000/v1"


def model_family(model: str) -> str:
    normalized = model.casefold()
    if "qwen" in normalized:
        return "qwen"
    if "kimi" in normalized or normalized in {"k3", "kimi-k3"}:
        return "kimi"
    return "openai"


def resolve_chat_base_url(base_url: str, model: str) -> str:
    """Resolve a gateway root to the model-specific OpenAI-compatible API."""
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("base_url must be non-empty")
    parsed = urlparse(value)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1") or path == "/v1":
        return value
    suffix = "/v1"
    resolved_path = (path + suffix) if path else suffix
    return urlunparse(parsed._replace(path=resolved_path))


def chat_call_options(model: str, *, thinking: bool) -> dict:
    """Return the chat-template controls used by the self-hosted models."""
    family = model_family(model)
    if family == "kimi":
        template = {"thinking": thinking}
    elif family == "qwen":
        template = {"enable_thinking": thinking}
    else:
        return {"thinking_enabled": thinking}
    return {
        "thinking_enabled": thinking,
        "include_thinking_control": False,
        "provider_extra_body": {"chat_template_kwargs": template},
    }
