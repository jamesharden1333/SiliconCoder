#!/usr/bin/env python3
"""Build one Debug planning prompt for each software source file."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import hashlib
import logging
import sys
from pathlib import Path

from planner_common import (
    prompt_with_packet,
    read_jsonl,
    selected_rows,
    source_packet,
    write_jsonl,
)
from prompt_templates import DEBUG_PROMPT
from software_context import (
    SOFTWARE_CONTEXTS,
    debug_software_packet,
    normalize_software,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        "--seeds",
        dest="input",
        type=Path,
        required=True,
        help="JSONL rows containing software and file_path",
    )
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-source-chars", type=int, default=160_000)
    parser.add_argument(
        "--min-code-lines",
        type=int,
        default=20,
        help="minimum significant lines enforced by the model (default: 20)",
    )
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.max_source_chars < 1000:
        parser.error("--max-source-chars must be at least 1000")
    if args.min_code_lines < 1:
        parser.error("--min-code-lines must be positive")

    log_path = args.output.parent / "logs" / "planning.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    logger = logging.getLogger(__name__)

    output_rows = []
    for row in selected_rows(read_jsonl(args.input), args.limit):
        raw_software = row.get("software")
        if not isinstance(raw_software, str) or not raw_software.strip():
            raise ValueError("every Debug input row must contain software")
        software = normalize_software(raw_software)
        if software not in SOFTWARE_CONTEXTS:
            raise ValueError(f"unknown software {software!r}")

        file_path = row.get("file_path") or row.get("seed_file")
        if not isinstance(file_path, str) or not file_path:
            raise ValueError("every Debug input row must contain file_path")
        seed_id = row.get("seed_id")
        if seed_id is None:
            seed_id = (
                "debug_"
                + hashlib.sha256(f"{software}\0{file_path}".encode()).hexdigest()[:16]
            )
        if not isinstance(seed_id, str) or not seed_id:
            raise ValueError("seed_id must be a non-empty string when supplied")

        full_source = source_packet(args.source_root, row, args.max_source_chars)
        source_profile = full_source.get("source_profile", {})
        source = {
            "file_path": full_source["file_path"],
            "source_sha256": full_source["source_sha256"],
            "significant_lines": source_profile.get("significant_lines", 0),
            "source_excerpt": full_source["source_excerpt"],
        }
        packet = {
            **debug_software_packet(software),
            "source": source,
            "minimum_significant_lines": args.min_code_lines,
        }
        output_rows.append(
            {
                "seed_id": seed_id,
                "prompt": prompt_with_packet(DEBUG_PROMPT, "DEBUG_INPUT", packet),
            }
        )
    count = write_jsonl(args.output, output_rows)
    logger.info("Built %d Debug planning prompts", count)
    print(f"wrote {count} debug planning prompts to {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
