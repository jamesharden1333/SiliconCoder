from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from code_qa_pipeline.contracts import validate_contract
from code_qa_pipeline.execution import ExecutionFailure, RepositoryExecutionVerifier
from code_qa_pipeline.models import QASample


ANSWER_PATCH = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1 +1 @@
-def add(a, b): return a - b
+def add(a, b): return a + b
"""

WRONG_ANSWER_PATCH = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1 +1 @@
-def add(a, b): return a - b
+def add(a, b): return a * b
"""

UNAPPLICABLE_PATCH = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1 +1 @@
-def add(a, b): return unknown(a, b)
+def add(a, b): return a + b
"""

TEST_PATCH = """diff --git a/test_calc.py b/test_calc.py
new file mode 100644
--- /dev/null
+++ b/test_calc.py
@@ -0,0 +1,2 @@
+from calc import add
+assert add(2, 3) == 5
"""


def run(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        list(args),
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return completed.stdout.strip()


class ExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        run("git", "init", "-q", cwd=self.repo)
        run("git", "config", "user.email", "tests@example.invalid", cwd=self.repo)
        run("git", "config", "user.name", "Pipeline Tests", cwd=self.repo)
        (self.repo / "calc.py").write_text(
            "def add(a, b): return a - b\n", encoding="utf-8"
        )
        run("git", "add", "calc.py", cwd=self.repo)
        run("git", "commit", "-q", "-m", "base", cwd=self.repo)
        self.base_commit = run("git", "rev-parse", "HEAD", cwd=self.repo)
        self.test_patch = self.root / "test.diff"
        self.test_patch.write_text(TEST_PATCH, encoding="utf-8")

    def sample(self, answer: dict | None = None) -> QASample:
        return QASample(
            id="sample-1",
            repo="owner/repo",
            question="Fix add() so it adds both inputs.",
            answer=answer or {"type": "patch", "patch": ANSWER_PATCH},
            seed_context={"files": [{"path": "calc.py"}]},
            validator={},
            task_type="bug_fix",
            provenance={"base_commit": self.base_commit},
            upstream_validation={"passed": True},
        )

    def config(self, **overrides):
        value = {
            "mode": "local",
            "allow_host_execution": True,
            "repo_path": str(self.repo),
            "base_commit": self.base_commit,
            "test_patch_path": str(self.test_patch),
            "commands": [
                {
                    "name": "held-out-test",
                    "kind": "test",
                    "command": "python3 test_calc.py",
                    "timeout_seconds": 10,
                }
            ],
        }
        value.update(overrides)
        return value

    def test_ephemeral_worktree_applies_answer_and_held_out_test(self) -> None:
        result = RepositoryExecutionVerifier(self.config()).verify(self.sample())
        self.assertTrue(result.passed, result.to_dict())
        self.assertTrue(result.details["held_out_test_applied"])
        self.assertEqual(result.details["resolved_base_commit"], self.base_commit)
        self.assertEqual(result.details["commands"][0]["exit_code"], 0)
        validate_contract("verification_result", result.to_dict())

        # The source checkout is immutable and temporary worktrees are cleaned up.
        self.assertEqual(
            (self.repo / "calc.py").read_text(encoding="utf-8"),
            "def add(a, b): return a - b\n",
        )
        worktree_output = run("git", "worktree", "list", "--porcelain", cwd=self.repo)
        self.assertEqual(worktree_output.count("worktree "), 1)

    def test_test_failure_is_answer_repairable(self) -> None:
        result = RepositoryExecutionVerifier(self.config()).verify(
            self.sample({"type": "patch", "patch": WRONG_ANSWER_PATCH})
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.failure_class, "test_failure")
        self.assertEqual(result.issues[0].repair_target, ["answer"])
        self.assertTrue(result.issues[0].retryable)

    def test_unapplicable_answer_patch_is_not_an_infrastructure_failure(self) -> None:
        result = RepositoryExecutionVerifier(self.config()).verify(
            self.sample({"type": "patch", "patch": UNAPPLICABLE_PATCH})
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.failure_class, "answer_semantic")
        self.assertEqual(result.issues[0].code, "answer_patch_not_applicable")

    def test_file_answer_cannot_escape_worktree(self) -> None:
        result = RepositoryExecutionVerifier(
            self.config(test_patch_path=None)
        ).verify(
            self.sample(
                {
                    "type": "files",
                    "files": [{"path": "../outside.py", "content": "bad"}],
                }
            )
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.failure_class, "policy_violation")
        self.assertEqual(result.issues[0].code, "unsafe_answer_path")

    def test_local_execution_needs_explicit_opt_in(self) -> None:
        config = self.config()
        config["allow_host_execution"] = False
        result = RepositoryExecutionVerifier(config).verify(self.sample())
        self.assertFalse(result.passed)
        self.assertEqual(result.failure_class, "policy_violation")
        self.assertEqual(result.issues[0].code, "host_execution_not_allowed")

    def test_missing_docker_binary_is_an_infrastructure_failure(self) -> None:
        config = self.config(
            mode="docker",
            docker_binary=str(self.root / "missing-docker"),
            image="validation:test",
        )
        result = RepositoryExecutionVerifier(config).verify(self.sample())
        self.assertFalse(result.passed)
        self.assertEqual(result.failure_class, "docker_unavailable")
        self.assertEqual(result.issues[0].repair_target, ["environment"])

    def test_docker_command_has_isolation_controls(self) -> None:
        verifier = RepositoryExecutionVerifier(
            self.config(mode="docker", image="validation:test")
        )
        command = verifier._docker_command(
            {
                "name": "test",
                "kind": "test",
                "command": "make test",
                "timeout_seconds": 10,
            },
            self.repo,
            {
                "docker_binary": "/usr/bin/docker",
                "image": "validation:test",
            },
            "container-name",
        )
        self.assertIn("--network", command)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
        self.assertIn("--cap-drop", command)
        self.assertIn("no-new-privileges", command)
        self.assertIn("HOME=/tmp/home", command)
        self.assertNotIn("--privileged", command)

    def test_docker_network_cannot_be_enabled_even_via_direct_api(self) -> None:
        verifier = RepositoryExecutionVerifier(
            self.config(mode="docker", image="validation:test", network="host")
        )
        with self.assertRaises(ExecutionFailure) as raised:
            verifier.preflight()
        self.assertEqual(raised.exception.code, "docker_network_must_be_disabled")


if __name__ == "__main__":
    unittest.main()
