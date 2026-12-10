#!/usr/bin/env python3
"""Staged dual-region QA: K3 generates, Qwen verifies, stages overlap.

Generation and verification run as concurrent stages. Essence lives in the
system prompt so every request of one software shares a stable prefix.
Review is a single Qwen pass covering alignment, file whitelist, and invented
harness; K3 is not used as a verifier. Deterministic gates retry generation
without spending a Qwen call.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from openai import OpenAI


PROJECT = Path(__file__).resolve().parents[1]
WORKSPACE = PROJECT.parent
sys.path.insert(0, str(PROJECT))

from generator.blueprint_qa import (  # noqa: E402
    build_blueprint_qa_prompt,
    build_blueprint_question_verification_prompt,
    validate_blueprint_qa_response,
    validate_blueprint_question_verification,
    validate_task_blueprint,
)
from scripts.guide_regions import (  # noqa: E402
    QWEN_BASE_URL,
    QWEN_MODEL,
    REGIONS,
    region_api_keys,
    shard_for,
)
from scripts.run_guide_qa_batch_pipeline import issue_blame  # noqa: E402
from clients.chunk_store import (  # noqa: E402
    ChunkStore,
    attach_source_chunks,
    load_guide_chunk_store,
)
from scripts.run_guide_qa_gen import (  # noqa: E402
    VERIFY_SYSTEM_PROMPT,
    qa_system_with_essence,
)
TERMINAL = {"question_pass", "blueprint_feedback", "qa_regeneration_exhausted"}

INFRA_ERROR_MARKERS = (
    "APIConnectionError",
    "APITimeout",
    "APIError",
    "InternalServerError",
    "no healthy upstream",
    "Connection error",
    "ReadTimeout",
    "ConnectTimeout",
    "Connection reset",
    "RemoteProtocolError",
    "502",
    "503",
    "504",
    "empty content",
)


def is_infra_error(error_text: str) -> bool:
    """Transport/API-availability failures, not model-content failures.

    Baseline (CORE-22, 2026-09-04): 365/655 recorded failed attempts were
    connection/5xx errors. Treating them like content gate failures both
    burned a retry round and injected a misleading deterministic-gate
    prior_issue into the next generation request.
    """
    lowered = error_text.casefold()
    return any(marker.casefold() in lowered for marker in INFRA_ERROR_MARKERS)


def qwen_api_key() -> str:
    return os.getenv("REVIEW_API_KEY") or os.getenv("QWEN_API_KEY") or os.environ["OPENAI_API_KEY"]


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(path)


def write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)


def record_path(output_dir: Path, task_id: str) -> Path:
    return output_dir / "records" / f"{safe_name(task_id)}.json"


def load_existing(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if existing.get("status") in TERMINAL:
        return existing
    return None


def call_json(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    template: dict[str, Any],
    timeout_seconds: int,
    temperature: float,
    cache_salt: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout_seconds,
        max_retries=0,
    )
    extra_body: dict[str, Any] = {
        "chat_template_kwargs": template,
        "cache_salt": cache_salt,
    }
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        max_tokens=max_tokens,
        temperature=temperature,
        extra_body=extra_body,
    )
    message = response.choices[0].message
    content = str(message.content or "")
    if not content.strip():
        raise ValueError("model returned empty content")
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("model response must be a JSON object")
    return parsed, response.model_dump(mode="json")


def qa_user_prompt(
    entry: dict[str, Any],
    *,
    language: str,
    prior_issues: list[dict[str, Any]],
    prompt_version: str = "v1",
    evidence_chunks: list[dict[str, Any]] | None = None,
) -> str:
    blueprint = validate_task_blueprint(entry["blueprint"])
    if isinstance(entry["blueprint"].get("project_contract"), dict):
        blueprint["project_contract"] = entry["blueprint"]["project_contract"]
    prompt = build_blueprint_qa_prompt(
        blueprint=blueprint,
        software=str(entry["software"]),
        version=str(blueprint.get("version") or "latest"),
        language=language,
        prompt_version=prompt_version,
        evidence_chunks=evidence_chunks,
    )
    if prior_issues:
        prompt += (
            "\n\n上一轮 QA 的 blocking issues：\n"
            + json.dumps(prior_issues, ensure_ascii=False, indent=2)
            + "\n逐项修正后输出完整 Question+Answer JSON。不得再引入白名单外文件或虚构 harness。"
        )
    return prompt


def record_for_pass(
    entry: dict[str, Any],
    qa: dict[str, Any],
    verdict: dict[str, Any],
    history: list[dict[str, Any]],
    chunk_store: ChunkStore | None = None,
) -> dict[str, Any]:
    blueprint = entry["blueprint"]
    record = {
        "sample_id": f"guide-{str(entry['task_id']).casefold()}",
        "task_id": entry["task_id"],
        "software": entry["software"],
        "version": str(blueprint.get("version") or "latest"),
        "mode": entry.get("mode"),
        "node_ids": list(blueprint.get("node_ids") or []),
        "source_chunk_ids": list(
            entry.get("source_chunk_ids") or blueprint.get("source_chunks") or []
        ),
        "context_chunk_ids": list(entry.get("context_chunk_ids") or []),
        "task_blueprint": blueprint,
        "blueprint": blueprint,
        "qa": qa,
        "blueprint_question_verification": verdict,
        "attempts": history,
        "status": "question_pass",
    }
    if chunk_store is not None:
        attach_source_chunks(record, chunk_store)
    return record


def warm_prefix(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    template: dict[str, Any],
    cache_salt: str,
    timeout_seconds: int,
) -> None:
    try:
        call_json(
            base_url=base_url,
            api_key=api_key,
            model=model,
            system_prompt=system_prompt,
            user_prompt='Reply with {"ok":true} and nothing else.',
            max_tokens=32,
            template=template,
            timeout_seconds=min(timeout_seconds, 120),
            temperature=0.0,
            cache_salt=cache_salt,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"prefix warm skipped: {type(exc).__name__}: {exc}"[:300], flush=True)


class StagedQA:
    def __init__(
        self,
        *,
        entries: list[dict[str, Any]],
        output_dir: Path,
        language: str,
        qa_system: str,
        keys: dict[str, str],
        qwen_key: str,
        gen_semaphores: dict[str, threading.Semaphore],
        qwen_semaphore: threading.Semaphore,
        gen_pool: ThreadPoolExecutor,
        verify_pool: ThreadPoolExecutor,
        max_attempts: int,
        timeout_seconds: int,
        software: str,
        chunk_store: ChunkStore | None = None,
        prompt_version: str = "v1",
        infra_retries: int = 3,
        infra_backoff_seconds: float = 10.0,
    ) -> None:
        self.entries = {entry["task_id"]: entry for entry in entries}
        self.output_dir = output_dir
        self.language = language
        self.qa_system = qa_system
        self.keys = keys
        self.qwen_key = qwen_key
        self.gen_semaphores = gen_semaphores
        self.qwen_semaphore = qwen_semaphore
        self.gen_pool = gen_pool
        self.verify_pool = verify_pool
        self.max_attempts = max_attempts
        self.timeout_seconds = timeout_seconds
        self.software = software
        self.chunk_store = chunk_store
        self.prompt_version = prompt_version
        self.infra_retries = infra_retries
        self.infra_backoff_seconds = infra_backoff_seconds
        self.qa_salt = f"guide-qa:{software}:{prompt_version}"
        self.verify_salt = f"guide-q-verify:{software}:v3"
        self.lock = threading.Lock()
        self.results: dict[str, dict[str, Any]] = {}
        self.remaining = 0
        self.done = threading.Event()
        self.completed = 0
        self.total = 0
        self.started_at = time.monotonic()

    def evidence_chunks_for(self, entry: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Source-chunk payloads for the v3 evidence-grounded prompt/verifier."""

        if self.prompt_version != "v3" or self.chunk_store is None:
            return None
        blueprint = entry.get("blueprint") or {}
        chunk_ids = list(
            entry.get("source_chunk_ids") or blueprint.get("source_chunks") or []
        )
        return [
            chunk
            for chunk_id in chunk_ids
            if (chunk := self.chunk_store.get(str(chunk_id))) is not None
        ] or None

    def start(self, pending: list[dict[str, Any]]) -> None:
        self.remaining = len(pending)
        self.total = len(pending)
        if not pending:
            self.done.set()
            return
        threading.Thread(target=self._heartbeat, daemon=True).start()
        for entry in pending:
            self.gen_pool.submit(self._generate_safe, entry, 1, [], [])

    def _heartbeat(self) -> None:
        while not self.done.wait(60):
            elapsed = round(time.monotonic() - self.started_at)
            with self.lock:
                print(
                    f"heartbeat elapsed={elapsed}s completed={self.completed}/"
                    f"{self.total} remaining={self.remaining}",
                    flush=True,
                )

    def _finish(self, result: dict[str, Any]) -> None:
        if self.chunk_store is not None:
            attach_source_chunks(result, self.chunk_store)
        task_id = str(result["task_id"])
        path = record_path(self.output_dir, task_id)
        with self.lock:
            if task_id in self.results:
                return
            write_json(path, result)
            self.results[task_id] = result
            self.completed += 1
            self.remaining -= 1
            if self.completed % 10 == 0 or self.remaining == 0:
                print(f"completed {self.completed}/{self.total}", flush=True)
            if self.remaining <= 0:
                self.done.set()

    def _generate_safe(
        self,
        entry: dict[str, Any],
        attempt: int,
        prior_issues: list[dict[str, Any]],
        history: list[dict[str, Any]],
        infra_tries: int = 0,
    ) -> None:
        try:
            self.generate(entry, attempt, prior_issues, history, infra_tries)
        except Exception as exc:  # noqa: BLE001
            self._finish(
                {
                    "task_id": str(entry["task_id"]),
                    "software": entry.get("software"),
                    "blueprint": entry.get("blueprint"),
                    "attempts": history,
                    "status": "qa_regeneration_exhausted",
                    "error": f"{type(exc).__name__}: {exc}"[:1200],
                }
            )

    def generate(
        self,
        entry: dict[str, Any],
        attempt: int,
        prior_issues: list[dict[str, Any]],
        history: list[dict[str, Any]],
        infra_tries: int = 0,
    ) -> None:
        task_id = str(entry["task_id"])
        existing = load_existing(record_path(self.output_dir, task_id))
        if existing is not None:
            self._finish(existing)
            return
        regions = ["domestic", "overseas"]
        preferred = shard_for(task_id)
        failover = os.environ.get("GUIDE_QA_FAILOVER_REGION")
        if failover:
            region = failover
        elif attempt == 1:
            region = preferred
        else:
            region = "overseas" if preferred == "domestic" else "domestic"
        if region not in regions:
            region = preferred
        prompt = qa_user_prompt(
            entry,
            language=self.language,
            prior_issues=prior_issues,
            prompt_version=self.prompt_version,
            evidence_chunks=self.evidence_chunks_for(entry),
        )
        started = time.monotonic()
        try:
            with self.gen_semaphores[region]:
                response, raw = call_json(
                    base_url=str(REGIONS[region]["base_url"]).rstrip("/"),
                    api_key=self.keys[region],
                    model="kimi-k3",
                    system_prompt=self.qa_system,
                    user_prompt=prompt,
                    max_tokens=16000,
                    template={"thinking": False},
                    timeout_seconds=self.timeout_seconds,
                    temperature=0.2,
                    cache_salt=self.qa_salt,
                )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"[:1200]
            # Infra/transport failure: retry in place without consuming an
            # attempt and without injecting content-gate prior_issues.
            if is_infra_error(error) and infra_tries < self.infra_retries:
                time.sleep(self.infra_backoff_seconds)
                self.gen_pool.submit(
                    self._generate_safe,
                    entry,
                    attempt,
                    prior_issues,
                    [
                        *history,
                        {
                            "attempt": attempt,
                            "stage": "generation",
                            "region": region,
                            "status": "infra_retry",
                            "infra_try": infra_tries + 1,
                            "error": error,
                        },
                    ],
                    infra_tries + 1,
                )
                return
            history = [
                *history,
                {
                    "attempt": attempt,
                    "stage": "generation",
                    "region": region,
                    "status": "error",
                    "error": error,
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                },
            ]
            if attempt < self.max_attempts:
                gate_issue = {
                    "issue_type": "deterministic_generation_gate",
                    "severity": "major",
                    "reason": error,
                    "requirement": (
                        "Regenerate complete QA and satisfy the named "
                        "contract, file-world, or formatting requirement."
                    ),
                }
                if is_infra_error(error):
                    # Infra retries exhausted: the model never answered, so a
                    # content-gate requirement would mislead the next attempt.
                    gate_issue["issue_type"] = "environment_transient"
                    gate_issue["requirement"] = (
                        "Previous request failed with an environment/transport "
                        "error before the model answered. Regenerate the "
                        "complete QA normally."
                    )
                self.gen_pool.submit(
                    self._generate_safe,
                    entry,
                    attempt + 1,
                    [gate_issue],
                    history,
                )
                return
            self._finish(
                {
                    "task_id": task_id,
                    "software": entry["software"],
                    "blueprint": entry["blueprint"],
                    "attempts": history,
                    "status": "qa_regeneration_exhausted",
                }
            )
            return
        try:
            qa = validate_blueprint_qa_response(
                response,
                blueprint=entry["blueprint"],
                language=self.language,
                software=entry["software"],
                require_evidence=self.prompt_version == "v3",
            )
            if qa.get("generation_status") == "skip":
                raise ValueError(str(qa.get("skip_detail") or "QA skipped"))
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"[:1200]
            history = [
                *history,
                {
                    "attempt": attempt,
                    "stage": "generation",
                    "region": region,
                    "status": "error",
                    "error": error,
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                },
            ]
            if attempt < self.max_attempts:
                self.gen_pool.submit(
                    self._generate_safe,
                    entry,
                    attempt + 1,
                    [
                        {
                            "issue_type": "deterministic_generation_gate",
                            "severity": "major",
                            "reason": error,
                            "requirement": (
                                "Regenerate complete QA and satisfy the named "
                                "contract, file-world, or formatting requirement."
                            ),
                        }
                    ],
                    history,
                )
                return
            self._finish(
                {
                    "task_id": task_id,
                    "software": entry["software"],
                    "blueprint": entry["blueprint"],
                    "attempts": history,
                    "status": "qa_regeneration_exhausted",
                }
            )
            return
        history = [
            *history,
            {
                "attempt": attempt,
                "stage": "generation",
                "region": region,
                "status": "valid",
                "elapsed_seconds": round(time.monotonic() - started, 2),
                "usage": raw.get("usage") or {},
            },
        ]
        self.verify_pool.submit(self.verify, entry, attempt, qa, history)

    def verify(
        self,
        entry: dict[str, Any],
        attempt: int,
        qa: dict[str, Any],
        history: list[dict[str, Any]],
        infra_tries: int = 0,
    ) -> None:
        task_id = str(entry["task_id"])
        verify_prompt = build_blueprint_question_verification_prompt(
            {
                "task_blueprint": entry["blueprint"],
                "qa": qa,
                "software": entry["software"],
            },
            evidence_chunks=self.evidence_chunks_for(entry),
        )
        started = time.monotonic()
        try:
            with self.qwen_semaphore:
                verify_response, verify_raw = call_json(
                    base_url=QWEN_BASE_URL,
                    api_key=self.qwen_key,
                    model=QWEN_MODEL,
                    system_prompt=VERIFY_SYSTEM_PROMPT,
                    user_prompt=verify_prompt,
                    max_tokens=2048,
                    template={"enable_thinking": False},
                    timeout_seconds=self.timeout_seconds,
                    temperature=0.0,
                    cache_salt=self.verify_salt,
                )
            verdict = validate_blueprint_question_verification(verify_response)
            history = [
                *history,
                {
                    "attempt": attempt,
                    "stage": "question_verify",
                    "region": "overseas-qwen",
                    "status": verdict["status"],
                    "issues": verdict["issues"],
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                    "usage": verify_raw.get("usage") or {},
                },
            ]
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"[:1200]
            # A transient Qwen/transport failure must not burn a full K3
            # regeneration round: retry the same verification in place.
            if is_infra_error(error) and infra_tries < self.infra_retries:
                time.sleep(self.infra_backoff_seconds)
                self.verify_pool.submit(
                    self.verify,
                    entry,
                    attempt,
                    qa,
                    [
                        *history,
                        {
                            "attempt": attempt,
                            "stage": "question_verify",
                            "region": "overseas-qwen",
                            "status": "infra_retry",
                            "infra_try": infra_tries + 1,
                            "error": error,
                        },
                    ],
                    infra_tries + 1,
                )
                return
            history = [
                *history,
                {
                    "attempt": attempt,
                    "stage": "question_verify",
                    "region": "overseas-qwen",
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}"[:1200],
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                },
            ]
            if attempt < self.max_attempts:
                self.gen_pool.submit(self._generate_safe, entry, attempt + 1, [], history)
                return
            self._finish(
                {
                    "task_id": task_id,
                    "software": entry["software"],
                    "blueprint": entry["blueprint"],
                    "attempts": history,
                    "status": "qa_regeneration_exhausted",
                }
            )
            return

        if verdict["status"] == "pass":
            self._finish(
                record_for_pass(
                    entry, qa, verdict, history, chunk_store=self.chunk_store
                )
            )
            return
        if verdict["status"] == "unverifiable":
            # CORE-101: 题面超出 evidence 覆盖时走题目修复（重新出题），
            # 永不路由到 Answer repair；不占 blueprint 修复额度。
            if attempt < self.max_attempts:
                self.gen_pool.submit(
                    self._generate_safe, entry, attempt + 1, verdict["issues"], history
                )
                return
            self._finish(
                {
                    "task_id": task_id,
                    "software": entry["software"],
                    "blueprint": entry["blueprint"],
                    "attempts": history,
                    "status": "qa_regeneration_exhausted",
                }
            )
            return
        if issue_blame(verdict["issues"]) == "blueprint":
            self._finish(
                {
                    "task_id": task_id,
                    "software": entry["software"],
                    "blueprint": entry["blueprint"],
                    "qa": qa,
                    "issues": verdict["issues"],
                    "attempts": history,
                    "status": "blueprint_feedback",
                }
            )
            return
        if attempt < self.max_attempts:
            self.gen_pool.submit(
                self._generate_safe, entry, attempt + 1, verdict["issues"], history
            )
            return
        self._finish(
            {
                "task_id": task_id,
                "software": entry["software"],
                "blueprint": entry["blueprint"],
                "attempts": history,
                "status": "qa_regeneration_exhausted",
            }
        )


def write_ledgers(
    output_dir: Path,
    software: str,
    max_attempts: int,
    results: list[dict[str, Any]],
    chunk_store: ChunkStore | None = None,
    prompt_version: str = "v1",
    infra_retries: int = 3,
) -> dict[str, Any]:
    if chunk_store is not None:
        for row in results:
            attach_source_chunks(row, chunk_store)
    passed = sorted(
        (row for row in results if row.get("status") == "question_pass"),
        key=lambda row: row["task_id"],
    )
    for rank, row in enumerate(passed):
        row["sample_rank"] = rank
    feedback = sorted(
        (row for row in results if row.get("status") == "blueprint_feedback"),
        key=lambda row: row["task_id"],
    )
    exhausted = sorted(
        (row for row in results if row.get("status") == "qa_regeneration_exhausted"),
        key=lambda row: row["task_id"],
    )
    write_jsonl(output_dir / "question_pass.jsonl", passed)
    write_jsonl(output_dir / "blueprint_feedback.jsonl", feedback)
    write_jsonl(output_dir / "qa_regeneration_exhausted.jsonl", exhausted)
    summary = {
        "schema": "zhiman.dual-region-guide-qa/v2-staged",
        "software": software,
        "blueprints": len(results),
        "pass": len(passed),
        "blueprint_feedback": len(feedback),
        "exhausted": len(exhausted),
        "regions": ["domestic", "overseas"],
        "question_verifier": QWEN_MODEL,
        "max_attempts": max_attempts,
        "k3_verify": False,
        "prefix_mode": "system-essence",
        "prompt_version": prompt_version,
        "infra_retries": infra_retries,
    }
    write_json(output_dir / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprints", required=True, type=Path)
    parser.add_argument("--essence", required=True, type=Path)
    parser.add_argument("--chunks", type=Path)
    parser.add_argument("--software", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--language", default="en", choices=("en", "zh"))
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--gen-workers", type=int, default=16)
    parser.add_argument("--verify-workers", type=int, default=16)
    parser.add_argument("--workers", type=int, default=0, help="deprecated alias for gen-workers")
    parser.add_argument("--domestic-concurrency", type=int, default=8)
    parser.add_argument("--overseas-concurrency", type=int, default=6)
    parser.add_argument("--qwen-concurrency", type=int, default=20)
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--prompt-version",
        choices=("v1", "v2", "v3"),
        default="v1",
        help=(
            "v2 adds an explicit step list + pre-submit self-check checklist to the QA prompt; "
            "v3 (CORE-101) adds evidence grounding (source chunks injected, evidence array required) "
            "plus an explicit-constraint self-check, and enables the three-way question verifier "
            "(pass/reject/unverifiable, unverifiable routes to question regeneration)."
        ),
    )
    parser.add_argument(
        "--infra-retries",
        type=int,
        default=3,
        help="In-place retries for transport/API-availability failures; these do not consume a content round.",
    )
    parser.add_argument(
        "--infra-backoff-seconds",
        type=float,
        default=10.0,
    )
    parser.add_argument(
        "--compile-validate",
        action="store_true",
        help="After question-pass, run validate.sh and repair Answers until they compile.",
    )
    parser.add_argument("--compile-workers", type=int, default=4)
    parser.add_argument("--max-code-repairs", type=int, default=3)
    args = parser.parse_args()
    if args.workers:
        args.gen_workers = args.workers

    entries = read_jsonl(args.blueprints)
    if args.limit:
        entries = entries[: args.limit]
    if args.chunks:
        chunk_store = ChunkStore(args.chunks) if args.chunks.is_file() else None
    else:
        try:
            chunk_store = load_guide_chunk_store(PROJECT, args.software)
        except FileNotFoundError:
            chunk_store = None
    essence = args.essence.read_text(encoding="utf-8")
    qa_system = qa_system_with_essence(essence)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "records").mkdir(parents=True, exist_ok=True)

    existing_results: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for entry in entries:
        loaded = load_existing(record_path(args.output_dir, str(entry["task_id"])))
        if loaded is not None:
            existing_results.append(loaded)
        else:
            pending.append(entry)
    print(
        f"{len(entries)} blueprints, resume {len(existing_results)}, pending {len(pending)}",
        flush=True,
    )

    keys = region_api_keys()
    qwen_key = qwen_api_key()
    print("warming shared prefixes", flush=True)
    for region, spec in REGIONS.items():
        warm_prefix(
            base_url=str(spec["base_url"]).rstrip("/"),
            api_key=keys[region],
            model="kimi-k3",
            system_prompt=qa_system,
            template={"thinking": False},
            cache_salt=f"guide-qa:{args.software}:{args.prompt_version}",
            timeout_seconds=args.timeout_seconds,
        )
    warm_prefix(
        base_url=QWEN_BASE_URL,
        api_key=qwen_key,
        model=QWEN_MODEL,
        system_prompt=VERIFY_SYSTEM_PROMPT,
        template={"enable_thinking": False},
        cache_salt=f"guide-q-verify:{args.software}:v3",
        timeout_seconds=args.timeout_seconds,
    )

    gen_semaphores = {
        "domestic": threading.Semaphore(args.domestic_concurrency),
        "overseas": threading.Semaphore(args.overseas_concurrency),
    }
    qwen_semaphore = threading.Semaphore(args.qwen_concurrency)
    with ThreadPoolExecutor(max_workers=args.gen_workers) as gen_pool, ThreadPoolExecutor(
        max_workers=args.verify_workers
    ) as verify_pool:
        runner = StagedQA(
            entries=entries,
            output_dir=args.output_dir,
            language=args.language,
            qa_system=qa_system,
            keys=keys,
            qwen_key=qwen_key,
            gen_semaphores=gen_semaphores,
            qwen_semaphore=qwen_semaphore,
            gen_pool=gen_pool,
            verify_pool=verify_pool,
            max_attempts=args.max_attempts,
            timeout_seconds=args.timeout_seconds,
            software=args.software,
            chunk_store=chunk_store,
            prompt_version=args.prompt_version,
            infra_retries=args.infra_retries,
            infra_backoff_seconds=args.infra_backoff_seconds,
        )
        runner.start(pending)
        runner.done.wait()
        results = list(existing_results) + list(runner.results.values())

    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for row in results:
        task_id = str(row.get("task_id") or "")
        if task_id in seen:
            continue
        seen.add(task_id)
        ordered.append(row)
    summary = write_ledgers(
        args.output_dir,
        args.software,
        args.max_attempts,
        ordered,
        chunk_store=chunk_store,
        prompt_version=args.prompt_version,
        infra_retries=args.infra_retries,
    )
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    if args.compile_validate:
        compile_dir = args.output_dir / "compile"
        command = [
            sys.executable,
            "scripts/run_guide_compile_loop.py",
            "--input-jsonl",
            str(args.output_dir / "question_pass.jsonl"),
            "--output-dir",
            str(compile_dir),
            "--validate-workers",
            str(args.compile_workers),
            "--max-code-repairs",
            str(args.max_code_repairs),
        ]
        print(" ".join(command), flush=True)
        subprocess.run(command, cwd=PROJECT, check=True)


if __name__ == "__main__":
    main()
