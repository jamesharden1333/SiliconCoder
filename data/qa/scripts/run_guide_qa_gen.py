#!/usr/bin/env python3
"""Generate QA from guide-driven blueprints with an alignment-verify loop.

Per accepted blueprint: one call produces Question+Answer together (teacher
side gets the guide essence as background). The frozen-Question verifier then
checks blueprint/question alignment. Rejections are triaged: question-side
problems regenerate the QA pair with the issues fed back; blueprint-side
problems consume bounded evidence-grounded repair rounds before the QA loop
restarts for that task.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
from scripts.qa_runtime import openai_json_call, openai_json_stream_call  # noqa: E402
from scripts.guide_runtime import (  # noqa: E402
    DEFAULT_SELF_HOSTED_API_ROOT,
    chat_call_options,
    resolve_chat_base_url,
)
from scripts.run_guide_blueprint_gen import (  # noqa: E402
    CRITIC_SYSTEM_PROMPT,
    GEN_SYSTEM_PROMPT,
    build_critic_prompt,
    build_revision_prompt,
    validate_against_job,
)

QA_SYSTEM_PROMPT = (
    "你是 Coding SFT QA 生成器。Task Blueprint 是唯一任务规范。"
    "一次生成完整 Question 与 Answer，禁止 thinking。只输出合法 JSON。"
    "题面世界不得包含学生不写、harness 又不提供的文件；需要未物化 harness 时 skip。"
    "每个交付文件在 Answer 中只能出现一个 filename= 代码块。"
)
VERIFY_SYSTEM_PROMPT = (
    "你是 Coding QA Question verifier。只判断 Question 与 Blueprint 是否可冻结，"
    "不读取 Answer。一次完成对齐、自包含、文件白名单和虚构 harness 检查。"
    "只输出一个 JSON。"
)
TRIAGE_SYSTEM_PROMPT = (
    "你是 QA 循环的判责器。给定 Blueprint、Question 和 verify 问题，判断责任归属。"
    "只输出 JSON。"
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def parse_json_object(text: str) -> dict[str, Any]:
    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        candidate = "\n".join(lines)
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            raise
        value = json.loads(candidate[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    return value


def call_json(**kwargs: Any) -> dict[str, Any]:
    thinking = bool(kwargs.pop("thinking", kwargs.pop("thinking_enabled", False)))
    stream = bool(kwargs.pop("stream", False))
    receipt_dir = kwargs.pop("receipt_dir", None)
    request_id = kwargs.pop("request_id", None)
    idle_timeout_seconds = float(kwargs.pop("idle_timeout_seconds", 0.0) or 0.0)
    kwargs["base_url"] = resolve_chat_base_url(kwargs["base_url"], kwargs["model"])
    kwargs.update(chat_call_options(kwargs["model"], thinking=thinking))
    if stream:
        parsed, _raw = openai_json_stream_call(
            **kwargs,
            receipt_dir=receipt_dir,
            request_id=request_id,
            idle_timeout_seconds=idle_timeout_seconds,
        )
    else:
        parsed, _raw = openai_json_call(**kwargs)
    return parsed


def build_triage_prompt(blueprint: dict[str, Any], question: str, issues: list[dict[str, Any]]) -> str:
    oracle = {
        "scenario": blueprint.get("scenario"),
        "required_capabilities": blueprint.get("required_capabilities"),
        "required_commands": blueprint.get("required_commands"),
        "required_solution_elements": blueprint.get("required_solution_elements"),
        "forbidden_assumptions": blueprint.get("forbidden_assumptions"),
        "project_contract": blueprint.get("project_contract"),
    }
    return (
        "Question 在冻结校验中被 reject。判断原因归属：\n"
        "- question：题面自身问题（不自包含、泄漏、缺文件声明、写出了答案），换一次生成能解决。\n"
        "- blueprint：Blueprint 本身缺陷（目标矛盾、约束不足、contract 不可执行），"
        "重出题也解决不了。\n"
        "- both：两者都有问题。\n\n"
        "Blueprint oracle：\n"
        + json.dumps(oracle, ensure_ascii=False, indent=2)
        + "\n\nQuestion：\n"
        + str(question)
        + "\n\nverify 问题：\n"
        + json.dumps(issues, ensure_ascii=False, indent=2)
        + "\n\n输出严格 JSON："
        '{"blame":"question|blueprint|both","explanation":"<不超过80字>"}'
    )


def qa_system_with_essence(essence: str) -> str:
    return (
        QA_SYSTEM_PROMPT
        + "\n\n教师侧背景知识（该软件官方 User Guide 精要；Question 和 Answer 都不得提及"
        " User Guide、chunk、蓝图或教师材料）：\n\n<essence>\n"
        + essence
        + "\n</essence>"
    )


def qa_with_essence(
    blueprint: dict[str, Any], *, software: str, version: str, language: str,
    essence: str, evidence_chunks: list[dict[str, Any]] | None = None,
) -> str:
    return (
        "教师侧背景知识（来自该软件官方 User Guide 的精要总结；"
        "Question 和 Answer 都不得提及 User Guide、chunk、蓝图或教师材料）：\n\n"
        "<essence>\n" + essence + "\n</essence>\n\n"
        + build_blueprint_qa_prompt(
            blueprint=blueprint, software=software, version=version, language=language,
            prompt_version="v3", evidence_chunks=evidence_chunks or [],
        )
    )


def repair_blueprint(
    blueprint: dict[str, Any],
    *,
    entry: dict[str, Any],
    issues: list[dict[str, Any]],
    args: argparse.Namespace,
    review_api_key: str,
    essence: str,
    chunks_by_id: dict[str, dict[str, Any]],
    max_rounds: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    source_ids = list(entry.get("source_chunk_ids") or blueprint.get("source_chunks") or [])
    context_ids = list(entry.get("context_chunk_ids") or [])
    try:
        sources = [chunks_by_id[chunk_id] for chunk_id in source_ids]
    except KeyError as exc:
        return None, [{"repair_error": f"missing source chunk {exc}"}]
    contexts = [chunks_by_id[cid] for cid in context_ids if cid in chunks_by_id]
    job = {
        "task_id": entry["task_id"],
        "software": entry["software"],
        "task_type": blueprint["task_type"],
        "difficulty": blueprint["difficulty"],
        "source_chunk_ids": source_ids,
    }
    contract_hint = dict(blueprint.get("project_contract") or {})
    feedback = issues
    current = blueprint
    history: list[dict[str, Any]] = []
    for round_index in range(1, max_rounds + 1):
        try:
            revised = call_json(
                api_key=review_api_key,
                base_url=args.review_base_url,
                model=args.review_model,
                system_prompt=GEN_SYSTEM_PROMPT,
                user_prompt=build_revision_prompt(
                    current,
                    essence=essence,
                    sources=sources,
                    contexts=contexts,
                    software=str(entry["software"]),
                    problems=feedback,
                    revision_focus="修复 Question verifier 发现的 Blueprint 根因",
                    contract_hint=contract_hint,
                ),
                max_tokens=args.blueprint_repair_max_tokens,
                temperature=0.1,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{entry['task_id']}.blueprint_repair.{round_index}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            current = validate_against_job(revised, job)
            verdict = call_json(
                thinking=True,
                api_key=review_api_key,
                base_url=args.review_base_url,
                model=args.review_model,
                system_prompt=CRITIC_SYSTEM_PROMPT,
                user_prompt=build_critic_prompt(
                    current,
                    essence=essence,
                    sources=sources,
                    contexts=contexts,
                    contract_hint=contract_hint,
                    software=str(entry["software"]),
                ),
                max_tokens=12000,
                temperature=0.0,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{entry['task_id']}.blueprint_critic.{round_index}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
        except Exception as exc:  # noqa: BLE001
            history.append(
                {"round": round_index, "repair_error": f"{type(exc).__name__}: {exc}"[:400]}
            )
            return None, history
        assessment = str(verdict.get("assessment") or "").lower()
        problems = verdict.get("problems") if isinstance(verdict.get("problems"), list) else []
        history.append(
            {"round": round_index, "assessment": assessment, "problems": problems}
        )
        if assessment == "sound":
            return current, history
        if assessment == "abandon":
            return None, history
        if assessment != "revise":
            return None, history
        feedback = problems or [
            {"field": "general", "issue": str(verdict.get("revision_focus") or "")}
        ]
    return None, history


def process_task(
    entry: dict[str, Any],
    *,
    args: argparse.Namespace,
    api_key: str,
    review_api_key: str,
    essence: str,
    chunks_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    task_id = entry["task_id"]
    software = str(entry["software"])
    version = str(entry.get("blueprint", {}).get("version") or "latest")
    blueprint = validate_task_blueprint(entry["blueprint"])
    if isinstance(entry["blueprint"].get("project_contract"), dict):
        blueprint["project_contract"] = entry["blueprint"]["project_contract"]

    record: dict[str, Any] = {"task_id": task_id, "software": software, "attempts": []}
    qa_attempts = 0
    blueprint_repairs_used = 0

    while True:
        qa_attempts += 1
        if qa_attempts > args.max_qa_attempts:
            record["status"] = "regeneration_exhausted"
            return record
        feedback = ""
        prior_issues = record["attempts"][-1].get("issues") if record["attempts"] else None
        if prior_issues:
            feedback = "\n\n上一次生成的 Question 被 reject，问题：\n" + json.dumps(
                prior_issues, ensure_ascii=False
            ) + "\n请重新生成一组完整 QA JSON，修正上述问题。"
        try:
            parsed = call_json(
                api_key=api_key,
                base_url=args.base_url,
                model=args.model,
                system_prompt=QA_SYSTEM_PROMPT,
                user_prompt=qa_with_essence(
                    blueprint, software=software, version=version, language=args.language,
                    essence=essence,
                    evidence_chunks=[chunks_by_id[cid] for cid in (entry.get("source_chunk_ids") or blueprint.get("source_chunks") or []) if cid in chunks_by_id],
                ) + feedback,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.2,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.qa.{qa_attempts}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            qa = validate_blueprint_qa_response(
                parsed, blueprint=blueprint, language=args.language, software=software,
                require_evidence=True,
            )
        except Exception as exc:  # noqa: BLE001
            record["attempts"].append({"attempt": qa_attempts, "error": f"{type(exc).__name__}: {exc}"[:400]})
            continue

        verify_record = {"task_blueprint": blueprint, "qa": qa, "software": software}
        try:
            verdict = call_json(
                api_key=review_api_key,
                base_url=args.review_base_url,
                model=args.review_model,
                system_prompt=VERIFY_SYSTEM_PROMPT,
                user_prompt=build_blueprint_question_verification_prompt(verify_record),
                max_tokens=1500,
                thinking_enabled=False,
                temperature=0.0,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.qa_verify.{qa_attempts}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            verified = validate_blueprint_question_verification(verdict)
        except Exception as exc:  # noqa: BLE001
            record["attempts"].append(
                {"attempt": qa_attempts, "qa": qa, "verify_error": f"{type(exc).__name__}: {exc}"[:400]}
            )
            continue

        if verified["status"] == "pass":
            record["status"] = "pass"
            record["qa"] = qa
            record["blueprint"] = blueprint
            record["attempts"].append({"attempt": qa_attempts, "verify": "pass"})
            return record

        issues = verified.get("issues") or []
        if verified["status"] == "unverifiable":
            # CORE-101: 题面超出 evidence 覆盖 → 题目侧重新生成，不走
            # blueprint repair，更不路由到 Answer repair。
            record["attempts"].append(
                {"attempt": qa_attempts, "qa": qa, "verify": "unverifiable", "issues": issues}
            )
            continue
        try:
            triage = call_json(
                api_key=review_api_key,
                base_url=args.review_base_url,
                model=args.review_model,
                system_prompt=TRIAGE_SYSTEM_PROMPT,
                user_prompt=build_triage_prompt(blueprint, qa["question"], issues),
                max_tokens=400,
                thinking_enabled=False,
                temperature=0.0,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.triage.{qa_attempts}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            blame = str(triage.get("blame") or "question").lower()
        except Exception:  # noqa: BLE001 - triage failure defaults to question retry
            blame = "question"
        record["attempts"].append(
            {"attempt": qa_attempts, "qa": qa, "verify": "reject", "issues": issues, "blame": blame}
        )
        if blame == "question":
            continue  # question-side problem: regenerate with issues fed back
        remaining_repairs = args.max_blueprint_repairs - blueprint_repairs_used
        if chunks_by_id and remaining_repairs > 0:
            repaired, repair_history = repair_blueprint(
                blueprint,
                entry=entry,
                issues=issues,
                args=args,
                review_api_key=review_api_key,
                essence=essence,
                chunks_by_id=chunks_by_id,
                max_rounds=remaining_repairs,
            )
            blueprint_repairs_used += len(repair_history)
            record.setdefault("blueprint_repairs", []).extend(repair_history)
            if repaired is not None:
                blueprint = repaired
                continue
        record["status"] = "blueprint_feedback"
        record["issues"] = issues
        record["blueprint"] = blueprint
        return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprints", required=True, type=Path, help="accepted_blueprints.jsonl")
    parser.add_argument("--essence", required=True, type=Path)
    parser.add_argument("--base-url", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--model", default="kimi-k3")
    parser.add_argument("--api-key-env", default="K3_API_KEY")
    parser.add_argument("--review-base-url", help="independent verifier/repair endpoint")
    parser.add_argument("--review-model", help="independent verifier/repair model")
    parser.add_argument("--review-api-key-env", help="review endpoint key environment variable")
    parser.add_argument("--chunks", type=Path, help="full chunk JSONL; enables Blueprint repair")
    parser.add_argument("--language", default="zh", choices=["zh", "en"])
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--max-qa-attempts", type=int, default=3)
    parser.add_argument("--max-blueprint-repairs", type=int, default=0)
    parser.add_argument("--blueprint-repair-max-tokens", type=int, default=6000)
    parser.add_argument("--max-tokens", type=int, default=12000)
    parser.add_argument("--stream", action="store_true", help="use SSE with durable per-request receipts")
    parser.add_argument("--request-root", type=Path, help="receipt root (defaults to output-dir/requests)")
    parser.add_argument("--idle-timeout", type=float, default=0.0, help="stream idle timeout seconds; 0 disables it")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    api_key = os.environ.get(args.api_key_env, "")
    if not api_key:
        raise SystemExit(f"missing API key in env {args.api_key_env}")
    args.review_base_url = args.review_base_url or args.base_url
    args.review_model = args.review_model or args.model
    review_key_env = args.review_api_key_env or args.api_key_env
    review_api_key = os.environ.get(review_key_env, "")
    if not review_api_key:
        raise SystemExit(f"missing review API key in env {review_key_env}")

    entries = read_jsonl(args.blueprints)
    if args.limit:
        entries = entries[: args.limit]
    essence = args.essence.read_text(encoding="utf-8")
    chunks_by_id = (
        {chunk["chunk_id"]: chunk for chunk in read_jsonl(args.chunks)}
        if args.chunks
        else {}
    )

    output_dir = args.output_dir
    args.request_root = args.request_root or (output_dir / "requests")
    records_dir = output_dir / "records"
    records_dir.mkdir(parents=True, exist_ok=True)

    pending = []
    for entry in entries:
        record_path = records_dir / f"{entry['task_id']}.json"
        if not record_path.is_file():
            pending.append(entry)
            continue
        try:
            cached = json.loads(record_path.read_text(encoding="utf-8"))
            if cached.get("status") in {"pass", "blueprint_feedback", "regeneration_exhausted"}:
                continue
        except (OSError, json.JSONDecodeError):
            pass
        pending.append(entry)
    print(f"{len(entries)} blueprints, running {len(pending)}")

    lock = threading.Lock()
    progress = {"done": 0}

    def run_one(entry: dict[str, Any]) -> None:
        record = process_task(
            entry,
            args=args,
            api_key=api_key,
            review_api_key=review_api_key,
            essence=essence,
            chunks_by_id=chunks_by_id,
        )
        (records_dir / f"{entry['task_id']}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        with lock:
            progress["done"] += 1
            if progress["done"] % 10 == 0:
                print(f"  {progress['done']}/{len(pending)}")

    if pending:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            list(pool.map(run_one, pending))

    statuses: dict[str, int] = {}
    pass_rows: list[dict[str, Any]] = []
    regen_rows: list[dict[str, Any]] = []
    feedback_rows: list[dict[str, Any]] = []
    for entry in entries:
        record_path = records_dir / f"{entry['task_id']}.json"
        if not record_path.is_file():
            continue
        record = json.loads(record_path.read_text(encoding="utf-8"))
        status = record.get("status", "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        if status == "pass":
            pass_rows.append(
                {
                    "task_id": entry["task_id"],
                    "software": entry["software"],
                    "mode": entry.get("mode"),
                    "source_chunk_ids": entry.get("source_chunk_ids"),
                    "blueprint": record.get("blueprint") or entry["blueprint"],
                    "qa": record["qa"],
                    "attempts_used": len(record.get("attempts") or []),
                }
            )
        elif status == "blueprint_feedback":
            feedback_rows.append(
                {
                    "task_id": entry["task_id"],
                    "software": entry["software"],
                    "issues": record.get("issues") or [],
                    "repairs": record.get("blueprint_repairs") or [],
                }
            )
        else:
            regen_rows.append({"task_id": entry["task_id"], "status": status})

    for name, rows in (
        ("question_pass.jsonl", pass_rows),
        ("blueprint_feedback.jsonl", feedback_rows),
        ("qa_regeneration_required.jsonl", regen_rows),
    ):
        with (output_dir / name).open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary = {
        "schema": "zhiman.guide-qa-gen/v1",
        "blueprints": len(entries),
        "statuses": statuses,
        "pass": len(pass_rows),
        "blueprint_feedback": len(feedback_rows),
        "regeneration_required": len(regen_rows),
        "generation_model": args.model,
        "review_model": args.review_model,
        "generation_base_url": resolve_chat_base_url(args.base_url, args.model),
        "review_base_url": resolve_chat_base_url(
            args.review_base_url, args.review_model
        ),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
