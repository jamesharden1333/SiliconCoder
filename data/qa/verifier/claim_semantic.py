"""Claim-level semantic verification for generated QA records.

The verifier performs five checks in one independent model request:

1. Whether the generated question is self-contained, coherent, and well formed.
2. Whether every atomic answer claim is entailed by its cited source chunks.
3. Whether the QA and its cited sources remain scientifically correct when checked
   against established domain knowledge, arithmetic, units, and internal logic.
4. Whether time-sensitive claims conflict with the current state while preserving
   stable principles and explicitly anchored historical facts.
5. Whether the final answer faithfully expresses the supported claims without
   introducing unsupported facts, changed equations, or mixed mechanisms.

The generated QA is never overwritten.  Repairs produced by the verifier are
stored as suggestions and must pass another verification request before they
can be treated as accepted training data.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts.self_containment import (
    find_self_containment_issues,
    find_source_binding_issues,
)
from version import VERIFIER_SCHEMA_VERSION

SCHEMA_VERSION = VERIFIER_SCHEMA_VERSION
CLAIM_VERDICTS = {"supported", "contradicted", "insufficient"}
ANSWER_VERDICTS = {"faithful", "minor_error", "major_error"}
QUESTION_VERDICTS = {"pass", "repair", "reject"}
ACTIONS = {"pass", "repair", "reject"}
TEMPORAL_VERDICTS = {"pass", "repair", "reject"}
SCIENTIFIC_VERDICTS = {"pass", "reject"}
SCIENTIFIC_CONFIDENCE_LEVELS = {"high", "medium", "low"}
TEMPORAL_SCOPES = {
    "stable_principle",
    "historical_anchored",
    "time_sensitive",
    "mixed",
}
ISSUE_TYPES = {
    "arithmetic",
    "dimensional_analysis",
    "equation",
    "internal_consistency",
    "number",
    "scientific_fact",
    "source_corruption",
    "unit",
    "condition",
    "negation",
    "direction",
    "mechanism",
    "unsupported",
    "omission",
    "self_containment",
    "topic_coherence",
    "invalid_comparison",
    "source_binding",
    "answer_leakage",
    "other",
}
PROMPT_QUESTION_ISSUE_TYPES = {
    "article_binding",
    "missing_context",
    "source_binding",
    "multiple_objectives",
    "answer_leakage",
    "topic_coherence",
    "invalid_comparison",
    "other",
}


class SemanticVerificationError(ValueError):
    """Raised when the verifier response does not satisfy the contract."""


@dataclass(frozen=True)
class VerificationDecision:
    status: str
    repair_scope: str
    supported_claims: int
    contradicted_claims: int
    insufficient_claims: int
    supported_ratio: float
    answer_verdict: str
    question_verdict: str
    scientific_verdict: str
    temporal_verdict: str


def _material_by_id(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    materials = [bundle["current_chunk"], *bundle["evidence_chunks"]]
    return {str(item["chunk_id"]): item for item in materials}


def current_verification_reference_date() -> str:
    """Return the UTC date used as the temporal-currentness reference."""

    return datetime.now(timezone.utc).date().isoformat()


def _normalize_source_span(value: str) -> str:
    """Normalize presentation whitespace without allowing semantic paraphrases."""

    return "".join(value.split()).casefold()


def _temporal_markers(value: str) -> set[str]:
    """Extract explicit years/decades for conservative source grounding."""

    markers = set(
        re.findall(r"(?<!\d)(?:1[5-9]\d{2}|20\d{2}|21\d{2})(?!\d)", value)
    )
    for century, decade in re.findall(
        r"(?<!\d)(\d{1,2})\s*世纪\s*(\d{2})\s*年代",
        value,
    ):
        markers.add(str((int(century) - 1) * 100 + int(decade)))
    return markers


def _time_anchor_is_source_grounded(anchor: str, source_texts: list[str]) -> bool:
    normalized_anchor = _normalize_source_span(anchor)
    if normalized_anchor and any(
        normalized_anchor in _normalize_source_span(source_text)
        for source_text in source_texts
    ):
        return True
    anchor_markers = _temporal_markers(anchor)
    source_markers = {
        marker
        for source_text in source_texts
        for marker in _temporal_markers(source_text)
    }
    return bool(anchor_markers) and anchor_markers <= source_markers


def build_semantic_verification_prompt(
    record: dict[str, Any],
    bundle: dict[str, Any],
    *,
    reference_date: str | None = None,
) -> str:
    """Build a verifier prompt containing only chunks cited by answer_claims."""

    qa = record.get("qa")
    if not isinstance(qa, dict):
        raise SemanticVerificationError("record.qa must be an object")
    claims = qa.get("answer_claims")
    if not isinstance(claims, list) or not claims:
        raise SemanticVerificationError("record.qa.answer_claims must be non-empty")

    materials = _material_by_id(bundle)
    cited_ids: list[str] = []
    for claim in claims:
        if not isinstance(claim, dict):
            raise SemanticVerificationError("every answer_claim must be an object")
        evidence = claim.get("evidence")
        if not isinstance(evidence, list):
            raise SemanticVerificationError("every answer_claim needs evidence")
        for item in evidence:
            chunk_id = str(item.get("chunk_id") or "") if isinstance(item, dict) else ""
            if chunk_id not in materials:
                raise SemanticVerificationError(
                    f"claim cites a chunk absent from its bundle: {chunk_id!r}"
                )
            if chunk_id not in cited_ids:
                cited_ids.append(chunk_id)

    evidence_payload = [
        {
            "chunk_id": chunk_id,
            "role": (
                "current"
                if chunk_id == str(bundle["current_chunk"]["chunk_id"])
                else "retrieved_evidence"
            ),
            "content": str(materials[chunk_id].get("content") or ""),
        }
        for chunk_id in cited_ids
    ]
    verification_reference_date = (
        reference_date or current_verification_reference_date()
    )
    verification_input = {
        "verification_reference_date": verification_reference_date,
        "question": qa.get("question"),
        "final_answer": qa.get("answer"),
        "answer_claims": claims,
        "source_chunks": evidence_payload,
    }
    return (
        "你是半导体技术 QA 验证器。你的任务是审查，不是重新生成答案。\n\n"
        "必须区分两个概念：来源支持表示结论能否从 source_chunks 直接推出；科学正确表示结论"
        "是否符合可靠的数学、物理、化学、半导体和工程知识。来源支持不等于科学正确。即使来源"
        "明确支持错误结论，科学检查仍必须拒绝。\n\n"
        "外部知识使用规则：claim-evidence 只能依据 source_chunks；scientific-correctness 和"
        f" temporal-currentness 可以使用可靠外部知识，时效基准日为 {verification_reference_date}；"
        "外部知识不能把来源未支持的 claim 判成 supported，也不能被补写进 corrected_question、"
        "corrected_answer 或 corrected_claim。需要来源外事实才能修正时，必须 reject。\n\n"
        "依次完成五项检查：\n"
        "1. question-quality：检查问题是否自包含、来源独立、只有一个最终回答目标、没有答案泄漏，"
        "并给出必要条件、符号和单位。经典且可迁移的方法名称可以保留；依赖论文身份、章节图表、"
        "专有实现、单次实验或多个独立子问的问题不能通过。pass 表示可直接使用；repair 表示只需"
        "局部改写且目标不变；reject 表示缺关键上下文或需要重新设计。\n"
        "2. claim-evidence：逐条检查 answer_claims。supported 表示引用来源直接支持全部关键命题；"
        "contradicted 表示公式、数值、条件、方向、否定或机制与来源冲突；insufficient 表示证据不足。"
        "一个 claim 含多个事实时，只要关键事实缺少支持，就不能判 supported。\n"
        "3. scientific-correctness：使用可靠领域知识独立检查 question、final_answer、answer_claims"
        "及 QA 采用的来源结论。复算算术，检查公式和变量、量纲和单位制、题设与答案一致性、正负号和"
        "方向、因果机制、基础技术事实、OCR/脚注污染，以及特定条件被错误泛化。明确错误必须 reject；"
        "不要仅因无法外部确认某个来源特定实验结果而拒绝，但仍须检查其内部逻辑、计算、单位和条件。\n"
        "4. temporal-currentness：区分 stable_principle、historical_anchored、time_sensitive 和 mixed。"
        "稳定原理不能仅因来源较旧而拒绝。无时间限定的结论与基准日状态明确冲突时 reject。只有"
        "source_chunks 自身包含明确时间锚点时才允许 repair，不得编造年份。\n"
        "5. answer-quality：检查 final_answer 是否回答 question、忠实表达受到支持的 claims、没有加入"
        "未覆盖事实，也没有改错公式、数值、单位、条件、方向或机制。faithful 表示准确；minor_error"
        "表示可依据当前输入明确修复；major_error 表示核心错误或需要重写。\n\n"
        "总体规则：pass 要求 question=pass、全部 claims=supported、scientific=pass、temporal=pass、"
        "answer=faithful。repair 只允许不含科学或核心错误、且仅依靠当前输入即可给出完整修复文本的"
        "情况。其他情况 reject。不要输出推理过程。\n\n"
        "输出严格 JSON：\n"
        "{\n"
        '  "question_check": {"verdict": "pass|repair|reject", "reason": "...", '
        '"issue_types": ["article_binding|missing_context|source_binding|multiple_objectives|answer_leakage|topic_coherence|invalid_comparison|other"], '
        '"corrected_question": null},\n'
        '  "claim_checks": [{"claim_index": 1, "verdict": "supported|contradicted|insufficient", '
        '"reason": "...", "evidence_chunk_ids": ["..."], "corrected_claim": null}],\n'
        '  "scientific_check": {"verdict": "pass|reject", "confidence": "high|medium|low", '
        '"reason": "...", "issues": [{"statement": "...", "issue_type": '
        '"arithmetic|dimensional_analysis|equation|internal_consistency|number|scientific_fact|source_corruption|unit|condition|negation|direction|mechanism|unsupported|omission|other", '
        '"reason": "...", "corrected_statement": null}]},\n'
        '  "temporal_check": {"verdict": "pass|repair|reject", '
        '"scope": "stable_principle|historical_anchored|time_sensitive|mixed", '
        '"reason": "...", "source_time_anchor": null},\n'
        '  "answer_check": {"verdict": "faithful|minor_error|major_error", "reason": "...", '
        '"issues": [{"statement": "...", "issue_type": '
        '"arithmetic|dimensional_analysis|equation|internal_consistency|number|scientific_fact|source_corruption|unit|condition|negation|direction|mechanism|unsupported|omission|self_containment|source_binding|topic_coherence|invalid_comparison|other", '
        '"reason": "...", "corrected_statement": null}], "corrected_answer": null},\n'
        '  "recommended_action": "pass|repair|reject"\n'
        "}\n\n"
        "待校验数据：\n"
        + json.dumps(verification_input, ensure_ascii=False)
    )


def validate_semantic_verification_response(
    response: dict[str, Any],
    *,
    record: dict[str, Any],
    bundle: dict[str, Any],
    expected_reference_date: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize one semantic verifier response."""

    if not isinstance(response, dict):
        raise SemanticVerificationError("verifier response must be an object")
    qa = record.get("qa")
    claims = qa.get("answer_claims") if isinstance(qa, dict) else None
    if not isinstance(claims, list) or not claims:
        raise SemanticVerificationError("input answer_claims must be non-empty")
    materials = _material_by_id(bundle)
    allowed_ids = set(materials)
    cited_ids = {
        str(item.get("chunk_id") or "")
        for claim in claims
        if isinstance(claim, dict)
        for item in claim.get("evidence") or []
        if isinstance(item, dict)
    }
    cited_source_texts = [
        str(materials[chunk_id].get("content") or "")
        for chunk_id in cited_ids
        if chunk_id in materials
    ]

    question = response.get("question_check")
    if not isinstance(question, dict):
        raise SemanticVerificationError("question_check must be an object")
    question_verdict = str(question.get("verdict") or "").strip().lower()
    if question_verdict not in QUESTION_VERDICTS:
        raise SemanticVerificationError("question_check.verdict is invalid")
    question_reason = str(question.get("reason") or "").strip()
    if not question_reason:
        raise SemanticVerificationError("question_check.reason is empty")
    issue_types = question.get("issue_types")
    if not isinstance(issue_types, list) or not all(
        isinstance(item, str) for item in issue_types
    ):
        raise SemanticVerificationError(
            "question_check.issue_types must be a string list"
        )
    normalized_prompt_issue_types = list(
        dict.fromkeys(str(item).strip().lower() for item in issue_types if str(item).strip())
    )
    unknown_issue_types = set(normalized_prompt_issue_types) - PROMPT_QUESTION_ISSUE_TYPES
    if unknown_issue_types:
        raise SemanticVerificationError(
            "question_check.issue_types contains invalid values: "
            + ", ".join(sorted(unknown_issue_types))
        )
    if question_verdict == "pass" and normalized_prompt_issue_types:
        raise SemanticVerificationError(
            "passing question cannot contain question issues"
        )
    if question_verdict != "pass" and not normalized_prompt_issue_types:
        raise SemanticVerificationError(
            "non-passing question must identify at least one issue type"
        )
    if "multiple_objectives" in normalized_prompt_issue_types and question_verdict != "reject":
        raise SemanticVerificationError(
            "multiple objectives must be rejected"
        )
    corrected_question = question.get("corrected_question")
    if corrected_question is not None and not isinstance(corrected_question, str):
        raise SemanticVerificationError(
            "question_check.corrected_question must be a string or null"
        )
    normalized_corrected_question = (
        corrected_question.strip() if isinstance(corrected_question, str) else None
    )
    if question_verdict == "repair" and not normalized_corrected_question:
        raise SemanticVerificationError(
            "repairable question must provide a complete corrected_question"
        )
    if question_verdict != "repair" and normalized_corrected_question:
        raise SemanticVerificationError(
            "corrected_question is only allowed for a repairable question"
        )
    if normalized_corrected_question:
        if find_self_containment_issues(normalized_corrected_question):
            raise SemanticVerificationError(
                "corrected_question remains textbook-bound"
            )
        if find_source_binding_issues(normalized_corrected_question):
            raise SemanticVerificationError(
                "corrected_question remains source-bound"
            )
        if isinstance(qa, dict) and normalized_corrected_question == str(
            qa.get("question") or ""
        ).strip():
            raise SemanticVerificationError(
                "corrected_question must differ from the original question"
            )
    internal_issue_type_map = {
        "multiple_objectives": "independent_enumeration",
    }
    normalized_question_issues = [
        {
            "issue_type": internal_issue_type_map.get(issue_type, issue_type),
            "statement": str(qa.get("question") or "") if isinstance(qa, dict) else "",
            "reason": question_reason,
        }
        for issue_type in normalized_prompt_issue_types
    ]
    has_article_binding = "article_binding" in normalized_prompt_issue_types
    has_missing_context = "missing_context" in normalized_prompt_issue_types
    has_source_binding = "source_binding" in normalized_prompt_issue_types
    has_multiple_objectives = "multiple_objectives" in normalized_prompt_issue_types
    has_answer_leakage = "answer_leakage" in normalized_prompt_issue_types
    normalized_question = {
        "verdict": question_verdict,
        "reason": question_reason,
        "self_contained": not (has_article_binding or has_missing_context),
        "article_bound": has_article_binding,
        "single_objective": not has_multiple_objectives,
        "subquestions": [],
        "dependency": "none" if has_multiple_objectives else "not_applicable",
        "independent_enumeration": has_multiple_objectives,
        "answer_leakage": has_answer_leakage,
        "answer_leakage_reason": question_reason,
        "leaked_answer_spans": [],
        "method_reference": {
            "status": "not_applicable",
            "method_names": [],
            "transferable_without_publication_identity": not has_source_binding,
            "one_off_result_dependency": False,
            "reason": "Method identity is folded into the source-binding check.",
        },
        "issue_types": normalized_prompt_issue_types,
        "issues": normalized_question_issues,
    }

    checks = response.get("claim_checks")
    if not isinstance(checks, list) or len(checks) != len(claims):
        raise SemanticVerificationError(
            f"claim_checks must contain exactly {len(claims)} items"
        )
    normalized_checks = []
    seen_indexes = set()
    for position, check in enumerate(checks, start=1):
        if not isinstance(check, dict):
            raise SemanticVerificationError(f"claim_checks[{position}] must be an object")
        index = check.get("claim_index")
        if not isinstance(index, int) or index not in range(1, len(claims) + 1):
            raise SemanticVerificationError(f"invalid claim_index at position {position}")
        if index in seen_indexes:
            raise SemanticVerificationError(f"duplicate claim_index: {index}")
        seen_indexes.add(index)
        verdict = str(check.get("verdict") or "").strip().lower()
        if verdict not in CLAIM_VERDICTS:
            raise SemanticVerificationError(f"invalid verdict for claim {index}")
        reason = str(check.get("reason") or "").strip()
        if not reason:
            raise SemanticVerificationError(f"claim {index} has no reason")
        reason_lower = reason.lower()
        contradiction_words = ("不一致", "矛盾", "相反", "错误", "冲突", "not supported", "contradict")
        explicit_agreement = (
            ("一致" in reason and not any(word in reason for word in contradiction_words[:5]))
            or (
                any(
                    phrase in reason_lower
                    for phrase in ("directly supported", "fully supported", "supports the claim")
                )
                and not any(word in reason_lower for word in contradiction_words[5:])
            )
        )
        if verdict == "contradicted" and explicit_agreement:
            raise SemanticVerificationError(
                f"claim {index} verdict contradicts its own reason"
            )
        evidence_ids = check.get("evidence_chunk_ids")
        if not isinstance(evidence_ids, list) or not all(
            isinstance(chunk_id, str) for chunk_id in evidence_ids
        ):
            raise SemanticVerificationError(
                f"claim {index}.evidence_chunk_ids must be a string list"
            )
        unknown = set(evidence_ids) - allowed_ids
        if unknown:
            raise SemanticVerificationError(
                f"claim {index} cites unknown verifier evidence: {sorted(unknown)}"
            )
        if verdict == "supported" and not evidence_ids:
            raise SemanticVerificationError(
                f"supported claim {index} must identify supporting evidence"
            )
        corrected = check.get("corrected_claim")
        if corrected is not None and not isinstance(corrected, str):
            raise SemanticVerificationError(
                f"claim {index}.corrected_claim must be a string or null"
            )
        normalized_checks.append(
            {
                "claim_index": index,
                "verdict": verdict,
                "reason": reason,
                "evidence_chunk_ids": list(dict.fromkeys(evidence_ids)),
                "corrected_claim": corrected.strip() if isinstance(corrected, str) else None,
            }
        )
    expected_indexes = set(range(1, len(claims) + 1))
    if seen_indexes != expected_indexes:
        raise SemanticVerificationError("claim_checks has missing claim indexes")
    normalized_checks.sort(key=lambda item: item["claim_index"])

    scientific = response.get("scientific_check")
    if not isinstance(scientific, dict):
        raise SemanticVerificationError("scientific_check must be an object")
    scientific_verdict = str(scientific.get("verdict") or "").strip().lower()
    if scientific_verdict not in SCIENTIFIC_VERDICTS:
        raise SemanticVerificationError("scientific_check.verdict is invalid")
    scientific_confidence = str(
        scientific.get("confidence") or ""
    ).strip().lower()
    if scientific_confidence not in SCIENTIFIC_CONFIDENCE_LEVELS:
        raise SemanticVerificationError("scientific_check.confidence is invalid")
    scientific_reason = str(scientific.get("reason") or "").strip()
    if not scientific_reason:
        raise SemanticVerificationError("scientific_check.reason is empty")
    scientific_issues = scientific.get("issues")
    if not isinstance(scientific_issues, list):
        raise SemanticVerificationError("scientific_check.issues must be a list")
    normalized_scientific_issues = []
    for position, issue in enumerate(scientific_issues, start=1):
        if not isinstance(issue, dict):
            raise SemanticVerificationError(
                f"scientific issue {position} must be an object"
            )
        issue_type = str(issue.get("issue_type") or "other").strip().lower()
        if issue_type not in ISSUE_TYPES:
            issue_type = "other"
        statement = str(issue.get("statement") or "").strip()
        reason = str(issue.get("reason") or "").strip()
        corrected_statement = issue.get("corrected_statement")
        if corrected_statement is not None and not isinstance(
            corrected_statement, str
        ):
            raise SemanticVerificationError(
                f"scientific issue {position}.corrected_statement "
                "must be a string or null"
            )
        if not statement or not reason:
            raise SemanticVerificationError(
                f"scientific issue {position} needs statement and reason"
            )
        normalized_scientific_issues.append(
            {
                "statement": statement,
                "issue_type": issue_type,
                "reason": reason,
                "corrected_statement": (
                    corrected_statement.strip()
                    if isinstance(corrected_statement, str)
                    and corrected_statement.strip()
                    else None
                ),
            }
        )
    if scientific_verdict == "pass" and normalized_scientific_issues:
        raise SemanticVerificationError(
            "passing scientific check cannot contain issues"
        )
    if scientific_verdict == "reject" and not normalized_scientific_issues:
        raise SemanticVerificationError(
            "rejected scientific check must identify issues"
        )
    normalized_scientific = {
        "verdict": scientific_verdict,
        "confidence": scientific_confidence,
        "reason": scientific_reason,
        "issues": normalized_scientific_issues,
    }

    temporal = response.get("temporal_check")
    if not isinstance(temporal, dict):
        raise SemanticVerificationError("temporal_check must be an object")
    temporal_verdict = str(temporal.get("verdict") or "").strip().lower()
    if temporal_verdict not in TEMPORAL_VERDICTS:
        raise SemanticVerificationError("temporal_check.verdict is invalid")
    knowledge_scope = str(temporal.get("scope") or "").strip().lower()
    if knowledge_scope not in TEMPORAL_SCOPES:
        raise SemanticVerificationError("temporal_check.scope is invalid")
    expected_date = expected_reference_date or current_verification_reference_date()
    # The reference date is run metadata, not a model judgment. Normalize it
    # deterministically instead of rejecting an otherwise useful QA because the
    # model copied or formatted this field incorrectly.
    reference_date = expected_date
    source_time_anchor = temporal.get("source_time_anchor")
    if source_time_anchor is not None and not isinstance(source_time_anchor, str):
        raise SemanticVerificationError(
            "temporal_check.source_time_anchor must be a string or null"
        )
    normalized_source_time_anchor = (
        source_time_anchor.strip() if isinstance(source_time_anchor, str) else None
    )
    if not normalized_source_time_anchor:
        normalized_source_time_anchor = None
    if normalized_source_time_anchor:
        if not _time_anchor_is_source_grounded(
            normalized_source_time_anchor,
            cited_source_texts,
        ):
            raise SemanticVerificationError(
                "temporal_check.source_time_anchor has no matching source phrase "
                "or explicit year/decade in a claim-cited source chunk"
            )
    temporal_reason = str(temporal.get("reason") or "").strip()
    if not temporal_reason:
        raise SemanticVerificationError("temporal_check.reason is empty")
    if knowledge_scope == "historical_anchored" and not normalized_source_time_anchor:
        raise SemanticVerificationError(
            "historical_anchored knowledge requires a source-backed time anchor"
        )
    if knowledge_scope == "stable_principle" and temporal_verdict == "reject":
        raise SemanticVerificationError(
            "stable_principle cannot be rejected for currentness"
        )
    if temporal_verdict == "repair" and not normalized_source_time_anchor:
        raise SemanticVerificationError(
            "temporal repair requires a source-backed time anchor"
        )
    temporal_flags = {
        "time_anchor_required": knowledge_scope == "historical_anchored"
        or temporal_verdict == "repair",
        "time_anchor_present": bool(normalized_source_time_anchor),
        "presented_as_current": knowledge_scope in {"time_sensitive", "mixed"},
        "conflicts_with_current_knowledge": temporal_verdict == "reject"
        and knowledge_scope in {"time_sensitive", "mixed"},
        "currentness_uncertain": False,
    }
    normalized_temporal = {
        "verdict": temporal_verdict,
        "knowledge_scope": knowledge_scope,
        "reference_date": reference_date,
        **temporal_flags,
        "source_time_anchor": normalized_source_time_anchor,
        "affected_statements": [],
        "reason": temporal_reason,
    }

    answer = response.get("answer_check")
    if not isinstance(answer, dict):
        raise SemanticVerificationError("answer_check must be an object")
    answer_verdict = str(answer.get("verdict") or "").strip().lower()
    if answer_verdict not in ANSWER_VERDICTS:
        raise SemanticVerificationError("answer_check.verdict is invalid")
    answer_reason = str(answer.get("reason") or "").strip()
    if not answer_reason:
        raise SemanticVerificationError("answer_check.reason is empty")
    issues = answer.get("issues")
    if not isinstance(issues, list):
        raise SemanticVerificationError("answer_check.issues must be a list")
    normalized_issues = []
    for position, issue in enumerate(issues, start=1):
        if not isinstance(issue, dict):
            raise SemanticVerificationError(f"answer issue {position} must be an object")
        issue_type = str(issue.get("issue_type") or "other").strip().lower()
        if issue_type not in ISSUE_TYPES:
            issue_type = "other"
        statement = str(issue.get("statement") or "").strip()
        reason = str(issue.get("reason") or "").strip()
        corrected_statement = str(issue.get("corrected_statement") or "").strip()
        if not statement or not reason:
            raise SemanticVerificationError(
                f"answer issue {position} needs statement and reason"
            )
        normalized_issues.append(
            {
                "statement": statement,
                "issue_type": issue_type,
                "reason": reason,
                "corrected_statement": corrected_statement,
            }
        )
    if answer_verdict == "faithful" and normalized_issues:
        raise SemanticVerificationError("faithful answer cannot contain issues")
    if answer_verdict != "faithful" and not normalized_issues:
        raise SemanticVerificationError("non-faithful answer must identify issues")
    local_question_issues = find_self_containment_issues(
        str(qa.get("question") or "") if isinstance(qa, dict) else ""
    )
    if question_verdict == "pass" and local_question_issues:
        excerpts = ", ".join(repr(item["excerpt"]) for item in local_question_issues)
        raise SemanticVerificationError(
            f"passing question conflicts with textbook-bound references: {excerpts}"
        )
    local_question_source_issues = find_source_binding_issues(
        str(qa.get("question") or "") if isinstance(qa, dict) else ""
    )
    if question_verdict == "pass" and local_question_source_issues:
        excerpts = ", ".join(
            repr(item["excerpt"]) for item in local_question_source_issues
        )
        raise SemanticVerificationError(
            f"passing question conflicts with source-bound references: {excerpts}"
        )
    local_answer_issues = find_self_containment_issues(
        str(qa.get("answer") or "") if isinstance(qa, dict) else ""
    )
    if answer_verdict == "faithful" and local_answer_issues:
        excerpts = ", ".join(repr(item["excerpt"]) for item in local_answer_issues)
        raise SemanticVerificationError(
            f"faithful answer conflicts with textbook-bound references: {excerpts}"
        )
    local_answer_source_issues = find_source_binding_issues(
        str(qa.get("answer") or "") if isinstance(qa, dict) else ""
    )
    if answer_verdict == "faithful" and local_answer_source_issues:
        excerpts = ", ".join(
            repr(item["excerpt"]) for item in local_answer_source_issues
        )
        raise SemanticVerificationError(
            f"faithful answer conflicts with source-bound references: {excerpts}"
        )

    model_action = str(response.get("recommended_action") or "").strip().lower()
    if model_action not in ACTIONS:
        raise SemanticVerificationError("recommended_action is invalid")
    corrected_answer = answer.get("corrected_answer")
    if corrected_answer is not None and not isinstance(corrected_answer, str):
        raise SemanticVerificationError(
            "answer_check.corrected_answer must be a string or null"
        )
    normalized_corrected_answer = (
        corrected_answer.strip() if isinstance(corrected_answer, str) else None
    )
    if answer_verdict == "minor_error" and not normalized_corrected_answer:
        raise SemanticVerificationError(
            "minor_error answer must provide a complete corrected_answer"
        )
    if normalized_corrected_answer:
        corrected_answer_issues = find_source_binding_issues(
            normalized_corrected_answer
        )
        if corrected_answer_issues:
            excerpts = ", ".join(
                repr(item["excerpt"]) for item in corrected_answer_issues
            )
            raise SemanticVerificationError(
                "corrected_answer remains source-bound: " + excerpts
            )
    if model_action == "repair" and not (
        normalized_corrected_question or normalized_corrected_answer
    ):
        raise SemanticVerificationError(
            "repair action must provide corrected_question or corrected_answer"
        )
    if temporal_verdict == "repair":
        if question_verdict != "repair":
            raise SemanticVerificationError(
                "temporal repair also requires question_check.verdict=repair"
            )
        if not normalized_corrected_question or not normalized_corrected_answer:
            raise SemanticVerificationError(
                "temporal repair requires corrected_question and corrected_answer"
            )
        if model_action != "repair":
            raise SemanticVerificationError(
                "temporal repair requires recommended_action=repair"
            )
    if temporal_verdict == "reject" and model_action != "reject":
        raise SemanticVerificationError(
            "temporal rejection requires recommended_action=reject"
        )
    if scientific_verdict == "reject" and model_action != "reject":
        raise SemanticVerificationError(
            "scientific rejection requires recommended_action=reject"
        )

    return {
        "question_check": normalized_question,
        "claim_checks": normalized_checks,
        "scientific_check": normalized_scientific,
        "temporal_check": normalized_temporal,
        "answer_check": {
            "verdict": answer_verdict,
            "reason": answer_reason,
            "issues": normalized_issues,
            "corrected_answer": normalized_corrected_answer,
        },
        "recommended_action": model_action,
        "corrected_question": normalized_corrected_question,
        "corrected_answer": normalized_corrected_answer,
    }


def derive_verification_decision(
    verification: dict[str, Any],
) -> VerificationDecision:
    """Derive the final gate instead of trusting the model's action label."""

    verdicts = [item["verdict"] for item in verification["claim_checks"]]
    supported = verdicts.count("supported")
    contradicted = verdicts.count("contradicted")
    insufficient = verdicts.count("insufficient")
    supported_ratio = supported / len(verdicts) if verdicts else 0.0
    answer_verdict = verification["answer_check"]["verdict"]
    question_check = verification["question_check"]
    question_verdict = question_check["verdict"]
    scientific_verdict = verification["scientific_check"]["verdict"]
    temporal_verdict = verification["temporal_check"]["verdict"]
    if scientific_verdict == "reject":
        status = "reject"
        repair_scope = "scientific"
    elif temporal_verdict == "reject":
        status = "reject"
        repair_scope = "temporal"
    elif question_verdict == "reject":
        status = "reject"
        repair_scope = "question"
    elif temporal_verdict == "repair":
        if (
            question_verdict == "repair"
            and answer_verdict != "major_error"
            and supported_ratio >= 0.5
            and bool(verification.get("corrected_question"))
            and bool(verification.get("corrected_answer"))
        ):
            status = "repair"
            repair_scope = "temporal"
        else:
            status = "reject"
            repair_scope = "temporal"
    elif question_verdict == "repair":
        answer_repair_ready = (
            answer_verdict == "faithful"
            or bool(verification.get("corrected_answer"))
        )
        if (
            answer_verdict != "major_error"
            and supported_ratio >= 0.5
            and bool(verification.get("corrected_question"))
            and answer_repair_ready
        ):
            status = "repair"
            repair_scope = (
                "question"
                if answer_verdict == "faithful"
                else "question_and_answer"
            )
        else:
            status = "reject"
            repair_scope = "question"
    elif supported == len(verdicts) and answer_verdict == "faithful":
        status = "pass"
        repair_scope = "none"
    elif answer_verdict == "faithful" and supported_ratio >= 0.5:
        # The training Q/A itself is faithful; only claim audit metadata needs repair.
        status = "repair"
        repair_scope = "claims"
    elif (
        answer_verdict != "major_error"
        and supported_ratio >= 0.5
        and bool(verification.get("corrected_answer"))
    ):
        status = "repair"
        repair_scope = "answer"
    else:
        status = "reject"
        repair_scope = "answer"
    return VerificationDecision(
        status=status,
        repair_scope=repair_scope,
        supported_claims=supported,
        contradicted_claims=contradicted,
        insufficient_claims=insufficient,
        supported_ratio=round(supported_ratio, 4),
        answer_verdict=answer_verdict,
        question_verdict=question_verdict,
        scientific_verdict=scientific_verdict,
        temporal_verdict=temporal_verdict,
    )


def call_semantic_verifier(
    *,
    api_key: str,
    base_url: str,
    model: str,
    prompt: str,
    max_tokens: int = 12_288,
    thinking_enabled: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call an OpenAI-compatible verifier endpoint and require JSON output."""

    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=300.0, max_retries=0)
    request: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是独立的技术事实审校器。证据忠实性严格以所给原文为准；"
                    "科学正确性层必须使用可靠领域知识独立检查来源和 QA 是否存在事实、公式、计算、"
                    "单位、条件、方向、机制或内部一致性错误；经典方法身份识别和时效层也允许使用"
                    "相应领域知识。外部知识只能用于检查和否决，不能把来源未支持的命题判成 supported，"
                    "也不能用于补写 QA 事实。"
                    "必须输出符合用户 schema 的 JSON。"
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
        "stream": False,
        "extra_body": {
            "thinking": {"type": "enabled" if thinking_enabled else "disabled"}
        },
    }
    if thinking_enabled:
        request["reasoning_effort"] = "high"
    response = client.chat.completions.create(**request)
    message = response.choices[0].message
    content = message.content or ""
    if not content.strip():
        raise SemanticVerificationError("verifier returned empty content")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise SemanticVerificationError(f"verifier returned invalid JSON: {exc}") from exc
    return parsed, response.model_dump(mode="json")


def build_verified_record(
    *,
    record: dict[str, Any],
    verification: dict[str, Any],
    model: str,
    thinking_enabled: bool,
    verification_prompt_sha256: str | None = None,
) -> dict[str, Any]:
    decision = derive_verification_decision(verification)
    result = dict(record)
    result.pop("generated_requires_reasoning", None)
    result.pop("verified_requires_reasoning", None)
    result.pop("reasoning_requirement_match", None)
    result["verification_model_used"] = True
    result["semantic_verification"] = {
        "schema_version": SCHEMA_VERSION,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "thinking_enabled": thinking_enabled,
        "verification_prompt_sha256": verification_prompt_sha256,
        "status": decision.status,
        "repair_scope": decision.repair_scope,
        "supported_claims": decision.supported_claims,
        "contradicted_claims": decision.contradicted_claims,
        "insufficient_claims": decision.insufficient_claims,
        "supported_ratio": decision.supported_ratio,
        "answer_verdict": decision.answer_verdict,
        "question_verdict": decision.question_verdict,
        "scientific_verdict": decision.scientific_verdict,
        "temporal_verdict": decision.temporal_verdict,
        "reasoning_evaluation": "not_performed",
        **verification,
    }
    return result


def refresh_verified_record_decision(record: dict[str, Any]) -> dict[str, Any]:
    """Recompute deterministic gate fields without making another API call."""

    verification = record.get("semantic_verification")
    if not isinstance(verification, dict):
        raise SemanticVerificationError("record has no semantic_verification object")
    decision = derive_verification_decision(verification)
    result = dict(record)
    result.pop("generated_requires_reasoning", None)
    result.pop("verified_requires_reasoning", None)
    result.pop("reasoning_requirement_match", None)
    refreshed = dict(verification)
    for field in (
        "generated_requires_reasoning",
        "verified_requires_reasoning",
        "reasoning_requirement_match",
    ):
        refreshed.pop(field, None)
    refreshed_question = dict(refreshed.get("question_check") or {})
    for field in (
        "generated_requires_reasoning",
        "verified_requires_reasoning",
        "reasoning_requirement_reason",
        "reasoning_requirement_match",
    ):
        refreshed_question.pop(field, None)
    refreshed_question["issues"] = [
        issue
        for issue in refreshed_question.get("issues") or []
        if issue.get("issue_type") != "reasoning_requirement_mismatch"
    ]
    refreshed["question_check"] = refreshed_question
    refreshed.update(
        {
            "schema_version": SCHEMA_VERSION,
            "status": decision.status,
            "repair_scope": decision.repair_scope,
            "supported_claims": decision.supported_claims,
            "contradicted_claims": decision.contradicted_claims,
            "insufficient_claims": decision.insufficient_claims,
            "supported_ratio": decision.supported_ratio,
            "answer_verdict": decision.answer_verdict,
            "question_verdict": decision.question_verdict,
            "scientific_verdict": decision.scientific_verdict,
            "temporal_verdict": decision.temporal_verdict,
            "reasoning_evaluation": "not_performed",
        }
    )
    result["semantic_verification"] = refreshed
    return result


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
