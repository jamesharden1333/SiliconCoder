"""batch 模式：合批提交 + 轮询，对齐 run_full_blueprint_verify_batch 公共内核。

sGLang batch API（POST /v1/batches → start → GET /v1/batches/{id}/completed
游标分页）。传输重试语义与该脚本一致：429/5xx/连接/超时退避重试，
4xx（非 429）直接上浮；轮询间隔 async 挂起（设计 §4.2 等待让出）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from syn.llm.retry import RetryPolicy

DEFAULT_BATCH_POLICY = {
    "target_batch_tokens": 131072,
    "max_batch_size": 16,
    "max_wait_ms": 100,
    "cache_affinity": True,
    "warm_prefixes": False,
}


async def batch_request(
    method: str,
    url: str,
    *,
    client: httpx.AsyncClient,
    attempts: int = 8,
    retry: RetryPolicy | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """批量 API 传输重试：不重复 batch 状态的前提下重试瞬时故障。

    与 scripts/run_full_blueprint_verify_batch.batch_request 同一语义，
    阻塞 sleep 改 async 挂起。
    """
    policy = retry or RetryPolicy(max_attempts=attempts, base_seconds=1.0, cap_seconds=30.0)
    last_error: Exception | None = None
    for attempt in range(1, policy.max_attempts + 1):
        try:
            response = await client.request(method, url, **kwargs)
            if response.status_code == 429 or response.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"transient batch API status {response.status_code}",
                    request=response.request,
                    response=response,
                )
            response.raise_for_status()
            return response
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.HTTPStatusError) as exc:
            last_error = exc
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status is not None and status < 500 and status != 429:
                raise
            if attempt >= policy.max_attempts:
                break
            retry_after_header = (
                exc.response.headers.get("Retry-After") if isinstance(exc, httpx.HTTPStatusError) else None
            )
            retry_after: float | None = None
            if retry_after_header:
                try:
                    retry_after = float(retry_after_header)
                except ValueError:
                    retry_after = None
            delay = policy.delay_for(attempt, retry_after)
            if delay > 0:
                await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


async def run_batch(
    *,
    base_url: str,
    token: str,
    output_dir: Path,
    stage: str,
    requests: list[dict[str, Any]],
    max_concurrency: int,
    client: httpx.AsyncClient | None = None,
    poll_interval_seconds: float = 1.0,
    policy_overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """提交一个 batch 并轮询到终态，返回按 candidate 聚合的结果行。

    manifest / 结果 jsonl 的落盘格式与 run_full_blueprint_verify_batch
    完全一致（双轨期可互换审计）；resume 语义一致（manifest 存在则续跑）。
    """
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=120.0)
    try:
        return await _run_batch_inner(
            client,
            base_url=base_url,
            token=token,
            output_dir=Path(output_dir),
            stage=stage,
            requests=requests,
            max_concurrency=max_concurrency,
            poll_interval_seconds=poll_interval_seconds,
            policy_overrides=policy_overrides or {},
        )
    finally:
        if owns_client:
            await client.aclose()


async def _run_batch_inner(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    token: str,
    output_dir: Path,
    stage: str,
    requests: list[dict[str, Any]],
    max_concurrency: int,
    poll_interval_seconds: float,
    policy_overrides: dict[str, Any],
) -> list[dict[str, Any]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / f"{stage}.batch.json"
    results_path = output_dir / f"{stage}.jsonl"
    existing = {row["candidate_id"]: row for row in read_jsonl(results_path)}
    cursor = max((int(row.get("completion_seq") or 0) for row in existing.values()), default=0)
    headers = {"Authorization": "Bearer " + token}

    if manifest_path.is_file():
        batch_id = json.loads(manifest_path.read_text(encoding="utf-8"))["batch_id"]
        status_response = await batch_request(
            "GET", base_url.rstrip("/") + f"/v1/batches/{batch_id}", headers=headers, client=client
        )
        if status_response.json()["status"] == "queued":
            start = await batch_request(
                "POST",
                base_url.rstrip("/") + f"/v1/batches/{batch_id}/start",
                headers=headers,
                client=client,
            )
            start.raise_for_status()
    else:
        policy = dict(DEFAULT_BATCH_POLICY)
        policy.update(policy_overrides)
        policy["max_concurrency"] = max_concurrency
        body = {
            "requests": requests,
            "policy": policy,
            "metadata": {
                "pipeline": "syn-llm-batch-v1",
                "stage": stage,
                "requests": len(requests),
            },
        }
        response = await batch_request(
            "POST", base_url.rstrip("/") + "/v1/batches", headers=headers, json=body, client=client
        )
        batch_id = response.json()["batch_id"]
        manifest_path.write_text(
            json.dumps({"batch_id": batch_id, "stage": stage, "requests": len(requests)}, indent=2),
            encoding="utf-8",
        )
        start = await batch_request(
            "POST",
            base_url.rstrip("/") + f"/v1/batches/{batch_id}/start",
            headers=headers,
            client=client,
        )
        start.raise_for_status()

    while True:
        page_response = await batch_request(
            "GET",
            base_url.rstrip("/") + f"/v1/batches/{batch_id}/completed",
            headers=headers,
            params={"after": cursor, "limit": 1000},
            client=client,
        )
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
        await asyncio.sleep(poll_interval_seconds)
    return list(existing.values())


def parse_completed(item: dict[str, Any], stage: str) -> dict[str, Any]:
    """与 run_full_blueprint_verify_batch.parse_completed 一致的行格式。"""
    raw = item.get("result") or {}
    choices = raw.get("choices") or []
    message = choices[0].get("message") if choices else {}
    content = (message or {}).get("content") or ""
    review = None
    parse_error = ""
    try:
        review = json.loads(content) if content else None
    except Exception as exc:  # noqa: BLE001
        parse_error = f"{type(exc).__name__}: {exc}"
    return {
        "candidate_id": item["custom_id"],
        "stage": stage,
        "request_status": item.get("status"),
        "review": review,
        "content": content,
        "parse_error": parse_error,
        "api_error": item.get("error"),
        "usage": raw.get("usage") or {},
        "finish_reason": choices[0].get("finish_reason") if choices else None,
        "completion_seq": item.get("completion_seq"),
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not Path(path).is_file():
        return []
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
