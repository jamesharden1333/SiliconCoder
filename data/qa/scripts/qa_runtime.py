#!/usr/bin/env python3
"""Shared V13 I/O, retrieval scoring, source loading, and model-call helpers."""

from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Union

from generator.connected_qa_policy import (
    normalize_evidence_text as normalize_policy_evidence_text,
    validate_generation_relevance_gate as validate_self_contained_gate,
)


COMPOSITION_ROLES = {
    "anchor_fact",
    "definition",
    "condition",
    "mechanism",
    "method",
    "result",
    "limitation",
    "comparison",
    "formula",
    "example",
    "engineering_tradeoff",
}
COMPOSITION_ROLE_ALIASES = {
    "same_object": "anchor_fact",
    "same_process": "method",
    "causal_dependency": "mechanism",
    "part_whole": "definition",
    "method_result": "result",
    "valid_comparison": "comparison",
}
CURRENT_COMPOSITION_ID = "CURRENT"


class ApiKeyPool:
    """Thread-safe round-robin selection across distinct API accounts."""

    def __init__(
        self,
        keys: Iterable[tuple[str, str]],
        *,
        requests_per_minute: float | None = None,
        telemetry_enabled: bool = False,
        initial_concurrency: int | None = None,
        minimum_concurrency: int | None = None,
        maximum_concurrency: int | None = None,
        account_concurrency: Mapping[str, tuple[int, int, int]] | None = None,
        base_urls: Mapping[str, str] | None = None,
        models: Mapping[str, str] | None = None,
    ) -> None:
        distinct: list[tuple[str, str]] = []
        seen_values: set[str] = set()
        for env_name, value in keys:
            if value and value not in seen_values:
                distinct.append((env_name, value))
                seen_values.add(value)
        if not distinct:
            raise ValueError("API key pool cannot be empty")
        self._keys = distinct
        self._position = 0
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        if requests_per_minute is not None and requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self._requests_per_minute = requests_per_minute
        self._minimum_interval_seconds = (
            60.0 / requests_per_minute if requests_per_minute is not None else 0.0
        )
        self._next_request_at = [0.0] * len(self._keys)
        self._env_name_by_value = {value: env_name for env_name, value in self._keys}
        configured_base_urls = base_urls or {}
        self._base_url_by_value = {
            value: str(configured_base_urls.get(env_name) or "").rstrip("/")
            for env_name, value in self._keys
            if str(configured_base_urls.get(env_name) or "").strip()
        }
        configured_models = models or {}
        self._model_by_value = {
            value: str(configured_models.get(env_name) or "").strip()
            for env_name, value in self._keys
            if str(configured_models.get(env_name) or "").strip()
        }
        self._telemetry_enabled = telemetry_enabled
        self._telemetry_started_at: float | None = None
        self._telemetry_by_account: dict[str, dict[str, Any]] = {}
        concurrency_overrides = account_concurrency or {}
        if initial_concurrency is None and not concurrency_overrides:
            if minimum_concurrency is not None or maximum_concurrency is not None:
                raise ValueError(
                    "initial_concurrency is required when adaptive bounds are set"
                )
            self._adaptive_concurrency = False
            self._minimum_concurrency = [0] * len(self._keys)
            self._maximum_concurrency = [0] * len(self._keys)
            self._concurrency_limits = [0] * len(self._keys)
        else:
            self._adaptive_concurrency = True
            self._minimum_concurrency = []
            self._maximum_concurrency = []
            self._concurrency_limits = []
            for env_name, _value in self._keys:
                override = concurrency_overrides.get(env_name)
                if override is not None:
                    account_initial, account_minimum, account_maximum = override
                else:
                    if initial_concurrency is None:
                        raise ValueError(
                            f"adaptive concurrency is missing for {env_name}"
                        )
                    account_initial = initial_concurrency
                    account_minimum = minimum_concurrency or account_initial
                    account_maximum = maximum_concurrency or account_initial
                if not (
                    0 < account_minimum <= account_initial <= account_maximum
                ):
                    raise ValueError(
                        "adaptive concurrency must satisfy "
                        "0 < minimum <= initial <= maximum"
                    )
                self._minimum_concurrency.append(account_minimum)
                self._maximum_concurrency.append(account_maximum)
                self._concurrency_limits.append(account_initial)
        self._in_flight = [0] * len(self._keys)
        self._successes_since_increase = [0] * len(self._keys)
        adaptive_started_at = time.monotonic()
        self._last_decrease_at = [adaptive_started_at] * len(self._keys)
        self._overload_window_started_at = [adaptive_started_at] * len(self._keys)
        self._overloads_in_window = [0] * len(self._keys)

    @property
    def size(self) -> int:
        return len(self._keys)

    @property
    def env_names(self) -> list[str]:
        return [env_name for env_name, _value in self._keys]

    @property
    def requests_per_minute(self) -> float | None:
        return self._requests_per_minute

    def base_url_for_key(self, api_key: str, default: str) -> str:
        return self._base_url_by_value.get(api_key, default).rstrip("/")

    def model_for_key(self, api_key: str, default: str) -> str:
        return self._model_by_value.get(api_key, default)

    @property
    def adaptive_state(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                env_name: {
                    "limit": self._concurrency_limits[index],
                    "in_flight": self._in_flight[index],
                }
                for index, (env_name, _value) in enumerate(self._keys)
            }

    def _reserve_rate_limited_key(self) -> tuple[int, str, float]:
        with self._lock:
            index = self._position
            _env_name, value = self._keys[index]
            self._position = (self._position + 1) % len(self._keys)
            delay = 0.0
            if self._minimum_interval_seconds:
                now = time.monotonic()
                scheduled_at = max(now, self._next_request_at[index])
                self._next_request_at[index] = (
                    scheduled_at + self._minimum_interval_seconds
                )
                delay = scheduled_at - now
        return index, value, delay

    def next_key(self) -> str:
        _index, value, delay = self._reserve_rate_limited_key()
        if delay > 0:
            time.sleep(delay)
        return value

    def acquire_key(self) -> str:
        """Reserve an RPM slot and an adaptive in-flight slot for one request."""

        if not self._adaptive_concurrency:
            return self.next_key()
        with self._condition:
            while True:
                index = next(
                    (
                        (self._position + offset) % len(self._keys)
                        for offset in range(len(self._keys))
                        if self._in_flight[
                            (self._position + offset) % len(self._keys)
                        ]
                        < self._concurrency_limits[
                            (self._position + offset) % len(self._keys)
                        ]
                    ),
                    None,
                )
                if index is not None:
                    break
                self._condition.wait()
            _env_name, value = self._keys[index]
            self._position = (index + 1) % len(self._keys)
            self._in_flight[index] += 1
            delay = 0.0
            if self._minimum_interval_seconds:
                now = time.monotonic()
                scheduled_at = max(now, self._next_request_at[index])
                self._next_request_at[index] = (
                    scheduled_at + self._minimum_interval_seconds
                )
                delay = scheduled_at - now
        if delay > 0:
            time.sleep(delay)
        return value

    def release_key(self, api_key: str) -> None:
        """Release an adaptive slot when no provider request was issued."""

        if not self._adaptive_concurrency:
            return
        with self._condition:
            index = next(
                (
                    index
                    for index, (_name, value) in enumerate(self._keys)
                    if value == api_key
                ),
                None,
            )
            if index is not None and self._in_flight[index] > 0:
                self._in_flight[index] -= 1
                self._condition.notify_all()

    def record_result(
        self,
        api_key: str,
        *,
        success: bool,
        latency_seconds: float,
        error: Exception | None = None,
    ) -> None:
        event: dict[str, Any] | None = None
        now = time.monotonic()
        match = re.search(r"\b(429|5\d\d)\b", str(error)) if error else None
        error_code = (
            match.group(1)
            if match
            else (type(error).__name__ if error is not None else None)
        )
        with self._condition:
            index = next(
                (
                    index
                    for index, (_name, value) in enumerate(self._keys)
                    if value == api_key
                ),
                None,
            )
            if self._adaptive_concurrency and index is not None:
                if self._in_flight[index] > 0:
                    self._in_flight[index] -= 1
                overload = not success and error_code in {
                    "429",
                    "502",
                    "503",
                    "524",
                    "APITimeoutError",
                    "TimeoutError",
                }
                if now - self._overload_window_started_at[index] >= 60.0:
                    self._overload_window_started_at[index] = now
                    self._overloads_in_window[index] = 0
                if overload:
                    self._overloads_in_window[index] += 1
                if (
                    self._overloads_in_window[index] >= 3
                    and now - self._last_decrease_at[index] >= 30.0
                ):
                    current = self._concurrency_limits[index]
                    reduced = max(
                        self._minimum_concurrency[index],
                        min(current - 1, int(current * 0.8)),
                    )
                    self._concurrency_limits[index] = reduced
                    self._last_decrease_at[index] = now
                    self._successes_since_increase[index] = 0
                    self._overload_window_started_at[index] = now
                    self._overloads_in_window[index] = 0
                elif success and now - self._last_decrease_at[index] >= 60.0:
                    self._successes_since_increase[index] += 1
                    if (
                        self._successes_since_increase[index] >= 20
                        and self._concurrency_limits[index]
                        < self._maximum_concurrency[index]
                    ):
                        self._concurrency_limits[index] += 1
                        self._successes_since_increase[index] = 0
                self._condition.notify_all()

            if self._telemetry_enabled:
                if self._telemetry_started_at is None:
                    self._telemetry_started_at = now
                env_name = self._env_name_by_value.get(api_key, "unknown")
                stats = self._telemetry_by_account.setdefault(
                    env_name,
                    {
                        "completed": 0,
                        "success": 0,
                        "errors": 0,
                        "latency_seconds": 0.0,
                        "max_latency_seconds": 0.0,
                        "error_codes": {},
                    },
                )
                stats["completed"] += 1
                stats["success" if success else "errors"] += 1
                stats["latency_seconds"] += latency_seconds
                stats["max_latency_seconds"] = max(
                    stats["max_latency_seconds"], latency_seconds
                )
                if error_code is not None:
                    error_codes = stats["error_codes"]
                    error_codes[error_code] = error_codes.get(error_code, 0) + 1
                elapsed = now - self._telemetry_started_at
            else:
                elapsed = 0.0
            if self._telemetry_enabled and elapsed >= 60.0:
                by_account = {}
                for name, values in self._telemetry_by_account.items():
                    completed = values["completed"]
                    account_index = next(
                        index
                        for index, (env_name, _value) in enumerate(self._keys)
                        if env_name == name
                    )
                    by_account[name] = {
                        "completed": completed,
                        "calls_per_minute": round(completed * 60.0 / elapsed, 2),
                        "success": values["success"],
                        "errors": values["errors"],
                        "success_rate": round(values["success"] / completed, 4),
                        "average_latency_seconds": round(
                            values["latency_seconds"] / completed, 2
                        ),
                        "max_latency_seconds": round(
                            values["max_latency_seconds"], 2
                        ),
                        "error_codes": values["error_codes"],
                        "concurrency_limit": self._concurrency_limits[account_index],
                        "in_flight": self._in_flight[account_index],
                    }
                event = {
                    "telemetry": "api_key_pool",
                    "window_seconds": round(elapsed, 2),
                    "requests_per_minute_limit_per_account": (
                        self._requests_per_minute
                    ),
                    "adaptive_concurrency": self._adaptive_concurrency,
                    "by_account": by_account,
                }
                self._telemetry_started_at = now
                self._telemetry_by_account = {}
        if event is not None:
            print(json.dumps(event, ensure_ascii=False), flush=True)


ApiKeySource = Union[str, ApiKeyPool]


def load_api_key_pool(primary_env: str) -> ApiKeyPool:
    env_names = (
        primary_env,
        f"{primary_env}_SECONDARY",
        f"{primary_env}_TERTIARY",
        f"{primary_env}_QUATERNARY",
    )
    rpm_text = os.environ.get(f"{primary_env}_REQUESTS_PER_MINUTE", "").strip()
    try:
        requests_per_minute = float(rpm_text) if rpm_text else None
    except ValueError as exc:
        raise ValueError(
            f"{primary_env}_REQUESTS_PER_MINUTE must be numeric"
        ) from exc
    telemetry_enabled = os.environ.get(
        f"{primary_env}_TELEMETRY", ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    concurrency_values: dict[str, int | None] = {}
    for label in ("INITIAL", "MIN", "MAX"):
        text = os.environ.get(
            f"{primary_env}_{label}_CONCURRENCY", ""
        ).strip()
        try:
            concurrency_values[label] = int(text) if text else None
        except ValueError as exc:
            raise ValueError(
                f"{primary_env}_{label}_CONCURRENCY must be an integer"
            ) from exc
    account_concurrency: dict[str, tuple[int, int, int]] = {}
    for env_name in env_names:
        if env_name == primary_env:
            continue
        override_texts = {
            label: os.environ.get(
                f"{env_name}_{label}_CONCURRENCY",
                "",
            ).strip()
            for label in ("INITIAL", "MIN", "MAX")
        }
        if not any(override_texts.values()):
            continue
        try:
            account_initial = int(
                override_texts["INITIAL"]
                or concurrency_values["INITIAL"]
                or 0
            )
            account_minimum = int(
                override_texts["MIN"]
                or concurrency_values["MIN"]
                or account_initial
            )
            account_maximum = int(
                override_texts["MAX"]
                or concurrency_values["MAX"]
                or account_initial
            )
        except ValueError as exc:
            raise ValueError(
                f"{env_name} concurrency overrides must be integers"
            ) from exc
        account_concurrency[env_name] = (
            account_initial,
            account_minimum,
            account_maximum,
        )
    return ApiKeyPool(
        ((env_name, os.environ.get(env_name, "")) for env_name in env_names),
        requests_per_minute=requests_per_minute,
        telemetry_enabled=telemetry_enabled,
        initial_concurrency=concurrency_values["INITIAL"],
        minimum_concurrency=concurrency_values["MIN"],
        maximum_concurrency=concurrency_values["MAX"],
        account_concurrency=account_concurrency,
        base_urls={
            env_name: os.environ.get(f"{env_name}_BASE_URL", "")
            for env_name in env_names
        },
        models={
            env_name: os.environ.get(f"{env_name}_MODEL", "")
            for env_name in env_names
        },
    )


def next_api_key(source: ApiKeySource) -> str:
    return source.next_key() if isinstance(source, ApiKeyPool) else source

def write_json(path: Path, value: Any, *, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")
    temporary.replace(path)


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            handle.write("\n")
    temporary.replace(path)


def build_evidence_leaf_usage(
    evidence_chunks: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Record the related leaves contributed by each evidence chunk."""

    assignments = []
    used_leaf_node_ids: list[str] = []
    for chunk in evidence_chunks:
        chunk_id = str(chunk.get("chunk_id") or "").strip()
        leaf_node_ids = list(
            dict.fromkeys(
                str(leaf_id).strip()
                for leaf_id in chunk.get("matched_related_leaf_ids") or []
                if str(leaf_id).strip()
            )
        )
        if not chunk_id:
            continue
        assignments.append(
            {"chunk_id": chunk_id, "leaf_node_ids": leaf_node_ids}
        )
        for leaf_node_id in leaf_node_ids:
            if leaf_node_id not in used_leaf_node_ids:
                used_leaf_node_ids.append(leaf_node_id)
    return assignments, used_leaf_node_ids


def tokenize_mixed(text: str) -> list[str]:
    chinese = re.findall(r"[一-鿿]", text)
    tokens = ["".join(chinese[index : index + 2]) for index in range(len(chinese) - 1)]
    tokens.extend(chinese)
    tokens.extend(re.findall(r"[a-zA-Z][a-zA-Z0-9]{1,}", text.lower()))
    tokens.extend(re.findall(r"\d+[a-zA-Z]*|[a-zA-Z]+\d+", text.lower()))
    return tokens


class BM25Index:
    """Small exact BM25 index for one sample's related-leaf candidate library."""

    def __init__(
        self,
        documents: Iterable[str],
        *,
        k1: float = 1.5,
        b: float = 0.75,
        tokenizer: Callable[[str], list[str]] = tokenize_mixed,
    ) -> None:
        self.k1 = k1
        self.b = b
        self.tokenizer = tokenizer
        tokenized = [tokenizer(text) for text in documents]
        self.lengths = [len(tokens) for tokens in tokenized]
        self.average_length = sum(self.lengths) / max(len(self.lengths), 1)
        self.postings: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
        for document_index, tokens in enumerate(tokenized):
            for token, frequency in collections.Counter(tokens).items():
                self.postings[token].append((document_index, frequency))
        count = len(tokenized)
        self.idf = {
            token: math.log(1.0 + (count - len(rows) + 0.5) / (len(rows) + 0.5))
            for token, rows in self.postings.items()
        }

    def rank(self, query: str, count: int) -> tuple[list[int], dict[int, float]]:
        scores: collections.defaultdict[int, float] = collections.defaultdict(float)
        query_frequency = collections.Counter(self.tokenizer(query))
        for token, qtf in query_frequency.items():
            postings = self.postings.get(token)
            if not postings:
                continue
            idf = self.idf[token]
            query_weight = 1.0 + math.log(qtf)
            for document_index, frequency in postings:
                length_normalizer = self.k1 * (
                    1.0
                    - self.b
                    + self.b * self.lengths[document_index] / max(self.average_length, 1.0)
                )
                scores[document_index] += (
                    idf
                    * query_weight
                    * frequency
                    * (self.k1 + 1.0)
                    / (frequency + length_normalizer)
                )
        ranking = sorted(scores, key=lambda index: (-scores[index], index))[:count]
        return ranking, dict(scores)


def top_dense_indices(scores: Any, count: int) -> list[int]:
    import numpy as np

    values = np.asarray(scores)
    if count >= len(values):
        selected = np.arange(len(values))
    else:
        selected = np.argpartition(-values, count - 1)[:count]
    return sorted(
        (int(index) for index in selected),
        key=lambda index: (-float(values[index]), index),
    )[:count]


def reciprocal_rank_fusion(
    rankings: list[list[int]],
    *,
    weights: list[float],
    rrf_k: int,
    best_channel_bonus: float,
    limit: int,
) -> list[tuple[int, float, list[int]]]:
    scores: collections.Counter[int] = collections.Counter()
    best_contribution: collections.Counter[int] = collections.Counter()
    rank_by_channel = []
    for ranking, weight in zip(rankings, weights):
        ranks = {document_index: rank for rank, document_index in enumerate(ranking, 1)}
        rank_by_channel.append(ranks)
        for document_index, rank in ranks.items():
            contribution = weight / (rrf_k + rank)
            scores[document_index] += contribution
            best_contribution[document_index] = max(
                best_contribution[document_index], contribution
            )
    for document_index, contribution in best_contribution.items():
        scores[document_index] += best_channel_bonus * contribution
    ordered = sorted(scores, key=lambda index: (-scores[index], index))[:limit]
    return [
        (
            index,
            float(scores[index]),
            [ranks.get(index) for ranks in rank_by_channel],
        )
        for index in ordered
    ]


def keyword_text(record: dict[str, Any]) -> str:
    value = record.get("key_words") or []
    if isinstance(value, str):
        return value.strip()
    return " ".join(str(item).strip() for item in value if str(item).strip())


def dense_text(record: dict[str, Any]) -> str:
    return " ".join(
        value
        for value in (keyword_text(record), str(record.get("summary") or "").strip())
        if value
    )


def stable_dense_text(record: dict[str, Any]) -> str:
    return " ".join(
        value
        for value in (str(record.get("summary") or "").strip(), keyword_text(record))
        if value
    )


def choose_embedding_device(requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        import torch
    except ModuleNotFoundError:
        return "cpu"

    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def hybrid_coarse_recall(
    *,
    current: dict[str, Any],
    candidates: list[dict[str, Any]],
    bge_model_name: str,
    minilm_model_name: str,
    model_cache: Path,
    device: str,
    top_k: int,
    rrf_k: int,
    best_channel_bonus: float,
    use_bge: bool,
    use_tfidf: bool,
) -> dict[str, Any]:
    import numpy as np

    if len(candidates) < top_k:
        top_k = len(candidates)
    query_dense = dense_text(current)
    query_keyword = keyword_text(current) or query_dense
    query_stable = stable_dense_text(current)
    candidate_dense = [dense_text(record) for record in candidates]
    candidate_stable = [stable_dense_text(record) for record in candidates]
    candidate_keywords = [keyword_text(record) for record in candidates]

    bge_scores = None
    keyword_dense_scores = None
    if use_bge:
        from sentence_transformers import SentenceTransformer

        print(f"Loading BGE model {bge_model_name} on {device}", flush=True)
        bge = SentenceTransformer(
            bge_model_name,
            device=device,
            cache_folder=str(model_cache),
        )
        bge.max_seq_length = min(getattr(bge, "max_seq_length", 512), 512)
        bge_candidate_vectors = bge.encode(
            candidate_dense,
            batch_size=8,
            show_progress_bar=True,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        bge_queries = bge.encode(
            [query_dense, query_keyword],
            batch_size=2,
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        bge_scores = np.matmul(bge_candidate_vectors, bge_queries[0])
        keyword_dense_scores = np.matmul(bge_candidate_vectors, bge_queries[1])
        del bge_candidate_vectors, bge_queries, bge

    if use_tfidf:
        from sklearn.feature_extraction.text import TfidfVectorizer

        print("Building local TF-IDF embedding index", flush=True)
        vectorizer = TfidfVectorizer(
            analyzer="char_wb",
            ngram_range=(3, 5),
            min_df=1,
            max_features=100_000,
            sublinear_tf=True,
            norm="l2",
        )
        matrix = vectorizer.fit_transform(candidate_stable + [query_stable])
        minilm_scores = (matrix[:-1] @ matrix[-1].T).toarray().reshape(-1)
        stable_channel_name = "tfidf_char_embedding"
    else:
        from sentence_transformers import SentenceTransformer

        print(f"Loading MiniLM model {minilm_model_name} on {device}", flush=True)
        minilm = SentenceTransformer(
            minilm_model_name,
            device=device,
            cache_folder=str(model_cache),
        )
        minilm_candidate_vectors = minilm.encode(
            candidate_stable,
            batch_size=64,
            show_progress_bar=True,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        minilm_query = minilm.encode(
            [query_stable],
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )[0]
        minilm_scores = np.matmul(minilm_candidate_vectors, minilm_query)
        del minilm_candidate_vectors, minilm_query, minilm
        stable_channel_name = "minilm"

    channel_limit = min(top_k, len(candidates))
    minilm_ranking = top_dense_indices(minilm_scores, channel_limit)
    bm25_ranking, bm25_scores = BM25Index(candidate_dense).rank(
        query_dense,
        channel_limit,
    )
    keyword_bm25_ranking, keyword_bm25_scores = BM25Index(
        candidate_keywords
    ).rank(query_keyword, channel_limit)

    channel_names = [stable_channel_name]
    rankings = [minilm_ranking]
    weights = [3.0]
    if use_bge:
        channel_names.extend(["bge_dense", "bge_keyword_dense"])
        rankings.extend(
            [
                top_dense_indices(bge_scores, channel_limit),
                top_dense_indices(keyword_dense_scores, channel_limit),
            ]
        )
        weights.extend([2.0, 0.5])
    channel_names.extend(["bm25", "keyword_bm25"])
    rankings.extend([bm25_ranking, keyword_bm25_ranking])
    weights.extend([0.5, 1.0])
    fused = reciprocal_rank_fusion(
        rankings,
        weights=weights,
        rrf_k=rrf_k,
        best_channel_bonus=best_channel_bonus,
        limit=top_k,
    )
    output = []
    for rank, (index, score, channel_ranks) in enumerate(fused, start=1):
        record = candidates[index]
        channel_scores = {
            stable_channel_name: round(float(minilm_scores[index]), 6),
            "bm25": round(float(bm25_scores.get(index, 0.0)), 6),
            "keyword_bm25": round(
                float(keyword_bm25_scores.get(index, 0.0)),
                6,
            ),
        }
        if use_bge:
            channel_scores.update(
                {
                    "bge_dense": round(float(bge_scores[index]), 6),
                    "bge_keyword_dense": round(
                        float(keyword_dense_scores[index]), 6
                    ),
                }
            )
        output.append(
            {
                **record,
                "coarse_rank": rank,
                "rrf_score": round(score, 8),
                "channel_ranks": dict(zip(channel_names, channel_ranks)),
                "channel_scores": channel_scores,
            }
        )
    return {
        "metadata": {
            "strategy": (
                "tfidf_embedding_bm25_weighted_rrf"
                if use_tfidf
                else (
                    "bge_m3_minilm_bm25_weighted_rrf"
                    if use_bge
                    else "minilm_bm25_weighted_rrf"
                )
            ),
            "source_reference": "scripts.qa_runtime.hybrid_coarse_recall",
            "bge_model": bge_model_name,
            "minilm_model": minilm_model_name,
            "device": device,
            "rrf_k": rrf_k,
            "best_channel_bonus": best_channel_bonus,
            "channel_weights": dict(zip(channel_names, weights)),
            "candidate_count": len(candidates),
            "returned_count": len(output),
        },
        "candidates": output,
    }


def openai_json_call(
    *,
    api_key: ApiKeySource,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    thinking_enabled: bool = True,
    temperature: float | None = None,
    provider_extra_body: Mapping[str, Any] | None = None,
    include_thinking_control: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from openai import OpenAI

    selected_api_key = (
        api_key.acquire_key() if isinstance(api_key, ApiKeyPool) else api_key
    )
    selected_base_url = (
        api_key.base_url_for_key(selected_api_key, base_url)
        if isinstance(api_key, ApiKeyPool)
        else base_url
    )
    request_started_at = time.monotonic()
    client = OpenAI(
        api_key=selected_api_key,
        base_url=selected_base_url,
        timeout=float(os.environ.get("QA_TIMEOUT_SECONDS") or 300.0),
        # Retries must return through ApiKeyPool so provider RPM limits also
        # account for failed requests.
        max_retries=0,
    )
    extra_body: dict[str, Any] = dict(provider_extra_body or {})
    if os.environ.get("QA_EXTRA_BODY_JSON"):
        extra_body.update(json.loads(os.environ["QA_EXTRA_BODY_JSON"]))
    if include_thinking_control and not model.casefold().startswith("gpt-5") and os.environ.get("QA_DISABLE_THINKING_PARAM") != "1":
        extra_body["thinking"] = {
            "type": "enabled" if thinking_enabled else "disabled"
        }
    request: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
        ("max_completion_tokens" if model.casefold().startswith("gpt-5") else "max_tokens"): max_tokens,
        "stream": False,
    }
    if extra_body:
        request["extra_body"] = extra_body
    if temperature is not None and not model.casefold().startswith("gpt-5"):
        request["temperature"] = temperature
    if thinking_enabled:
        request["reasoning_effort"] = "high"
    try:
        response = client.chat.completions.create(
            **request,
        )
        message = response.choices[0].message
        content = message.content or ""
        if not content.strip():
            raise ValueError("model returned empty content")
        parsed = json.loads(content)
        raw = response.model_dump(mode="json")
    except Exception as exc:
        if isinstance(api_key, ApiKeyPool):
            api_key.record_result(
                selected_api_key,
                success=False,
                latency_seconds=time.monotonic() - request_started_at,
                error=exc,
            )
        raise
    if isinstance(api_key, ApiKeyPool):
        api_key.record_result(
            selected_api_key,
            success=True,
            latency_seconds=time.monotonic() - request_started_at,
        )
    return parsed, raw



def openai_json_stream_call(
    *,
    api_key: ApiKeySource,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    thinking_enabled: bool = True,
    temperature: float | None = None,
    provider_extra_body: Mapping[str, Any] | None = None,
    include_thinking_control: bool = True,
    receipt_dir: Path | None = None,
    request_id: str | None = None,
    idle_timeout_seconds: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call an OpenAI-compatible endpoint with durable SSE receipts.

    This is used by long K3 guide requests. Completed requests are reused on
    resume, while a partial/response receipt is kept when the stream breaks.
    ``idle_timeout_seconds=0`` disables the client-side wall/idle timeout.
    """
    selected_api_key = (
        api_key.acquire_key() if isinstance(api_key, ApiKeyPool) else api_key
    )
    selected_base_url = (
        api_key.base_url_for_key(selected_api_key, base_url)
        if isinstance(api_key, ApiKeyPool)
        else base_url
    ).rstrip("/")
    extra_body: dict[str, Any] = dict(provider_extra_body or {})
    if os.environ.get("QA_EXTRA_BODY_JSON"):
        extra_body.update(json.loads(os.environ["QA_EXTRA_BODY_JSON"]))
    if include_thinking_control and not model.casefold().startswith("gpt-5") and os.environ.get("QA_DISABLE_THINKING_PARAM") != "1":
        extra_body["thinking"] = {"type": "enabled" if thinking_enabled else "disabled"}
    request: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
        ("max_completion_tokens" if model.casefold().startswith("gpt-5") else "max_tokens"): max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if extra_body:
        # The OpenAI SDK's ``extra_body`` is flattened into the HTTP payload.
        # Match that behavior for urllib so K3 receives chat_template_kwargs
        # (including the explicit thinking=false generation lane).
        request.update(extra_body)
    if temperature is not None and not model.casefold().startswith("gpt-5"):
        request["temperature"] = temperature
    if thinking_enabled:
        request["reasoning_effort"] = "high"

    fingerprint = hashlib.sha256(
        json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    folder: Path | None = None
    if receipt_dir is not None:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", request_id or fingerprint[:20])
        folder = receipt_dir / safe_id / fingerprint
        folder.mkdir(parents=True, exist_ok=True)
        cached = folder / "result.json"
        if cached.is_file():
            try:
                value = json.loads(cached.read_text(encoding="utf-8"))
                if value.get("fingerprint") == fingerprint and isinstance(value.get("parsed"), dict):
                    return value["parsed"], value.get("raw") or {}
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        (folder / "request.json").write_text(
            json.dumps({"fingerprint": fingerprint, "request": request}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    started = time.monotonic()
    content: list[str] = []
    reasoning: list[str] = []
    events = 0
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    returned_model: str | None = None
    first_token: float | None = None
    first_content: float | None = None
    last_partial = started
    timeout_value = float(idle_timeout_seconds) if idle_timeout_seconds and idle_timeout_seconds > 0 else None
    req = urllib.request.Request(
        selected_base_url + "/chat/completions",
        data=json.dumps(request, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": "Bearer " + selected_api_key,
        },
        method="POST",
    )

    def save_partial() -> None:
        if folder is None:
            return
        payload = {
            "fingerprint": fingerprint,
            "content": "".join(content),
            "reasoning": "".join(reasoning),
            "seconds": time.monotonic() - started,
            "finish_reason": finish_reason,
            "usage": usage,
            "stream_events": events,
        }
        temporary = folder / "partial.json.tmp"
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(folder / "partial.json")

    try:
        with urllib.request.urlopen(req, timeout=timeout_value) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                part = json.loads(payload)
                events += 1
                if part.get("error"):
                    raise ValueError("upstream_error:" + str(part["error"])[:500])
                returned_model = part.get("model") or returned_model
                if isinstance(part.get("usage"), dict):
                    usage = part["usage"]
                choices = part.get("choices") or []
                if choices:
                    choice = choices[0] or {}
                    delta = choice.get("delta") or {}
                    text = delta.get("content") or ""
                    thought = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if isinstance(text, str) and text:
                        content.append(text)
                        if first_content is None:
                            first_content = time.monotonic() - started
                    if isinstance(thought, str) and thought:
                        reasoning.append(thought)
                    if (text or thought) and first_token is None:
                        first_token = time.monotonic() - started
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                if time.monotonic() - last_partial >= 5.0:
                    save_partial()
                    last_partial = time.monotonic()
    except Exception as exc:
        save_partial()
        error = type(exc).__name__ + ": " + str(exc)[:600]
        if isinstance(exc, urllib.error.HTTPError):
            try:
                error += " " + exc.read(1500).decode("utf-8", "replace")
            except OSError:
                pass
        if folder is not None:
            (folder / "response.json").write_text(
                json.dumps({"fingerprint": fingerprint, "error": error, "content": "".join(content), "reasoning": "".join(reasoning), "stream_events": events}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if isinstance(api_key, ApiKeyPool):
            api_key.record_result(selected_api_key, success=False, latency_seconds=time.monotonic() - started, error=exc)
        raise

    if not content:
        exc = ValueError("model returned empty content")
        if isinstance(api_key, ApiKeyPool):
            api_key.record_result(selected_api_key, success=False, latency_seconds=time.monotonic() - started, error=exc)
        raise exc
    raw = {
        "id": request_id or fingerprint[:20],
        "model": returned_model or model,
        "choices": [{"message": {"role": "assistant", "content": "".join(content)}, "finish_reason": finish_reason}],
        "usage": usage,
        "reasoning_content": "".join(reasoning),
    }
    text = "".join(content).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        candidate = text
        if candidate.startswith("```"):
            lines = candidate.splitlines()[1:]
            if lines and lines[-1].strip() == "```":
                lines.pop()
            candidate = "\n".join(lines).strip()
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            raise
        parsed = json.loads(candidate[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("stream response must be a JSON object")
    result = {
        "fingerprint": fingerprint,
        "parsed": parsed,
        "raw": raw,
        "seconds": time.monotonic() - started,
        "ttft_any_s": first_token,
        "ttft_content_s": first_content,
        "stream_events": events,
        "finish_reason": finish_reason,
    }
    if folder is not None:
        (folder / "response.json").write_text(
            json.dumps({**raw, "seconds": result["seconds"], "ttft_any_s": first_token, "ttft_content_s": first_content, "stream_events": events}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary = folder / "result.json.tmp"
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(folder / "result.json")
    if isinstance(api_key, ApiKeyPool):
        api_key.record_result(selected_api_key, success=True, latency_seconds=time.monotonic() - started)
    return parsed, raw

def validate_rerank(
    response: dict[str, Any],
    labels: dict[str, str],
    max_count: int,
) -> list[dict[str, Any]]:
    selected = response.get("selected")
    if not isinstance(selected, list):
        raise ValueError("rerank response does not contain a selected list")
    output = []
    seen = set()
    for item in selected:
        if not isinstance(item, dict):
            continue
        label = str(item.get("candidate_id") or "")
        if label not in labels or label in seen:
            continue
        seen.add(label)
        output.append(
            {
                "rerank_rank": len(output) + 1,
                "candidate_id": label,
                "chunk_id": labels[label],
                "relevance_score": item.get("relevance_score"),
                "information_gain_score": item.get("information_gain_score"),
                "redundancy_score": item.get("redundancy_score"),
                "reason": item.get("reason"),
                "shared_subject": item.get("shared_subject"),
                "relation_type": item.get("relation_type"),
                "relation": item.get("relation"),
                "comparison_basis": item.get("comparison_basis"),
                "current_quote": item.get("current_quote"),
                "evidence_quote": item.get("evidence_quote"),
            }
        )
    if len(output) > max_count:
        raise ValueError(
            f"model selected {len(output)} valid unique chunks; maximum is {max_count}"
        )
    return output


def validate_ranked_evidence_gate(
    response: dict[str, Any],
    labels: dict[str, str],
    max_count: int,
    *,
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate gate fields against an already frozen ranked-evidence list."""

    selected = validate_rerank(response, labels, max_count)
    preview_plan = response.get("composition_plan")
    if isinstance(preview_plan, dict):
        contribution_by_ref = {
            str(item.get("candidate_id") or "").strip(): item
            for item in preview_plan.get("contributions") or []
            if isinstance(item, dict)
        }
        current_fallback = str(
            (contribution_by_ref.get(CURRENT_COMPOSITION_ID) or {}).get("quote")
            or ""
        ).strip()
        normalized_current = normalize_policy_evidence_text(
            str(current.get("content") or "")
        )
        evidence_by_id_for_quotes = {
            item["chunk_id"]: item for item in evidence
        }
        for item in selected:
            current_quote = normalize_policy_evidence_text(
                str(item.get("current_quote") or "")
            )
            normalized_current_fallback = normalize_policy_evidence_text(
                current_fallback
            )
            if (
                (len(current_quote) < 8 or current_quote not in normalized_current)
                and len(normalized_current_fallback) >= 8
                and normalized_current_fallback in normalized_current
            ):
                item["current_quote"] = current_fallback
            source_content = normalize_policy_evidence_text(
                str(
                    (
                        evidence_by_id_for_quotes.get(item["chunk_id"])
                        or {}
                    ).get("content")
                    or ""
                )
            )
            evidence_quote = normalize_policy_evidence_text(
                str(item.get("evidence_quote") or "")
            )
            contribution_fallback = str(
                (
                    contribution_by_ref.get(item["candidate_id"])
                    or {}
                ).get("quote")
                or ""
            ).strip()
            normalized_contribution_fallback = normalize_policy_evidence_text(
                contribution_fallback
            )
            if (
                (len(evidence_quote) < 8 or evidence_quote not in source_content)
                and len(normalized_contribution_fallback) >= 8
                and normalized_contribution_fallback in source_content
            ):
                item["evidence_quote"] = contribution_fallback
    gate_response = {
        "decision": response.get("decision"),
        "current_leaf_match": response.get("current_leaf_match"),
        "skip_reason": response.get("skip_reason"),
        "detail": response.get("detail"),
        "requires_reasoning": response.get("requires_reasoning"),
        "reasoning_requirement_reason": response.get(
            "reasoning_requirement_reason"
        ),
        "usable_evidence": [
            {
                "chunk_id": item["chunk_id"],
                "shared_subject": item.get("shared_subject"),
                "relation_type": item.get("relation_type"),
                "relation": item.get("relation"),
                "comparison_basis": item.get("comparison_basis"),
                "current_quote": item.get("current_quote"),
                "evidence_quote": item.get("evidence_quote"),
            }
            for item in selected
        ],
    }
    gate = validate_self_contained_gate(
        gate_response,
        current=current,
        evidence=evidence,
    )
    eligible_ids = set(gate["usable_evidence_chunk_ids"])
    ranked_selected = selected
    selected = [
        item for item in ranked_selected if item["chunk_id"] in eligible_ids
    ]
    for rank, item in enumerate(selected, start=1):
        item["rerank_rank"] = rank

    if gate["decision"] == "skip":
        if response.get("composition_plan") not in (None, "", "null"):
            raise ValueError("skipped rerank/gate response needs null composition_plan")
        gate["composition_plan"] = None
        gate["rerank_selected_chunk_ids"] = []
        return [], gate

    plan = response.get("composition_plan")
    if not isinstance(plan, dict):
        raise ValueError("generated rerank/gate response needs composition_plan")
    mode = str(plan.get("mode") or "").strip()
    if mode not in {"current_only", "multi_chunk"}:
        raise ValueError("composition_plan.mode must be current_only or multi_chunk")
    question_target = str(plan.get("question_target") or "").strip()
    if not question_target:
        raise ValueError("composition_plan.question_target must be non-empty")
    final_answer_slot = str(plan.get("final_answer_slot") or "").strip()
    if not final_answer_slot:
        raise ValueError("composition_plan.final_answer_slot must be non-empty")
    evidence_usage_policy = "prefer_multiple_allow_subset"
    refs_field = "candidate_pool_ids"
    planned_refs = plan.get(refs_field)
    if not isinstance(planned_refs, list):
        raise ValueError(f"composition_plan.{refs_field} must be a list")
    planned_refs = [str(value or "").strip() for value in planned_refs]
    if not planned_refs or len(planned_refs) != len(set(planned_refs)):
        raise ValueError(f"composition plan needs unique {refs_field}")
    if CURRENT_COMPOSITION_ID not in planned_refs:
        raise ValueError("composition plan must include CURRENT")
    if mode == "current_only" and planned_refs != [CURRENT_COMPOSITION_ID]:
        raise ValueError("current_only composition may include only CURRENT")
    if mode == "multi_chunk" and not 2 <= len(planned_refs) <= 5:
        raise ValueError("multi_chunk composition needs 2 to 5 total pool chunks")

    planned_evidence_ids: list[str] = []
    selected_by_ref = {item["candidate_id"]: item for item in ranked_selected}
    evidence_by_id = {item["chunk_id"]: item for item in evidence}
    for candidate_ref in planned_refs:
        if candidate_ref == CURRENT_COMPOSITION_ID:
            continue
        chunk_id = labels.get(candidate_ref)
        if chunk_id is None or chunk_id not in eligible_ids:
            item = selected_by_ref.get(candidate_ref) or {}
            reasons = []
            relation_type = str(item.get("relation_type") or "").strip()
            comparison_basis = item.get("comparison_basis")
            if relation_type not in {
                "same_object",
                "same_process",
                "causal_dependency",
                "part_whole",
                "method_result",
                "valid_comparison",
            }:
                reasons.append(f"invalid relation_type {relation_type!r}")
            if relation_type == "valid_comparison" and not comparison_basis:
                reasons.append("valid_comparison needs comparison_basis")
            if relation_type != "valid_comparison" and comparison_basis:
                reasons.append(
                    "comparison_basis must be null unless relation_type is valid_comparison"
                )
            current_quote = normalize_policy_evidence_text(
                str(item.get("current_quote") or "")
            )
            if (
                len(current_quote) < 8
                or current_quote
                not in normalize_policy_evidence_text(str(current.get("content") or ""))
            ):
                reasons.append("current_quote is not an exact source substring")
            source_content = str(
                (evidence_by_id.get(chunk_id or "") or {}).get("content") or ""
            )
            evidence_quote = normalize_policy_evidence_text(
                str(item.get("evidence_quote") or "")
            )
            if (
                len(evidence_quote) < 8
                or evidence_quote not in normalize_policy_evidence_text(source_content)
            ):
                reasons.append("evidence_quote is not an exact source substring")
            detail = "; ".join(reasons) or "missing or invalid relation metadata"
            raise ValueError(
                f"composition plan candidate {candidate_ref} did not pass gating: {detail}"
            )
        planned_evidence_ids.append(chunk_id)

    contributions = plan.get("contributions")
    if not isinstance(contributions, list):
        raise ValueError("composition_plan.contributions must be a list")
    contribution_by_ref: dict[str, dict[str, Any]] = {}
    for index, contribution in enumerate(contributions, start=1):
        if not isinstance(contribution, dict):
            raise ValueError(f"composition contribution {index} must be an object")
        candidate_ref = str(contribution.get("candidate_id") or "").strip()
        if candidate_ref in contribution_by_ref:
            raise ValueError("composition contributions must have unique candidate_id")
        role = str(contribution.get("role") or "").strip()
        role = COMPOSITION_ROLE_ALIASES.get(role, role)
        fact = str(contribution.get("contribution") or "").strip()
        quote = str(contribution.get("quote") or "").strip()
        if role not in COMPOSITION_ROLES or not fact:
            raise ValueError(
                f"composition contribution {candidate_ref or index} has invalid role "
                f"{role!r} or empty fact"
            )
        if candidate_ref == CURRENT_COMPOSITION_ID:
            chunk_id = current["chunk_id"]
            source_content = str(current.get("content") or "")
        else:
            chunk_id = labels.get(candidate_ref)
            source_content = str((evidence_by_id.get(chunk_id or "") or {}).get("content") or "")
        normalized_quote = normalize_policy_evidence_text(quote)
        normalized_source_content = normalize_policy_evidence_text(source_content)
        if len(normalized_quote) < 8 or normalized_quote not in normalized_source_content:
            # The combined model response carries source quotes twice: once in the
            # selected relation metadata and once in the composition plan.  Models
            # occasionally paraphrase only the latter.  Reuse the already validated
            # relation quote instead of spending another API call or weakening the
            # exact-substring evidence contract.
            if candidate_ref == CURRENT_COMPOSITION_ID:
                fallback_quotes = [
                    str(item.get("current_quote") or "").strip()
                    for item in selected
                ]
            else:
                fallback_quotes = [
                    str(
                        (selected_by_ref.get(candidate_ref) or {}).get(
                            "evidence_quote"
                        )
                        or ""
                    ).strip()
                ]
            for fallback_quote in fallback_quotes:
                normalized_fallback = normalize_policy_evidence_text(fallback_quote)
                if (
                    len(normalized_fallback) >= 8
                    and normalized_fallback in normalized_source_content
                ):
                    quote = fallback_quote
                    normalized_quote = normalized_fallback
                    break
        if len(normalized_quote) < 8 or normalized_quote not in normalized_source_content:
            raise ValueError(
                f"composition contribution {candidate_ref or index} quote is not "
                "an exact source substring"
            )
        contribution_by_ref[candidate_ref] = {
            "chunk_id": chunk_id,
            "role": role,
            "contribution": fact,
            "quote": quote,
        }
    if set(contribution_by_ref) != set(planned_refs):
        raise ValueError("composition contributions must exactly cover planned chunks")
    rationale_field = "why_pool_useful"
    plan_rationale = str(plan.get(rationale_field) or "").strip()
    if mode == "multi_chunk" and not plan_rationale:
        raise ValueError(f"multi_chunk composition needs {rationale_field}")

    eligible_by_id = {
        item["chunk_id"]: item for item in gate["usable_evidence"]
    }
    gate["usable_evidence_chunk_ids"] = planned_evidence_ids
    gate["usable_evidence"] = [
        eligible_by_id[chunk_id] for chunk_id in planned_evidence_ids
    ]
    gate["rerank_selected_chunk_ids"] = [item["chunk_id"] for item in selected]
    gate["composition_plan"] = {
        "mode": mode,
        "evidence_usage_policy": evidence_usage_policy,
        "question_target": question_target,
        "final_answer_slot": final_answer_slot,
        "candidate_pool_chunk_ids": [
            current["chunk_id"],
            *planned_evidence_ids,
        ],
        "contributions": [
            contribution_by_ref[candidate_ref] for candidate_ref in planned_refs
        ],
    }
    gate["composition_plan"][rationale_field] = plan_rationale
    return selected, gate


def fetch_source_file(
    *,
    source_path: str,
    cache_dir: Path,
    ossutil: str,
) -> Path:
    if source_path.startswith("file://"):
        local_source = Path(source_path[7:])
    elif "://" not in source_path:
        local_source = Path(source_path)
    else:
        local_source = None
    if local_source is not None:
        if not local_source.is_file():
            raise FileNotFoundError(f"Local chunk source does not exist: {local_source}")
        return local_source

    digest = hashlib.sha1(source_path.encode("utf-8")).hexdigest()
    destination = cache_dir / f"{digest}.jsonl"
    if destination.is_file() and destination.stat().st_size > 0:
        return destination
    cache_dir.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f"{destination.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    command = [
        ossutil,
        "cp",
        source_path,
        str(temporary),
        "--force",
        "--ignore-env-var",
        "--quiet",
    ]
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(
            f"ossutil failed for {source_path}: {completed.stderr.strip()}"
        )
    if not destination.is_file():
        temporary.replace(destination)
    else:
        temporary.unlink(missing_ok=True)
    return destination


def load_source_chunk(source_file: Path, sequence: int) -> dict[str, Any]:
    rows = []
    with source_file.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and "content" in row:
                rows.append(row)
    if sequence < 1 or sequence > len(rows):
        raise ValueError(
            f"chunk_sequence={sequence} outside source row count {len(rows)} for {source_file}"
        )
    return rows[sequence - 1]


def materialize_selected_contents(
    *,
    selected_records: list[dict[str, Any]],
    cache_dir: Path,
    ossutil: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    output = []
    manifest_by_source = {}
    for record in selected_records:
        inline_content = str(record.get("content") or "")
        if inline_content:
            output.append(dict(record))
            continue
        source_path = record.get("source_path")
        sequence = int(record.get("chunk_sequence") or 0)
        if not source_path or not sequence:
            raise ValueError(f"Chunk {record['chunk_id']} has no source path/sequence")
        source_file = fetch_source_file(
            source_path=source_path,
            cache_dir=cache_dir,
            ossutil=ossutil,
        )
        source_row = load_source_chunk(source_file, sequence)
        manifest_by_source[source_path] = {
            "source_path": source_path,
            "local_cache": str(source_file.resolve()),
            "size_bytes": source_file.stat().st_size,
        }
        output.append(
            {
                **record,
                "source_record_id": source_row.get("id"),
                "content": source_row.get("content") or "",
            }
        )
    return output, sorted(manifest_by_source.values(), key=lambda item: item["source_path"])
