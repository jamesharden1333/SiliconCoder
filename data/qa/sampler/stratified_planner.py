"""Deterministic tree-balanced sampling and exact finite-batch QA planning."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from version import CONTRACT_VERSION


ZH_RE = re.compile(r"[\u4e00-\u9fff]")


def load_sampling_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    with config_path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if value.get("contract_version") != CONTRACT_VERSION:
        raise ValueError(f"unsupported contract version in {config_path}")
    if value.get("sampling_strategy") != "tree_round_robin_exact_quota":
        raise ValueError(f"unsupported sampling strategy in {config_path}")
    if value.get("reasoning_requirement_strategy") != "content_gate":
        raise ValueError("reasoning_requirement_strategy must be content_gate")
    if value.get("language_strategy") != "source":
        raise ValueError("language_strategy must be source")
    if set(value.get("split_ratio") or {}) != {"train", "validation", "test"}:
        raise ValueError("split_ratio must contain train, validation, and test")
    if "difficulty_ratio" in value:
        raise ValueError("difficulty_ratio is not supported")
    for name in ("split_ratio",):
        ratios = value[name]
        if any(float(weight) < 0 for weight in ratios.values()):
            raise ValueError(f"{name} cannot contain negative weights")
        if sum(float(weight) for weight in ratios.values()) <= 0:
            raise ValueError(f"{name} needs a positive total weight")
    bounds = value.get("answer_length_chars")
    if (
        not isinstance(bounds, list)
        or len(bounds) != 2
        or not all(isinstance(bound, int) for bound in bounds)
        or bounds[0] < 0
        or bounds[0] > bounds[1]
    ):
        raise ValueError("answer_length_chars must be one valid [minimum, maximum] range")
    return value


def largest_remainder_quotas(total: int, ratios: Mapping[str, float]) -> dict[str, int]:
    """Convert ratios to exact finite-batch counts using Hamilton allocation."""

    if total < 0:
        raise ValueError("total cannot be negative")
    weight_total = sum(max(0.0, float(value)) for value in ratios.values())
    if weight_total <= 0:
        raise ValueError("at least one ratio must be positive")
    raw = {
        key: total * max(0.0, float(weight)) / weight_total
        for key, weight in ratios.items()
    }
    quotas = {key: int(value) for key, value in raw.items()}
    remaining = total - sum(quotas.values())
    order = sorted(raw, key=lambda key: (-(raw[key] - quotas[key]), key))
    for key in order[:remaining]:
        quotas[key] += 1
    return quotas


def _hash_int(seed: str | int, *parts: object) -> int:
    payload = "\0".join([str(seed), *(str(part) for part in parts)]).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _stable_order(values: Sequence[Any], seed: str | int, namespace: str) -> list[Any]:
    return sorted(values, key=lambda value: (_hash_int(seed, namespace, value), str(value)))


def sample_leaf_chunks_stratified(
    *,
    leaves: Mapping[str, dict[str, Any]],
    sampleable_chunks_by_leaf: Mapping[str, Sequence[str]],
    relation_lookup: Callable[[str, str], tuple[list[str], list[str]]],
    sample_count: int,
    min_candidate_count: int,
    seed: str | int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Sample unique chunk anchors while rotating across their owning trees.

    Every unique usable chunk is eligible. A leaf may therefore contribute
    multiple anchors in one run. For a multi-label chunk, one owning leaf is
    chosen deterministically from the usable assignments before tree-round-robin
    sampling, so that extra assignments do not increase its sampling probability.
    """

    assignments_by_chunk: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rejected_leaves = 0
    rejected_assignments = 0
    feasible_leaf_ids: set[str] = set()
    for leaf_id in sorted(sampleable_chunks_by_leaf):
        leaf = leaves.get(leaf_id)
        if leaf is None:
            continue
        options = _stable_order(
            list(dict.fromkeys(sampleable_chunks_by_leaf[leaf_id])),
            seed,
            f"chunks:{leaf_id}",
        )
        accepted_for_leaf = 0
        for chunk_id in options:
            if min_candidate_count > 0:
                related_leaves, candidate_pool = relation_lookup(leaf_id, chunk_id)
                if len(candidate_pool) < min_candidate_count:
                    rejected_assignments += 1
                    continue
            else:
                # The preparation stage only needs unique feasible anchors here;
                # it resolves the selected anchor's relation before writing targets.
                related_leaves = []
                candidate_pool = []
            assignments_by_chunk[chunk_id].append(
                {
                    "leaf": {
                        key: value
                        for key, value in leaf.items()
                        if key != "current_chunk_ids"
                    },
                    "current_chunk_id": chunk_id,
                    "related_leaf_ids": related_leaves,
                    "candidate_pool_count": len(candidate_pool),
                }
            )
            feasible_leaf_ids.add(leaf_id)
            accepted_for_leaf += 1
        if accepted_for_leaf == 0:
            rejected_leaves += 1

    # Multi-label chunks must not receive multiple chances in the random order.
    # Choose exactly one owning leaf first, then sample unique chunk anchors.
    feasible_by_tree: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk_id in sorted(assignments_by_chunk):
        assignments = assignments_by_chunk[chunk_id]
        chosen = min(
            assignments,
            key=lambda row: (
                _hash_int(
                    seed,
                    f"owner:{chunk_id}",
                    row["leaf"]["tree_name"],
                    row["leaf"]["leaf_id"],
                ),
                row["leaf"]["leaf_id"],
            ),
        )
        feasible_by_tree[str(chosen["leaf"].get("tree_name") or "unknown")].append(
            chosen
        )

    for tree_name, rows in list(feasible_by_tree.items()):
        feasible_by_tree[tree_name] = sorted(
            rows,
            key=lambda row: (
                _hash_int(
                    seed,
                    f"chunk-anchors:{tree_name}",
                    row["leaf"]["leaf_id"],
                    row["current_chunk_id"],
                ),
                row["leaf"]["leaf_id"],
                row["current_chunk_id"],
            ),
        )
    tree_order = _stable_order(list(feasible_by_tree), seed, "trees")
    sampled: list[dict[str, Any]] = []
    used_anchor_chunks: set[str] = set()
    positions: Counter[str] = Counter()
    round_index = 0
    while len(sampled) < sample_count:
        advanced_this_round = False
        for tree_name in tree_order:
            rows = feasible_by_tree[tree_name]
            position = positions[tree_name]
            if position >= len(rows):
                continue
            row = dict(rows[position])
            positions[tree_name] += 1
            advanced_this_round = True
            row["sample_rank"] = len(sampled) + 1
            row["sampling_metadata"] = {
                "strategy": "tree_round_robin_exact_quota",
                "sampling_unit": "unique_chunk_anchor",
                "tree_round": round_index,
                "tree_position": position,
            }
            sampled.append(row)
            used_anchor_chunks.add(row["current_chunk_id"])
            if len(sampled) >= sample_count:
                break
        if not advanced_this_round:
            break
        round_index += 1
    if len(sampled) != sample_count:
        raise ValueError(
            f"Could sample only {len(sampled)} unique feasible chunks, "
            f"requested {sample_count}"
        )
    tree_counts = Counter(row["leaf"]["tree_name"] for row in sampled)
    leaf_counts = Counter(row["leaf"]["leaf_id"] for row in sampled)
    summary = {
        "strategy": "tree_round_robin_exact_quota",
        "sampling_unit": "unique_chunk_anchor",
        "requested": sample_count,
        "feasible_leaf_count": len(feasible_leaf_ids),
        "feasible_chunk_count": len(assignments_by_chunk),
        "feasible_assignment_count": sum(
            len(assignments) for assignments in assignments_by_chunk.values()
        ),
        "multi_label_chunk_count": sum(
            len(assignments) > 1 for assignments in assignments_by_chunk.values()
        ),
        "rejected_leaf_count": rejected_leaves,
        "rejected_assignment_count": rejected_assignments,
        "available_tree_count": len(feasible_by_tree),
        "selected_tree_count": len(tree_counts),
        "selected_tree_counts": dict(sorted(tree_counts.items())),
        "selected_leaf_count": len(leaf_counts),
        "selected_leaf_max_anchor_count": max(leaf_counts.values(), default=0),
        "unique_anchor_chunk_count": len(used_anchor_chunks),
    }
    return sampled, summary


def _assign_categorical(
    rows: Sequence[dict[str, Any]],
    *,
    quotas: Mapping[str, int],
    eligible: Callable[[dict[str, Any]], Sequence[str]],
    seed: str | int,
    namespace: str,
) -> tuple[dict[int, str], dict[str, int]]:
    """Meet exact quotas while maximizing preferred row/category assignments."""

    preferred = {
        index: [
            option
            for option in dict.fromkeys(eligible(row))
            if option in quotas and quotas[option] > 0
        ]
        for index, row in enumerate(rows)
    }
    order = sorted(
        range(len(rows)),
        key=lambda index: (
            len(preferred[index]),
            _hash_int(seed, namespace, rows[index]["current_chunk_id"]),
        ),
    )

    # Max-flow finds the largest possible set of preferred assignments without
    # expanding each category quota into thousands of individual slots.
    categories = list(quotas)
    source = 0
    row_offset = 1
    category_offset = row_offset + len(rows)
    sink = category_offset + len(categories)
    graph: list[list[list[int]]] = [[] for _ in range(sink + 1)]

    def add_edge(start: int, end: int, capacity: int) -> list[int]:
        forward = [end, len(graph[end]), capacity]
        reverse = [start, len(graph[start]), 0]
        graph[start].append(forward)
        graph[end].append(reverse)
        return forward

    for index in order:
        add_edge(source, row_offset + index, 1)
    category_node = {
        category: category_offset + position
        for position, category in enumerate(categories)
    }
    preferred_edges: dict[tuple[int, str], list[int]] = {}
    for index in order:
        category_order = sorted(
            preferred[index],
            key=lambda category: (
                _hash_int(
                    seed,
                    namespace,
                    rows[index]["current_chunk_id"],
                    category,
                ),
                category,
            ),
        )
        for category in category_order:
            preferred_edges[(index, category)] = add_edge(
                row_offset + index,
                category_node[category],
                1,
            )
    for category in categories:
        add_edge(category_node[category], sink, int(quotas[category]))

    while True:
        levels = [-1] * len(graph)
        levels[source] = 0
        queue = [source]
        for node in queue:
            for target, _reverse_index, capacity in graph[node]:
                if capacity > 0 and levels[target] < 0:
                    levels[target] = levels[node] + 1
                    queue.append(target)
        if levels[sink] < 0:
            break
        positions = [0] * len(graph)

        def push(node: int, flow: int) -> int:
            if node == sink:
                return flow
            while positions[node] < len(graph[node]):
                edge = graph[node][positions[node]]
                target, reverse_index, capacity = edge
                if capacity > 0 and levels[target] == levels[node] + 1:
                    sent = push(target, min(flow, capacity))
                    if sent:
                        edge[2] -= sent
                        graph[target][reverse_index][2] += sent
                        return sent
                positions[node] += 1
            return 0

        while push(source, len(rows)):
            pass

    assigned = {
        index: category
        for (index, category), edge in preferred_edges.items()
        if edge[2] == 0
    }
    remaining = Counter(quotas)
    remaining.subtract(assigned.values())
    for index in order:
        if index in assigned:
            continue
        choices = [category for category, count in remaining.items() if count > 0]
        if not choices:
            raise AssertionError(f"{namespace} quotas were exhausted too early")
        category = min(
            choices,
            key=lambda value: (
                _hash_int(
                    seed,
                    namespace,
                    "fallback",
                    rows[index]["current_chunk_id"],
                    value,
                ),
                value,
            ),
        )
        assigned[index] = category
        remaining[category] -= 1

    counts = Counter(assigned.values())
    actual = {key: counts.get(key, 0) for key in quotas}
    if actual != dict(quotas):
        raise AssertionError(f"failed to satisfy exact {namespace} quotas")
    return assigned, actual


def assign_sampling_plans(
    samples: Sequence[dict[str, Any]],
    *,
    chunk_records: Mapping[str, dict[str, Any]],
    config: Mapping[str, Any],
    seed: str | int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Attach language/split plans without pre-assigning reasoning need.

    The content-aware relevance gate assigns ``requires_reasoning`` later after it
    has seen the complete current chunk and the reranked evidence.
    """

    rows = [dict(sample) for sample in samples]

    split_quotas = largest_remainder_quotas(len(rows), config["split_ratio"])
    split_assignment, split_actual = _assign_categorical(
        rows,
        quotas=split_quotas,
        eligible=lambda _row: tuple(config["split_ratio"]),
        seed=seed,
        namespace="split",
    )

    planned = []
    for index, row in enumerate(rows):
        record = chunk_records[row["current_chunk_id"]]
        keywords = record.get("key_words") or []
        keyword_text = keywords if isinstance(keywords, str) else " ".join(map(str, keywords))
        source_text = f"{record.get('summary') or ''} {keyword_text}"
        language = "zh" if ZH_RE.search(source_text) else "en"
        identity = "\0".join(
            [
                row["leaf"]["leaf_id"],
                row["current_chunk_id"],
                language,
            ]
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        length_range = config["answer_length_chars"]
        plan = {
            "sample_id": f"qa:{digest[:20]}",
            "bundle_id": f"{row['leaf']['leaf_id']}::{row['current_chunk_id']}",
            "contract_version": config["contract_version"],
            "language": language,
            "split": split_assignment[index],
            "answer_length_chars": [int(length_range[0]), int(length_range[1])],
            "reasoning_requirement_strategy": config[
                "reasoning_requirement_strategy"
            ],
        }
        row["qa_plan"] = plan
        planned.append(row)

    summary = {
        "strategy": config["sampling_strategy"],
        "contract_version": config["contract_version"],
        "reasoning_requirement_strategy": config[
            "reasoning_requirement_strategy"
        ],
        "reasoning_requirement_note": (
            "Assigned after full-content analysis; no reasoning or difficulty quota is forced."
        ),
        "split_target": split_quotas,
        "split_actual": split_actual,
        "language_actual": dict(
            Counter(row["qa_plan"]["language"] for row in planned)
        ),
    }
    return planned, summary
