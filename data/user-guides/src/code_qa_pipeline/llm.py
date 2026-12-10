from __future__ import annotations

import http.client
import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .models import ProviderConfig


logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class StructuredLLM(Protocol):
    def complete_json(
        self,
        *,
        system_prompt: str,
        payload: dict[str, Any],
        schema_name: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]: ...


class QuestionOnlyReasoningLLM(Protocol):
    def complete_question_only(self, *, question: str) -> dict[str, str]: ...


class LLM(StructuredLLM, QuestionOnlyReasoningLLM, Protocol):
    pass


def _endpoint(base_url: str, suffix: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith(suffix):
        return clean
    return f"{clean}{suffix}"


def _extract_json_text(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Model returned invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LLMError("Model returned JSON that is not an object")
    return value


@dataclass(slots=True)
class OpenAICompatibleLLM:
    config: ProviderConfig

    def _api_key(self) -> str | None:
        if not self.config.api_key_env:
            return None
        value = os.environ.get(self.config.api_key_env)
        if not value:
            raise LLMError(
                f"Missing API key environment variable {self.config.api_key_env!r}"
            )
        return value

    def _chat_request(
        self,
        system_prompt: str,
        payload: dict[str, Any],
        schema_name: str,
        schema: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        response_format: dict[str, Any]
        if self.config.response_format == "json_schema":
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            }
        else:
            response_format = {"type": "json_object"}
        request = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(payload, ensure_ascii=False, sort_keys=True),
                },
            ],
            "temperature": self.config.temperature,
            "response_format": response_format,
            "stream": False,
        }
        if self.config.max_completion_tokens is not None:
            request["max_completion_tokens"] = self.config.max_completion_tokens
        if self.config.reasoning_effort is not None:
            request["reasoning_effort"] = self.config.reasoning_effort
        return _endpoint(self.config.base_url, "/chat/completions"), request

    def _question_only_chat_request(self, question: str) -> tuple[str, dict[str, Any]]:
        request = {
            "model": self.config.model,
            "messages": [{"role": "user", "content": question}],
            "temperature": self.config.temperature,
            "stream": False,
        }
        if self.config.max_completion_tokens is not None:
            request["max_completion_tokens"] = self.config.max_completion_tokens
        if self.config.reasoning_effort is not None:
            request["reasoning_effort"] = self.config.reasoning_effort
        return _endpoint(self.config.base_url, "/chat/completions"), request

    def _responses_request(
        self,
        system_prompt: str,
        payload: dict[str, Any],
        schema_name: str,
        schema: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        text: dict[str, Any]
        if self.config.response_format == "json_schema":
            text = {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                }
            }
        else:
            text = {"format": {"type": "json_object"}}
        request = {
            "model": self.config.model,
            "input": [
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": system_prompt}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        }
                    ],
                },
            ],
            "text": text,
            "store": False,
        }
        if self.config.max_completion_tokens is not None:
            request["max_output_tokens"] = self.config.max_completion_tokens
        if self.config.reasoning_effort is not None:
            request["reasoning"] = {"effort": self.config.reasoning_effort}
        return _endpoint(self.config.base_url, "/responses"), request

    def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.config.user_agent:
            headers["User-Agent"] = self.config.user_agent
        api_key = self._api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        last_error: Exception | None = None

        for attempt in range(self.config.max_retries + 1):
            request = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(
                    request, timeout=self.config.timeout_seconds
                ) as response:
                    raw = response.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        raise LLMError("Model response exceeded 16 MiB")
                    value = json.loads(raw.decode("utf-8"))
                    if not isinstance(value, dict):
                        raise LLMError("Provider response is not a JSON object")
                    return value
            except urllib.error.HTTPError as exc:
                response_body = exc.read(4096).decode("utf-8", errors="replace")
                last_error = LLMError(f"Provider HTTP {exc.code}: {response_body}")
                retryable = exc.code in {408, 409, 429} or 500 <= exc.code <= 599
                if not retryable or attempt >= self.config.max_retries:
                    raise last_error from exc
                logger.warning(
                    "LLM provider HTTP retry attempt=%d/%d status=%d",
                    attempt + 1,
                    self.config.max_retries,
                    exc.code,
                )
                retry_after = exc.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = min(float(retry_after), 30.0)
                else:
                    delay = min(0.5 * (2**attempt) + random.random() * 0.25, 10.0)
                time.sleep(delay)
            except (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
                json.JSONDecodeError,
            ) as exc:
                last_error = exc
                if attempt >= self.config.max_retries:
                    raise LLMError(f"Provider request failed: {exc}") from exc
                logger.warning(
                    "LLM provider transport retry attempt=%d/%d error=%s",
                    attempt + 1,
                    self.config.max_retries,
                    type(exc).__name__,
                )
                time.sleep(min(0.5 * (2**attempt) + random.random() * 0.25, 10.0))
        raise LLMError(f"Provider request failed: {last_error}")

    def _complete_structured(
        self,
        url: str,
        request: dict[str, Any],
        text_reader: Callable[[dict[str, Any]], str],
    ) -> dict[str, Any]:
        content_retries = 1 if self.config.max_retries > 0 else 0
        for attempt in range(content_retries + 1):
            response = self._post(url, request)
            self._validate_model_identity(response)
            try:
                return _extract_json_text(text_reader(response))
            except LLMError as exc:
                if attempt >= content_retries:
                    raise
                request = dict(request)
                request.pop("reasoning_effort", None)
                request.pop("reasoning", None)
                logger.warning(
                    "LLM structured-content retry attempt=%d/%d "
                    "without explicit reasoning effort error=%s",
                    attempt + 1,
                    content_retries,
                    exc,
                )
        raise LLMError("Structured model response could not be decoded")

    def _validate_model_identity(self, response: dict[str, Any]) -> None:
        actual = response.get("model")
        allowed = self.config.accepted_models or [self.config.model]
        if not isinstance(actual, str) or actual not in allowed:
            raise LLMError(
                f"Provider model mismatch: expected one of {allowed!r}, got {actual!r}"
            )

    @staticmethod
    def _chat_text(response: dict[str, Any]) -> str:
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("Chat Completions response has no assistant content") from exc
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
            ]
            if texts:
                return "".join(texts)
        raise LLMError("Chat Completions assistant content is not text")

    @staticmethod
    def _responses_text(response: dict[str, Any]) -> str:
        if isinstance(response.get("output_text"), str):
            return str(response["output_text"])
        texts: list[str] = []
        for item in response.get("output", []):
            if not isinstance(item, dict):
                continue
            for content in item.get("content", []):
                if not isinstance(content, dict):
                    continue
                if content.get("type") in {"output_text", "text"} and isinstance(
                    content.get("text"), str
                ):
                    texts.append(content["text"])
        if not texts:
            raise LLMError("Responses response has no output text")
        return "".join(texts)

    def complete_json(
        self,
        *,
        system_prompt: str,
        payload: dict[str, Any],
        schema_name: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.config.base_url or not self.config.model:
            raise LLMError("Provider base_url and model are required")
        if self.config.protocol == "chat_completions":
            url, request = self._chat_request(system_prompt, payload, schema_name, schema)
            return self._complete_structured(url, request, self._chat_text)
        if self.config.protocol == "responses":
            url, request = self._responses_request(system_prompt, payload, schema_name, schema)
            return self._complete_structured(url, request, self._responses_text)
        raise LLMError(f"Unsupported network protocol: {self.config.protocol}")

    def complete_question_only(self, *, question: str) -> dict[str, str]:
        if not self.config.base_url or not self.config.model:
            raise LLMError("Provider base_url and model are required")
        if self.config.protocol != "chat_completions":
            raise LLMError("Question-only reasoning requires chat_completions")
        url, request = self._question_only_chat_request(question)
        response = self._post(url, request)
        self._validate_model_identity(response)
        try:
            message = response["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("Chat Completions response has no assistant message") from exc
        if not isinstance(message, dict):
            raise LLMError("Chat Completions assistant message is not an object")
        reasoning = message.get("reasoning_content")
        if not isinstance(reasoning, str):
            reasoning = message.get("reasoning")
        answer = self._chat_text(response)
        if not isinstance(reasoning, str) or not reasoning.strip():
            raise LLMError("Question-only response has no reasoning_content")
        if not answer.strip():
            raise LLMError("Question-only response has no answer content")
        return {
            "reasoning_content": reasoning,
            "answer_content": answer,
        }


@dataclass(slots=True)
class MockLLM:
    role: str

    def complete_question_only(self, *, question: str) -> dict[str, str]:
        if self.role != "generator":
            raise LLMError(f"Unsupported mock role {self.role!r} for question-only generation")
        del question
        return {
            "reasoning_content": (
                "Read the requested source layer, keep the operation inside the KLayout "
                "DRC expression context, and write the selected geometry to the requested "
                "output layer."
            ),
            "answer_content": (
                "```text filename=solution.drc\n"
                "input_layer = input(1, 0)\n"
                "input_layer.output(100, 0)\n"
                "```"
            ),
        }

    def complete_json(
        self,
        *,
        system_prompt: str,
        payload: dict[str, Any],
        schema_name: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        del system_prompt, schema
        if self.role == "generator":
            return {
                "answer": {
                    "files": [
                        {
                            "path": "solution.drc",
                            "content": (
                                "input_layer = input(1, 0)\n"
                                "input_layer.output(100, 0)"
                            ),
                        }
                    ]
                },
                "cot": (
                    "Read the requested source layer, keep the operation inside the "
                    "KLayout DRC expression context, and write the selected geometry "
                    "to the requested output layer."
                ),
            }
        if self.role == "cot":
            if schema_name == "user_guide_cot_v1":
                question = str(payload.get("question", "the user question"))
                return {
                    "cot": (
                        "Use the supplied guide context to identify the relevant instructions "
                        f"for the question ({question[:120]}), then connect those instructions "
                        "to the provided answer without adding unsupported details."
                    )
                }
            question = str(payload.get("question", "the coding task"))
            return {
                "cot": (
                    "Inspect the supplied base context, identify the behavior required by the "
                    f"task ({question[:120]}), apply the answer's focused code change, and "
                    "confirm the result with the configured build and test commands."
                )
            }
        if self.role == "judge":
            if schema_name == "klayout_answer_only_verify_v2":
                file = payload["answer"]["files"][0]
                return {
                    "verdict": "pass", "summary": "Deterministic mock acceptance; not a real semantic review.",
                    "checks": [{"requirement": "Mock delivery", "claim": "A candidate file is supplied",
                                "file_path": file["path"], "candidate_quote": file["path"],
                                "verdict": "pass", "reason": "Mock fixture only; no code was executed.",
                                "basis": ["answer"], "evidence_assessments": [], "unresolved_question": None}],
                    "unresolved_questions": [], "validation_scope": "static_only",
                }
            if schema_name in {
                "klayout_initial_verify_v1",
                "klayout_post_repair_verify_v1",
            }:
                check_names = [
                    "question_requirements",
                    "klayout_api_semantics",
                    "answer_cot_consistency",
                ]
                if schema_name == "klayout_post_repair_verify_v1":
                    check_names.append("repair_integrity")
                return {
                    "passed": True,
                    "answer_verdict": "pass",
                    "cot_verdict": "pass",
                    "summary": "Mock KLayout semantic verification passed.",
                    "checks": [
                        {
                            "name": name,
                            "verdict": "pass",
                            "reason": "The deterministic mock accepts the candidate.",
                            "evidence_ids": [],
                        }
                        for name in check_names
                    ],
                    "issues": [],
                }
            missing = [
                name
                for name in ("question", "answer", "cot")
                if not payload.get(name)
            ]
            if missing:
                return {
                    "passed": False,
                    "summary": "Required fields are missing.",
                    "issues": [
                        {
                            "code": "missing_field",
                            "message": f"Missing required fields: {', '.join(missing)}",
                            "severity": "error",
                            "evidence": missing,
                            "repair_target": missing,
                            "retryable": True,
                        }
                    ],
                    "failure_class": "cot_mismatch" if "cot" in missing else "unknown",
                }
            return {
                "passed": True,
                "summary": "Mock semantic verification passed.",
                "failure_class": None,
                "issues": [],
            }
        if self.role == "repair":
            return {
                "question": None,
                "answer": None,
                "cot": payload.get("cot") or "Re-evaluate the code change and validation evidence.",
                "change_summary": "Mock repair supplied a missing rationale only.",
            }
        if self.role == "user_guide_repair":
            candidate = payload.get("current_candidate", {})
            answer = candidate.get("answer") if isinstance(candidate, dict) else None
            if not isinstance(answer, dict):
                answer = {
                    "files": [
                        {"path": "solution.drc", "content": "input(1, 0).output(100, 0)"}
                    ]
                }
            return {
                "answer": answer,
                "cot_edits": [],
                "change_summary": "Aligned the candidate with the supplied validation messages.",
            }
        raise LLMError(f"Unsupported mock role {self.role!r} for {schema_name}")


def create_llm(config: ProviderConfig, *, role: str) -> LLM:
    if config.protocol == "mock":
        return MockLLM(role)
    return OpenAICompatibleLLM(config)
