#!/usr/bin/env python3
"""Build feature-planning prompts from one anchor seed and two retrieved files."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import sys
from pathlib import Path
from typing import Any

from planner_common import (
    add_common_arguments,
    check_seed,
    planning_preamble,
    prompt_with_packet,
    read_jsonl,
    selected_rows,
    seed_file,
    source_packet,
    write_jsonl,
)
from prompt_templates import FEATURE_IMPLEMENTATION_PROMPT


def retrieval_index(path: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(path):
        seed_id = row.get("seed_id") or row.get("retrieval_anchor_seed_id")
        if not isinstance(seed_id, str) or not seed_id:
            raise ValueError("every RAG row must contain seed_id")
        if seed_id in result:
            raise ValueError(f"duplicate RAG row for {seed_id}")
        result[seed_id] = row
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_arguments(parser, task_name="feature-implementation")
    parser.add_argument("--rag", type=Path, required=True, help="retrieval JSONL with two files per seed")
    args = parser.parse_args()
    if args.max_source_chars < 3000:
        parser.error("--max-source-chars must be at least 3000")
    preamble = planning_preamble(parser, args)

    rag_by_seed = retrieval_index(args.rag)
    output_rows = []
    for seed in selected_rows(read_jsonl(args.seeds), args.limit):
        check_seed(seed, "feature_implementation")
        seed_id = seed["seed_id"]
        rag = rag_by_seed.get(seed_id)
        if rag is None:
            raise ValueError(f"missing RAG row for {seed_id}")
        retrieved = rag.get("retrieved")
        if not isinstance(retrieved, list) or len(retrieved) != 2:
            raise ValueError(f"RAG row for {seed_id} must contain exactly two retrieved files")

        metadata_rows = [seed, *retrieved]
        files = [seed_file(item) for item in metadata_rows]
        if len(set(files)) != 3:
            raise ValueError(f"feature materials for {seed_id} must be three distinct files")

        per_material_budget = max(args.max_source_chars // 3, 1000)
        materials = []
        for index, metadata in enumerate(metadata_rows, 1):
            material = source_packet(args.source_root, metadata, per_material_budget)
            material["material_id"] = f"material_{index}"
            material["relation_to_anchor"] = (
                "anchor" if index == 1 else metadata.get("relation_to_anchor", "retrieved")
            )
            materials.append(material)

        packet = {
            "task_type": "feature_implementation",
            "retrieval_anchor_seed_id": seed_id,
            "planning_policy": "synthesize_one_new_coherent_feature_from_all_materials",
            "materials": materials,
        }
        output_rows.append(
            {
                "retrieval_anchor_seed_id": seed_id,
                "material_files": files,
                "planning_role_policy": "synthesize_one_new_coherent_feature_from_all_materials",
                "prompt": prompt_with_packet(
                    FEATURE_IMPLEMENTATION_PROMPT, "MATERIAL_PACKET", packet, preamble=preamble
                ),
            }
        )

    count = write_jsonl(args.output, output_rows)
    print(f"wrote {count} feature-implementation planning prompts to {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
