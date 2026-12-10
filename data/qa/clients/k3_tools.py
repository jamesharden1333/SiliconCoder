"""Single-tool schemas for structured K3 outputs.

Blueprint planning uses one submit_task_blueprint tool whose input_schema is
the V2 Task Blueprint object. Do not split the blueprint across smaller tools.
"""
from __future__ import annotations

from typing import Any

from generator.task_taxonomy import ALL_TASK_TYPES

RELATIONS = [
    "prerequisite",
    "workflow_sequence",
    "producer_consumer",
    "shared_object",
    "debugging_dependency",
]
TASK_TYPES = sorted(ALL_TASK_TYPES)
SKILL_KEYS = {
    "node_id",
    "node_path",
    "processing_status",
    "coding_relevance",
    "can_generate_coding_qa",
    "filter_reason",
    "software",
    "version",
    "language",
    "skill",
    "commands",
    "options",
    "objects",
    "prerequisites",
    "operations",
    "common_errors",
    "source_chunks",
}

BLUEPRINT_KEYS = {
    "task_id",
    "node_ids",
    "task_type",
    "difficulty",
    "scenario",
    "required_capabilities",
    "required_commands",
    "required_solution_elements",
    "forbidden_assumptions",
    "source_chunks",
}
SCENARIO_KEYS = {
    "composition_mode",
    "context",
    "givens",
    "parameters",
    "goal",
    "constraints",
    "node_contributions",
    "node_relationships",
}


def submit_node_skill_tool(leaf: dict[str, Any]) -> dict[str, Any]:
    node_id = str(leaf["node_id"])
    path = [str(item) for item in (leaf.get("node_path") or [])]
    allowed_chunks = [str(item) for item in (leaf.get("allowed_chunks") or [])]
    return {
        "name": "submit_node_skill",
        "description": (
            "Submit exactly one V2 Skill Card for this leaf. "
            "Use only the supplied chunk bodies. Do not invent commands, "
            "options, versions, or chunk IDs. Do not write a question or answer."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": sorted(SKILL_KEYS),
            "properties": {
                "node_id": {"type": "string", "enum": [node_id]},
                "node_path": {
                    "type": "array",
                    "minItems": len(path),
                    "maxItems": len(path),
                    "items": {"type": "string", "enum": path} if path else {"type": "string"},
                },
                "processing_status": {"type": "string", "enum": ["completed", "insufficient_evidence"]},
                "coding_relevance": {"type": "number", "minimum": 0, "maximum": 1},
                "can_generate_coding_qa": {"type": "boolean"},
                "filter_reason": {"type": "string"},
                "software": {"type": "string", "enum": ["Yosys"]},
                "version": {"type": "string"},
                "language": {"type": "string"},
                "skill": {"type": "string"},
                "commands": {"type": "array", "items": {"type": "string"}},
                "options": {"type": "array", "items": {"type": "string"}},
                "objects": {"type": "array", "items": {"type": "string"}},
                "prerequisites": {"type": "array", "items": {"type": "string"}},
                "operations": {"type": "array", "items": {"type": "string"}},
                "common_errors": {"type": "array", "items": {"type": "string"}},
                "source_chunks": {
                    "type": "array",
                    "items": {"type": "string", "enum": allowed_chunks} if allowed_chunks else {"type": "string"},
                },
            },
        },
    }


def submit_task_blueprint_tool(seed: dict[str, Any]) -> dict[str, Any]:
    node_ids = [str(node_id) for node_id in seed["node_ids"]]
    multi = len(node_ids) > 1
    task_id = str(seed["task_id"])
    task_type = str(seed.get("task_type") or "")
    allowed_types = [task_type] if task_type in TASK_TYPES else list(TASK_TYPES)
    if multi:
        difficulties = ["D3", "D4"] if len(node_ids) >= 3 else ["D3"]
    else:
        difficulties = ["D1", "D2"]
    if seed.get("difficulty") in difficulties:
        difficulties = [str(seed["difficulty"])]
    return {
        "name": "submit_task_blueprint",
        "description": (
            "Submit exactly one V2 Task Blueprint. Schema is this tool's input_schema. "
            "Do not write a student question, answer, messages, or thinking_chain. "
            "Every listed node must have one irreplaceable contribution. "
            "Multi-node relationships must be connected and cite source_chunks from both ends."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": sorted(BLUEPRINT_KEYS),
            "properties": {
                "task_id": {"type": "string", "enum": [task_id]},
                "node_ids": {
                    "type": "array",
                    "minItems": len(node_ids),
                    "maxItems": len(node_ids),
                    "items": {"type": "string", "enum": node_ids},
                },
                "task_type": {"type": "string", "enum": allowed_types},
                "difficulty": {"type": "string", "enum": difficulties},
                "required_capabilities": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "required_commands": {"type": "array", "items": {"type": "string"}},
                "required_solution_elements": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "forbidden_assumptions": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "source_chunks": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "scenario": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(SCENARIO_KEYS),
                    "properties": {
                        "composition_mode": {
                            "type": "string",
                            "enum": ["multi_node" if multi else "single_node"],
                        },
                        "context": {"type": "string", "minLength": 12},
                        "givens": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                        "parameters": {
                            "type": "object",
                            "description": "Named parameter slots for the Question Writer. Not node outputs.",
                        },
                        "goal": {"type": "string", "minLength": 12},
                        "constraints": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                        "node_contributions": {
                            "type": "array",
                            "minItems": len(node_ids),
                            "maxItems": len(node_ids),
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["node_id", "contribution"],
                                "properties": {
                                    "node_id": {"type": "string", "enum": node_ids},
                                    "contribution": {"type": "string", "minLength": 16},
                                },
                            },
                        },
                        "node_relationships": {
                            "type": "array",
                            "minItems": 1 if multi else 0,
                            "maxItems": 0 if not multi else 12,
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": [
                                    "from_node_id",
                                    "to_node_id",
                                    "relationship",
                                    "reason",
                                    "source_chunks",
                                ],
                                "properties": {
                                    "from_node_id": {"type": "string", "enum": node_ids},
                                    "to_node_id": {"type": "string", "enum": node_ids},
                                    "relationship": {"type": "string", "enum": RELATIONS},
                                    "reason": {"type": "string", "minLength": 12},
                                    "source_chunks": {
                                        "type": "array",
                                        "minItems": 1,
                                        "items": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    }


def submit_answer_files_tool(required_paths: list[str] | None = None) -> dict[str, Any]:
    file_item: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["path", "content"],
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string", "minLength": 1},
        },
    }
    if required_paths:
        file_item["properties"]["path"] = {"type": "string", "enum": list(required_paths)}
    files_schema: dict[str, Any] = {
        "type": "array",
        "minItems": len(required_paths) if required_paths else 1,
        "items": file_item,
    }
    if required_paths:
        files_schema["maxItems"] = len(required_paths)
    return {
        "name": "submit_answer_files",
        "description": (
            "Submit the repaired or generated files only. Do not invent a thinking_chain. "
            "Use exact case-relative paths."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["answer_files"],
            "properties": {"answer_files": files_schema},
        },
    }


def _gate_object(*extra_required: str, extra_props: dict[str, Any] | None = None) -> dict[str, Any]:
    required = ["verdict", "notes", *extra_required]
    properties: dict[str, Any] = {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "notes": {"type": "string"},
    }
    if extra_props:
        properties.update(extra_props)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def submit_post_execution_judgment_tool() -> dict[str, Any]:
    """Content gates after software execution already passed.

    Leakage is a separate tool call. Semantic is an LLM gate, not a harness.
    """

    string_list = {"type": "array", "items": {"type": "string"}}
    return {
        "name": "submit_post_execution_judgment",
        "description": (
            "Judge one execution-valid coding sample. Execution already passed; "
            "do not re-score compile/run. Do not judge leakage here. "
            "Documentation grounding uses only the supplied source chunk bodies. "
            "Semantic means the files fulfill the question intent, not that they ran."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "documentation_grounding",
                "static_api",
                "qa_consistency",
                "evidence",
                "coding_quality",
                "semantic",
            ],
            "properties": {
                "documentation_grounding": _gate_object(
                    "unsupported_claims",
                    extra_props={"unsupported_claims": string_list},
                ),
                "static_api": _gate_object(
                    "unknown_symbols",
                    extra_props={"unknown_symbols": string_list},
                ),
                "qa_consistency": _gate_object(
                    "missing_requirements",
                    extra_props={"missing_requirements": string_list},
                ),
                "evidence": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "api_grounded",
                        "options_grounded",
                        "semantic_grounded",
                        "unsupported_claims",
                        "notes",
                    ],
                    "properties": {
                        "api_grounded": {"type": "boolean"},
                        "options_grounded": {"type": "boolean"},
                        "semantic_grounded": {"type": "boolean"},
                        "unsupported_claims": string_list,
                        "notes": {"type": "string"},
                    },
                },
                "coding_quality": _gate_object(
                    "issues",
                    extra_props={
                        "verdict": {"type": "string", "enum": ["pass", "repair", "fail"]},
                        "issues": string_list,
                    },
                ),
                "semantic": _gate_object(
                    "mismatches",
                    extra_props={"mismatches": string_list},
                ),
            },
        },
    }


def submit_leakage_judgment_tool() -> dict[str, Any]:
    """Separate LLM call: privileged-context leakage in thinking or answer."""

    return {
        "name": "submit_leakage_judgment",
        "description": (
            "Judge whether native thinking or the answer reveals that extra "
            "tutorial chunks were supplied beyond the question. "
            "This is a semantic judgment, not a banned-word match. "
            "Fail paraphrases of 'I used the given/provided excerpt/tutorial'. "
            "Pass public-concept wording such as 根据牛顿流体概念. "
            "Do not fail merely because correct software keywords appear."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["verdict", "spans", "notes"],
            "properties": {
                "verdict": {"type": "string", "enum": ["pass", "fail"]},
                "spans": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["where", "quote", "why"],
                        "properties": {
                            "where": {"type": "string", "enum": ["thinking", "answer"]},
                            "quote": {"type": "string"},
                            "why": {"type": "string"},
                        },
                    },
                },
                "notes": {"type": "string"},
            },
        },
    }
