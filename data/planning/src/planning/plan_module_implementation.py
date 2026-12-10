#!/usr/bin/env python3
"""Build one model-planning prompt for every module-implementation seed."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import sys

from planner_common import (
    add_common_arguments,
    check_seed,
    planning_preamble,
    prompt_with_packet,
    read_jsonl,
    selected_rows,
    source_packet,
    write_jsonl,
)
from prompt_templates import MODULE_IMPLEMENTATION_PROMPT


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_arguments(parser, task_name="module-implementation")
    args = parser.parse_args()
    if args.max_source_chars < 1000:
        parser.error("--max-source-chars must be at least 1000")
    preamble = planning_preamble(parser, args)

    output_rows = []
    for seed in selected_rows(read_jsonl(args.seeds), args.limit):
        check_seed(seed, "module_implementation")
        packet = {
            "task_type": "module_implementation",
            "seed_id": seed["seed_id"],
            "seed": source_packet(args.source_root, seed, args.max_source_chars),
        }
        output_rows.append(
            {
                "seed_id": seed["seed_id"],
                "prompt": prompt_with_packet(
                    MODULE_IMPLEMENTATION_PROMPT, "SOURCE_PACKET", packet, preamble=preamble
                ),
            }
        )
    count = write_jsonl(args.output, output_rows)
    print(f"wrote {count} module-implementation planning prompts to {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
