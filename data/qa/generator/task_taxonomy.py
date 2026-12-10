"""Canonical repo-coding task taxonomy and legacy Blueprint mappings.

The guide Blueprint pipeline historically used six native types.  Repo-coding
QA uses four canonical types; this module keeps both names explicit so old
records remain traceable while new planning and output can use the canonical
taxonomy.
"""
from __future__ import annotations

NATIVE_TASK_TYPES = frozenset({
    "atomic_coding",
    "parameterized_code_generation",
    "code_completion",
    "debugging_code_repair",
    "workflow_coding",
    "multi_skill_composition",
})

CANONICAL_TASK_TYPES = frozenset({
    "module_implementation",
    "feature_implementation",
    "code_completion",
    "debug",
})

# The mapping is intentionally many-to-one.  The native type is retained in
# ``native_task_type`` whenever a record crosses the compatibility boundary.
NATIVE_TO_CANONICAL = {
    "atomic_coding": "module_implementation",
    "parameterized_code_generation": "module_implementation",
    "code_completion": "code_completion",
    "debugging_code_repair": "debug",
    "workflow_coding": "feature_implementation",
    "multi_skill_composition": "feature_implementation",
}
CANONICAL_TO_NATIVE_DEFAULT = {
    "module_implementation": "parameterized_code_generation",
    "code_completion": "code_completion",
    "debug": "debugging_code_repair",
    "feature_implementation": "multi_skill_composition",
}
ALL_TASK_TYPES = frozenset(NATIVE_TO_CANONICAL) | CANONICAL_TASK_TYPES

def canonical_task_type(value: str) -> str:
    value = str(value or "").strip()
    if value in CANONICAL_TASK_TYPES:
        return value
    return NATIVE_TO_CANONICAL.get(value, value)

def native_task_type(value: str) -> str:
    value = str(value or "").strip()
    if value in NATIVE_TASK_TYPES:
        return value
    return CANONICAL_TO_NATIVE_DEFAULT.get(value, value)

def is_canonical(value: str) -> bool:
    return str(value or "").strip() in CANONICAL_TASK_TYPES
