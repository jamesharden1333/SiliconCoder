#!/usr/bin/env python3
"""Report or remove deterministic duplicate Slang tasks."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil


def load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_rows(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(path)


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def normalize_code(text: str) -> str:
    return "".join(text.split())


def duplicate_fingerprint(plan: dict) -> tuple[str, str] | None:
    task_type = plan.get("task_type")
    if task_type == "feature_implementation":
        hashes = sorted(material.get("source_sha256", "") for material in plan.get("retrieval_materials", []))
        if len(hashes) != 3 or any(len(value) != 64 for value in hashes):
            return None
        payload = json.dumps(hashes, separators=(",", ":"))
        return "feature_material_set", hashlib.sha256(payload.encode()).hexdigest()

    ground_truth = plan.get("ground_truth") or {}
    if task_type in {"code_completion", "module_implementation"}:
        excerpts = [ground_truth.get("correct_code_excerpt")]
    elif task_type == "debug":
        excerpts = [mutation.get("correct_code_excerpt") for mutation in ground_truth.get("mutations", [])]
    else:
        return None
    if not excerpts or any(not isinstance(excerpt, str) or not excerpt for excerpt in excerpts):
        return None
    payload = json.dumps([normalize_code(excerpt) for excerpt in excerpts], separators=(",", ":"))
    return "normalized_ground_truth", hashlib.sha256(payload.encode()).hexdigest()


def duplicate_groups(existing: list[dict], accepted: list[dict]) -> list[dict]:
    grouped = defaultdict(list)
    legacy_ids = {plan["task_id"] for plan in existing}
    for plan in [*existing, *accepted]:
        fingerprint = duplicate_fingerprint(plan)
        if fingerprint:
            grouped[fingerprint].append(plan)

    groups = []
    for (rule, fingerprint), plans in grouped.items():
        if len(plans) < 2:
            continue
        plans.sort(key=lambda plan: (plan["task_id"] not in legacy_ids, plan["task_id"]))
        groups.append({
            "rule": rule,
            "fingerprint": fingerprint,
            "retained_task_id": plans[0]["task_id"],
            "rejected_task_ids": [plan["task_id"] for plan in plans[1:]],
            "task_ids": [plan["task_id"] for plan in plans],
        })
    return sorted(groups, key=lambda group: (group["rule"], group["task_ids"]))


def counts(plans) -> dict[str, int]:
    return dict(sorted(Counter(plan["task_type"] for plan in plans).items()))


# Keep the cross-software export in the same order as the KLayout task-plan
# records. JSON key order is not semantic, but a stable shared layout makes
# line-oriented inspection and downstream comparisons deterministic.
NON_FEATURE_FIELDS = (
    "task_id", "seed_id", "seed_file", "cluster_id", "cluster_name", "task_type",
    "debug_subtype", "difficulty", "title", "task_description", "expected_behavior",
    "verification", "constraints", "focus_symbols", "target_scope", "implementation_strategy",
    "ground_truth", "is_suitable", "unsuitable_reason", "planner", "planning_prompt_type",
    "mutation_or_blank_strategy", "source_context",
)
FEATURE_FIELDS = (
    "task_id", "seed_id", "seed_file", "cluster_id", "cluster_name", "task_type",
    "debug_subtype", "difficulty", "title", "task_description", "expected_behavior",
    "verification", "constraints", "focus_symbols", "target_scope", "implementation_strategy",
    "ground_truth", "is_suitable", "unsuitable_reason", "planner", "planning_prompt_type",
    "retrieval_materials", "similar_files", "similarity_basis", "learning_summary",
    "coherence_rationale", "source_context",
)


def _source_context(run_dir: Path, plan: dict) -> str:
    current = plan.get("source_context")
    if isinstance(current, str) and current:
        return current
    ground_truth = plan.get("ground_truth") or {}
    source_file = ground_truth.get("source_file") or plan.get("seed_file")
    if not isinstance(source_file, str):
        return ""
    source = run_dir.parent / "source_cache" / source_file
    try:
        lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError):
        return ""
    start = ground_truth.get("line_start")
    end = ground_truth.get("line_end")
    if not isinstance(start, int) or not isinstance(end, int):
        start, end = 1, min(30, len(lines))
    else:
        start, end = max(1, start - 10), min(len(lines), end + 10)
    return "".join(lines[start - 1:end])


def _feature_ground_truth(run_dir: Path, plan: dict, context: str) -> dict:
    existing = plan.get("ground_truth")
    if isinstance(existing, dict):
        return existing
    source_file = plan["seed_file"]
    source = run_dir.parent / "source_cache" / source_file
    try:
        data = source.read_bytes()
        text = data.decode("utf-8")
        source_hash = hashlib.sha256(data).hexdigest()
    except (OSError, UnicodeError):
        text, source_hash = context, plan.get("source_sha256", "")
    lines = text.splitlines(keepends=True)
    end = min(30, len(lines))
    excerpt = "".join(lines[:end])
    return {
        "source_file": source_file,
        "source_sha256": source_hash,
        "line_start": 1,
        "line_end": end,
        "correct_code_excerpt": excerpt,
        "correct_code_sha256": hashlib.sha256(excerpt.encode()).hexdigest(),
        "answer_type": "planned_feature",
        "verification_oracle": "运行端到端测试或构建流程",
    }


def normalize_klayout_plan(run_dir: Path, plan: dict) -> dict:
    """Map a Slang plan to KLayout's task-type-specific JSONL schema."""
    task_type = plan["task_type"]
    symbols = plan.get("focus_symbols", [])
    if isinstance(symbols, list):
        symbols = [item.get("name") or item.get("responsibility", "") if isinstance(item, dict) else item for item in symbols]
    else:
        symbols = []
    context = _source_context(run_dir, plan)
    common = {
        "cluster_id": plan.get("cluster_id"),
        "cluster_name": plan.get("cluster_name"),
        "constraints": plan.get("constraints") or [],
        "debug_subtype": plan.get("debug_subtype") if task_type == "debug" else None,
        "difficulty": plan.get("difficulty"),
        "expected_behavior": plan.get("expected_behavior"),
        "focus_symbols": symbols,
        "ground_truth": _feature_ground_truth(run_dir, plan, context) if task_type == "feature_implementation" else plan.get("ground_truth"),
        "implementation_strategy": plan.get("implementation_strategy") or "依据源码证据完成目标范围内的实现，并按验收条件核对。",
        "is_suitable": plan.get("is_suitable"),
        "planner": plan.get("planner"),
        "planning_prompt_type": task_type,
        "seed_file": plan.get("seed_file"),
        "seed_id": plan.get("seed_id"),
        "source_context": context,
        "target_scope": plan.get("target_scope") or plan.get("feature_scope") or "围绕检索材料设计完整端到端功能。",
        "task_description": plan.get("task_description"),
        "task_id": plan.get("task_id"),
        "task_type": task_type,
        "title": plan.get("title"),
        "unsuitable_reason": plan.get("unsuitable_reason"),
        "verification": plan.get("verification") or [],
    }
    if task_type != "feature_implementation":
        common["mutation_or_blank_strategy"] = (
            plan.get("mutation_strategy") or plan.get("completion_strategy")
            or ("移除一个完整符号实现并保留接口脚手架。" if task_type == "module_implementation" else "")
        )
        return {key: common.get(key) for key in NON_FEATURE_FIELDS}

    materials = plan.get("retrieval_materials") or []
    material_paths = [item.get("file_path", "") if isinstance(item, dict) else item for item in materials]
    common.update({
        "coherence_rationale": plan.get("coherence_rationale") or "三个文件的功能材料用于形成一个连贯的完整功能规划。",
        "learning_summary": plan.get("learning_summary") if isinstance(plan.get("learning_summary"), str) else "联合学习三个文件的接口、数据流和边界约束。",
        "retrieval_materials": material_paths,
        "similar_files": material_paths[1:],
        "similarity_basis": "同软件代码库中的相近文件候选",
    })
    return {key: common.get(key) for key in FEATURE_FIELDS}


def build_report(existing: list[dict], accepted: list[dict], groups: list[dict]) -> tuple[dict, set[str]]:
    rejected_ids = {task_id for group in groups for task_id in group["rejected_task_ids"]}
    combined = [*existing, *accepted]
    kept = [plan for plan in combined if plan["task_id"] not in rejected_ids]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "deterministic_post_generation_deduplication",
        "rules": {
            "normalized_ground_truth": "Reject repeated GT after removing all whitespace.",
            "feature_material_set": "Reject repeated unordered sets of three retrieval material SHA-256 values.",
            "survivor": "Prefer legacy sample10, then the lexicographically smallest task_id.",
        },
        "before": {"total": len(combined), "counts": counts(combined)},
        "after": {"total": len(kept), "counts": counts(kept)},
        "duplicate_groups": len(groups),
        "rejected_tasks": len(rejected_ids),
        "groups": groups,
    }
    return report, rejected_ids


def archive_file(source: Path, destination: Path) -> None:
    if source.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def apply_filter(run_dir: Path, existing: list[dict], accepted: list[dict], groups: list[dict], rejected_ids: set[str]) -> None:
    legacy_ids = {plan["task_id"] for plan in existing}
    rejected_legacy = rejected_ids & legacy_ids
    if rejected_legacy:
        raise ValueError("refusing to modify legacy sample10 tasks: " + ", ".join(sorted(rejected_legacy)))

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    history = run_dir / "dedup_history" / timestamp
    for name in ("accepted.jsonl", "all_plans.jsonl", "rejected.jsonl"):
        archive_file(run_dir / name, history / name)

    accepted_by_id = {plan["task_id"]: plan for plan in accepted}
    retained = [plan for plan in accepted if plan["task_id"] not in rejected_ids]
    failures = {row["seed_file"]: row for row in load_rows(run_dir / "rejected.jsonl")}
    retained_by_group = {
        task_id: group["retained_task_id"]
        for group in groups
        for task_id in group["rejected_task_ids"]
    }
    rule_by_group = {
        task_id: group["rule"]
        for group in groups
        for task_id in group["rejected_task_ids"]
    }
    for task_id in sorted(rejected_ids):
        plan = accepted_by_id[task_id]
        failures[plan["seed_file"]] = {
            "seed_file": plan["seed_file"],
            "task_id": task_id,
            "task_type": plan["task_type"],
            "state": "dedup_rejected",
            "reason": rule_by_group[task_id],
            "duplicate_of": retained_by_group[task_id],
        }
        private = run_dir / "dataset" / "private" / f"{task_id}.json"
        public = run_dir / "dataset" / "public" / task_id
        archive_file(private, history / "dataset" / "private" / private.name)
        if public.exists():
            shutil.copytree(public, history / "dataset" / "public" / task_id)

    write_rows(run_dir / "accepted.jsonl", retained)
    write_rows(run_dir / "all_plans.jsonl", [*existing, *retained])
    write_rows(run_dir / "rejected.jsonl", failures.values())
    for task_id in rejected_ids:
        private = run_dir / "dataset" / "private" / f"{task_id}.json"
        public = run_dir / "dataset" / "public" / task_id
        private.unlink(missing_ok=True)
        if public.exists():
            shutil.rmtree(public)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--existing", type=Path, required=True)
    parser.add_argument(
        "--final-output",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "plans/slang/slang_5000_task_plans.jsonl",
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    existing = [json.loads(path.read_text()) for path in sorted(args.existing.glob("*.json"))]
    accepted = load_rows(args.run_dir / "accepted.jsonl")
    groups = duplicate_groups(existing, accepted)
    report, rejected_ids = build_report(existing, accepted, groups)
    if args.apply:
        if rejected_ids:
            apply_filter(args.run_dir, existing, accepted, groups, rejected_ids)
        filtered = [plan for plan in accepted if plan["task_id"] not in rejected_ids]
        write_rows(args.final_output, [normalize_klayout_plan(args.run_dir, plan) for plan in [*existing, *filtered]])
        report["applied"] = True
        report["final_output"] = str(args.final_output.resolve())
    else:
        report["applied"] = False
    write_json(args.run_dir / "dedup_report.json", report)
    write_rows(args.run_dir / "dedup_rejected.jsonl", (
        {
            "task_id": task_id,
            "rule": group["rule"],
            "duplicate_of": group["retained_task_id"],
        }
        for group in groups
        for task_id in group["rejected_task_ids"]
    ))
    print(json.dumps({
        "duplicate_groups": report["duplicate_groups"],
        "rejected_tasks": report["rejected_tasks"],
        "before": report["before"],
        "after": report["after"],
        "applied": report["applied"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
