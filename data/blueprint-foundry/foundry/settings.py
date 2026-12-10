"""Run configuration.

Model routing lives in ``configs/profiles.json``, not in Python. Endpoints and
credentials come from the environment: the self-hosted gateway's address has
changed repeatedly, and a hard-coded host in the repo is a stale fact waiting
to be reported as current.

Agent instructions are data too, in ``configs/prompts.json`` (override the path
with ``--prompt-file`` or ``FOUNDRY_PROMPT_FILE``). Each module keeps its text as
a fallback constant, and the SHA-256 of the text actually used is recorded in the
run summary -- a batch whose prompt is unknown cannot be audited.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILES = PROJECT_ROOT / "configs" / "profiles.json"
DEFAULT_PROMPTS = PROJECT_ROOT / "configs" / "prompts.json"
PROMPT_FILE_ENV = "FOUNDRY_PROMPT_FILE"
# File-level metadata, not prompts.
RESERVED_PROMPT_KEYS = frozenset({"schema"})


class ModelProfile(BaseModel):
    """Per-role model routing."""

    model: str
    api_key_env: str
    temperature: float = 0.2
    max_tokens: int = 6000
    # K3's sglang deployment reasons by default. See runtime.llm for why this
    # flag has to travel all the way into the request body.
    thinking: bool = False
    concurrency: int = 6
    attempts: int = 2


class FoundrySettings(BaseModel):
    base_url: str
    profiles: dict[str, ModelProfile] = Field(default_factory=dict)
    prompt_file: Path | None = None
    _prompts: dict[str, str] = PrivateAttr(default_factory=dict)
    _defaults: dict[str, str] = PrivateAttr(default_factory=dict)

    @classmethod
    def load(
        cls,
        path: Path | None = None,
        *,
        base_url: str | None = None,
        prompt_file: Path | str | None = None,
    ) -> "FoundrySettings":
        resolved = base_url or os.environ.get("FOUNDRY_BASE_URL", "").strip()
        if not resolved:
            raise SystemExit(
                "missing endpoint: set FOUNDRY_BASE_URL (or pass --base-url). "
                "Pull the current gateway address rather than reusing a documented one."
            )
        payload = json.loads((path or DEFAULT_PROFILES).read_text(encoding="utf-8"))
        prompts_path = cls._resolve_prompt_file(prompt_file)
        prompts: dict[str, str] = {}
        if prompts_path is not None:
            raw = json.loads(prompts_path.read_text(encoding="utf-8"))
            prompts = {
                key: value
                for key, value in raw.items()
                if isinstance(value, str)
                and not key.startswith("_")
                and key not in RESERVED_PROMPT_KEYS
            }
        settings = cls(
            base_url=resolved,
            profiles={
                name: ModelProfile.model_validate(value)
                for name, value in (payload.get("profiles") or {}).items()
            },
            prompt_file=prompts_path,
        )
        settings._prompts = prompts
        return settings

    @staticmethod
    def _resolve_prompt_file(prompt_file: Path | str | None) -> Path | None:
        explicit = str(prompt_file or os.environ.get(PROMPT_FILE_ENV, "")).strip()
        if explicit:
            path = Path(explicit)
            if not path.is_file():
                raise SystemExit(f"prompt file not found: {path}")
            return path.resolve()
        return DEFAULT_PROMPTS if DEFAULT_PROMPTS.is_file() else None

    def register_default(self, key: str, text: str) -> None:
        """Record the module constant a role falls back to, for the run snapshot."""
        self._defaults[key] = text

    def instructions(self, key: str, default: str) -> str:
        # Remembering the fallback is what lets the run snapshot name the text
        # that actually ran when no prompt file supplied this key.
        self.register_default(key, default)
        return self._prompts.get(key, default)

    def prompt_sha256(self, key: str, default: str) -> str:
        return hashlib.sha256(self.instructions(key, default).encode("utf-8")).hexdigest()

    def prompt_digest(self) -> dict[str, Any]:
        """Hash + length per prompt key. The text itself goes in the run directory."""
        return {
            key: {
                "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                "chars": len(value),
                "source": "prompt_file" if key in self._prompts else "module_constant",
            }
            for key, value in sorted(self._effective().items())
        }

    def effective_prompts(self) -> dict[str, str]:
        return dict(sorted(self._effective().items()))

    def _effective(self) -> dict[str, str]:
        merged = dict(self._defaults)
        merged.update(self._prompts)
        return merged

    def profile(self, role: str) -> ModelProfile:
        try:
            return self.profiles[role]
        except KeyError:
            raise SystemExit(f"no profile for role {role!r} in configs/profiles.json") from None

    def api_key(self, profile: ModelProfile) -> str:
        key = os.environ.get(profile.api_key_env, "").strip()
        if not key:
            raise SystemExit(f"missing API key in env {profile.api_key_env}")
        return key
