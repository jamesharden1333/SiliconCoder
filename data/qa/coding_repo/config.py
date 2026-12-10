"""Small, explicit defaults for the coding-repo branch.

Generation and review prompts remain in their existing modules. This file only
centralizes endpoint/model/concurrency defaults used by the thin entrypoint.
"""

from __future__ import annotations

CODING_REPO_VERSION = "coding-repo-20260912"
DEFAULTS = {
    "generation_model": "kimi-k3",
    "review_model": "Qwen/Qwen3.8-27B",
    "qwen_temperature": 1.0,
    "qwen_top_p": 0.95,
    "qwen_top_k": 20,
    "qwen_min_p": 0.0,
    "qwen_presence_penalty": 0.0,
    "qwen_repetition_penalty": 1.0,
    "qwen_enable_thinking": True,
    "review_workers": 200,
    "stream_poll_seconds": 15.0,
    "retry_attempts": 3,
}
