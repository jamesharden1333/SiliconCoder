"""Deterministic two-layer routing for post-V13 CoT enrichment."""

from __future__ import annotations

import copy
import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from contracts.connected_qa import validate_contract_record
from version import COT_CONTRACT_VERSION


ROUTING_POLICY_VERSION = "v13_cot_two_layer_exact_quota_v1"
ENRICHMENT_CONTRACT_VERSION = COT_CONTRACT_VERSION

ROUTE_NONE = "none_CoT"
ROUTE_Q_ONLY = "q_only"
ROUTE_HACK_LONG_THOUGHT = "hack_long_thought"
ROUTE_LEIYU = "leiyu"
THINKING_ROUTES = (ROUTE_Q_ONLY, ROUTE_HACK_LONG_THOUGHT, ROUTE_LEIYU)

_ENRICHMENT_FIELDS = {"none_CoT", "thinking_path", "thinking"}


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _decimal_ratio(value: Any, label: str) -> Decimal:
    try:
        ratio = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be a decimal ratio") from exc
    if not ratio.is_finite() or ratio < 0 or ratio > 1:
        raise ValueError(f"{label} must be between 0 and 1")
    return ratio


def normalize_route_ratios(values: Mapping[str, Any]) -> dict[str, Decimal]:
    if set(values) != set(THINKING_ROUTES):
        raise ValueError(
            "route ratios must contain exactly: " + ", ".join(THINKING_ROUTES)
        )
    ratios = {
        route: _decimal_ratio(values[route], f"route ratio {route}")
        for route in THINKING_ROUTES
    }
    if sum(ratios.values(), Decimal(0)) != Decimal(1):
        raise ValueError("thinking route ratios must sum exactly to 1")
    return ratios


def hamilton_counts(
    total: int,
    ratios: Mapping[str, Decimal],
    order: Sequence[str],
) -> dict[str, int]:
    """Allocate an exact finite-batch quota with deterministic tie-breaking."""

    if total < 0:
        raise ValueError("total must be non-negative")
    if set(ratios) != set(order):
        raise ValueError("ratio keys and allocation order differ")
    if sum(ratios.values(), Decimal(0)) != Decimal(1):
        raise ValueError("allocation ratios must sum exactly to 1")

    quotas = {name: Decimal(total) * ratios[name] for name in order}
    counts = {name: int(quotas[name]) for name in order}
    remaining = total - sum(counts.values())
    ranked = sorted(
        order,
        key=lambda name: (-(quotas[name] - counts[name]), order.index(name)),
    )
    for name in ranked[:remaining]:
        counts[name] += 1
    if sum(counts.values()) != total:
        raise AssertionError("Hamilton allocation did not preserve the batch size")
    return counts


def _stable_rank(sample_id: str, seed: str, phase: str) -> str:
    return canonical_hash({"sample_id": sample_id, "seed": seed, "phase": phase})


def _validated_inputs(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise ValueError(f"input record {index} must be an object")
        if _ENRICHMENT_FIELDS & set(record):
            raise ValueError(f"input record {index} is already CoT-enriched")
        validate_contract_record(record)
        if record.get("status") != "verified_pass":
            raise ValueError(f"input record {index} is not a verified V13 pass")
        if record.get("cot") is not False:
            raise ValueError(f"input record {index} must be a native cot=false V13 row")
        sample_id = record.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise ValueError(f"input record {index} has no sample_id")
        if sample_id in seen:
            raise ValueError(f"duplicate sample_id: {sample_id}")
        seen.add(sample_id)
        normalized.append(
            {
                "sample_id": sample_id,
                "source_sha256": canonical_hash(record),
            }
        )
    return normalized


def build_routing_plan(
    records: Sequence[dict[str, Any]],
    *,
    cot_ratio: Any,
    route_ratios: Mapping[str, Any],
    seed: str,
) -> dict[str, Any]:
    """Build an order-independent, exact-quota route manifest."""

    if not isinstance(seed, str) or not seed:
        raise ValueError("routing seed must be a non-empty string")
    inputs = _validated_inputs(records)
    first_ratio = _decimal_ratio(cot_ratio, "cot_ratio")
    normalized_routes = normalize_route_ratios(route_ratios)

    first_counts = hamilton_counts(
        len(inputs),
        {"thinking": first_ratio, "none": Decimal(1) - first_ratio},
        ("thinking", "none"),
    )
    first_ranked = sorted(
        inputs,
        key=lambda item: (
            _stable_rank(item["sample_id"], seed, "thinking-selection"),
            item["sample_id"],
        ),
    )
    selected_ids = {
        item["sample_id"] for item in first_ranked[: first_counts["thinking"]]
    }
    selected = [item for item in inputs if item["sample_id"] in selected_ids]
    route_counts = hamilton_counts(
        len(selected), normalized_routes, THINKING_ROUTES
    )
    route_ranked = sorted(
        selected,
        key=lambda item: (
            _stable_rank(item["sample_id"], seed, "thinking-route"),
            item["sample_id"],
        ),
    )
    route_by_id: dict[str, str] = {}
    offset = 0
    for route in THINKING_ROUTES:
        next_offset = offset + route_counts[route]
        for item in route_ranked[offset:next_offset]:
            route_by_id[item["sample_id"]] = route
        offset = next_offset

    items = []
    for item in sorted(inputs, key=lambda value: value["sample_id"]):
        route = route_by_id.get(item["sample_id"], ROUTE_NONE)
        items.append(
            {
                **item,
                "route": route,
                "none_CoT": route == ROUTE_NONE,
            }
        )
    input_fingerprint = canonical_hash(sorted(inputs, key=lambda item: item["sample_id"]))
    config = {
        "policy_version": ROUTING_POLICY_VERSION,
        "enrichment_contract_version": ENRICHMENT_CONTRACT_VERSION,
        "seed": seed,
        "cot_ratio": str(first_ratio),
        "route_ratios": {
            route: str(normalized_routes[route]) for route in THINKING_ROUTES
        },
    }
    return {
        **config,
        "config_fingerprint": canonical_hash(config),
        "input_fingerprint": input_fingerprint,
        "input_count": len(inputs),
        "first_gate_counts": first_counts,
        "thinking_route_counts": route_counts,
        "items": items,
    }


def enrich_record(
    original: dict[str, Any],
    route: str,
    thinking: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preserve V13 fields byte-for-value and append only enrichment fields."""

    validate_contract_record(original)
    output = copy.deepcopy(original)
    output["none_CoT"] = route == ROUTE_NONE
    if route != ROUTE_NONE:
        if route not in THINKING_ROUTES:
            raise ValueError(f"unsupported thinking route: {route}")
        if not isinstance(thinking, dict):
            raise ValueError("a selected thinking route requires a result object")
        output["thinking_path"] = route
        output["thinking"] = copy.deepcopy(thinking)
    validate_enriched_record(output, expected_original=original)
    return output


def base_v13_record(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in _ENRICHMENT_FIELDS}


def validate_enriched_record(
    record: dict[str, Any],
    *,
    expected_original: dict[str, Any] | None = None,
) -> None:
    if not isinstance(record, dict):
        raise ValueError("enriched record must be an object")
    if not isinstance(record.get("none_CoT"), bool):
        raise ValueError("none_CoT must be a boolean")
    base = base_v13_record(record)
    if expected_original is not None and base != expected_original:
        raise ValueError("CoT enrichment modified an original V13 field")
    validate_contract_record(base)

    if record["none_CoT"]:
        if set(record) - set(base) != {"none_CoT"}:
            raise ValueError("none_CoT records may add only the none_CoT field")
        return

    if set(record) - set(base) != {"none_CoT", "thinking_path", "thinking"}:
        raise ValueError("thinking records have invalid enrichment fields")
    route = record.get("thinking_path")
    result = record.get("thinking")
    if route not in THINKING_ROUTES or not isinstance(result, dict):
        raise ValueError("selected records need a valid thinking path and result")
    if result.get("route") != route:
        raise ValueError("thinking.route does not match thinking_path")
    if not isinstance(result.get("status"), str) or not result["status"]:
        raise ValueError("thinking.status must be a non-empty string")
    if not isinstance(result.get("eligible_for_sft"), bool):
        raise ValueError("thinking.eligible_for_sft must be a boolean")

    status = result["status"]
    if route == ROUTE_LEIYU:
        if (
            set(result)
            != {"adapter_version", "route", "status", "eligible_for_sft", "detail"}
            or result.get("adapter_version") != "leiyu_placeholder_v1"
            or status != "not_implemented"
            or result["eligible_for_sft"]
            or not isinstance(result.get("detail"), str)
        ):
            raise ValueError("the Leiyu placeholder must be non-trainable")
        return
    if status == "error":
        if result["eligible_for_sft"] or not isinstance(result.get("error"), str):
            raise ValueError("error results must be non-trainable and describe the error")
        return
    for field in ("reasoning_content", "answer_content", "formatted_output"):
        if not isinstance(result.get(field), str) or not result[field].strip():
            raise ValueError(f"completed {route} result needs {field}")
    if route == ROUTE_Q_ONLY:
        if status not in {"pass", "reject", "insufficient_reference"}:
            raise ValueError("Q-only status is invalid")
        if result["eligible_for_sft"] is not (status == "pass"):
            raise ValueError("only Q-only pass results may enter SFT")
        if not isinstance(result.get("verifier"), dict):
            raise ValueError("completed Q-only result needs its verifier audit")
    elif route == ROUTE_HACK_LONG_THOUGHT:
        if status != "generated" or not result["eligible_for_sft"]:
            raise ValueError("completed long-thought output must be generated")
        notes = result.get("thinking_trace")
        if not isinstance(notes, list) or not notes or not all(
            isinstance(item, str) and item for item in notes
        ):
            raise ValueError("long-thought output needs a non-empty thinking_trace")


def build_mixed_train_record(enriched: dict[str, Any]) -> dict[str, Any]:
    """Create a contract-valid training envelope without pretending it is V13."""

    validate_enriched_record(enriched)
    base = base_v13_record(enriched)
    split_eligible = base["split"] == "train"
    if enriched["none_CoT"]:
        training = {
            "eligible": split_eligible,
            "format": "answer_only" if split_eligible else "excluded",
            "messages": copy.deepcopy(base["messages"]) if split_eligible else [],
        }
        disposition = "train" if split_eligible else "audit_only"
    else:
        result = enriched["thinking"]
        eligible = bool(result["eligible_for_sft"]) and split_eligible
        training = {
            "eligible": eligible,
            "format": "cot" if eligible else "excluded",
            "messages": (
                [
                    {"role": "user", "content": base["question"]},
                    {"role": "assistant", "content": result["formatted_output"]},
                ]
                if eligible
                else []
            ),
        }
        disposition = "train" if eligible else "audit_only"
    return {
        "enrichment_contract_version": ENRICHMENT_CONTRACT_VERSION,
        "sample_id": base["sample_id"],
        "base_v13": copy.deepcopy(base),
        "none_CoT": enriched["none_CoT"],
        "thinking_path": enriched.get("thinking_path"),
        "thinking": copy.deepcopy(enriched.get("thinking")),
        "disposition": disposition,
        "training": training,
    }


def validate_mixed_train_record(record: dict[str, Any]) -> None:
    required = {
        "enrichment_contract_version",
        "sample_id",
        "base_v13",
        "none_CoT",
        "thinking_path",
        "thinking",
        "disposition",
        "training",
    }
    if not isinstance(record, dict) or set(record) != required:
        raise ValueError("mixed training record has invalid fields")
    if record.get("enrichment_contract_version") != ENRICHMENT_CONTRACT_VERSION:
        raise ValueError("mixed training contract version is invalid")
    base = record.get("base_v13")
    if not isinstance(base, dict):
        raise ValueError("mixed training record needs base_v13")
    validate_contract_record(base)
    if record.get("sample_id") != base.get("sample_id"):
        raise ValueError("mixed training sample_id does not match base_v13")
    enriched = copy.deepcopy(base)
    enriched["none_CoT"] = record.get("none_CoT")
    if not record.get("none_CoT"):
        enriched["thinking_path"] = record.get("thinking_path")
        enriched["thinking"] = record.get("thinking")
    elif record.get("thinking_path") is not None or record.get("thinking") is not None:
        raise ValueError("none_CoT mixed row cannot carry thinking")
    validate_enriched_record(enriched, expected_original=base)
    expected = build_mixed_train_record(enriched)
    if record != expected:
        raise ValueError("mixed training record is internally inconsistent")
