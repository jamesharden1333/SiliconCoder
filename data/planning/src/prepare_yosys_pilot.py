#!/usr/bin/env python3
"""Build a source-hashed Yosys inventory and a diverse pilot routing pool."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import defaultdict, deque
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess


PAIR = re.compile(
    r"\*\*地址：\*\* `([^`]+)`\s*\n\s*\*\*摘要：\*\* (.*?)"
    r"(?=\n\s*\*\*地址：|\Z)",
    re.S,
)
CODE_SUFFIXES = {
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl",
    ".py", ".v", ".sv", ".vh", ".svh", ".vhd", ".vhdl", ".tcl", ".ys",
}
# Headers and HDL include files can contain complete inline/template or module
# implementations; Codex applies the semantic declaration-only filter later.
ROUTING_SUFFIXES = CODE_SUFFIXES
EXCLUDED_PARTS = {
    ".git", "tests", "test", "examples", "docs", "manual", "guidelines", "vendor",
}


def normalized_summary(value: str) -> str:
    return " ".join(value.split())


def source_row(root: Path, relative: str, summary: str, summary_index: int | None) -> dict:
    data = (root / relative).read_bytes()
    text = data.decode("utf-8")
    lines = text.splitlines()
    return {
        "source_index": summary_index,
        "summary_index": summary_index,
        "seed_id": f"yosys_seed_{summary_index:05d}" if summary_index is not None else None,
        "file_path": relative,
        "repository": PurePosixPath(relative).parts[0],
        "function_summary": summary,
        "source_sha256": hashlib.sha256(data).hexdigest(),
        "source_bytes": len(data),
        "source_lines": len(lines),
        "line_count": len(lines),
    }


def stratum(path: str) -> str:
    parts = PurePosixPath(path).parts
    if len(parts) < 2:
        return "root"
    if parts[1] == "passes" and len(parts) > 2:
        return "/".join(parts[1:3])
    if parts[1] == "techlibs" and len(parts) > 2:
        return "/".join(parts[1:3])
    return parts[1]


def candidate_key(row: dict) -> tuple:
    path = row["file_path"]
    orchestration = int(any(name in path for name in (
        "/fsm.cc", "/memory.cc", "/opt.cc", "/proc.cc", "/synth.cc",
        "/driver.cc", "/abc9.cc", "_frontend.cc",
    )))
    # Prefer a reviewable implementation size while retaining a few orchestration files.
    return (-orchestration, abs(row["source_bytes"] - 12000), path)


def choose_candidates(rows: list[dict], limit: int | None, *, broad: bool = False) -> list[dict]:
    groups: dict[str, deque] = defaultdict(deque)
    for row in sorted(rows, key=candidate_key):
        path = PurePosixPath(row["file_path"])
        lowered = {part.casefold() for part in path.parts}
        if broad:
            if row["source_bytes"] < 128:
                continue
        else:
            if path.suffix.casefold() not in ROUTING_SUFFIXES:
                continue
            if lowered & EXCLUDED_PARTS:
                continue
            if not 128 <= row["source_bytes"] <= 200000:
                continue
        groups[stratum(row["file_path"])].append(row)
    selected = []
    while groups and (limit is None or len(selected) < limit):
        empty = []
        for name in sorted(groups):
            if groups[name] and (limit is None or len(selected) < limit):
                selected.append(groups[name].popleft())
            if not groups[name]:
                empty.append(name)
        for name in empty:
            groups.pop(name, None)
    return selected


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summaries", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--candidate-limit", type=int)
    selection.add_argument(
        "--all-candidates", action="store_true",
        help="route every matched source passing the normal code/size/path eligibility filters",
    )
    parser.add_argument(
        "--candidate-regex",
        help="optional regex applied to path plus summary before mechanical selection",
    )
    parser.add_argument(
        "--exclude-jsonl", type=Path, action="append", default=[],
        help="exclude file_path values already routed in one or more JSONL files",
    )
    args = parser.parse_args()
    if args.candidate_limit is not None and args.candidate_limit < 1:
        parser.error("--candidate-limit must be positive")

    pairs = PAIR.findall(args.summaries.read_text(encoding="utf-8"))
    summary_by_path = {
        path: (index, normalized_summary(summary))
        for index, (path, summary) in enumerate(pairs, 1)
    }
    inventory = []
    matched = set()
    for path in sorted(args.source_root.rglob("*")):
        if not path.is_file() or ".git" in path.parts or path.suffix.casefold() not in CODE_SUFFIXES:
            continue
        relative = path.relative_to(args.source_root).as_posix()
        summary_index, summary = summary_by_path.get(relative, (None, ""))
        try:
            row = source_row(args.source_root, relative, summary, summary_index)
        except UnicodeDecodeError:
            continue
        inventory.append(row)
        if summary_index is not None:
            matched.add(relative)

    excluded = set()
    for path in args.exclude_jsonl:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                excluded.add(json.loads(line)["file_path"])
    eligible = [
        row for row in inventory
        if row["summary_index"] is not None and row["file_path"] not in excluded
    ]
    if args.candidate_regex:
        pattern = re.compile(args.candidate_regex)
        eligible = [
            row for row in eligible
            if pattern.search(row["file_path"] + "\n" + row["function_summary"])
        ]
    candidate_limit = None if args.all_candidates else (args.candidate_limit or 80)
    candidates = choose_candidates(eligible, candidate_limit, broad=args.all_candidates)
    if candidate_limit is not None and len(candidates) < candidate_limit:
        raise SystemExit(f"only {len(candidates)} eligible candidates for requested {candidate_limit}")
    write_jsonl(args.output / "inventory.jsonl", inventory)
    write_jsonl(args.output / "candidates.jsonl", candidates)
    commit = subprocess.run(
        ["git", "-C", str(args.source_root / "YosysHQ__yosys"), "rev-parse", "HEAD"],
        check=True, text=True, capture_output=True,
    ).stdout.strip()
    source_snapshots = []
    primary_commit = None
    for repository in sorted(path for path in args.source_root.iterdir() if (path / ".git").is_dir()):
        commit = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            check=True, text=True, capture_output=True,
        ).stdout.strip()
        submodules = []
        if (repository / ".gitmodules").is_file():
            status = subprocess.run(
                ["git", "-C", str(repository), "submodule", "status", "--recursive"],
                check=True, text=True, capture_output=True,
            ).stdout.splitlines()
            for line in status:
                if not line.strip():
                    continue
                fields = line[1:].split()
                submodules.append({
                    "path": fields[1],
                    "commit": fields[0],
                    "checkout_status": line[0],
                })
        source_snapshots.append({
            "repository": repository.name,
            "commit": commit,
            "submodules": submodules,
        })
        if repository.name == "YosysHQ__yosys":
            primary_commit = commit
    manifest = {
        "software": "yosys",
        "summary_file": str(args.summaries.resolve()),
        "summary_records": len(pairs),
        "source_root": str(args.source_root.resolve()),
        "source_snapshot": {"repository": "YosysHQ/yosys", "commit": primary_commit},
        "source_snapshots": source_snapshots,
        "inventory_records": len(inventory),
        "summary_source_matches": len(matched),
        "routing_candidates": len(candidates),
        "candidate_selection": (
            "all summary-matched source files represented in the UTF-8 code inventory (>=128 bytes) with directory round-robin; semantic filtering is delegated to Codex"
            if args.all_candidates else
            "mechanical size, extension, path-quality and directory round-robin; semantic routing is delegated to Codex"
        ),
        "candidate_regex": args.candidate_regex,
        "excluded_candidate_paths": len(excluded),
        "candidate_strata": dict(sorted((name, sum(stratum(r["file_path"]) == name for r in candidates)) for name in {stratum(r["file_path"]) for r in candidates})),
    }
    (args.output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
