#!/usr/bin/env python3
"""Plan chunk-combination jobs for guide-driven Blueprint generation.

Deterministic stage: consumes the prefilter-kept chunks of one software and
emits a job plan. Single jobs anchor one chunk; composite jobs bind 2-4
nearby chunks from the same page (or adjacent pages for sparse guides) and
attach surrounding chunks as orientation context. No LLM calls happen here.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SINGLE_TASK_TYPES = ("atomic_coding", "parameterized_code_generation", "code_completion")
COMPOSITE_TASK_TYPES = {
    2: ("debugging_code_repair", "workflow_coding"),
    3: ("workflow_coding", "multi_skill_composition"),
    4: ("multi_skill_composition",),
}
RELATIONS = (
    "prerequisite",
    "workflow_sequence",
    "producer_consumer",
    "shared_object",
    "debugging_dependency",
)
CONTEXT_WINDOW = 2  # chunks above/below each source chunk used as orientation


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def plan_singles(
    kept: list[dict[str, Any]], *, count: int, rng: random.Random
) -> list[list[str]]:
    by_page: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk in kept:
        by_page[chunk["page"]].append(chunk)
    for page in by_page:
        by_page[page].sort(key=lambda c: c["chunk_sequence"])
    pages = sorted(by_page)
    # Full-coverage runs deliberately include every prefilter-kept chunk.  The
    # Blueprint evidence gate remains responsible for skipping weak fragments.
    if count >= len(kept):
        return [
            [chunk["chunk_id"]]
            for chunk in sorted(kept, key=lambda c: c["chunk_sequence"])
        ]
    # Sampled runs prefer meaty chunks while keeping pages represented.
    candidates = [c for c in kept if c["content_chars"] >= 350]
    rng.shuffle(candidates)
    candidates.sort(key=lambda c: -min(c["content_chars"], 2600))
    per_page_cap = max(1, count // max(len(pages), 1) + 1)
    used_pages: dict[str, int] = defaultdict(int)
    picked: list[dict[str, Any]] = []
    for chunk in candidates:
        if len(picked) >= count:
            break
        if used_pages[chunk["page"]] >= per_page_cap:
            continue
        picked.append(chunk)
        used_pages[chunk["page"]] += 1
    return [[chunk["chunk_id"]] for chunk in picked]


def plan_composites(
    kept: list[dict[str, Any]], *, count: int, rng: random.Random, sizes: tuple[int, ...] = (2, 3, 4)
) -> list[list[str]]:
    by_page: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk in kept:
        by_page[chunk["page"]].append(chunk)
    for page in by_page:
        by_page[page].sort(key=lambda c: c["chunk_sequence"])

    size_cycle = []
    while len(size_cycle) < count:
        size_cycle.extend(sizes)

    groups: list[list[str]] = []
    used: set[str] = set()
    pages = sorted(by_page, key=lambda p: -len(by_page[p]))
    page_cursor = 0
    for size in size_cycle[:count]:
        group: list[str] | None = None
        for _ in range(len(pages)):
            page = pages[page_cursor % len(pages)]
            page_cursor += 1
            members = [c for c in by_page[page] if c["chunk_id"] not in used]
            if len(members) < size:
                continue
            # Slide a window over the page and take the group with the
            # highest combined content weight.
            best: list[dict[str, Any]] | None = None
            best_score = -1.0
            for start in range(0, len(members) - size + 1):
                window = members[start : start + size]
                score = sum(min(c["content_chars"], 2600) for c in window)
                if score > best_score:
                    best, best_score = window, score
            if best:
                group = [c["chunk_id"] for c in best]
                used.update(group)
                break
        if group:
            groups.append(group)
    return groups


def plan_overlapping_windows(
    kept: list[dict[str, Any]], *, sizes: tuple[int, ...] = (2, 3, 4)
) -> list[list[str]]:
    """Every consecutive window on a page. Chunks may appear in many jobs."""
    by_page: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for chunk in kept:
        by_page[chunk["page"]].append(chunk)
    groups: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for page in sorted(by_page):
        members = sorted(by_page[page], key=lambda c: c["chunk_sequence"])
        for size in sizes:
            if len(members) < size:
                continue
            for start in range(0, len(members) - size + 1):
                ids = tuple(c["chunk_id"] for c in members[start : start + size])
                if ids in seen:
                    continue
                seen.add(ids)
                groups.append(list(ids))
    return groups


def plan_cross_page_pairs(
    kept: list[dict[str, Any]], *, partners: int
) -> list[list[str]]:
    """Pair each chunk with `partners` chunks from other pages."""
    if partners <= 0 or len(kept) < 2:
        return []
    ordered = sorted(kept, key=lambda c: c["chunk_sequence"])
    groups: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    pages = sorted({chunk["page"] for chunk in ordered})
    by_page = defaultdict(list)
    for chunk in ordered:
        by_page[chunk["page"]].append(chunk)
    for left_page, right_page in zip(pages, pages[1:]):
        left = by_page[left_page][-1]
        right = by_page[right_page][0]
        key = tuple(sorted((left["chunk_id"], right["chunk_id"])))
        if key not in seen:
            seen.add(key)
            groups.append([left["chunk_id"], right["chunk_id"]])
    step = max(len(ordered) // (partners + 1), 1)
    for index, source in enumerate(ordered):
        added = 0
        for offset in range(1, len(ordered)):
            destination = ordered[(index + offset * step) % len(ordered)]
            if destination["page"] == source["page"]:
                continue
            key = tuple(sorted((source["chunk_id"], destination["chunk_id"])))
            if key in seen:
                continue
            seen.add(key)
            groups.append([source["chunk_id"], destination["chunk_id"]])
            added += 1
            if added >= partners:
                break
    return groups


def job_fingerprint(job: dict[str, Any]) -> tuple[frozenset[str], str]:
    return (frozenset(job.get("source_chunk_ids") or []), str(job.get("task_type") or ""))


def context_ids_for(
    source_ids: list[str],
    all_chunks: list[dict[str, Any]],
    *,
    window: int = CONTEXT_WINDOW,
) -> list[str]:
    ordered = sorted(all_chunks, key=lambda c: c["chunk_sequence"])
    index_by_id = {chunk["chunk_id"]: index for index, chunk in enumerate(ordered)}
    context: list[str] = []
    for source_id in source_ids:
        index = index_by_id[source_id]
        for offset in range(-window, window + 1):
            pos = index + offset
            if pos < 0 or pos >= len(ordered):
                continue
            candidate = ordered[pos]["chunk_id"]
            if candidate not in source_ids and candidate not in context:
                context.append(candidate)
    return context


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kept-chunks", required=True, type=Path)
    parser.add_argument("--all-chunks", required=True, type=Path, help="full chunk file for context lookup")
    parser.add_argument("--software", required=True)
    parser.add_argument("--single", type=int, default=30)
    parser.add_argument("--composite", type=int, default=30)
    parser.add_argument("--single-angles", type=int, default=1)
    parser.add_argument("--composite-angles", type=int, default=1)
    parser.add_argument(
        "--composite-mode",
        choices=("exclusive", "overlap"),
        default="exclusive",
        help="exclusive uses each chunk in at most one composite; overlap emits every window",
    )
    parser.add_argument(
        "--cross-page-partners",
        type=int,
        default=0,
        help="pair each chunk with this many chunks from other pages",
    )
    parser.add_argument("--id-start", type=int, default=1)
    parser.add_argument("--page-include-regex")
    parser.add_argument("--page-exclude-regex")
    parser.add_argument(
        "--exclude-jobs",
        type=Path,
        action="append",
        default=[],
        help="skip jobs whose source set + task_type already appear in these jsonl files",
    )
    parser.add_argument("--seed", type=int, default=20260901)
    parser.add_argument("--context-window", type=int, default=CONTEXT_WINDOW)
    parser.add_argument(
        "--group-order",
        choices=("interleave", "singles-first"),
        default="interleave",
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    kept = read_jsonl(args.kept_chunks)
    if args.page_include_regex:
        include = re.compile(args.page_include_regex)
        kept = [chunk for chunk in kept if include.search(str(chunk.get("page") or ""))]
    if args.page_exclude_regex:
        exclude = re.compile(args.page_exclude_regex)
        kept = [chunk for chunk in kept if not exclude.search(str(chunk.get("page") or ""))]
    all_chunks = read_jsonl(args.all_chunks)
    software = args.software

    single_groups = plan_singles(kept, count=args.single, rng=rng)
    if args.composite_mode == "overlap":
        composite_groups = plan_overlapping_windows(kept)
        if args.composite:
            composite_groups = composite_groups[: args.composite]
    else:
        composite_groups = plan_composites(kept, count=args.composite, rng=rng)
    if args.cross_page_partners:
        composite_groups.extend(
            plan_cross_page_pairs(kept, partners=args.cross_page_partners)
        )
    seen_groups: set[tuple[str, ...]] = set()
    unique_composites: list[list[str]] = []
    for group in composite_groups:
        key = tuple(group)
        if key in seen_groups:
            continue
        seen_groups.add(key)
        unique_composites.append(group)
    composite_groups = unique_composites

    blocked = {
        job_fingerprint(row)
        for path in args.exclude_jobs
        for row in read_jsonl(path)
    }

    jobs: list[dict[str, Any]] = []
    sequence = args.id_start - 1
    angles = max(1, args.single_angles)
    for group in single_groups:
        for angle in range(angles):
            sequence += 1
            task_type = (
                SINGLE_TASK_TYPES[angle % len(SINGLE_TASK_TYPES)]
                if angles > 1
                else SINGLE_TASK_TYPES[(sequence - 1) % len(SINGLE_TASK_TYPES)]
            )
            job = {
                "task_id": f"GUIDE-{software[:2].upper()}-{sequence:04d}",
                "software": software,
                "mode": "single",
                "task_type": task_type,
                "difficulty": "D1" if sequence % 2 else "D2",
                "relation": None,
                "source_chunk_ids": group,
                "context_chunk_ids": context_ids_for(
                    group, all_chunks, window=args.context_window
                ),
            }
            if job_fingerprint(job) in blocked:
                sequence -= 1
                continue
            jobs.append(job)
    composite_angles = max(1, args.composite_angles)
    for group in composite_groups:
        size = len(group)
        types = COMPOSITE_TASK_TYPES.get(size, ("multi_skill_composition",))
        angle_types = types if composite_angles > 1 else (
            types[(len(jobs)) % len(types)],
        )
        angle_types = list(angle_types)[:composite_angles]
        for task_type in angle_types:
            sequence += 1
            job = {
                "task_id": f"GUIDE-{software[:2].upper()}-{sequence:04d}",
                "software": software,
                "mode": "composite",
                "task_type": task_type,
                "difficulty": {2: "D3", 3: "D3", 4: "D4"}.get(size, "D4"),
                "relation": RELATIONS[sequence % len(RELATIONS)],
                "source_chunk_ids": group,
                "context_chunk_ids": context_ids_for(
                    group, all_chunks, window=args.context_window
                ),
            }
            if job_fingerprint(job) in blocked:
                sequence -= 1
                continue
            jobs.append(job)

    if args.group_order == "interleave":
        single_jobs = [job for job in jobs if job["mode"] == "single"]
        composite_jobs = [job for job in jobs if job["mode"] == "composite"]
        jobs = []
        while single_jobs or composite_jobs:
            if single_jobs:
                jobs.append(single_jobs.pop(0))
            if composite_jobs:
                jobs.append(composite_jobs.pop(0))

    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "jobs.jsonl").open("w", encoding="utf-8") as fh:
        for job in jobs:
            fh.write(json.dumps(job, ensure_ascii=False) + "\n")
    difficulty_counts: dict[str, int] = defaultdict(int)
    for job in jobs:
        difficulty_counts[job["difficulty"]] += 1
    plan = {
        "schema": "zhiman.guide-blueprint-job-plan/v1",
        "software": software,
        "kept_chunks_file": str(args.kept_chunks),
        "all_chunks_file": str(args.all_chunks),
        "seed": args.seed,
        "context_window": args.context_window,
        "group_order": args.group_order,
        "single_angles": args.single_angles,
        "composite_angles": args.composite_angles,
        "composite_mode": args.composite_mode,
        "cross_page_partners": args.cross_page_partners,
        "id_start": args.id_start,
        "planned": len(jobs),
        "single_jobs": sum(1 for job in jobs if job["mode"] == "single"),
        "composite_jobs": sum(1 for job in jobs if job["mode"] == "composite"),
        "composite_sizes": {str(size): sum(1 for g in composite_groups if len(g) == size) for size in (2, 3, 4)},
        "difficulty": dict(difficulty_counts),
    }
    (output_dir / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(plan, ensure_ascii=False))


if __name__ == "__main__":
    main()
