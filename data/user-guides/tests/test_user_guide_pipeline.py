from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any

from code_qa_pipeline.cli import main
from code_qa_pipeline.models import ProviderConfig
from code_qa_pipeline.user_guide_pipeline import (
    _apply_cot_edits,
    _cot_paragraphs,
    QUESTION_ONLY_GENERATION_STRATEGY,
    SoftwareValidationRunner,
    UserGuideKLayoutPipeline,
    UserGuidePipelineConfig,
    candidate_from_question_only_response,
    normalize_blueprint_record,
    user_guide_repair_kind,
    validate_candidate,
)
from code_qa_pipeline.utils import atomic_write_json, safe_name
from code_qa_pipeline.contracts import ContractError
from code_qa_pipeline.prompts import (
    USER_GUIDE_CORRECTNESS_REPAIR_SYSTEM_PROMPT,
    USER_GUIDE_GROUNDING_REPAIR_SYSTEM_PROMPT,
    USER_GUIDE_INITIAL_VERIFY_SYSTEM_PROMPT,
    USER_GUIDE_POST_REPAIR_VERIFY_SYSTEM_PROMPT,
    USER_GUIDE_REPAIR_SCHEMA,
)


def source_record() -> dict[str, Any]:
    return {
        "schema_version": "blueprint-qa-v1",
        "sample_id": "task-000005-qa",
        "task_id": "TASK_000005",
        "software": "KLayout",
        "qa_judge_route": "pass",
        "qa": {
            "question": "Create one file named solution.drc that reads layer 1/0 and outputs 100/0.",
            "answer": "```text filename=solution.drc\nl1 = input(1, 0)\nl1.output(100, 0)\n```",
            "language": "en",
        },
        "evidence": {
            "citations": [
                {
                    "command": "input",
                    "section": "input",
                    "quote": "input(layer, datatype) creates the input layer.",
                    "source_uri": "oss://guide/klayout.md",
                }
            ]
        },
        "validation_profile": {"validator_route": ["klayout"]},
        "code_validation": {
            "passed": True,
            "validate_sh": "klayout-runset/validate.sh",
        },
    }


def candidate(content: str = "l1 = input(1, 0)\nl1.output(100, 0)") -> dict[str, Any]:
    return {
        "answer": {"files": [{"path": "solution.drc", "content": content}]},
        "cot": "Read layer 1/0 and write the resulting geometry to output layer 100/0.",
    }


def repair_response(
    answer_candidate: dict[str, Any] | None = None,
    *,
    cot_edits: list[dict[str, str]] | None = None,
    change_summary: str = "Corrected the candidate locally.",
) -> dict[str, Any]:
    value = answer_candidate or candidate()
    return {
        "answer": json.loads(json.dumps(value["answer"])),
        "cot_edits": [{"paragraph_id": "p0001", **edit} for edit in (cot_edits or [])],
        "change_summary": change_summary,
    }


def native_generation(
    content: str = "l1 = input(1, 0)\nl1.output(100, 0)",
) -> dict[str, str]:
    return {
        "reasoning_content": candidate(content)["cot"],
        "answer_content": f"```text filename=solution.drc\n{content}\n```",
    }


def judge_checks(
    *, post_repair: bool = False, rejected_names: set[str] | None = None
) -> list[dict[str, Any]]:
    rejected_names = rejected_names or set()
    names = [
        "question_requirements",
        "klayout_api_semantics",
        "answer_cot_consistency",
    ]
    if post_repair:
        names.append("repair_integrity")
    return [
        {
            "name": name,
            "verdict": "reject" if name in rejected_names else "pass",
            "reason": (
                "The check found a candidate defect."
                if name in rejected_names
                else "The check passed."
            ),
            "evidence_ids": ["evidence-001"]
            if name == "klayout_api_semantics"
            else [],
        }
        for name in names
    ]


def judge_pass(*, post_repair: bool = False) -> dict[str, Any]:
    return {
        "passed": True,
        "answer_verdict": "pass",
        "cot_verdict": "pass",
        "summary": "The answer and CoT satisfy the question and guide evidence.",
        "checks": judge_checks(post_repair=post_repair),
        "issues": [],
    }


def judge_fail(
    candidate_quote: str = "output(101, 0)", *, post_repair: bool = False
) -> dict[str, Any]:
    return {
        "passed": False,
        "answer_verdict": "reject",
        "cot_verdict": "reject",
        "summary": "The output layer is wrong.",
        "checks": judge_checks(
            post_repair=post_repair,
            rejected_names={"question_requirements", "answer_cot_consistency"},
        ),
        "issues": [
            {
                "target": "both",
                "type": "requirement_missing",
                "message": "Use output layer 100/0 in the answer and CoT.",
                "candidate_quote": candidate_quote,
                "evidence_ids": [],
            }
        ],
    }


def judge_field_fail(target: str, *, post_repair: bool = False) -> dict[str, Any]:
    answer_reject = target == "answer"
    return {
        "passed": False,
        "answer_verdict": "reject" if answer_reject else "pass",
        "cot_verdict": "pass" if answer_reject else "reject",
        "summary": f"The {target} is incorrect.",
        "checks": judge_checks(
            post_repair=post_repair,
            rejected_names={"answer_cot_consistency"},
        ),
        "issues": [
            {
                "target": target,
                "type": "logical_error",
                "message": f"Correct the {target} defect.",
                "candidate_quote": (
                    "output(101, 0)" if answer_reject else "Read layer 1/0"
                ),
                "evidence_ids": [],
            }
        ],
    }


def docker_result(*, passed: bool) -> dict[str, Any]:
    failure = None
    if not passed:
        failure = {
            "category": "code_error",
            "domain": "answer",
            "type": "runset_execution_error",
            "summary": "KLayout rejected the generated runset.",
            "evidence": ["syntax error at line 1"],
            "recommended_route": "repair_answer",
        }
    return {
        "schema_version": "user-guide-docker-message-v1",
        "stage": "docker_verify",
        "status": "completed",
        "passed": passed,
        "candidate_sha256": "set-by-runner",
        "summary": "passed" if passed else failure["summary"],
        "failure": failure,
        "errors": [],
        "infrastructure_failure": False,
        "repairable": not passed,
        "result": {},
        "process": {"returncode": 0 if passed else 1},
    }


class SequenceLLM:
    def __init__(
        self, role: str, events: list[str], *responses: dict[str, Any] | Exception
    ) -> None:
        self.role = role
        self.events = events
        self.responses = deque(responses)
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def _complete(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.events.append(self.role)
            self.calls.append(kwargs)
            if not self.responses:
                raise AssertionError(f"Unexpected {self.role} call")
            response = self.responses.popleft()
            if isinstance(response, Exception):
                raise response
            return response

    def complete_json(self, **kwargs: Any) -> dict[str, Any]:
        return self._complete(kwargs)

    def complete_question_only(self, **kwargs: Any) -> dict[str, str]:
        return self._complete(kwargs)  # type: ignore[return-value]


class SequenceRunner:
    def __init__(self, events: list[str], *results: dict[str, Any]) -> None:
        self.events = events
        self.results = deque(results)
        self.calls = 0

    def preflight(self) -> dict[str, Any]:
        return {"mode": "fake", "status": "passed"}

    def verify(
        self,
        candidate_value: dict[str, Any],
        *,
        attempt_dir: Path,
        candidate_sha256: str,
    ) -> dict[str, Any]:
        del candidate_value, attempt_dir
        self.events.append("docker")
        self.calls += 1
        value = self.results.popleft()
        value["candidate_sha256"] = candidate_sha256
        return value


def pipeline_config(output_dir: Path) -> UserGuidePipelineConfig:
    provider = ProviderConfig(protocol="mock", model="test-model")
    return UserGuidePipelineConfig(
        generation_provider=provider,
        judge_provider=provider,
        repair_provider=provider,
        software_validation={"mode": "mock", "mock_passed": True, "enabled": True},
        max_repair_attempts=1,
        verification_scope="answer_and_cot",
        output_dir=output_dir,
    )


class UserGuidePipelineTests(unittest.TestCase):
    def sample(self):
        return normalize_blueprint_record(
            source_record(), input_path=Path("input.jsonl"), line_number=1
        )

    def test_duplicate_nested_cot_is_normalized(self) -> None:
        value = candidate()
        value["answer"]["cot"] = value["cot"]
        normalized = validate_candidate(value)
        self.assertNotIn("cot", normalized["answer"])
        self.assertEqual(normalized["cot"], value["cot"])

    def test_case_variant_cot_is_normalized(self) -> None:
        value = candidate()
        value["CoT"] = value.pop("cot")
        normalized = validate_candidate(value)
        self.assertNotIn("CoT", normalized)
        self.assertEqual(
            normalized["cot"],
            "Read layer 1/0 and write the resulting geometry to output layer 100/0.",
        )

    def test_conflicting_nested_cot_is_rejected(self) -> None:
        value = candidate()
        value["answer"]["cot"] = "A conflicting rationale."
        with self.assertRaises(ContractError):
            validate_candidate(value)

    def test_native_generation_uses_reasoning_and_fenced_filename(self) -> None:
        value = candidate_from_question_only_response(
            "Deliver one complete KLayout file.",
            native_generation(),
        )
        self.assertEqual(value, candidate())

    def test_native_generation_uses_question_filename_for_raw_answer(self) -> None:
        value = candidate_from_question_only_response(
            "Create the complete file named nested/solution.rb.",
            {
                "reasoning_content": "Use the requested Ruby API.",
                "answer_content": "include RBA\nputs 'done'",
            },
        )
        self.assertEqual(value["answer"]["files"][0]["path"], "nested/solution.rb")
        self.assertEqual(value["answer"]["files"][0]["content"], "include RBA\nputs 'done'")

    def test_native_generation_strips_single_trailing_fence(self) -> None:
        value = candidate_from_question_only_response(
            "Create the complete file named solution.drc.",
            {
                "reasoning_content": "Use the requested input and output layers.",
                "answer_content": "l1 = input(1, 0)\nl1.output(100, 0)\n```",
            },
        )
        self.assertEqual(
            value["answer"]["files"][0]["content"],
            "l1 = input(1, 0)\nl1.output(100, 0)",
        )

    def test_native_generation_strips_single_leading_fence(self) -> None:
        value = candidate_from_question_only_response(
            "Create the complete file named solution.drc.",
            {
                "reasoning_content": "Use the requested input and output layers.",
                "answer_content": "```ruby\nl1 = input(1, 0)\nl1.output(100, 0)",
            },
        )
        self.assertEqual(
            value["answer"]["files"][0]["content"],
            "l1 = input(1, 0)\nl1.output(100, 0)",
        )

    def test_reuses_raw_generation_without_model_call(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "source-output"
            target_root = root / "target-output"
            events: list[str] = []
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(target_root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )
            sample = self.sample()
            source_sample_dir = (
                source_root
                / ".work"
                / safe_name(sample.sample_id)
                / "old-input"
                / "old-policy"
            )
            atomic_write_json(
                source_root / "run_manifest.json",
                {
                    "config": {
                        "generation_provider": asdict(
                            pipeline.config.generation_provider
                        )
                    }
                },
            )
            atomic_write_json(source_sample_dir / "input.json", sample.source_record)
            atomic_write_json(
                source_sample_dir / "generation.raw.json",
                {
                    "prompt_strategy": QUESTION_ONLY_GENERATION_STRATEGY,
                    "response": {
                        "reasoning_content": "Use the requested input and output layers.",
                        "answer_content": (
                            "l1 = input(1, 0)\nl1.output(100, 0)\n```"
                        ),
                    },
                },
            )

            current_dir = target_root / "sample"
            current_dir.mkdir(parents=True)
            result = pipeline._generate(
                sample,
                current_dir,
                force=True,
                reuse_generation_from=source_root,
            )

            self.assertEqual(events, [])
            self.assertNotIn("```", result["answer"]["files"][0]["content"])
            artifact = json.loads(
                (current_dir / "generation.json").read_text(encoding="utf-8")
            )
            self.assertTrue(
                artifact["reused_from"]["artifact"].endswith("generation.raw.json")
            )

    def test_reuse_provider_mismatch_does_not_fall_back_to_generation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "source-output"
            events: list[str] = []
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root / "target-output"),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )
            atomic_write_json(
                source_root / "run_manifest.json",
                {"config": {"generation_provider": {"model": "different"}}},
            )

            with self.assertRaisesRegex(ContractError, "provider does not match"):
                pipeline._generate(
                    self.sample(),
                    root / "current",
                    force=True,
                    reuse_generation_from=source_root,
                )
            self.assertEqual(events, [])

    def test_native_generation_infers_default_drc_filename(self) -> None:
        value = candidate_from_question_only_response(
            "Write a complete runnable KLayout DRC rule file.",
            {
                "reasoning_content": "Use the non-destructive enclosing selection.",
                "answer_content": "```ruby\nm1 = input(1, 0)\nm1.output(101, 0)\n```",
            },
        )
        self.assertEqual(value["answer"]["files"][0]["path"], "solution.drc")

    def test_native_generation_infers_default_ruby_filename(self) -> None:
        value = candidate_from_question_only_response(
            "Write a complete runnable KLayout Ruby script.",
            {
                "reasoning_content": "Create the requested layout database.",
                "answer_content": "layout = RBA::Layout.new",
            },
        )
        self.assertEqual(value["answer"]["files"][0]["path"], "solution.rb")

    def test_initial_verify_prompt_requires_both_fields_to_pass(self) -> None:
        prompt = USER_GUIDE_INITIAL_VERIFY_SYSTEM_PROMPT
        self.assertIn("A correct CoT cannot compensate for an incorrect answer", prompt)
        self.assertIn("a correct answer cannot compensate", prompt)
        self.assertIn("answer=pass and cot=reject: reject", prompt)
        self.assertIn("answer=reject and cot=pass: reject", prompt)
        self.assertIn("Every payload field", prompt)
        self.assertIn("question_requirements", prompt)
        self.assertIn("klayout_api_semantics", prompt)
        self.assertIn("answer_cot_consistency", prompt)
        self.assertIn("authoritative task fact", prompt)
        self.assertIn("reject such a fact merely because guide_evidence", prompt)
        self.assertIn("hidden response settings", prompt)
        self.assertIn("prompt/schema metadata", prompt)
        self.assertIn("shortest exact leaked span", prompt)
        self.assertIn("copy candidate_quote verbatim", prompt)
        self.assertIn("exact substring", prompt)

    def test_post_repair_prompt_restores_re_review_contract_checks(self) -> None:
        prompt = USER_GUIDE_POST_REPAIR_VERIFY_SYSTEM_PROMPT
        for value in (
            "Every payload field",
            "original_candidate",
            "repair_length_stats",
            "hidden_facts_leakage",
            "system_prompt_leakage",
            "repair_meta_language",
            "draft_style_loss",
            "char_length_drift",
            "repair_integrity",
            "30%",
            "It must stand on its own as a complete, correct implementation",
            "internally coherent",
            "Every abandoned factual, logical, calculation, or API error",
            "answer=pass and cot=reject: reject",
            "answer=reject and cot=pass: reject",
            "authoritative task fact",
            "reject such a fact merely because guide_evidence",
        ):
            self.assertIn(value, prompt)

    def test_repair_prompts_preserve_original_two_scheme_semantics(self) -> None:
        correctness = USER_GUIDE_CORRECTNESS_REPAIR_SYSTEM_PROMPT
        grounding = USER_GUIDE_GROUNDING_REPAIR_SYSTEM_PROMPT
        for prompt in (correctness, grounding):
            self.assertIn("不要从头重写", prompt)
            self.assertIn("最小局部", prompt)
            self.assertIn("未受影响", prompt)
            self.assertIn("上游 verified answer", prompt)
            self.assertIn("guide_evidence", prompt)
            self.assertIn("隐藏事实", prompt)
            self.assertIn("定位并校验整组补丁", prompt)
            self.assertIn("不超过 10%", prompt)
            self.assertIn("硬限制不超过", prompt)
            self.assertIn("30%", prompt)
            self.assertIn("不超过 160 个字符", prompt)
            self.assertIn("cot_edits", prompt)
            self.assertIn("不要返回完整 CoT", prompt)
        self.assertIn("已确认存在错误", correctness)
        self.assertIn("最小传播", correctness)
        self.assertIn("全部 callable variants", correctness)
        self.assertIn("不能只修第一个", correctness)
        self.assertIn("category、description", correctness)
        self.assertIn("其他尾随参数", correctness)
        self.assertIn("仍有效的尾随值", correctness)
        self.assertIn("隐藏响应配置", correctness)
        self.assertIn("不得继续猜测", correctness)
        self.assertIn("没有被确认", grounding)
        self.assertIn("为事实错误", grounding)
        self.assertIn("无法证实", grounding)

    def test_repair_kind_only_grounds_cot_only_unsupported_claims(self) -> None:
        unsupported = judge_field_fail("cot")
        unsupported["issues"][0]["type"] = "unsupported_claim"
        self.assertEqual(
            user_guide_repair_kind(unsupported, docker_result(passed=True)),
            "grounding",
        )

        for target in ("answer", "both"):
            answer_unsupported = json.loads(json.dumps(unsupported))
            answer_unsupported["issues"][0]["target"] = target
            self.assertIsNone(
                user_guide_repair_kind(
                    answer_unsupported, docker_result(passed=True)
                )
            )

        mixed = json.loads(json.dumps(unsupported))
        mixed["issues"].append(
            {
                "target": "answer",
                "type": "logical_error",
                "message": "The answer contains a confirmed error.",
                "candidate_quote": "output(101, 0)",
                "evidence_ids": [],
            }
        )
        self.assertEqual(
            user_guide_repair_kind(mixed, docker_result(passed=True)),
            "correctness",
        )
        for target in ("answer", "both"):
            blocked = json.loads(json.dumps(mixed))
            blocked["issues"][0]["target"] = target
            self.assertIsNone(
                user_guide_repair_kind(blocked, docker_result(passed=True))
            )
        self.assertEqual(
            user_guide_repair_kind(unsupported, docker_result(passed=False)),
            "correctness",
        )

        input_conflict = json.loads(json.dumps(unsupported))
        input_conflict["issues"][0]["type"] = "input_conflict"
        self.assertIsNone(
            user_guide_repair_kind(input_conflict, docker_result(passed=True))
        )

    def test_repair_schema_enforces_prompt_summary_limit(self) -> None:
        self.assertEqual(
            USER_GUIDE_REPAIR_SCHEMA["properties"]["change_summary"]["maxLength"],
            160,
        )
        self.assertEqual(
            USER_GUIDE_REPAIR_SCHEMA["properties"]["cot_edits"]["maxItems"],
            12,
        )

    def test_input_preserves_evidence_for_semantic_review(self) -> None:
        record = source_record()
        record["evidence"]["citations"][0] = {
            "command": "Shapes#insert",
            "section": "SPICE output statement",
            "quote": "target_netlist(\"out.cir\", write_spice)",
            "source_uri": "oss://guide/klayout.md",
        }

        sample = normalize_blueprint_record(record, input_path=Path("input.jsonl"), line_number=1)
        self.assertEqual(sample.evidence["citations"][0]["command"], "Shapes#insert")
        self.assertEqual(sample.evidence["citations"][0]["quote"], record["evidence"]["citations"][0]["quote"])

    def test_input_accepts_api_signature_evidence(self) -> None:
        record = source_record()
        record["evidence"]["citations"][0] = {
            "command": "Shapes#insert",
            "section": "KLayout API reference",
            "quote": "Signature: Shape insert(Box box)",
            "source_uri": "oss://guide/klayout.md",
        }

        sample = normalize_blueprint_record(
            record,
            input_path=Path("input.jsonl"),
            line_number=1,
        )

        self.assertEqual(
            sample.evidence["citations"][0]["command"], "Shapes#insert"
        )

    def test_initial_verify_rejects_either_asymmetric_field_failure(self) -> None:
        for target in ("answer", "cot"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as raw:
                events: list[str] = []
                judge = SequenceLLM("judge", events, judge_field_fail(target))
                pipeline = UserGuideKLayoutPipeline(
                    pipeline_config(Path(raw)),
                    generation_llm=SequenceLLM("generation", events),
                    judge_llm=judge,
                    repair_llm=SequenceLLM("repair", events),
                    validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
                )
                result = pipeline._judge(
                    self.sample(),
                    candidate("l1 = input(1, 0)\nl1.output(101, 0)"),
                    docker_result(passed=True),
                    review_stage="initial",
                )
                self.assertFalse(result["passed"])
                self.assertEqual(result[f"{target}_verdict"], "reject")

    def test_post_repair_verify_rejects_either_asymmetric_field_failure(self) -> None:
        for target in ("answer", "cot"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as raw:
                events: list[str] = []
                pipeline = UserGuideKLayoutPipeline(
                    pipeline_config(Path(raw)),
                    generation_llm=SequenceLLM("generation", events),
                    judge_llm=SequenceLLM(
                        "judge", events, judge_field_fail(target, post_repair=True)
                    ),
                    repair_llm=SequenceLLM("repair", events),
                    validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
                )
                current = candidate("l1 = input(1, 0)\nl1.output(101, 0)")
                result = pipeline._judge(
                    self.sample(),
                    current,
                    docker_result(passed=True),
                    review_stage="post_repair",
                    original_candidate=current,
                )
                self.assertFalse(result["passed"])
                self.assertEqual(result[f"{target}_verdict"], "reject")

    def test_sol_local_validation_enforces_checks_quotes_and_evidence_ids(self) -> None:
        invalid_responses = []

        missing_check = judge_pass()
        missing_check["checks"] = missing_check["checks"][:-1]
        invalid_responses.append(missing_check)

        invalid_responses.append(judge_fail("not present in the candidate"))

        unknown_evidence = judge_fail()
        unknown_evidence["issues"][0]["evidence_ids"] = ["evidence-missing"]
        invalid_responses.append(unknown_evidence)

        for index, response in enumerate(invalid_responses):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as raw:
                events: list[str] = []
                pipeline = UserGuideKLayoutPipeline(
                    pipeline_config(Path(raw)),
                    generation_llm=SequenceLLM("generation", events),
                    judge_llm=SequenceLLM("judge", events, response),
                    repair_llm=SequenceLLM("repair", events),
                    validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
                )
                with self.assertRaises(ContractError):
                    pipeline._judge(
                        self.sample(),
                        candidate("l1 = input(1, 0)\nl1.output(101, 0)"),
                        docker_result(passed=True),
                        review_stage="initial",
                    )

    def test_invalid_sol_quote_preserves_raw_response(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            response = judge_fail("not present in the candidate")
            attempt_dir = Path(raw) / "attempt"
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events, response),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(
                    events, docker_result(passed=True)
                ),  # type: ignore[arg-type]
            )

            with self.assertRaises(ContractError):
                pipeline._verify_attempt(
                    self.sample(),
                    candidate(),
                    attempt_dir=attempt_dir,
                    review_stage="initial",
                    force=True,
                )

            raw_response = json.loads(
                (attempt_dir / "message1-sol.raw.json").read_text(encoding="utf-8")
            )
            self.assertEqual(raw_response["response"], response)

    def test_post_repair_semantic_issue_requires_consistency_reject(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            response = judge_field_fail("cot", post_repair=True)
            next(
                item
                for item in response["checks"]
                if item["name"] == "answer_cot_consistency"
            )["verdict"] = "pass"
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events, response),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )
            current = candidate()
            result = pipeline._judge(
                self.sample(),
                current,
                docker_result(passed=True),
                review_stage="post_repair",
                original_candidate=current,
            )
            self.assertFalse(result["passed"])
            self.assertEqual(
                next(
                    item
                    for item in result["checks"]
                    if item["name"] == "answer_cot_consistency"
                )["verdict"],
                "reject",
            )

    def test_initial_repair_only_issue_is_canonicalized_to_reject(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            response = judge_field_fail("cot")
            response["issues"][0]["type"] = "hidden_facts_leakage"
            next(
                item
                for item in response["checks"]
                if item["name"] == "answer_cot_consistency"
            )["verdict"] = "pass"
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events, response),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            result = pipeline._judge(
                self.sample(),
                candidate(),
                docker_result(passed=True),
                review_stage="initial",
            )

            self.assertFalse(result["passed"])
            self.assertEqual(result["issues"][0]["type"], "other")
            self.assertEqual(result["cot_verdict"], "reject")
            self.assertEqual(
                next(
                    item
                    for item in result["checks"]
                    if item["name"] == "answer_cot_consistency"
                )["verdict"],
                "reject",
            )

    def test_post_repair_length_drift_is_forced_by_local_validation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            original = candidate()
            original["cot"] = "A" * 100
            repaired = candidate()
            repaired["cot"] = "B" * 10
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM(
                    "judge", events, judge_pass(post_repair=True)
                ),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            result = pipeline._judge(
                self.sample(),
                repaired,
                docker_result(passed=True),
                review_stage="post_repair",
                original_candidate=original,
            )

            self.assertFalse(result["passed"])
            self.assertEqual(result["cot_verdict"], "reject")
            self.assertEqual(result["issues"][-1]["type"], "char_length_drift")
            self.assertEqual(result["issues"][-1]["candidate_quote"], "")
            self.assertEqual(
                next(
                    item
                    for item in result["checks"]
                    if item["name"] == "repair_integrity"
                )["verdict"],
                "reject",
            )
            self.assertEqual(
                next(
                    item
                    for item in result["checks"]
                    if item["name"] == "answer_cot_consistency"
                )["verdict"],
                "pass",
            )
            self.assertAlmostEqual(
                result["repair_length_stats"]["cot"]["char_drift_percent"],
                90.0,
            )

    def test_post_repair_rejects_false_length_drift_issue(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            response = judge_pass(post_repair=True)
            response["passed"] = False
            response["cot_verdict"] = "reject"
            next(
                item
                for item in response["checks"]
                if item["name"] == "repair_integrity"
            )["verdict"] = "reject"
            response["issues"] = [
                {
                    "target": "cot",
                    "type": "char_length_drift",
                    "message": "The CoT length drift exceeds the local threshold.",
                    "candidate_quote": "",
                    "evidence_ids": [],
                }
            ]
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events, response),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            with self.assertRaises(ContractError):
                pipeline._judge(
                    self.sample(),
                    candidate(),
                    docker_result(passed=True),
                    review_stage="post_repair",
                    original_candidate=candidate(),
                )

    def test_question_only_generation_then_docker_then_sol(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            record = source_record()
            record["qa"]["answer"] = "UPSTREAM_VERIFIED_ANSWER_SENTINEL"
            sample = normalize_blueprint_record(
                record, input_path=Path("input.jsonl"), line_number=1
            )
            generation = SequenceLLM("generation", events, native_generation())
            judge = SequenceLLM("judge", events, judge_pass())
            repair = SequenceLLM("repair", events)
            runner = SequenceRunner(events, docker_result(passed=True))
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=runner,  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(sample)

            self.assertEqual(result["status"], "accepted")
            self.assertEqual(events, ["generation", "docker", "judge"])
            self.assertEqual(
                generation.calls[0], {"question": sample.question}
            )
            judge_payload = judge.calls[0]["payload"]
            self.assertNotIn("verified_answer", judge_payload)
            self.assertNotIn(
                "UPSTREAM_VERIFIED_ANSWER_SENTINEL", json.dumps(judge_payload)
            )
            self.assertIn("guide_evidence", judge_payload)
            final = result["final_sample"]
            self.assertNotIn("verified_answer", final)
            self.assertNotIn("evidence", final)
            self.assertIn("filename=solution.drc", final["answer"])

    def test_disabled_validation_and_repair(self) -> None:
        from unittest.mock import Mock
        for passed in (True, False):
            with self.subTest(passed=passed), tempfile.TemporaryDirectory() as raw:
                events = []
                config = pipeline_config(Path(raw))
                config.software_validation["enabled"] = False
                config.max_repair_attempts = 0
                runner = Mock()
                runner.preflight.side_effect = AssertionError("Unexpected preflight")
                runner.verify.side_effect = AssertionError("Unexpected Docker call")
                repair = SequenceLLM("repair", events)
                pipeline = UserGuideKLayoutPipeline(
                    config,
                    generation_llm=SequenceLLM("generation", events, native_generation()),
                    judge_llm=SequenceLLM("judge", events, judge_pass() if passed else judge_fail("output(100, 0)")),
                    repair_llm=repair,
                    validation_runner=runner,
                )
                self.assertEqual(pipeline.preflight()["status"], "skipped")
                result = pipeline.run_sample(self.sample())
                self.assertEqual(result["status"], "accepted" if passed else "rejected")
                self.assertEqual(events, ["generation", "judge"])
                self.assertEqual(repair.calls, [])
                self.assertEqual(len(result["attempts"]), 1)
                self.assertEqual(result["attempts"][0]["message2"]["status"], "skipped")
                if passed:
                    self.assertIsNone(result["final_sample"]["verification"]["docker_passed"])
                runner.preflight.assert_not_called()
                runner.verify.assert_not_called()

    def test_verify_only_never_repairs_and_records_timing(self) -> None:
        for docker_passed, sol_passed in [(False, False), (True, False), (True, True)]:
            with self.subTest(docker=docker_passed, sol=sol_passed), tempfile.TemporaryDirectory() as raw:
                events: list[str] = []
                config = pipeline_config(Path(raw))
                config.max_repair_attempts = 0
                repair = SequenceLLM("repair", events)
                pipeline = UserGuideKLayoutPipeline(
                    config,
                    generation_llm=SequenceLLM("generation", events, native_generation()),
                    judge_llm=SequenceLLM("judge", events, judge_pass() if sol_passed else judge_fail("output(100, 0)")),
                    repair_llm=repair,
                    validation_runner=SequenceRunner(events, docker_result(passed=docker_passed)),
                )
                input_path = Path(raw) / "input.jsonl"
                input_path.write_text(json.dumps(source_record()) + "\n")
                result = pipeline.run_file(input_path)[0]
                self.assertEqual(result["status"], "accepted" if sol_passed else "rejected")
                self.assertEqual(events, ["generation", "docker"] + (["judge"] if docker_passed else []))
                self.assertEqual(repair.calls, [])
                self.assertEqual(len(result["attempts"]), 1)
                self.assertGreaterEqual(result["timing"]["duration_seconds"], 0)
                self.assertTrue(result["reason"])
                summary = json.loads((Path(raw) / "run_summary.json").read_text())
                self.assertEqual(summary["max_repair_attempts"], 0)
                self.assertEqual(summary["repair_used_count"], 0)
                self.assertGreaterEqual(summary["duration_seconds"], 0)
                self.assertEqual(len((Path(raw) / "sample_timings.jsonl").read_text().splitlines()), 1)

    def test_generation_contract_error_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM(
                    "generation",
                    events,
                    {
                        "reasoning_content": "Use the requested layers.",
                        "answer_content": (
                            "l1 = input(1, 0)\n```ruby\nl1.output(100, 0)"
                        ),
                    },
                ),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "rejected")
            self.assertIn("Markdown fences", result["reason"])
            self.assertEqual(result["attempts"], [])
            self.assertEqual(events, ["generation"])

    def test_generation_technical_error_is_infrastructure_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM(
                    "generation", events, RuntimeError("temporary provider outage")
                ),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "infrastructure_failed")
            self.assertIn("temporary provider outage", result["reason"])
            self.assertEqual(result["attempts"], [])
            self.assertEqual(events, ["generation"])

    def test_docker_failure_skips_sol_and_repairs_with_guide_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            generation = SequenceLLM(
                "generation", events, native_generation("this is invalid KLayout")
            )
            judge = SequenceLLM("judge", events, judge_pass(post_repair=True))
            repaired = repair_response(candidate())
            repaired["answer"]["CoT_Edits"] = repaired.pop("cot_edits")
            repaired["answer"]["change_summary"] = repaired.pop(
                "change_summary"
            )
            repaired["answer"]["change_summary"] = (
                "Corrected the syntax reported by Docker."
            )
            repair = SequenceLLM(
                "repair",
                events,
                repaired,
            )
            runner = SequenceRunner(
                events,
                docker_result(passed=False),
                docker_result(passed=True),
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=runner,  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "accepted")
            self.assertEqual(events, ["generation", "docker", "repair", "docker", "judge"])
            self.assertEqual(len(repair.calls), 1)
            repair_payload = repair.calls[0]["payload"]
            self.assertEqual(
                set(repair_payload),
                {
                    "question",
                    "current_candidate",
                    "cot_paragraphs",
                    "guide_evidence",
                    "message1",
                    "message2",
                },
            )
            serialized = json.dumps(repair_payload)
            self.assertNotIn("verified_answer", serialized)
            self.assertIn("guide_evidence", repair_payload)
            self.assertIn("evidence-001", serialized)
            self.assertEqual(
                repair_payload["message1"]["status"],
                "skipped_due_to_docker_failure",
            )
            self.assertTrue(result["final_sample"]["repair_used"])
            self.assertEqual(len(list(Path(raw).rglob("repair.raw.json"))), 1)

    def test_repair_raw_response_is_reused_without_another_model_call(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            repaired = repair_response(
                candidate(), change_summary="Corrected the output layer."
            )
            repair = SequenceLLM("repair", events, repaired)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=repair,
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )
            original = candidate("l1 = input(1, 0)\nl1.output(101, 0)")
            message1 = judge_fail()
            message2 = docker_result(passed=True)

            first, first_artifact = pipeline._repair(
                self.sample(),
                original,
                message1,
                message2,
                sample_dir=root,
                force=False,
            )
            (root / "repair.json").unlink()
            second, _ = pipeline._repair(
                self.sample(),
                original,
                message1,
                message2,
                sample_dir=root,
                force=False,
            )

            self.assertEqual(first, second)
            self.assertEqual(len(repair.calls), 1)
            self.assertEqual(events, ["repair"])
            self.assertEqual(first_artifact["repair_kind"], "correctness")
            self.assertEqual(
                repair.calls[0]["system_prompt"],
                USER_GUIDE_CORRECTNESS_REPAIR_SYSTEM_PROMPT,
            )

    def test_long_cot_repair_applies_small_exact_edits_locally(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate("l1 = input(1, 0)\nl1.output(101, 0)")
            original["cot"] = "A" * 70_000 + " wrong API claim " + "B" * 1000
            response = repair_response(
                candidate(),
                cot_edits=[
                    {"old": " wrong API claim ", "new": " correct API claim "}
                ],
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events, response),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            repaired, artifact = pipeline._repair(
                self.sample(),
                original,
                judge_fail(),
                docker_result(passed=True),
                sample_dir=root,
                force=False,
            )

            self.assertIn(" correct API claim ", repaired["cot"])
            self.assertNotIn(" wrong API claim ", repaired["cot"])
            self.assertGreater(len(repaired["cot"]), 70_000)
            self.assertEqual(artifact["cot_edits"], response["cot_edits"])
            raw_response = json.loads((root / "repair.raw.json").read_text())[
                "response"
            ]
            self.assertNotIn("cot", raw_response)
            self.assertLess(len(json.dumps(raw_response)), 1000)

    def test_cot_edit_old_text_must_be_unique(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate()
            original["cot"] = "duplicate duplicate"
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM(
                    "repair",
                    events,
                    repair_response(
                        original,
                        cot_edits=[{"old": "duplicate", "new": "fixed"}],
                    ),
                ),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            with self.assertRaisesRegex(ContractError, "occur exactly once"):
                pipeline._repair(
                    self.sample(),
                    original,
                    judge_fail(),
                    docker_result(passed=True),
                    sample_dir=root,
                    force=False,
                )

    def test_no_op_cot_edit_is_ignored_when_other_edits_repair_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate()
            original["cot"] = "keep this; wrong API claim"
            response = repair_response(
                original,
                cot_edits=[
                    {"old": "keep this", "new": "keep this"},
                    {"old": "wrong API claim", "new": "correct API claim"},
                ],
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events, response),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            repaired, artifact = pipeline._repair(
                self.sample(),
                original,
                judge_fail(),
                docker_result(passed=True),
                sample_dir=root,
                force=False,
            )

            self.assertEqual(repaired["cot"], "keep this; correct API claim")
            self.assertEqual(artifact["cot_edits"], response["cot_edits"])

    def test_cot_edits_use_disjoint_original_spans(self) -> None:
        for cot, edits in [
            ("aaa", [{"old": "aa", "new": "x"}]),
            ("abcdef", [{"old": "abc", "new": "x"}, {"old": "bcd", "new": "y"}]),
            ("abcdef", [{"old": "abc", "new": "x"}, {"old": "abc", "new": "y"}]),
            ("abcdef", [{"old": "abc", "new": "x"}, {"old": "x", "new": "y"}]),
            ("a\nb", [{"old": "a b", "new": "x"}]),
        ]:
            with self.subTest(cot=cot, edits=edits):
                with self.assertRaises(ContractError):
                    _apply_cot_edits(cot, [{"paragraph_id": "p0001", **e} for e in edits])
        self.assertEqual(
            _apply_cot_edits("abcdef", [
                {"paragraph_id": "p0001", "old": "def", "new": "abc"},
                {"paragraph_id": "p0001", "old": "abc", "new": "longer"},
            ]), "longerabc",
        )
        for prompt in (USER_GUIDE_CORRECTNESS_REPAIR_SYSTEM_PROMPT,
                       USER_GUIDE_GROUNDING_REPAIR_SYSTEM_PROMPT):
            for rule in ("原文精确引用", "唯一定位", "补丁不重叠", "Answer/CoT 分离"):
                self.assertIn(rule, prompt)

    def test_paragraph_ids_scope_exact_edits_without_changing_whitespace(self) -> None:
        cot = "same\r\n \r\nsame\n\nend"
        paragraphs = _cot_paragraphs(cot)
        self.assertEqual("".join(p["text"] for p in paragraphs), cot)
        self.assertEqual(paragraphs, _cot_paragraphs(cot))
        for paragraph in paragraphs:
            self.assertEqual(
                cot[paragraph["start"]:paragraph["start"] + len(paragraph["text"])],
                paragraph["text"],
            )
        self.assertEqual(_apply_cot_edits(cot, [
            {"paragraph_id": "p0002", "old": "same", "new": "fixed"},
        ]), "same\r\n \r\nfixed\n\nend")
        for edit in [
            {"old": "same", "new": "x"},
            {"paragraph_id": "p9999", "old": "same", "new": "x"},
            {"paragraph_id": "p0001", "old": "end", "new": "x"},
            {"paragraph_id": "p0001", "old": "same\r\n \r\nsame", "new": "x"},
            {"paragraph_id": "p0001", "old": "same\n\n", "new": "x"},
        ]:
            with self.subTest(edit=edit), self.assertRaises(ContractError):
                _apply_cot_edits(cot, [edit])
        with self.assertRaises(ContractError):
            _apply_cot_edits("same same\n\nend", [
                {"paragraph_id": "p0001", "old": "same", "new": "x"},
            ])
        self.assertEqual(_apply_cot_edits(cot, []), cot)
        self.assertIn("paragraph_id", USER_GUIDE_REPAIR_SCHEMA["properties"]["cot_edits"]["items"]["required"])

    def test_answer_only_replacement_in_cot_edits_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate("l1.output(101, 0)")
            response = repair_response(
                candidate("l1.output(100, 0)"),
                cot_edits=[
                    {"old": "l1.output(101, 0)", "new": "l1.output(100, 0)"}
                ],
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events, response),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            with self.assertRaisesRegex(ContractError, "Answer-only"):
                pipeline._repair(
                    self.sample(), original, judge_fail(), docker_result(passed=True),
                    sample_dir=root, force=False,
                )

    def test_repair_change_summary_is_bounded_locally(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            response = repair_response(
                candidate("l1.output(100, 0)"),
                change_summary="S" * 200,
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events, response),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            _, artifact = pipeline._repair(
                self.sample(),
                candidate("l1.output(101, 0)"),
                judge_fail(),
                docker_result(passed=True),
                sample_dir=root,
                force=False,
            )

            self.assertEqual(len(artifact["change_summary"]), 160)

    def test_only_unsupported_claims_use_grounding_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate()
            message1 = judge_field_fail("cot")
            message1["issues"][0]["type"] = "unsupported_claim"
            repaired = repair_response(
                original,
                cot_edits=[
                    {
                        "old": original["cot"],
                        "new": "The file reads layer 1/0 and outputs layer 100/0.",
                    }
                ],
                change_summary="Removed the unsupported rationale claim.",
            )
            repair = SequenceLLM("repair", events, repaired)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=repair,
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            _, artifact = pipeline._repair(
                self.sample(),
                original,
                message1,
                docker_result(passed=True),
                sample_dir=root,
                force=False,
            )

            self.assertEqual(artifact["repair_kind"], "grounding")
            self.assertEqual(
                repair.calls[0]["system_prompt"],
                USER_GUIDE_GROUNDING_REPAIR_SYSTEM_PROMPT,
            )
            self.assertEqual(
                set(repair.calls[0]["payload"]),
                {
                    "question",
                    "current_candidate",
                    "cot_paragraphs",
                    "guide_evidence",
                    "message1",
                    "message2",
                },
            )
            raw_artifact = json.loads((root / "repair.raw.json").read_text())
            self.assertEqual(
                artifact["guide_evidence_sha256"],
                raw_artifact["guide_evidence_sha256"],
            )

    def test_grounding_repair_cannot_modify_answer(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = candidate()
            message1 = judge_field_fail("cot")
            message1["issues"][0]["type"] = "unsupported_claim"
            repaired = repair_response(
                candidate("l1 = input(2, 0)\nl1.output(100, 0)"),
                change_summary="Removed an unsupported CoT claim.",
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events, repaired),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            with self.assertRaisesRegex(
                ContractError, "Grounding repair must not change Answer"
            ):
                pipeline._repair(
                    self.sample(),
                    original,
                    message1,
                    docker_result(passed=True),
                    sample_dir=root,
                    force=False,
                )

    def test_repair_requires_non_empty_guide_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            sample = self.sample()
            sample.evidence = {"citations": []}
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            with self.assertRaisesRegex(
                ContractError, "requires non-empty guide_evidence"
            ):
                pipeline._repair(
                    sample,
                    candidate(),
                    judge_fail(),
                    docker_result(passed=True),
                    sample_dir=Path(raw),
                    force=False,
                )

    def test_answer_level_unsupported_claim_is_rejected_without_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            unsupported = judge_fail()
            unsupported["issues"][0]["type"] = "unsupported_claim"
            repair = SequenceLLM("repair", events)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM(
                    "generation",
                    events,
                    native_generation("l1 = input(1, 0)\nl1.output(101, 0)"),
                ),
                judge_llm=SequenceLLM("judge", events, unsupported),
                repair_llm=repair,
                validation_runner=SequenceRunner(
                    events, docker_result(passed=True)
                ),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "rejected")
            self.assertIn(
                "cannot manufacture missing guide evidence", result["reason"]
            )
            self.assertEqual(events, ["generation", "docker", "judge"])
            self.assertEqual(repair.calls, [])

    def test_failed_final_sol_is_rejected_without_second_repair(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            generation = SequenceLLM(
                "generation",
                events,
                native_generation("l1 = input(1, 0)\nl1.output(101, 0)"),
            )
            judge = SequenceLLM(
                "judge",
                events,
                judge_fail(),
                judge_fail("output(102, 0)", post_repair=True),
            )
            repair = SequenceLLM(
                "repair",
                events,
                repair_response(
                    candidate("l1 = input(1, 0)\nl1.output(102, 0)"),
                    change_summary="Attempted to align the output layer.",
                ),
            )
            runner = SequenceRunner(
                events,
                docker_result(passed=True),
                docker_result(passed=True),
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=runner,  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "rejected")
            self.assertEqual(len(result["attempts"]), 2)
            self.assertEqual(len(repair.calls), 1)
            self.assertEqual(
                events,
                ["generation", "docker", "judge", "repair", "docker", "judge"],
            )
            post_repair_payload = judge.calls[1]["payload"]
            self.assertEqual(
                set(post_repair_payload),
                {
                    "question",
                    "candidate",
                    "guide_evidence",
                    "message2",
                    "original_candidate",
                    "repair_length_stats",
                },
            )
            self.assertNotIn("previous_messages", post_repair_payload)
            self.assertIn(
                "output(101, 0)",
                post_repair_payload["original_candidate"]["answer"]["files"][0][
                    "content"
                ],
            )
            self.assertIn(
                "output(102, 0)",
                post_repair_payload["candidate"]["answer"]["files"][0]["content"],
            )
            self.assertEqual(
                post_repair_payload["repair_length_stats"]["cot"][
                    "max_char_drift_percent"
                ],
                30.0,
            )
            self.assertTrue(post_repair_payload["message2"]["passed"])

    def test_retry_infrastructure_resumes_only_missing_post_repair_sol(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            events: list[str] = []
            original = native_generation("l1 = input(1, 0)\nl1.output(101, 0)")
            repaired = repair_response(
                candidate(),
                change_summary="Corrected the requested output layer.",
            )
            first_pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events, original),
                judge_llm=SequenceLLM(
                    "judge", events, judge_fail(), RuntimeError("temporary 502")
                ),
                repair_llm=SequenceLLM("repair", events, repaired),
                validation_runner=SequenceRunner(
                    events, docker_result(passed=True), docker_result(passed=True)
                ),  # type: ignore[arg-type]
            )

            first = first_pipeline.run_sample(self.sample())

            self.assertEqual(first["status"], "infrastructure_failed")
            self.assertIn("temporary 502", first["reason"])
            self.assertEqual(
                events,
                ["generation", "docker", "judge", "repair", "docker", "judge"],
            )

            events.clear()
            resumed_pipeline = UserGuideKLayoutPipeline(
                pipeline_config(root),
                generation_llm=SequenceLLM("generation", events),
                judge_llm=SequenceLLM("judge", events, judge_pass(post_repair=True)),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(events),  # type: ignore[arg-type]
            )

            resumed = resumed_pipeline.run_sample(
                self.sample(), retry_infrastructure=True
            )

            self.assertEqual(resumed["status"], "accepted")
            self.assertEqual(events, ["judge"])
            self.assertEqual(len(resumed["attempts"]), 2)

    def test_retry_infrastructure_keeps_cached_non_infrastructure_result(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=SequenceLLM(
                    "generation", events, native_generation()
                ),
                judge_llm=SequenceLLM("judge", events, judge_pass()),
                repair_llm=SequenceLLM("repair", events),
                validation_runner=SequenceRunner(
                    events, docker_result(passed=True)
                ),  # type: ignore[arg-type]
            )
            accepted = pipeline.run_sample(self.sample())
            events.clear()

            cached = pipeline.run_sample(
                self.sample(), retry_infrastructure=True
            )

            self.assertEqual(cached, accepted)
            self.assertEqual(events, [])

    def test_failed_post_repair_docker_discards_without_final_sol(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            generation = SequenceLLM(
                "generation",
                events,
                native_generation("l1 = input(1, 0)\nl1.output(101, 0)"),
            )
            judge = SequenceLLM("judge", events, judge_fail())
            repair = SequenceLLM(
                "repair",
                events,
                repair_response(
                    candidate("still invalid"),
                    change_summary="Attempted one correction.",
                ),
            )
            runner = SequenceRunner(
                events,
                docker_result(passed=True),
                docker_result(passed=False),
            )
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=runner,  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "rejected")
            self.assertEqual(
                events, ["generation", "docker", "judge", "repair", "docker"]
            )
            self.assertEqual(len(repair.calls), 1)
            self.assertEqual(len(judge.calls), 1)

    def test_docker_infrastructure_failure_never_calls_repair_or_sol(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            infra = docker_result(passed=False)
            infra["failure"] = {
                "domain": "environment",
                "type": "validator_image_unavailable",
                "summary": "The KLayout image is missing.",
                "evidence": ["image missing"],
                "recommended_route": "infrastructure_blocked",
            }
            infra["summary"] = "The KLayout image is missing."
            infra["infrastructure_failure"] = True
            infra["repairable"] = False
            generation = SequenceLLM("generation", events, native_generation())
            judge = SequenceLLM("judge", events)
            repair = SequenceLLM("repair", events)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=SequenceRunner(events, infra),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(self.sample())

            self.assertEqual(result["status"], "infrastructure_failed")
            self.assertEqual(events, ["generation", "docker"])
            self.assertEqual(len(judge.calls), 0)
            self.assertEqual(len(repair.calls), 0)

    def test_question_declared_missing_dependency_is_infrastructure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            record = source_record()
            record["qa"]["question"] = (
                "The shared library already exists at rules/shared.rb relative to "
                "solution.drc. Load it from the single runset."
            )
            sample = normalize_blueprint_record(
                record, input_path=Path("input.jsonl"), line_number=1
            )
            missing = docker_result(passed=False)
            missing["failure"]["evidence"] = [
                "ERROR: LoadError: cannot load such file -- rules/shared.rb"
            ]
            generation = SequenceLLM("generation", events, native_generation())
            judge = SequenceLLM("judge", events)
            repair = SequenceLLM("repair", events)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=SequenceRunner(events, missing),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(sample)

            self.assertEqual(result["status"], "infrastructure_failed")
            self.assertEqual(events, ["generation", "docker"])
            message2 = result["attempts"][0]["message2"]
            self.assertTrue(message2["infrastructure_failure"])
            self.assertFalse(message2["repairable"])
            self.assertEqual(
                message2["failure"]["type"],
                "question_declared_dependency_missing",
            )

    def test_question_declared_scope_binding_is_infrastructure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            events: list[str] = []
            record = source_record()
            record["qa"]["question"] = (
                "A polygon expression named `poly` is already available in scope. "
                "Deliver extract_edges.rb containing contour_edges = poly.edges."
            )
            sample = normalize_blueprint_record(
                record, input_path=Path("input.jsonl"), line_number=1
            )
            missing = docker_result(passed=False)
            missing["failure"]["evidence"] = [
                "ERROR: NameError: undefined local variable or method `poly' for main:Object"
            ]
            generation = SequenceLLM(
                "generation",
                events,
                {
                    "reasoning_content": "Use the receiver method on the supplied polygon layer.",
                    "answer_content": "contour_edges = poly.edges",
                },
            )
            judge = SequenceLLM("judge", events)
            repair = SequenceLLM("repair", events)
            pipeline = UserGuideKLayoutPipeline(
                pipeline_config(Path(raw)),
                generation_llm=generation,
                judge_llm=judge,
                repair_llm=repair,
                validation_runner=SequenceRunner(events, missing),  # type: ignore[arg-type]
            )

            result = pipeline.run_sample(sample)

            self.assertEqual(result["status"], "infrastructure_failed")
            self.assertEqual(events, ["generation", "docker"])
            message2 = result["attempts"][0]["message2"]
            self.assertTrue(message2["infrastructure_failure"])
            self.assertFalse(message2["repairable"])
            self.assertEqual(
                message2["failure"]["type"],
                "question_declared_runtime_binding_missing",
            )

    def test_software_validation_cli_result_is_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            script = root / "software-validate"
            script.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = --list ]; then echo klayout-runset; exit 0; fi\n"
                "printf '%s\\n' '{\"schema\":\"zhiman.eval/software-validation-result/1.2\",\"status\":\"succeeded\",\"exit_code\":0,\"errors\":[],\"failure\":null}'\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            runner = SoftwareValidationRunner(
                {
                    "mode": "cli",
                    "command": str(script),
                    "software": "klayout-runset",
                    "timeout_seconds": 10,
                }
            )
            self.assertEqual(runner.preflight()["software"], "klayout-runset")
            result = runner.verify(
                candidate(),
                attempt_dir=root / "attempt",
                candidate_sha256="a" * 64,
            )
            self.assertTrue(result["passed"])
            self.assertTrue((root / "attempt/candidate/solution.drc").is_file())

    def test_cli_mock_end_to_end_accepts_blueprint_input(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            config = root / "config.json"
            input_path = root / "input.jsonl"
            output = root / "output"
            config.write_text(
                json.dumps(
                    {
                        "providers": {
                            "generation": {"protocol": "mock"},
                            "judge": {"protocol": "mock"},
                            "repair": {"protocol": "mock"},
                        },
                        "software_validation": {
                            "mode": "mock",
                            "mock_passed": True,
                        },
                        "max_repair_attempts": 1,
                        "verification_scope": "answer_and_cot",
                        "output_dir": str(output),
                        "workers": 1,
                    }
                ),
                encoding="utf-8",
            )
            input_path.write_text(json.dumps(source_record()) + "\n", encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(
                    [
                        "run-user-guide-pipeline",
                        "--config",
                        str(config),
                        "--input",
                        str(input_path),
                        "--allow-mock",
                    ]
                )
            self.assertEqual(code, 0, stderr.getvalue())
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["status_counts"], {"accepted": 1})
            final_rows = [
                json.loads(line)
                for line in (output / "final_samples.jsonl").read_text().splitlines()
            ]
            self.assertEqual(len(final_rows), 1)
            self.assertEqual(final_rows[0]["sample_id"], "task-000005-qa")


if __name__ == "__main__":
    unittest.main()
