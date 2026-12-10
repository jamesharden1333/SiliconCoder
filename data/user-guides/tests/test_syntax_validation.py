import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from code_qa_pipeline.syntax_validation import verify_syntax


class SyntaxValidationTests(unittest.TestCase):
    def test_syntax_and_environment_failures_are_distinct(self):
        for code, text, domain in [(0, "Syntax OK", None),
                                   (1, "syntax error, unexpected end-of-input", "answer"),
                                   (1, "IndentationError: expected an indented block", "answer"),
                                   (125, "Cannot connect to the Docker daemon", "environment")]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as root:
                source = Path(root) / "snippet.rb"
                source.write_text("missing_object.call()")
                with patch("code_qa_pipeline.syntax_validation.subprocess.run",
                           return_value=CompletedProcess([], code, "", text)) as run:
                    result = verify_syntax(source, Path(root) / "out", "test-image", 30)
                self.assertEqual((result["failure"] or {}).get("domain"), domain)
                self.assertFalse(result["execution_performed"])
                self.assertEqual(run.call_args.args[0][-2:], ["-c", "/candidate.rb"])

