from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from code_qa_pipeline.cli import main


class UserGuideCotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config.json"
        self.input = self.root / "input.jsonl"
        self.output = self.root / "output.jsonl"
        self.config.write_text(
            json.dumps({"provider": {"protocol": "mock"}, "workers": 2}),
            encoding="utf-8",
        )

    def invoke(self, *argv: str) -> tuple[int, dict, dict | None]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(list(argv))
        out = json.loads(stdout.getvalue()) if stdout.getvalue() else {}
        err = json.loads(stderr.getvalue()) if stderr.getvalue() else None
        return code, out, err

    def test_generates_cot_for_question_answer_and_messages(self) -> None:
        self.input.write_text(
            json.dumps(
                {
                    "id": "guide-1",
                    "question": "How do I reset my password?",
                    "answer": "Open Settings, then Security, and select Reset password.",
                    "context": {"section": "Account security"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "id": "guide-2",
                    "messages": [
                        {"role": "user", "content": "How do I export a report?"},
                        {"role": "assistant", "content": "Use Export in the toolbar."},
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, err = self.invoke(
            "generate-user-guide-cot",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
            "--output",
            str(self.output),
            "--allow-mock",
        )

        self.assertEqual(code, 0, err)
        self.assertEqual(out["generated_count"], 2)
        rows = [json.loads(line) for line in self.output.read_text().splitlines()]
        self.assertEqual([row["id"] for row in rows], ["guide-1", "guide-2"])
        self.assertTrue(all(row["cot"] for row in rows))

    def test_reuses_existing_cot_without_force(self) -> None:
        self.input.write_text(
            json.dumps(
                {
                    "id": "guide-existing",
                    "question": "Where are audit logs?",
                    "answer": "Open Admin, then Audit logs.",
                    "cot": "The guide places audit logs under the Admin section.",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, err = self.invoke(
            "generate-user-guide-cot",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
            "--output",
            str(self.output),
            "--allow-mock",
        )

        self.assertEqual(code, 0, err)
        self.assertEqual(out["generated_count"], 0)
        self.assertEqual(out["reused_count"], 1)

    def test_missing_answer_returns_structured_error(self) -> None:
        self.input.write_text(
            json.dumps({"id": "bad", "question": "How?"}) + "\n",
            encoding="utf-8",
        )

        code, out, err = self.invoke(
            "generate-user-guide-cot",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
            "--output",
            str(self.output),
            "--allow-mock",
        )

        self.assertEqual(code, 2)
        self.assertEqual(out, {})
        self.assertIn("no non-empty answer", err["message"])


if __name__ == "__main__":
    unittest.main()
