#!/usr/bin/env python3
"""Verify every generated Blueprint with Qwen low and K3 high fallback."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.run_guide_blueprint_gen import build_critic_prompt  # noqa: E402
from scripts.blueprint_static_lint import find_blueprint_static_issues  # noqa: E402
from scripts.file_lock import acquire_nonblocking  # noqa: E402

SOFTWARE = ("ghdl", "verilator", "yosys", "klayout")
LABELS = {"sound", "revise", "abandon"}
SYSTEM_PROMPT = (
    "你是严格的 Coding Task Blueprint 审查员。完整阅读 User Guide 精要、source chunks、"
    "上下邻文和 Blueprint。审核证据选择、技术事实、自包含性、工程合同和执行验证。"
    "只输出提示词要求的 JSON。"
)


def batch_request(
    method: str,
    url: str,
    *,
    attempts: int = 8,
    **kwargs: Any,
) -> httpx.Response:
    """Retry transient queue/network failures without duplicating batch state."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            response = httpx.request(method, url, **kwargs)
            if response.status_code == 429 or response.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"transient batch API status {response.status_code}",
                    request=response.request,
                    response=response,
                )
            response.raise_for_status()
            return response
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_error = exc
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status is not None and status < 500 and status != 429:
                raise
            if attempt == attempts:
                break
            time.sleep(min(2 ** (attempt - 1), 30))
    assert last_error is not None
    raise last_error


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def update_candidate_ledger(
    path: Path, fresh_candidates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        while True:
            try:
                acquire_nonblocking(lock_handle)
                break
            except BlockingIOError:
                time.sleep(0.1)
        merged = {row["candidate_id"]: row for row in read_jsonl(path)}
        for candidate in fresh_candidates:
            merged[candidate["candidate_id"]] = candidate
        temp = path.with_name(path.name + f".{os.getpid()}.tmp")
        write_jsonl(temp, list(merged.values()))
        temp.replace(path)
        return list(merged.values())


def collect_candidates(root: Path, only_software: str | None = None) -> list[dict[str, Any]]:
    candidates = []
    for software in SOFTWARE:
        if only_software and software != only_software:
            continue
        run_root = root / "runs"
        plan_dir = run_root / f"guide_blueprint_full_plan_{software}"
        if not plan_dir.is_dir():
            plan_candidates = sorted(
                path
                for path in run_root.glob(f"guide_blueprint_full_plan_{software}_*")
                if path.is_dir() and (path / "jobs.jsonl").is_file()
            )
            if plan_candidates:
                plan_dir = plan_candidates[-1]
        gen_dir = run_root / f"guide_blueprint_full_gen_{software}"
        generated_candidates = sorted(
            path
            for path in run_root.glob(f"guide_blueprint_full_gen_{software}_*")
            if path.is_dir() and (path / "records").is_dir()
        )
        if generated_candidates:
            gen_dir = generated_candidates[-1]
        chunks_path = root / "dataset/user_guide_chunks" / f"{software}_guide_chunks.jsonl"
        essence_path = root / "dataset/user_guides" / f"essence_{software}.md"
        if not (plan_dir / "jobs.jsonl").is_file() or not chunks_path.is_file():
            continue
        jobs = {job["task_id"]: job for job in read_jsonl(plan_dir / "jobs.jsonl")}
        chunks = {chunk["chunk_id"]: chunk for chunk in read_jsonl(chunks_path)}
        essence = essence_path.read_text(encoding="utf-8")
        for record_path in sorted((gen_dir / "records").glob("*.json")):
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            blueprint = record.get("blueprint")
            job = jobs.get(record.get("task_id"))
            if not isinstance(blueprint, dict) or not job:
                continue
            sources = [chunks[cid] for cid in job["source_chunk_ids"] if cid in chunks]
            if len(sources) != len(job["source_chunk_ids"]):
                continue
            contexts = [chunks[cid] for cid in job["context_chunk_ids"] if cid in chunks]
            prompt = build_critic_prompt(
                blueprint,
                essence=essence,
                sources=sources,
                contexts=contexts,
                contract_hint=dict(blueprint.get("project_contract") or {}),
                software=software,
            )
            static_issues = find_blueprint_static_issues(blueprint)
            if static_issues:
                prompt += (
                    "\n\n程序静态预检发现以下候选阻断项。请核对真实执行语义；确认成立则判 revise，"
                    "工具会隐式满足或预检误报则忽略。\n"
                    + json.dumps(static_issues, ensure_ascii=False, indent=2)
                )
            candidates.append(
                {
                    "candidate_id": f"{software}:{record['task_id']}",
                    "task_id": record["task_id"],
                    "software": software,
                    "mode": job["mode"],
                    "source_count": len(sources),
                    "source_chunk_ids": job["source_chunk_ids"],
                    "context_chunk_ids": job["context_chunk_ids"],
                    "generation_status": record.get("status"),
                    "blueprint": blueprint,
                    "critic_prompt": prompt,
                    "static_issues": static_issues,
                }
            )
    return candidates


def request_for(
    candidate: dict[str, Any],
    *,
    family: str,
    qwen_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if family == "qwen":
        model = "Qwen/Qwen3.8-27B"
        template = {"enable_thinking": True}
    else:
        model = "kimi-k3"
        template = {"thinking": True}
    prompt = candidate["critic_prompt"]
    if qwen_review is not None:
        prompt += (
            "\n\n以下是 Qwen 主审意见。请独立复核原始证据和 Blueprint，主审意见只作为"
            "待核查线索：\n"
            + json.dumps(qwen_review, ensure_ascii=False, indent=2)
        )
    return {
        "custom_id": candidate["candidate_id"],
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 32768,
        "temperature": 0,
        "cache_key": f"blueprint-verify-full:{candidate['software']}:{family}:high:v1",
        "estimated_input_tokens": max(1, len(prompt) // 4),
        "priority": max(-100, min(100, 100 - max(1, len(prompt) // 4) // 250)),
        "chat_template_kwargs": template,
        "reasoning_effort": "low" if family == "qwen" else "high",
        "response_format": {"type": "json_object"},
    }


def parse_completed(item: dict[str, Any], stage: str) -> dict[str, Any]:
    raw = item.get("result") or {}
    choices = raw.get("choices") or []
    message = choices[0].get("message") if choices else {}
    content = (message or {}).get("content") or ""
    reasoning = (message or {}).get("reasoning_content") or ""
    review = None
    parse_error = ""
    try:
        review = json.loads(content)
    except Exception as exc:  # noqa: BLE001
        parse_error = f"{type(exc).__name__}: {exc}"
    assessment = str((review or {}).get("assessment") or "").lower()
    if assessment not in LABELS:
        assessment = "error"
    return {
        "candidate_id": item["custom_id"],
        "stage": stage,
        "request_status": item.get("status"),
        "assessment": assessment,
        "review": review,
        "reasoning_content": reasoning,
        "reasoning_chars": len(reasoning),
        "content": content,
        "parse_error": parse_error,
        "api_error": item.get("error"),
        "usage": raw.get("usage") or {},
        "finish_reason": choices[0].get("finish_reason") if choices else None,
        "completion_seq": item.get("completion_seq"),
    }


def resolve_decisions(
    candidates: list[dict[str, Any]],
    qwen: dict[str, dict[str, Any]],
    k3: dict[str, dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    verified = []
    revise = []
    abandon = []
    disagreements = []
    decisions = []
    for candidate in candidates:
        candidate_id = candidate["candidate_id"]
        if candidate.get("static_issues"):
            decision = {
                **{key: candidate[key] for key in (
                    "candidate_id", "task_id", "software", "mode", "source_count",
                    "source_chunk_ids", "context_chunk_ids", "generation_status",
                )},
                "qwen_assessment": "deterministic_reject",
                "k3_assessment": None,
                "final_assessment": "revise",
                "decision_route": "deterministic_static_gate",
                "static_issues": candidate["static_issues"],
                "blueprint": candidate["blueprint"],
            }
            decisions.append(decision)
            revise.append(decision)
            continue
        qwen_label = qwen.get(candidate_id, {}).get("assessment", "error")
        k3_label = k3.get(candidate_id, {}).get("assessment")
        if qwen_label == "sound":
            final = "sound"
            route = "qwen_primary"
        elif k3_label == "sound":
            final = "sound"
            route = "k3_fallback_override"
        elif k3_label == "abandon":
            final = "abandon"
            route = "k3_fallback"
        else:
            final = "revise"
            route = "k3_fallback" if k3_label else "fallback_error"
        decision = {
            **{key: candidate[key] for key in (
                "candidate_id", "task_id", "software", "mode", "source_count",
                "source_chunk_ids", "context_chunk_ids", "generation_status",
            )},
            "qwen_assessment": qwen_label,
            "k3_assessment": k3_label,
            "final_assessment": final,
            "decision_route": route,
            "qwen_review": qwen.get(candidate_id),
            "k3_review": k3.get(candidate_id),
            "blueprint": candidate["blueprint"],
        }
        decisions.append(decision)
        if k3_label and qwen_label != k3_label:
            disagreements.append(decision)
        if final == "sound":
            verified.append(
                {
                    "task_id": candidate["task_id"],
                    "software": candidate["software"],
                    "mode": candidate["mode"],
                    "source_chunk_ids": candidate["source_chunk_ids"],
                    "context_chunk_ids": candidate["context_chunk_ids"],
                    "blueprint": candidate["blueprint"],
                    "verification": {
                        "qwen_assessment": qwen_label,
                        "k3_assessment": k3_label,
                        "route": route,
                    },
                }
            )
        elif final == "abandon":
            abandon.append(decision)
        else:
            revise.append(decision)
    return {
        "decisions": decisions,
        "verified": verified,
        "revise": revise,
        "abandon": abandon,
        "disagreements": disagreements,
    }


def write_decision_ledgers(output_dir: Path, resolved: dict[str, list[dict[str, Any]]]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(output_dir / "decisions.jsonl", resolved["decisions"])
    write_jsonl(output_dir / "verified_blueprints.jsonl", resolved["verified"])
    write_jsonl(output_dir / "revise_queue.jsonl", resolved["revise"])
    write_jsonl(output_dir / "abandon.jsonl", resolved["abandon"])
    write_jsonl(output_dir / "disagreements.jsonl", resolved["disagreements"])


def run_batch(
    *,
    base_url: str,
    token: str,
    output_dir: Path,
    stage: str,
    requests: list[dict[str, Any]],
    max_concurrency: int,
) -> list[dict[str, Any]]:
    manifest_path = output_dir / f"{stage}.batch.json"
    results_path = output_dir / f"{stage}.jsonl"
    existing = {row["candidate_id"]: row for row in read_jsonl(results_path)}
    cursor = max((int(row.get("completion_seq") or 0) for row in existing.values()), default=0)
    headers = {"Authorization": "Bearer " + token}
    if manifest_path.is_file():
        batch_id = json.loads(manifest_path.read_text(encoding="utf-8"))["batch_id"]
        status_response = batch_request(
            "GET",
            base_url.rstrip("/") + f"/v1/batches/{batch_id}",
            headers=headers,
            timeout=60,
        )
        status_response.raise_for_status()
        if status_response.json()["status"] == "queued":
            start = batch_request(
                "POST",
                base_url.rstrip("/") + f"/v1/batches/{batch_id}/start",
                headers=headers,
                timeout=60,
            )
            start.raise_for_status()
    else:
        body = {
            "requests": requests,
            "policy": {
                "target_batch_tokens": 524288 if stage.startswith("qwen_primary") else 131072,
                "max_batch_size": 64 if stage.startswith("qwen_primary") else 16,
                "max_concurrency": max_concurrency,
                "max_wait_ms": 100,
                "cache_affinity": True,
                "warm_prefixes": False,
            },
            "metadata": {
                "pipeline": "qwen-low-k3-high-blueprint-verify-v1",
                "stage": stage,
                "requests": len(requests),
            },
        }
        response = batch_request(
            "POST",
            base_url.rstrip("/") + "/v1/batches",
            headers=headers,
            json=body,
            timeout=600,
        )
        response.raise_for_status()
        batch_id = response.json()["batch_id"]
        manifest_path.write_text(
            json.dumps({"batch_id": batch_id, "stage": stage, "requests": len(requests)}, indent=2),
            encoding="utf-8",
        )
        start = batch_request(
            "POST",
            base_url.rstrip("/") + f"/v1/batches/{batch_id}/start",
            headers=headers,
            timeout=60,
        )
        start.raise_for_status()

    while True:
        page_response = batch_request(
            "GET",
            base_url.rstrip("/") + f"/v1/batches/{batch_id}/completed",
            headers=headers,
            params={"after": cursor, "limit": 1000},
            timeout=120,
        )
        page_response.raise_for_status()
        page = page_response.json()
        fresh = []
        for item in page["data"]:
            parsed = parse_completed(item, stage)
            if parsed["candidate_id"] not in existing:
                existing[parsed["candidate_id"]] = parsed
                fresh.append(parsed)
        append_jsonl(results_path, fresh)
        cursor = page["next_after"]
        print(stage, page["batch"]["status"], len(existing), "/", len(requests), flush=True)
        if page["batch"]["status"] in {"completed", "failed"}:
            break
        time.sleep(1)
    return list(existing.values())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--qwen-batch-url", default="http://127.0.0.1:31001")
    parser.add_argument("--k3-batch-url", default="http://127.0.0.1:31000")
    parser.add_argument("--batch-token-env", default="BATCH_API_AUTH_TOKEN")
    parser.add_argument("--qwen-concurrency", type=int, default=64)
    parser.add_argument("--k3-concurrency", type=int, default=8)
    parser.add_argument("--software", choices=SOFTWARE)
    args = parser.parse_args()

    token = os.environ.get(args.batch_token_env, "")
    if not token:
        raise SystemExit(f"missing {args.batch_token_env}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    candidates_path = args.output_dir / "candidates.jsonl"
    fresh_candidates = collect_candidates(args.root, args.software)
    all_candidates = update_candidate_ledger(candidates_path, fresh_candidates)
    candidates = fresh_candidates if args.software else all_candidates
    by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
    print("candidates", len(candidates), flush=True)

    qwen_rows = []
    for software in SOFTWARE:
        software_candidates = [row for row in candidates if row["software"] == software]
        qwen_requests = [
            request_for(candidate, family="qwen")
            for candidate in software_candidates
            if not candidate.get("static_issues")
        ]
        if not qwen_requests:
            continue
        qwen_rows.extend(
            run_batch(
                base_url=args.qwen_batch_url,
                token=token,
                output_dir=args.output_dir,
                stage=f"qwen_primary_{software}",
                requests=qwen_requests,
                max_concurrency=args.qwen_concurrency,
            )
        )
    qwen = {row["candidate_id"]: row for row in qwen_rows}
    fallback_candidates = [
        candidate
        for candidate in candidates
        if not candidate.get("static_issues")
        if qwen.get(candidate["candidate_id"], {}).get("assessment") != "sound"
    ]
    k3_rows = []
    for software in SOFTWARE:
        software_candidates = [row for row in fallback_candidates if row["software"] == software]
        fallback_requests = [
            request_for(
                candidate,
                family="kimi",
                qwen_review=qwen.get(candidate["candidate_id"], {}).get("review"),
            )
            for candidate in software_candidates
        ]
        if not fallback_requests:
            continue
        k3_rows.extend(
            run_batch(
                base_url=args.k3_batch_url,
                token=token,
                output_dir=args.output_dir,
                stage=f"k3_fallback_{software}",
                requests=fallback_requests,
                max_concurrency=args.k3_concurrency,
            )
        )
    k3 = {row["candidate_id"]: row for row in k3_rows}

    if args.software:
        resolved = resolve_decisions(candidates, qwen, k3)
        partial_dir = args.output_dir / f"partial_{args.software}"
        write_decision_ledgers(partial_dir, resolved)
        partial = {
            "schema": "zhiman.full-blueprint-verify/partial-v1",
            "software": args.software,
            "candidates": len(candidates),
            "qwen_sound": sum(row.get("assessment") == "sound" for row in qwen_rows),
            "fallback": len(fallback_candidates),
            "k3_sound": sum(row.get("assessment") == "sound" for row in k3_rows),
            "k3_revise": sum(row.get("assessment") == "revise" for row in k3_rows),
            "k3_abandon": sum(row.get("assessment") == "abandon" for row in k3_rows),
            "verified": len(resolved["verified"]),
            "revise": len(resolved["revise"]),
            "abandon": len(resolved["abandon"]),
            "disagreements": len(resolved["disagreements"]),
        }
        (partial_dir / "summary.json").write_text(
            json.dumps(partial, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(partial, ensure_ascii=False), flush=True)
        return

    resolved = resolve_decisions(candidates, qwen, k3)
    write_decision_ledgers(args.output_dir, resolved)
    verified = resolved["verified"]
    revise = resolved["revise"]
    abandon = resolved["abandon"]
    disagreements = resolved["disagreements"]
    for software in SOFTWARE:
        write_jsonl(
            args.output_dir / f"verified_blueprints_{software}.jsonl",
            [row for row in verified if row["software"] == software],
        )
    summary = {
        "schema": "zhiman.full-blueprint-verify/qwen-low-k3-high-v1",
        "candidates": len(candidates),
        "qwen_sound": sum(row.get("assessment") == "sound" for row in qwen_rows),
        "fallback": len(fallback_candidates),
        "verified": len(verified),
        "revise": len(revise),
        "abandon": len(abandon),
        "disagreements": len(disagreements),
        "qwen_concurrency": args.qwen_concurrency,
        "k3_concurrency": args.k3_concurrency,
    }
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
