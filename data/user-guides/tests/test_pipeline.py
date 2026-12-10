from __future__ import annotations

import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from typing import Any

from code_qa_pipeline.models import (
    Issue,
    PipelineConfig,
    ProviderConfig,
    QASample,
    RepairConfig,
    VerificationResult,
)
from code_qa_pipeline.pipeline import CodeQAPipeline


def _provider() -> ProviderConfig:
    return ProviderConfig(protocol="mock", model="test-model")


def _config(output_dir: Path, *, max_attempts: int = 3) -> PipelineConfig:
    return PipelineConfig(
        cot_provider=_provider(),
        judge_provider=_provider(),
        repair_provider=_provider(),
        repair=RepairConfig(max_attempts=max_attempts),
        output_dir=output_dir,
    )


def _sample(*, sample_id: str = "sample-1", cot: str | None = None) -> QASample:
    return QASample(
        id=sample_id,
        repo="owner/repo",
        question="Implement add(a, b) in calc.py.",
        answer={
            "type": "files",
            "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
        },
        seed_context={"files": [{"path": "calc.py", "content": ""}]},
        validator={
            "base_commit": "0123456789abcdef",
            "commands": ["python -m unittest"],
        },
        task_type="module_implementation",
        cot=cot,
        provenance={"source": "unit-test"},
        upstream_validation={"passed": True},
    )


def _semantic_pass() -> dict[str, Any]:
    return {
        "passed": True,
        "summary": "The answer and rationale match the requested change.",
        "failure_class": None,
        "issues": [],
    }


def _semantic_failure(
    *,
    failure_class: str = "cot_mismatch",
    target: str = "cot",
    retryable: bool = True,
) -> dict[str, Any]:
    return {
        "passed": False,
        "summary": "The rationale does not match the implementation.",
        "failure_class": failure_class,
        "issues": [
            {
                "code": "semantic_mismatch",
                "message": "The stated implementation choice is inconsistent.",
                "severity": "error",
                "evidence": ["answer returns a+b"],
                "repair_target": [target],
                "retryable": retryable,
            }
        ],
    }


def _execution_pass(*, summary: str = "All commands passed.") -> VerificationResult:
    return VerificationResult(
        stage="execution_verify",
        passed=True,
        summary=summary,
        failure_class=None,
        issues=[],
        details={"mode": "fake", "commands": []},
    )


def _execution_failure(
    *,
    failure_class: str = "test_failure",
    target: str = "answer",
    retryable: bool = True,
) -> VerificationResult:
    return VerificationResult(
        stage="execution_verify",
        passed=False,
        summary="Validation command failed.",
        failure_class=failure_class,
        issues=[
            Issue(
                code="validation_failed",
                message="Validation command failed.",
                severity="error",
                evidence=["exit code 1"],
                repair_target=[target],
                retryable=retryable,
            )
        ],
        details={"mode": "fake", "commands": []},
    )


class SequenceLLM:
    def __init__(self, *responses: dict[str, Any]) -> None:
        self.responses = deque(responses)
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def complete_json(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.calls.append(kwargs)
            if not self.responses:
                raise AssertionError("Unexpected LLM call")
            return self.responses.popleft()


class SequenceExecutionFactory:
    def __init__(self, *results: VerificationResult) -> None:
        self.results = deque(results)
        self.calls = 0
        self.seen_answers: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def __call__(self, config: dict[str, Any]) -> "SequenceExecutionFactory":
        del config
        return self

    def verify(self, sample: QASample) -> VerificationResult:
        with self._lock:
            self.calls += 1
            self.seen_answers.append(sample.answer)
            if not self.results:
                raise AssertionError("Unexpected execution verification call")
            return self.results.popleft()


class PipelineTests(unittest.TestCase):
    def test_both_verifiers_pass_and_materialize_final_sample(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cot = SequenceLLM({"cot": "Implement addition directly and validate it."})
            judge = SequenceLLM(_semantic_pass())
            repair = SequenceLLM()
            execution = SequenceExecutionFactory(_execution_pass())
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=cot,
                judge_llm=judge,
                repair_llm=repair,
                execution_factory=execution,
            )

            result = pipeline.run_sample(_sample())

            self.assertEqual(result.status, "accepted")
            self.assertEqual(result.sample["schema_version"], "code-qa-final-v1")
            self.assertEqual(result.sample["attempt_count"], 1)
            self.assertTrue(result.sample["verification"]["semantic"]["passed"])
            self.assertTrue(result.sample["verification"]["execution"]["passed"])
            self.assertEqual(len(cot.calls), 1)
            self.assertEqual(len(judge.calls), 1)
            self.assertEqual(len(repair.calls), 0)
            self.assertEqual(execution.calls, 1)

    def test_cot_only_repair_reuses_passed_execution(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cot = SequenceLLM({"cot": "Incorrectly claim subtraction."})
            judge = SequenceLLM(_semantic_failure(), _semantic_pass())
            repair = SequenceLLM(
                {
                    "question": None,
                    "answer": None,
                    "cot": "Implement addition directly and validate the result.",
                    "change_summary": "Align the rationale with the answer.",
                }
            )
            execution = SequenceExecutionFactory(_execution_pass())
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=cot,
                judge_llm=judge,
                repair_llm=repair,
                execution_factory=execution,
            )

            result = pipeline.run_sample(_sample())

            self.assertEqual(result.status, "accepted")
            self.assertEqual(len(result.attempts), 2)
            self.assertEqual(execution.calls, 1)
            self.assertTrue(result.attempts[1].execution_verification.cached)
            self.assertEqual(result.attempts[0].repair["changed_fields"], ["cot"])

    def test_answer_repair_requires_new_execution_and_aligned_cot(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cot = SequenceLLM({"cot": "Return the current implementation."})
            judge = SequenceLLM(_semantic_pass(), _semantic_pass())
            repair = SequenceLLM(
                {
                    "question": None,
                    "answer": {
                        "type": "files",
                        "files": [
                            {
                                "path": "calc.py",
                                "content": "def add(a, b):\n    return int(a) + int(b)\n",
                            }
                        ],
                    },
                    "cot": "Normalize both inputs to integers before addition.",
                    "change_summary": "Fix the answer and keep the rationale aligned.",
                }
            )
            execution = SequenceExecutionFactory(
                _execution_failure(),
                _execution_pass(),
            )
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=cot,
                judge_llm=judge,
                repair_llm=repair,
                execution_factory=execution,
            )

            result = pipeline.run_sample(_sample())

            self.assertEqual(result.status, "accepted")
            self.assertEqual(execution.calls, 2)
            self.assertEqual(
                result.attempts[0].repair["changed_fields"], ["answer", "cot"]
            )
            self.assertIn("int(a)", result.sample["answer"]["files"][0]["content"])

    def test_infrastructure_failure_is_not_sent_to_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            judge = SequenceLLM(_semantic_pass())
            repair = SequenceLLM()
            execution = SequenceExecutionFactory(
                _execution_failure(
                    failure_class="docker_unavailable",
                    target="environment",
                    retryable=True,
                )
            )
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=SequenceLLM({"cot": "Implement and validate addition."}),
                judge_llm=judge,
                repair_llm=repair,
                execution_factory=execution,
            )

            result = pipeline.run_sample(_sample())

            self.assertEqual(result.status, "infrastructure_failed")
            self.assertEqual(len(repair.calls), 0)
            self.assertIn("infrastructure failure", result.rejection_reason)

    def test_forbidden_question_edit_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=SequenceLLM({"cot": "An inconsistent rationale."}),
                judge_llm=SequenceLLM(_semantic_failure()),
                repair_llm=SequenceLLM(
                    {
                        "question": "Implement a different and easier function.",
                        "answer": None,
                        "cot": None,
                        "change_summary": "Change the task.",
                    }
                ),
                execution_factory=SequenceExecutionFactory(_execution_pass()),
            )

            result = pipeline.run_sample(_sample())

            self.assertEqual(result.status, "rejected")
            self.assertEqual(len(result.attempts), 1)
            self.assertIn("forbidden question edit", result.rejection_reason)

    def test_cached_terminal_result_avoids_repeating_work(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cot = SequenceLLM({"cot": "Implement and validate addition."})
            judge = SequenceLLM(_semantic_pass())
            repair = SequenceLLM()
            execution = SequenceExecutionFactory(_execution_pass())
            pipeline = CodeQAPipeline(
                _config(Path(raw)),
                cot_llm=cot,
                judge_llm=judge,
                repair_llm=repair,
                execution_factory=execution,
            )

            first = pipeline.run_sample(_sample())
            second = pipeline.run_sample(_sample())

            self.assertEqual(first.to_dict(), second.to_dict())
            self.assertEqual(len(cot.calls), 1)
            self.assertEqual(len(judge.calls), 1)
            self.assertEqual(execution.calls, 1)


if __name__ == "__main__":
    unittest.main()
