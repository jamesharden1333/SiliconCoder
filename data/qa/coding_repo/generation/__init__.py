"""K3 authoring prompts and review-feedback normalization for coding QA."""

from .prompts import (
    K3_FIRST_PASS_PROMPT,
    K3_REWRITE_PROMPT,
    REVIEW_SCOPES,
    build_first_pass_prompt,
    build_rewrite_feedback,
    build_rewrite_prompt,
    declared_target_names,
    target_identity_errors,
)

__all__ = [
    "K3_FIRST_PASS_PROMPT",
    "K3_REWRITE_PROMPT",
    "REVIEW_SCOPES",
    "build_first_pass_prompt",
    "build_rewrite_feedback",
    "build_rewrite_prompt",
    "declared_target_names",
    "target_identity_errors",
]
