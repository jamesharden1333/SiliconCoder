"""Model construction for the self-hosted OpenAI-compatible gateway.

The one non-obvious thing in this module is ``chat_template_kwargs``.

The self-hosted sglang deployment of K3 only really disables reasoning when
``chat_template_kwargs: {"thinking": false}`` is present in the request body.
A dashscope-style top-level ``thinking`` field is silently ignored, and the
reasoning tokens then eat the ``max_tokens`` budget — which surfaces as
truncated or empty ``content`` rather than as an error. Every request therefore
carries the flag explicitly, including when reasoning is wanted, so the
intent is always visible in the body instead of relying on a server default.
"""

from __future__ import annotations

import httpx2
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider

from foundry.runtime.compat import SglangCompatTransport
from foundry.settings import FoundrySettings, ModelProfile

# Chunk mining is long-tail: a dense page can take minutes. The SDK default of
# 10 minutes is kept, but connection reuse is raised so a wide fan-out does not
# serialize behind the default pool of 10.
_LIMITS = httpx2.Limits(max_connections=64, max_keepalive_connections=32)


def build_http_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=SglangCompatTransport(), limits=_LIMITS)


def build_model(settings: FoundrySettings, profile: ModelProfile) -> OpenAIChatModel:
    return OpenAIChatModel(
        profile.model,
        provider=OpenAIProvider(
            base_url=settings.base_url,
            api_key=settings.api_key(profile),
            http_client=build_http_client(),
        ),
    )


def build_model_settings(profile: ModelProfile) -> OpenAIChatModelSettings:
    return OpenAIChatModelSettings(
        temperature=profile.temperature,
        max_tokens=profile.max_tokens,
        extra_body={"chat_template_kwargs": {"thinking": profile.thinking}},
    )
