from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from code_qa_pipeline.cli import main


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config.json"
        self.input = self.root / "input.jsonl"
        self.output = self.root / "outputs"
        self.config.write_text(
            json.dumps(
                {
                    "providers": {
                        "cot": {"protocol": "mock"},
                        "judge": {"protocol": "mock"},
                        "repair": {"protocol": "mock"},
                    },
                    "validation": {"mode": "mock", "mock_passed": True},
                    "output_dir": "outputs",
                    "workers": 1,
                }
            ),
            encoding="utf-8",
        )
        self.input.write_text(
            json.dumps(
                {
                    "id": "cli-sample",
                    "repo": "owner/repo",
                    "instruction": "Implement add(a, b).",
                    "context": {"files": [{"path": "calc.py", "content": ""}]},
                    "answer": {
                        "type": "files",
                        "files": [
                            {
                                "path": "calc.py",
                                "content": "def add(a, b):\n    return a + b\n",
                            }
                        ],
                    },
                    "validator": {"base_commit": "test-base-commit"},
                }
            )
            + "\n",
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

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return completed.stdout.strip()

    def test_validate_input(self) -> None:
        code, out, err = self.invoke(
            "validate-input",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out["sample_count"], 1)

    def test_mock_preflight_requires_explicit_test_flag(self) -> None:
        code, out, err = self.invoke(
            "preflight",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, {})
        self.assertIn("--allow-mock", err["message"])

    def test_mock_run_materializes_standard_outputs(self) -> None:
        code, out, err = self.invoke(
            "run",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
            "--allow-mock",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out["status_counts"], {"accepted": 1})
        self.assertTrue((self.output / "final_samples.jsonl").is_file())
        self.assertTrue((self.output / "run_manifest.json").is_file())
        self.assertTrue((self.output / "run_summary.json").is_file())

    def test_config_contract_rejects_unknown_fields(self) -> None:
        value = json.loads(self.config.read_text(encoding="utf-8"))
        value["validation"]["privileged"] = True
        self.config.write_text(json.dumps(value), encoding="utf-8")
        code, _, err = self.invoke(
            "validate-input",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
        )
        self.assertEqual(code, 2)
        self.assertIn("privileged", err["message"])

    def test_cli_end_to_end_with_real_ephemeral_worktree(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.email", "tests@example.invalid")
        self.git(repo, "config", "user.name", "Pipeline Tests")
        (repo / "calc.py").write_text(
            "def add(a, b): return a - b\n", encoding="utf-8"
        )
        self.git(repo, "add", "calc.py")
        self.git(repo, "commit", "-q", "-m", "base")
        base_commit = self.git(repo, "rev-parse", "HEAD")
        (self.root / "held-out.diff").write_text(
            "diff --git a/test_calc.py b/test_calc.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/test_calc.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+from calc import add\n"
            "+assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        self.config.write_text(
            json.dumps(
                {
                    "providers": {
                        "cot": {"protocol": "mock"},
                        "judge": {"protocol": "mock"},
                        "repair": {"protocol": "mock"},
                    },
                    "validation": {
                        "mode": "local",
                        "allow_host_execution": True,
                        "repo_path": "repo",
                        "patch_root": ".",
                        "commands": [
                            {
                                "name": "held-out-test",
                                "kind": "test",
                                "command": "python3 test_calc.py",
                                "timeout_seconds": 10,
                            }
                        ],
                    },
                    "output_dir": "real-output",
                }
            ),
            encoding="utf-8",
        )
        self.input.write_text(
            json.dumps(
                {
                    "id": "real-worktree-sample",
                    "repo": "owner/repo",
                    "instruction": "Fix add() so it returns the sum.",
                    "context": {
                        "files": [
                            {
                                "path": "calc.py",
                                "content": "def add(a, b): return a - b\n",
                            }
                        ]
                    },
                    "answer": {
                        "type": "patch",
                        "patch": "diff --git a/calc.py b/calc.py\n"
                        "--- a/calc.py\n"
                        "+++ b/calc.py\n"
                        "@@ -1 +1 @@\n"
                        "-def add(a, b): return a - b\n"
                        "+def add(a, b): return a + b\n",
                    },
                    "validator": {
                        "base_commit": base_commit,
                        "test_patch_path": "held-out.diff",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, err = self.invoke(
            "run",
            "--config",
            str(self.config),
            "--input",
            str(self.input),
            "--allow-mock",
        )

        self.assertEqual(code, 0, err)
        self.assertEqual(out["status_counts"], {"accepted": 1})
        self.assertEqual(
            (repo / "calc.py").read_text(encoding="utf-8"),
            "def add(a, b): return a - b\n",
        )
        worktrees = self.git(repo, "worktree", "list", "--porcelain")
        self.assertEqual(worktrees.count("worktree "), 1)


if __name__ == "__main__":
    unittest.main()
