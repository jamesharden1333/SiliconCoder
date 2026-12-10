#!/usr/bin/env python3
"""Generate and Question-verify guide-native QA through durable model batches."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from generator.blueprint_qa import (  # noqa: E402
    build_blueprint_qa_prompt,
    build_blueprint_question_verification_prompt,
    validate_blueprint_qa_response,
    validate_blueprint_question_verification,
    validate_task_blueprint,
)
from scripts.run_full_blueprint_verify_batch import (  # noqa: E402
    batch_request,
    read_jsonl,
    run_batch,
    write_jsonl,
)
from scripts.run_guide_qa_gen import (  # noqa: E402
    VERIFY_SYSTEM_PROMPT,
    qa_system_with_essence,
)
from scripts.audit_answer_contracts import audit_record  # noqa: E402
from clients.chunk_store import attach_source_chunks, load_guide_chunk_store  # noqa: E402


def run_answer_contract_gate(
    passed: dict[str, dict[str, Any]], output_dir: Path
) -> dict[str, Any]:
    """QA 后处理：对 question_pass 跑 Answer 合同静态门禁（CORE-88 常态化）。

    硬违规（R0/R1/R2）条目从 question_pass.jsonl 剔除（保留在
    question_pass_pre_gate.jsonl 供审计），违规详情写入
    answer_contract_gate/。返回门禁统计供 summary 记录。
    """
    results = [audit_record(record) for record in passed.values()]
    violators = {row["task_id"] for row in results if row["status"] == "violation"}
    by_status: dict[str, int] = {}
    for row in results:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    gate_dir = output_dir / "answer_contract_gate"
    gate_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(gate_dir / "answer_contract_gate.jsonl", results)
    write_jsonl(
        gate_dir / "answer_contract_violations.jsonl",
        [row for row in results if row["status"] != "pass"],
    )
    summary = {
        "schema_version": "answer-contract-gate-v1",
        "audited": len(results),
        "by_status": by_status,
        "hard_rules": ["R0_no_answer_files", "R1_duplicate_fence", "R2_file_set_mismatch"],
        "violation_task_ids": sorted(violators),
    }
    (gate_dir / "answer_contract_gate_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"gate": summary, "violators": violators}


def parse_message(item: dict[str, Any], stage: str) -> dict[str, Any]:
    raw = item.get("result") or {}
    choices = raw.get("choices") or []
    message = choices[0].get("message") if choices else {}
    content = (message or {}).get("content") or ""
    parsed = None
    parse_error = ""
    try:
        parsed = json.loads(content)
    except Exception as exc:  # noqa: BLE001
        parse_error = f"{type(exc).__name__}: {exc}"
    return {
        "candidate_id": item["custom_id"],
        "stage": stage,
        "request_status": item.get("status"),
        "response": parsed,
        "content": content,
        "parse_error": parse_error,
        "api_error": item.get("error"),
        "finish_reason": choices[0].get("finish_reason") if choices else None,
        "usage": raw.get("usage") or {},
        "completion_seq": item.get("completion_seq"),
    }


def run_parsed_batch(**kwargs: Any) -> list[dict[str, Any]]:
    from scripts import run_full_blueprint_verify_batch as batch_module

    original = batch_module.parse_completed
    batch_module.parse_completed = parse_message
    try:
        return run_batch(**kwargs)
    finally:
        batch_module.parse_completed = original


def qa_request(
    entry: dict[str, Any],
    *,
    essence: str,
    language: str,
    attempt: int,
    prior_issues: list[dict[str, Any]],
    prompt_version: str,
    evidence_chunks: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    blueprint = validate_task_blueprint(entry["blueprint"])
    if isinstance(entry["blueprint"].get("project_contract"), dict):
        blueprint["project_contract"] = entry["blueprint"]["project_contract"]
    software = str(entry["software"])
    version = str(blueprint.get("version") or "latest")
    prompt = build_blueprint_qa_prompt(
        blueprint=blueprint,
        software=software,
        version=version,
        language=language,
        prompt_version=prompt_version,
        evidence_chunks=evidence_chunks,
    )
    if prior_issues:
        prompt += (
            "\n\n上一轮 QA 的 blocking issues（可能来自确定性格式/语言/自包含检查"
            "或 Question verifier）：\n"
            + json.dumps(prior_issues, ensure_ascii=False, indent=2)
            + "\n逐项修正后，重新输出完整 Question+Answer JSON。不得重复原措辞或格式错误。"
        )
    estimated_tokens = max(1, (len(essence) + len(prompt)) // 4)
    return {
        "custom_id": entry["task_id"],
        "model": "kimi-k3",
        "messages": [
            {"role": "system", "content": qa_system_with_essence(essence)},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 16000,
        "temperature": 0.2,
        "cache_key": f"guide-qa:{software}:v3",
        "estimated_input_tokens": estimated_tokens,
        "priority": max(-100, min(100, 100 - estimated_tokens // 250)),
        "chat_template_kwargs": {"thinking": False},
        "response_format": {"type": "json_object"},
    }


def verify_request(
    entry: dict[str, Any],
    qa: dict[str, Any],
    attempt: int,
    evidence_chunks: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    blueprint = validate_task_blueprint(entry["blueprint"])
    if isinstance(entry["blueprint"].get("project_contract"), dict):
        blueprint["project_contract"] = entry["blueprint"]["project_contract"]
    prompt = build_blueprint_question_verification_prompt(
        {"task_blueprint": blueprint, "qa": qa, "software": entry["software"]},
        evidence_chunks=evidence_chunks,
    )
    estimated_tokens = max(1, len(prompt) // 4)
    return {
        "custom_id": entry["task_id"],
        "model": "Qwen/Qwen3.8-27B",
        "messages": [
            {"role": "system", "content": VERIFY_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 4096,
        "temperature": 0,
        "cache_key": f"guide-question-verify:{entry['software']}:v3",
        "estimated_input_tokens": estimated_tokens,
        "priority": max(-100, min(100, 100 - estimated_tokens // 250)),
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_object"},
    }


def issue_blame(issues: list[dict[str, Any]]) -> str:
    blueprint_markers = (
        "blueprint",
        "contract",
        "目标矛盾",
        "无法物化",
        "接口未定义",
        "任务本身",
        "unexecutable",
        "fictional harness",
        "虚构 harness",
    )
    text = json.dumps(issues, ensure_ascii=False).casefold()
    return "blueprint" if any(marker in text for marker in blueprint_markers) else "question"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprints", required=True, type=Path)
    parser.add_argument("--essence", required=True, type=Path)
    parser.add_argument("--software", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--k3-batch-url", default="http://127.0.0.1:31000")
    parser.add_argument("--qwen-batch-url", default="http://127.0.0.1:31001")
    parser.add_argument("--batch-token-env", default="BATCH_API_AUTH_TOKEN")
    parser.add_argument("--k3-concurrency", type=int, default=16)
    parser.add_argument("--qwen-concurrency", type=int, default=64)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--language", default="zh", choices=("zh", "en"))
    parser.add_argument("--prompt-version", default="v3", choices=("v1", "v2", "v3"))
    parser.add_argument(
        "--skip-answer-contract-gate",
        action="store_true",
        help="跳过 QA 后处理的 Answer 合同静态门禁（默认启用，硬违规剔除出 question_pass）。",
    )
    args = parser.parse_args()

    token = os.environ.get(args.batch_token_env, "")
    if not token:
        raise SystemExit(f"missing {args.batch_token_env}")
    entries = read_jsonl(args.blueprints)
    by_id = {entry["task_id"]: entry for entry in entries}
    essence = args.essence.read_text(encoding="utf-8")
    chunk_store = load_guide_chunk_store(PROJECT_ROOT, args.software)

    def evidence_for(entry: dict[str, Any]) -> list[dict[str, Any]] | None:
        if args.prompt_version != "v3":
            return None
        ids = list(entry.get("source_chunk_ids") or entry["blueprint"].get("source_chunks") or [])
        return [chunk for chunk_id in ids if (chunk := chunk_store.get(str(chunk_id))) is not None] or None
    args.output_dir.mkdir(parents=True, exist_ok=True)
    passed: dict[str, dict[str, Any]] = {}
    blueprint_feedback: dict[str, dict[str, Any]] = {}
    histories: dict[str, list[dict[str, Any]]] = {entry["task_id"]: [] for entry in entries}
    pending = list(entries)
    prior_issues: dict[str, list[dict[str, Any]]] = {}

    for attempt in range(1, args.max_attempts + 1):
        if not pending:
            break
        qa_requests = [
            qa_request(
                entry,
                essence=essence,
                language=args.language,
                attempt=attempt,
                prior_issues=prior_issues.get(entry["task_id"], []),
                prompt_version=args.prompt_version,
                evidence_chunks=evidence_for(entry),
            )
            for entry in pending
        ]
        qa_rows = run_parsed_batch(
            base_url=args.k3_batch_url,
            token=token,
            output_dir=args.output_dir,
            stage=f"qa_generation_attempt_{attempt}",
            requests=qa_requests,
            max_concurrency=args.k3_concurrency,
        )
        qa_by_id = {row["candidate_id"]: row for row in qa_rows}
        valid_qa: dict[str, dict[str, Any]] = {}
        retry_ids = set()
        for entry in pending:
            task_id = entry["task_id"]
            row = qa_by_id.get(task_id, {})
            response = row.get("response")
            try:
                qa = validate_blueprint_qa_response(
                    response if isinstance(response, dict) else {},
                    blueprint=entry["blueprint"],
                    language=args.language,
                    software=entry["software"],
                    require_evidence=args.prompt_version == "v3",
                )
                if qa.get("generation_status") == "skip":
                    raise ValueError(str(qa.get("skip_detail") or "QA skipped"))
                valid_qa[task_id] = qa
            except Exception as exc:  # noqa: BLE001
                error_text = f"{type(exc).__name__}: {exc}"[:500]
                histories[task_id].append(
                    {"attempt": attempt, "stage": "generation", "error": error_text}
                )
                prior_issues[task_id] = [
                    {
                        "issue_type": "deterministic_generation_gate",
                        "severity": "major",
                        "reason": error_text,
                        "requirement": (
                            "Regenerate the complete QA and directly fix the named "
                            "language, self-containment, source-bound wording, or "
                            "filename-fence defect."
                        ),
                    }
                ]
                retry_ids.add(task_id)
        verify_requests = [
            verify_request(by_id[task_id], qa, attempt, evidence_for(by_id[task_id]))
            for task_id, qa in valid_qa.items()
        ]
        verify_rows = run_parsed_batch(
            base_url=args.qwen_batch_url,
            token=token,
            output_dir=args.output_dir,
            stage=f"question_verify_attempt_{attempt}",
            requests=verify_requests,
            max_concurrency=args.qwen_concurrency,
        ) if verify_requests else []
        verify_by_id = {row["candidate_id"]: row for row in verify_rows}
        for task_id, qa in valid_qa.items():
            row = verify_by_id.get(task_id, {})
            response = row.get("response")
            try:
                verdict = validate_blueprint_question_verification(
                    response if isinstance(response, dict) else {}
                )
            except Exception as exc:  # noqa: BLE001
                histories[task_id].append(
                    {"attempt": attempt, "stage": "verify", "error": f"{type(exc).__name__}: {exc}"[:500]}
                )
                retry_ids.add(task_id)
                continue
            histories[task_id].append(
                {"attempt": attempt, "stage": "verify", "status": verdict["status"], "issues": verdict["issues"]}
            )
            if verdict["status"] == "pass":
                entry = by_id[task_id]
                passed[task_id] = {
                    "task_id": task_id,
                    "software": entry["software"],
                    "mode": entry.get("mode"),
                    "source_chunk_ids": entry.get("source_chunk_ids"),
                    "blueprint": entry["blueprint"],
                    "qa": qa,
                    "attempts": histories[task_id],
                }
                attach_source_chunks(passed[task_id], chunk_store)
            elif issue_blame(verdict["issues"]) == "blueprint":
                blueprint_feedback[task_id] = {
                    "task_id": task_id,
                    "software": by_id[task_id]["software"],
                    "blueprint": by_id[task_id]["blueprint"],
                    "qa": qa,
                    "issues": verdict["issues"],
                    "attempts": histories[task_id],
                }
            else:
                prior_issues[task_id] = verdict["issues"]
                retry_ids.add(task_id)
        pending = [
            entry
            for entry in entries
            if entry["task_id"] in retry_ids
            and entry["task_id"] not in passed
            and entry["task_id"] not in blueprint_feedback
        ]

    exhausted = [
        {
            "task_id": entry["task_id"],
            "software": entry["software"],
            "attempts": histories[entry["task_id"]],
        }
        for entry in pending
        if entry["task_id"] not in passed and entry["task_id"] not in blueprint_feedback
    ]
    gate_info: dict[str, Any] = {"gate": None, "violators": set()}
    if not args.skip_answer_contract_gate and passed:
        gate_info = run_answer_contract_gate(passed, args.output_dir)
    pre_gate_passed = list(passed.values())
    pre_gate_passed.sort(key=lambda record: str(record["task_id"]))
    for rank, record in enumerate(pre_gate_passed):
        record["sample_rank"] = rank
    write_jsonl(args.output_dir / "question_pass_pre_gate.jsonl", pre_gate_passed)
    gated_passed = [
        record
        for record in pre_gate_passed
        if record["task_id"] not in gate_info["violators"]
    ]
    write_jsonl(args.output_dir / "question_pass.jsonl", gated_passed)
    write_jsonl(args.output_dir / "blueprint_feedback.jsonl", list(blueprint_feedback.values()))
    write_jsonl(args.output_dir / "qa_regeneration_exhausted.jsonl", exhausted)
    summary = {
        "schema": "zhiman.guide-qa-batch-pipeline/v1",
        "software": args.software,
        "blueprints": len(entries),
        "pass": len(gated_passed),
        "pass_pre_gate": len(pre_gate_passed),
        "answer_contract_gate": gate_info["gate"],
        "blueprint_feedback": len(blueprint_feedback),
        "exhausted": len(exhausted),
        "max_attempts": args.max_attempts,
        "prompt_version": args.prompt_version,
        "question_verifier": "domestic-or-configured Qwen batch endpoint",
    }
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
