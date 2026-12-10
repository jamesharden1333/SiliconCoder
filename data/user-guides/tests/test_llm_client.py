from __future__ import annotations

import json
import os
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

from code_qa_pipeline.llm import LLMError, OpenAICompatibleLLM
from code_qa_pipeline.models import ProviderConfig


class ProviderHandler(BaseHTTPRequestHandler):
    requests: list[dict[str, Any]] = []
    response_model = "test-model"
    failures_remaining = 0
    disconnects_remaining = 0
    invalid_json_remaining = 0

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests.append(
            {
                "path": self.path,
                "body": body,
                "authorization": self.headers.get("Authorization"),
                "user_agent": self.headers.get("User-Agent"),
            }
        )
        if type(self).disconnects_remaining:
            type(self).disconnects_remaining -= 1
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        if type(self).failures_remaining:
            type(self).failures_remaining -= 1
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "0")
            self.end_headers()
            self.wfile.write(b'{"error":"rate limited"}')
            return

        if self.path.endswith("/chat/completions"):
            message = (
                {
                    "role": "assistant",
                    "reasoning_content": "Native reasoning trace.",
                    "content": "```text filename=solution.drc\ninput(1, 0).output(100, 0)\n```",
                }
                if "response_format" not in body
                else {
                    "role": "assistant",
                    "content": (
                        ""
                        if type(self).invalid_json_remaining
                        else '{"ok":true}'
                    ),
                }
            )
            if "response_format" in body and type(self).invalid_json_remaining:
                type(self).invalid_json_remaining -= 1
            response = {
                "id": "chat-1",
                "model": type(self).response_model,
                "choices": [{"message": message}],
                "usage": {"total_tokens": 10},
            }
        else:
            response = {
                "id": "response-1",
                "model": type(self).response_model,
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": '{"ok":true}'}],
                    }
                ],
                "usage": {"total_tokens": 10},
            }
        encoded = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


class LLMClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        ProviderHandler.requests = []
        ProviderHandler.response_model = "test-model"
        ProviderHandler.failures_remaining = 0
        ProviderHandler.disconnects_remaining = 0
        ProviderHandler.invalid_json_remaining = 0

    def client(self, protocol: str, **overrides: Any) -> OpenAICompatibleLLM:
        values = {
            "protocol": protocol,
            "base_url": self.base_url,
            "model": "test-model",
            "api_key_env": "TEST_CODE_QA_API_KEY",
            "max_retries": 1,
            "timeout_seconds": 5,
        }
        values.update(overrides)
        return OpenAICompatibleLLM(ProviderConfig.from_dict(values))

    def call(self, client: OpenAICompatibleLLM) -> dict[str, Any]:
        return client.complete_json(
            system_prompt="Return JSON.",
            payload={"input": "value"},
            schema_name="test_schema",
            schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
            },
        )

    def test_chat_completions_contract(self) -> None:
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            result = self.call(self.client("chat_completions"))
        self.assertEqual(result, {"ok": True})
        request = ProviderHandler.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["authorization"], "Bearer REDACTED_CREDENTIAL")
        self.assertEqual(request["body"]["response_format"]["type"], "json_schema")
        self.assertNotIn("REDACTED_CREDENTIAL", json.dumps(request["body"]))

    def test_chat_request_supports_reasoning_and_token_budget(self) -> None:
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            result = self.call(
                self.client(
                    "chat_completions",
                    reasoning_effort="max",
                    max_completion_tokens=32768,
                )
            )
        self.assertEqual(result, {"ok": True})
        body = ProviderHandler.requests[0]["body"]
        self.assertEqual(body["reasoning_effort"], "max")
        self.assertEqual(body["max_completion_tokens"], 32768)

    def test_question_only_generation_sends_only_the_raw_question(self) -> None:
        client = self.client(
            "chat_completions",
            temperature=1,
            reasoning_effort="max",
            max_completion_tokens=32768,
        )
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            result = client.complete_question_only(question="Write solution.drc")

        self.assertEqual(result["reasoning_content"], "Native reasoning trace.")
        self.assertIn("input(1, 0)", result["answer_content"])
        body = ProviderHandler.requests[0]["body"]
        self.assertEqual(
            body["messages"], [{"role": "user", "content": "Write solution.drc"}]
        )
        self.assertNotIn("response_format", body)

    def test_responses_contract_disables_remote_storage(self) -> None:
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            result = self.call(
                self.client("responses", user_agent="custom-test-client/1.0")
            )
        self.assertEqual(result, {"ok": True})
        request = ProviderHandler.requests[0]
        self.assertEqual(request["path"], "/v1/responses")
        self.assertEqual(request["user_agent"], "custom-test-client/1.0")
        self.assertIs(request["body"]["store"], False)
        self.assertEqual(request["body"]["text"]["format"]["type"], "json_schema")

    def test_retryable_http_failure_is_bounded(self) -> None:
        ProviderHandler.failures_remaining = 1
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            self.assertEqual(self.call(self.client("chat_completions")), {"ok": True})
        self.assertEqual(len(ProviderHandler.requests), 2)

    def test_remote_disconnect_is_retried(self) -> None:
        ProviderHandler.disconnects_remaining = 1
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            self.assertEqual(self.call(self.client("chat_completions")), {"ok": True})
        self.assertEqual(len(ProviderHandler.requests), 2)

    def test_invalid_structured_content_is_retried_once(self) -> None:
        ProviderHandler.invalid_json_remaining = 1
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            self.assertEqual(
                self.call(
                    self.client("chat_completions", reasoning_effort="max")
                ),
                {"ok": True},
            )
        self.assertEqual(len(ProviderHandler.requests), 2)
        self.assertEqual(
            ProviderHandler.requests[0]["body"]["reasoning_effort"], "max"
        )
        self.assertNotIn("reasoning_effort", ProviderHandler.requests[1]["body"])

    def test_provider_model_mismatch_is_rejected(self) -> None:
        ProviderHandler.response_model = "silent-substitute"
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            with self.assertRaisesRegex(LLMError, "model mismatch"):
                self.call(self.client("chat_completions"))

    def test_explicit_model_alias_can_be_allowed(self) -> None:
        ProviderHandler.response_model = "provider-alias"
        with patch.dict(os.environ, {"TEST_CODE_QA_API_KEY": "REDACTED_CREDENTIAL"}):
            result = self.call(
                self.client("chat_completions", accepted_models=["provider-alias"])
            )
        self.assertEqual(result, {"ok": True})

    def test_missing_api_key_fails_before_network_request(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(LLMError, "Missing API key"):
                self.call(self.client("chat_completions"))
        self.assertEqual(ProviderHandler.requests, [])


if __name__ == "__main__":
    unittest.main()
