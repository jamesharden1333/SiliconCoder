#!/usr/bin/env python3
"""Answer 文件合同静态门禁（对齐 BLUEPRINT_QA_PROGRESS_REPORT_20260902 P1）。

在 QA 生成后、Code Validation 前对 question_pass 条目做确定性检查：

- R1 duplicate_fence: 同一 filename= 出现多个代码块（多版本并存）。
- R2 file_set_mismatch: Answer 文件集合与 project_contract.answer_files 不完全一致
  （细分 missing / extra；extra 中的脚本文件单独标出）。
- R3 no_contract: 记录缺 project_contract，无法对齐合同（不判违规，单独路由）。
- R4 prose_code: 代码块之外出现疑似代码行（保留执行说明之外的实现内容）。

用法:
    python scripts/audit_answer_contracts.py \
        --input-jsonl pool.jsonl [--input-jsonl ...] \
        --report-dir runs/<run>/answer_contract_gate

退出码: 0 = 全部通过; 1 = 存在违规（CI 门禁语义）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.validation_adapter import BARE_INFO_RE, FENCE_RE  # noqa: E402

# 代码块外疑似代码的保守信号：连续命中 >=3 行才 flag，避免误伤执行说明。
PROSE_CODE_RE = re.compile(
    r"^\s*(?:"
    r"#include\b|"
    r"(?:entity|architecture|endmodule|end\s+entity|end\s+architecture)\b[^.]*$"
    r"|module\s+[A-Za-z_]"
    r"|always(?:_ff|_comb|_latch)?\b"
    r"|assign\s+\S+\s*="
    r"|initial\b"
    r"|\bprocess\b"
    r"|\bdef\s+\w+\s*\("
    r"|\bclass\s+\w+"
    r"|\bimport\s+\w+"
    r"|\bbegin\b.*;\s*$"
    r")"
)
SCRIPT_SUFFIXES = {".sh", ".py", ".rb", ".pl", ".tcl", ".bash"}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    records = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    records.append(value)
    return records


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def contract_answer_paths(record: dict[str, Any]) -> list[str] | None:
    blueprint = record.get("task_blueprint")
    if not isinstance(blueprint, dict):
        blueprint = record.get("blueprint")
    contract = blueprint.get("project_contract") if isinstance(blueprint, dict) else None
    if not isinstance(contract, dict):
        return None
    raw = contract.get("answer_files")
    if not isinstance(raw, list):
        return None
    paths = []
    for item in raw:
        if isinstance(item, str) and item:
            paths.append(item)
        elif isinstance(item, dict) and str(item.get("path") or ""):
            paths.append(str(item["path"]))
    return paths


def extract_fences(answer: str) -> tuple[dict[str, str], list[str], str]:
    """返回 (files, duplicate_names, mode)；mode 为 fence / bare / none。"""
    matches = FENCE_RE.findall(answer)
    names = [name.strip() for name, _body in matches]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    files = {name: body for name, body in matches}
    if files:
        return files, duplicates, "fence"
    bare = BARE_INFO_RE.findall(answer)
    names = [name.strip() for name, _body in bare]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    files = {name: body for name, body in bare}
    if files:
        return files, duplicates, "bare"
    return {}, [], "none"


def prose_code_lines(answer: str) -> list[str]:
    fenced = FENCE_RE.sub("\n", answer)
    hits = []
    for line in fenced.splitlines():
        if PROSE_CODE_RE.match(line):
            hits.append(line.strip()[:120])
    return hits


def audit_record(record: dict[str, Any]) -> dict[str, Any]:
    qa = record.get("qa") if isinstance(record.get("qa"), dict) else {}
    answer = str(qa.get("answer") or record.get("answer") or "")
    task_id = str(record.get("task_id") or record.get("sample_id") or "?")
    software = str(record.get("software") or "")
    violations: list[dict[str, Any]] = []

    contract_paths = contract_answer_paths(record)
    files, duplicates, mode = extract_fences(answer)

    if duplicates:
        violations.append(
            {"rule": "R1_duplicate_fence", "files": duplicates,
             "detail": "同一 filename= 出现多个代码块（多版本并存）"}
        )
    if contract_paths is None:
        violations.append(
            {"rule": "R3_no_contract", "files": [],
             "detail": "记录缺少 project_contract.answer_files，无法对齐合同"}
        )
    else:
        contract_set = set(contract_paths)
        answer_set = set(files)
        missing = sorted(contract_set - answer_set)
        extra = sorted(answer_set - contract_set)
        if missing or extra:
            detail = {}
            if missing:
                detail["missing"] = missing
            if extra:
                detail["extra"] = extra
                detail["extra_scripts"] = sorted(
                    name for name in extra
                    if Path(name).suffix.lower() in SCRIPT_SUFFIXES
                )
            violations.append(
                {"rule": "R2_file_set_mismatch", "files": sorted(set(missing) | set(extra)),
                 "detail": detail}
            )
    if not files and mode == "none" and contract_paths is not None:
        violations.append(
            {"rule": "R0_no_answer_files", "files": [],
             "detail": "Answer 中未提取到任何 filename= 代码块"}
        )
    prose_hits = prose_code_lines(answer)
    if len(prose_hits) >= 3:
        violations.append(
            {"rule": "R4_prose_code", "files": [],
             "detail": {"lines": prose_hits[:5], "count": len(prose_hits)}}
        )

    hard_rules = {"R0_no_answer_files", "R1_duplicate_fence", "R2_file_set_mismatch"}
    hard = [v for v in violations if v["rule"] in hard_rules]
    return {
        "task_id": task_id,
        "software": software,
        "sample_rank": record.get("sample_rank"),
        "extraction_mode": mode,
        "n_files": len(files),
        "contract_answer_files": contract_paths or [],
        "status": "violation" if hard else ("warn" if violations else "pass"),
        "violations": violations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-jsonl", type=Path, action="append", required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    args = parser.parse_args()

    records: list[dict[str, Any]] = []
    for path in args.input_jsonl:
        records.extend(read_jsonl(path))

    results = [audit_record(record) for record in records]
    by_status = Counter(row["status"] for row in results)
    by_rule: Counter[str] = Counter()
    for row in results:
        for violation in row["violations"]:
            by_rule[violation["rule"]] += 1
    by_software: dict[str, Counter[str]] = {}
    for row in results:
        by_software.setdefault(row["software"], Counter())[row["status"]] += 1

    args.report_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(args.report_dir / "answer_contract_gate.jsonl", results)
    write_jsonl(
        args.report_dir / "answer_contract_violations.jsonl",
        [row for row in results if row["status"] != "pass"],
    )
    summary = {
        "schema_version": "answer-contract-gate-v1",
        "audited": len(results),
        "pass": by_status.get("pass", 0),
        "warn": by_status.get("warn", 0),
        "violation": by_status.get("violation", 0),
        "by_rule": dict(sorted(by_rule.items())),
        "by_software": {
            name: dict(counts) for name, counts in sorted(by_software.items())
        },
        "gate_rules": {
            "hard": ["R0_no_answer_files", "R1_duplicate_fence", "R2_file_set_mismatch"],
            "warn": ["R3_no_contract", "R4_prose_code"],
        },
    }
    write_json(args.report_dir / "answer_contract_gate_summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if by_status.get("violation") else 0


if __name__ == "__main__":
    raise SystemExit(main())
