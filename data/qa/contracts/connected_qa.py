"""Production SFT projection for the connected-leaf QA pipeline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from contracts.self_containment import (
    find_self_containment_issues,
    format_self_containment_issues,
)
from version import CONTRACT_VERSION, VERIFIER_SCHEMA_VERSION


class ContractError(ValueError):
    pass


def _source_document_id(chunk_id: str) -> str:
    return chunk_id.rsplit("::", 1)[0] if "::" in chunk_id else chunk_id


def _first_boolean(*values: Any) -> bool | None:
    for value in values:
        if isinstance(value, bool):
            return value
    return None


def build_contract_record(record: dict[str, Any]) -> dict[str, Any]:
    """Project one internal auditable record into a stable training contract."""

    plan = record.get("qa_plan")
    qa = record.get("qa")
    leaf = record.get("leaf")
    if not isinstance(plan, dict):
        raise ContractError("record has no qa_plan")
    if not isinstance(qa, dict) or not isinstance(leaf, dict):
        raise ContractError("record needs qa and leaf objects")

    claims = []
    used_ids: list[str] = []
    for claim in qa.get("answer_claims") or []:
        evidence = []
        for item in claim.get("evidence") or []:
            chunk_id = str(item.get("chunk_id") or "")
            if chunk_id and chunk_id not in used_ids:
                used_ids.append(chunk_id)
            evidence.append(
                {"chunk_id": chunk_id, "quote": str(item.get("quote") or "")}
            )
        claims.append(
            {
                "claim": str(claim.get("claim") or ""),
                "evidence_chunk_ids": list(
                    dict.fromkeys(item["chunk_id"] for item in evidence if item["chunk_id"])
                ),
                "evidence": evidence,
            }
        )

    semantic = record.get("semantic_verification")
    if isinstance(semantic, dict):
        if semantic.get("schema_version") != VERIFIER_SCHEMA_VERSION:
            raise ContractError(
                f"V13 accepts only {VERIFIER_SCHEMA_VERSION} verification records"
            )
        semantic_status = semantic.get("status")
        status = {
            "pass": "verified_pass",
            "repair": "needs_repair",
            "reject": "rejected",
        }.get(str(semantic_status), "verification_failed")
        quality_verification = {
            "performed": True,
            "accept": semantic_status == "pass",
            "status": semantic_status,
            "model": semantic.get("model"),
            "question_verdict": semantic.get("question_verdict"),
            "answer_verdict": semantic.get("answer_verdict"),
            "scientific_verdict": semantic.get("scientific_verdict"),
            "scientific_check": semantic.get("scientific_check"),
            "temporal_verdict": semantic.get("temporal_verdict"),
            "temporal_check": semantic.get("temporal_check"),
            "reasoning_evaluation": "not_performed",
            "supported_claims": semantic.get("supported_claims"),
            "contradicted_claims": semantic.get("contradicted_claims"),
            "insufficient_claims": semantic.get("insufficient_claims"),
            "repair_scope": semantic.get("repair_scope"),
            "question_issues": (semantic.get("question_check") or {}).get(
                "issues"
            ) or [],
            "answer_issues": (semantic.get("answer_check") or {}).get(
                "issues"
            ) or [],
            "scientific_issues": (semantic.get("scientific_check") or {}).get(
                "issues"
            ) or [],
            "issues": [
                *((semantic.get("question_check") or {}).get("issues") or []),
                *((semantic.get("scientific_check") or {}).get("issues") or []),
                *((semantic.get("answer_check") or {}).get("issues") or []),
            ],
            "corrected_question": semantic.get("corrected_question"),
            "corrected_answer": semantic.get("corrected_answer"),
        }
        verifier_model = semantic.get("model")
    else:
        status = "generated_unverified"
        quality_verification = {
            "performed": False,
            "accept": None,
            "status": "not_run",
        }
        verifier_model = None

    input_evidence_ids = list(record.get("evidence_chunk_ids") or [])
    current_chunk_id = str(record.get("current_chunk_id") or "")
    input_chunk_ids = [current_chunk_id, *input_evidence_ids]
    raw_leaf_assignments = record.get("evidence_chunk_leaf_assignments")
    assignment_by_chunk = {
        str(item.get("chunk_id") or ""): list(item.get("leaf_node_ids") or [])
        for item in raw_leaf_assignments or []
        if isinstance(item, dict) and str(item.get("chunk_id") or "")
    }
    cited_evidence_ids = [
        chunk_id for chunk_id in used_ids if chunk_id != current_chunk_id
    ]
    evidence_chunk_leaf_assignments = [
        {
            "chunk_id": chunk_id,
            "leaf_node_ids": assignment_by_chunk.get(chunk_id, []),
        }
        for chunk_id in cited_evidence_ids
    ]
    used_evidence_leaf_node_ids = list(
        dict.fromkeys(
            leaf_node_id
            for assignment in evidence_chunk_leaf_assignments
            for leaf_node_id in assignment["leaf_node_ids"]
        )
    )
    retrieval_evidence = list(record.get("retrieval_evidence") or [])
    relevance_gate = record.get("generation_relevance_gate") or {}
    requires_reasoning = _first_boolean(
        record.get("requires_reasoning"),
        qa.get("requires_reasoning"),
        relevance_gate.get("requires_reasoning"),
    )
    contract = {
        "sample_id": plan["sample_id"],
        "contract_version": CONTRACT_VERSION,
        "bundle_id": plan["bundle_id"],
        "leaf_node_id": leaf["leaf_id"],
        "leaf_node_name": leaf.get("name_zh") or leaf.get("name_en") or leaf["node_id"],
        "knowledge_path": list(leaf.get("knowledge_path") or []),
        "tree_name": leaf.get("tree_name"),
        "knowledge": {
            "anchor_node_id": leaf["leaf_id"],
            "related_node_ids": list(record.get("related_leaf_ids") or []),
            "used_evidence_node_ids": used_evidence_leaf_node_ids,
            "knowledge_path": list(leaf.get("knowledge_path") or []),
        },
        "source_chunk_id": current_chunk_id,
        "source_document_id": _source_document_id(current_chunk_id),
        "split": plan["split"],
        "status": status,
        "requires_reasoning": requires_reasoning,
        "language": plan["language"],
        "question": qa.get("question"),
        "answer": qa.get("answer"),
        "reasoning_summary": qa.get("generation_rationale") or "",
        "supporting_claims": claims,
        "evidence_chunk_ids": used_ids,
        "retrieval": {
            "related_node_ids": list(record.get("related_leaf_ids") or []),
            "input_chunk_ids": input_chunk_ids,
            "input_evidence_chunk_ids": input_evidence_ids,
            "used_evidence_chunk_ids": used_ids,
            "used_evidence_chunk_leaf_nodes": evidence_chunk_leaf_assignments,
            "input_chunk_count": int(record.get("input_chunk_count") or 0),
            "source_chunk_metadata": dict(record.get("source_chunk_metadata") or {}),
            "retrieved_evidence": retrieval_evidence,
        },
        "sampling": {
            "strategy": "tree_round_robin_exact_quota",
            "answer_length_chars": list(plan.get("answer_length_chars") or []),
        },
        "messages": [
            {"role": "user", "content": qa.get("question")},
            {"role": "assistant", "content": qa.get("answer")},
        ],
        "quality_verification": quality_verification,
        "verification_performed": isinstance(semantic, dict),
        "generation_model": record.get("model"),
        "verifier_model": verifier_model,
        "cot": False,
    }
    validate_contract_record(contract)
    return contract


def validate_contract_record(record: dict[str, Any]) -> None:
    required_strings = (
        "sample_id",
        "contract_version",
        "bundle_id",
        "leaf_node_id",
        "source_chunk_id",
        "question",
        "answer",
        "language",
        "split",
        "status",
    )
    for field in required_strings:
        if not isinstance(record.get(field), str) or not record[field].strip():
            raise ContractError(f"{field} must be a non-empty string")
    if record["contract_version"] != CONTRACT_VERSION:
        raise ContractError(f"unsupported contract_version: {record['contract_version']}")
    if not isinstance(record.get("requires_reasoning"), bool):
        raise ContractError("requires_reasoning must be a boolean")
    if record["language"] not in {"zh", "en"}:
        raise ContractError("language must be zh or en")
    if record["split"] not in {"train", "validation", "test"}:
        raise ContractError("split is invalid")
    containment_errors = []
    for field in ("question", "answer"):
        containment_errors.extend(
            format_self_containment_issues(
                field, find_self_containment_issues(record.get(field) or "")
            )
        )
    for index, claim in enumerate(record.get("supporting_claims") or [], start=1):
        containment_errors.extend(
            format_self_containment_issues(
                f"supporting_claims[{index}].claim",
                find_self_containment_issues(claim.get("claim") or ""),
            )
        )
    if containment_errors:
        raise ContractError("; ".join(containment_errors))
    messages = record.get("messages")
    expected = [
        {"role": "user", "content": record["question"]},
        {"role": "assistant", "content": record["answer"]},
    ]
    if messages != expected:
        raise ContractError("messages must exactly mirror question and answer")
    claims = record.get("supporting_claims")
    if not isinstance(claims, list) or not claims:
        raise ContractError("supporting_claims must be non-empty")
    evidence_ids = record.get("evidence_chunk_ids")
    if not isinstance(evidence_ids, list) or not evidence_ids:
        raise ContractError("evidence_chunk_ids must be non-empty")
    if record["source_chunk_id"] not in evidence_ids:
        raise ContractError("source_chunk_id must be used by at least one claim")
    claim_ids = {
        chunk_id
        for claim in claims
        for chunk_id in claim.get("evidence_chunk_ids") or []
    }
    if claim_ids != set(evidence_ids):
        raise ContractError("evidence_chunk_ids must equal the union of claim citations")
    retrieval = record.get("retrieval")
    if not isinstance(retrieval, dict):
        raise ContractError("retrieval must be an object")
    input_chunk_ids = retrieval.get("input_chunk_ids")
    if not isinstance(input_chunk_ids, list) or record["source_chunk_id"] not in input_chunk_ids:
        raise ContractError("retrieval.input_chunk_ids must include source_chunk_id")
    if not set(evidence_ids).issubset(input_chunk_ids):
        raise ContractError("all cited chunks must be present in retrieval.input_chunk_ids")
    if retrieval.get("input_chunk_count") != len(input_chunk_ids):
        raise ContractError("retrieval.input_chunk_count does not match input_chunk_ids")
    leaf_assignments = retrieval.get("used_evidence_chunk_leaf_nodes")
    if leaf_assignments is not None and not isinstance(leaf_assignments, list):
        raise ContractError(
            "retrieval.used_evidence_chunk_leaf_nodes must be an array"
        )
    if leaf_assignments is not None:
        assignment_chunk_ids = [item.get("chunk_id") for item in leaf_assignments]
        cited_evidence_ids = [
            chunk_id
            for chunk_id in retrieval.get("used_evidence_chunk_ids") or []
            if chunk_id != record["source_chunk_id"]
        ]
        if assignment_chunk_ids != cited_evidence_ids:
            raise ContractError(
                "used evidence leaf assignments must match cited evidence chunks"
            )
        assigned_leaf_ids = {
            leaf_node_id
            for item in leaf_assignments
            for leaf_node_id in item.get("leaf_node_ids") or []
        }
        knowledge = record.get("knowledge") or {}
        if assigned_leaf_ids != set(knowledge.get("used_evidence_node_ids") or []):
            raise ContractError(
                "knowledge.used_evidence_node_ids must match evidence leaf assignments"
            )
    verification = record.get("quality_verification")
    if not isinstance(verification, dict):
        raise ContractError("quality_verification must be an object")
    if record["status"] == "verified_pass" and verification.get("accept") is not True:
        raise ContractError("verified_pass requires an accepting verification")


def export_contract_records(
    path: str | Path,
    records: Iterable[dict[str, Any]],
) -> int:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + ".tmp")
    count = 0
    with temporary.open("w", encoding="utf-8") as handle:
        for record in records:
            contract = build_contract_record(record)
            handle.write(json.dumps(contract, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
            count += 1
    temporary.replace(output_path)
    return count
