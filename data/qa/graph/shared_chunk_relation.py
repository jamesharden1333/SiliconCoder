"""Read a persisted shared-chunk leaf graph as a retrieval relation index."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .multilabel_tree import TreeMultilabelMapping


@dataclass(frozen=True)
class SharedChunkRelationIndex:
    """Leaf adjacency recovered from shared-chunk graph edges."""

    related_leaves_by_leaf: dict[str, tuple[str, ...]]
    metadata: dict[str, Any]
    node_count: int
    edge_count: int
    relation_evidence_count: int

    def candidate_pool_for_leaf(
        self,
        current_leaf: str,
        current_chunk: str,
        leaf_to_chunks: dict[str, list[str]],
    ) -> tuple[list[str], list[str]]:
        """Return all direct leaf neighbors and their chunk-library IDs."""

        related = list(self.related_leaves_by_leaf.get(current_leaf, ()))
        pool: set[str] = set()
        for leaf_id in related:
            pool.update(leaf_to_chunks.get(leaf_id, ()))
        pool.discard(current_chunk)
        return related, sorted(pool)


def load_shared_chunk_relation_graph(
    path: Path,
    *,
    leaves: dict[str, dict[str, Any]],
    mapping: TreeMultilabelMapping,
    required_edge_scope: str | None = None,
) -> SharedChunkRelationIndex:
    """Load and validate a graph without falling back to implicit cross-tree links."""

    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    metadata = payload.get("metadata")
    nodes = payload.get("nodes")
    edges = payload.get("edges")
    if not isinstance(metadata, dict):
        raise ValueError(f"Relation graph {path} has no metadata object")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError(f"Relation graph {path} must contain node and edge arrays")

    edge_scope = str(metadata.get("edge_scope") or "")
    if required_edge_scope and edge_scope != required_edge_scope:
        raise ValueError(
            f"Relation graph edge_scope={edge_scope!r}; expected {required_edge_scope!r}"
        )

    graph_node_ids = [str(node.get("id") or "") for node in nodes]
    if any(not node_id for node_id in graph_node_ids):
        raise ValueError(f"Relation graph {path} contains a node without an id")
    if len(set(graph_node_ids)) != len(graph_node_ids):
        raise ValueError(f"Relation graph {path} contains duplicate node ids")
    tree_leaf_ids = set(leaves)
    graph_leaf_ids = set(graph_node_ids)
    if graph_leaf_ids != tree_leaf_ids:
        missing = sorted(tree_leaf_ids - graph_leaf_ids)[:5]
        extra = sorted(graph_leaf_ids - tree_leaf_ids)[:5]
        raise ValueError(
            "Relation graph nodes do not match the selected tree root; "
            f"missing={missing}, extra={extra}"
        )

    related: dict[str, set[str]] = defaultdict(set)
    seen_edges: set[tuple[str, str]] = set()
    evidence_count = 0
    for index, edge in enumerate(edges, start=1):
        if not isinstance(edge, dict):
            raise ValueError(f"Relation graph edge {index} is not an object")
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if source not in tree_leaf_ids or target not in tree_leaf_ids:
            raise ValueError(f"Relation graph edge {index} references an unknown leaf")
        if source == target:
            raise ValueError(f"Relation graph edge {index} is a self-loop")
        pair = tuple(sorted((source, target)))
        if pair in seen_edges:
            raise ValueError(f"Relation graph contains duplicate edge {pair}")
        seen_edges.add(pair)

        if required_edge_scope == "intra-tree":
            if bool(edge.get("cross_tree")):
                raise ValueError(f"Relation graph edge {index} is marked cross-tree")
            if leaves[source]["tree_name"] != leaves[target]["tree_name"]:
                raise ValueError(f"Relation graph edge {index} crosses tree boundaries")

        shared_chunk_ids = edge.get("shared_chunk_ids")
        if not isinstance(shared_chunk_ids, list) or not shared_chunk_ids:
            raise ValueError(f"Relation graph edge {index} has no shared_chunk_ids")
        normalized_chunks = tuple(dict.fromkeys(map(str, shared_chunk_ids)))
        if int(edge.get("shared_chunk_count") or 0) != len(normalized_chunks):
            raise ValueError(f"Relation graph edge {index} has inconsistent evidence count")
        for chunk_id in normalized_chunks:
            selected = mapping.current_chunk_to_selected_leaves.get(chunk_id, ())
            if source not in selected or target not in selected:
                raise ValueError(
                    f"Relation graph edge {index} cites chunk {chunk_id!r} "
                    "without matching tree assignments"
                )
            evidence_count += 1
        related[source].add(target)
        related[target].add(source)

    normalized_related = {
        leaf_id: tuple(sorted(neighbors)) for leaf_id, neighbors in related.items()
    }

    return SharedChunkRelationIndex(
        related_leaves_by_leaf=normalized_related,
        metadata=metadata,
        node_count=len(nodes),
        edge_count=len(edges),
        relation_evidence_count=evidence_count,
    )
