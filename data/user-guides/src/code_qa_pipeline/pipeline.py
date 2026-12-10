from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from jsonschema import Draft202012Validator

from .adapters import normalize_record
from .contracts import ContractError, validate_contract
from .execution import ExecutionVerifier, create_execution_verifier
from .llm import LLMError, StructuredLLM, create_llm
from .models import (
    AttemptRecord,
    Issue,
    PipelineConfig,
    QASample,
    SampleResult,
    VerificationResult,
)
from .prompts import (
    COT_SCHEMA,
    COT_SYSTEM_PROMPT,
    REPAIR_SCHEMA,
    REPAIR_SYSTEM_PROMPT,
    VERIFY_SCHEMA,
    VERIFY_SYSTEM_PROMPT,
)
from .semantic import cot_payload, generate_cot, verify_semantics
from .utils import (
    atomic_write_json,
    atomic_write_jsonl,
    fingerprint,
    iter_jsonl,
    read_json,
    safe_name,
)


PIPELINE_POLICY_VERSION = "code_qa_finalizer_v1"
INFRASTRUCTURE_FAILURES = {
    "docker_unavailable",
    "image_missing",
    "checkout_failure",
    "timeout_infra",
}
NON_REPAIRABLE_FAILURES = {
    "question_invalid",
    "answer_leakage",
    "context_insufficient",
    "policy_violation",
}


class RepairPolicyError(ContractError):
    pass


ExecutionFactory = Callable[[dict[str, Any]], ExecutionVerifier]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _inline_validate(name: str, schema: dict[str, Any], value: Any) -> None:
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ContractError(f"{name} violation at {location}: {error.message}")


def _stage_error(stage: str, exc: BaseException) -> VerificationResult:
    result = VerificationResult(
        stage=stage,  # type: ignore[arg-type]
        passed=False,
        summary=f"{stage} could not complete: {type(exc).__name__}: {exc}",
        failure_class="unknown",
        issues=[
            Issue(
                code="stage_execution_error",
                message=f"{type(exc).__name__}: {exc}",
                severity="error",
                evidence=[],
                repair_target=["environment"],
                retryable=True,
            )
        ],
        details={"stage_error": True, "error_type": type(exc).__name__},
        cached=False,
    )
    validate_contract("verification_result", result.to_dict())
    return result


class CodeQAPipeline:
    def __init__(
        self,
        config: PipelineConfig,
        *,
        cot_llm: StructuredLLM | None = None,
        judge_llm: StructuredLLM | None = None,
        repair_llm: StructuredLLM | None = None,
        execution_factory: ExecutionFactory = create_execution_verifier,
    ) -> None:
        self.config = config
        self.cot_llm = cot_llm or create_llm(config.cot_provider, role="cot")
        self.judge_llm = judge_llm or create_llm(config.judge_provider, role="judge")
        self.repair_llm = repair_llm or create_llm(config.repair_provider, role="repair")
        self.execution_factory = execution_factory
        self.config.output_dir.mkdir(parents=True, exist_ok=True)
        self.policy_fingerprint = fingerprint(
            {
                "policy_version": PIPELINE_POLICY_VERSION,
                "config": config.fingerprint_payload(),
                "prompts": {
                    "cot": COT_SYSTEM_PROMPT,
                    "verify": VERIFY_SYSTEM_PROMPT,
                    "repair": REPAIR_SYSTEM_PROMPT,
                },
                "schemas": {
                    "cot": COT_SCHEMA,
                    "verify": VERIFY_SCHEMA,
                    "repair": REPAIR_SCHEMA,
                },
            }
        )

    def _sample_dir(self, sample: QASample, input_fingerprint: str) -> Path:
        return (
            self.config.output_dir
            / ".work"
            / safe_name(sample.id)
            / input_fingerprint[:16]
            / self.policy_fingerprint[:16]
        )

    def _load_cached_result(
        self,
        path: Path,
        *,
        input_fingerprint: str,
    ) -> SampleResult | None:
        if not path.is_file():
            return None
        try:
            result = SampleResult.from_dict(read_json(path))
            if (
                result.input_fingerprint != input_fingerprint
                or result.config_fingerprint != self.policy_fingerprint
            ):
                return None
            for attempt in result.attempts:
                validate_contract(
                    "verification_result", attempt.llm_verification.to_dict()
                )
                validate_contract(
                    "verification_result", attempt.execution_verification.to_dict()
                )
            if result.status == "accepted":
                validate_contract("final_sample", result.sample)
            else:
                validate_contract("retained_qa", result.sample)
            return result
        except (ContractError, KeyError, TypeError, ValueError):
            return None

    def _ensure_cot(
        self,
        sample: QASample,
        *,
        sample_dir: Path,
    ) -> dict[str, Any]:
        payload = cot_payload(sample)
        source = "input" if sample.cot else "model"
        stage_key = fingerprint(
            {
                "stage": "cot",
                "source": source,
                "payload": payload,
                "input_cot": sample.cot,
                "provider": asdict(self.config.cot_provider),
                "prompt": COT_SYSTEM_PROMPT,
                "schema": COT_SCHEMA,
            }
        )
        path = sample_dir / "cot.json"
        if path.is_file():
            try:
                cached = read_json(path)
                if (
                    cached.get("stage_key") == stage_key
                    and isinstance(cached.get("cot"), str)
                    and cached["cot"].strip()
                ):
                    sample.cot = cached["cot"]
                    cached["cached"] = True
                    return cached
            except (OSError, ValueError):
                pass

        if not sample.cot:
            sample.cot = generate_cot(sample, self.cot_llm)
        stage = {
            "stage": "cot",
            "stage_key": stage_key,
            "source": source,
            "cot": sample.cot,
            "payload_sha256": fingerprint(payload),
            "output_sha256": fingerprint({"cot": sample.cot}),
            "provider": asdict(self.config.cot_provider),
            "created_at_utc": _utc_now(),
            "cached": False,
        }
        atomic_write_json(path, stage)
        return stage

    def _verify_once(
        self,
        sample: QASample,
        *,
        execution_cache: dict[str, VerificationResult],
    ) -> tuple[VerificationResult, VerificationResult]:
        execution_key = fingerprint(
            {"answer": sample.answer, "validation": sample.validator}
        )

        def run_semantic() -> VerificationResult:
            try:
                result = verify_semantics(sample, self.judge_llm)
                result.details["input_sha256"] = fingerprint(
                    {
                        "sample_id": sample.id,
                        "repo": sample.repo,
                        "task_type": sample.task_type,
                        "question": sample.question,
                        "answer": sample.answer,
                        "cot": sample.cot,
                        "seed_context": sample.seed_context,
                    }
                )
                result.details["response_sha256"] = fingerprint(
                    {
                        "passed": result.passed,
                        "summary": result.summary,
                        "failure_class": result.failure_class,
                        "issues": [asdict(issue) for issue in result.issues],
                    }
                )
                return result
            except Exception as exc:
                return _stage_error("llm_verify", exc)

        def run_execution() -> VerificationResult:
            cached = execution_cache.get(execution_key)
            if (
                cached is not None
                and cached.passed
                and self.config.repair.reuse_execution_if_answer_unchanged
            ):
                value = VerificationResult.from_dict(cached.to_dict())
                value.cached = True
                return value
            try:
                result = self.execution_factory(sample.validator).verify(sample)
            except Exception as exc:
                return _stage_error("execution_verify", exc)
            result.details["input_sha256"] = execution_key
            result.details["response_sha256"] = fingerprint(
                {
                    "passed": result.passed,
                    "summary": result.summary,
                    "failure_class": result.failure_class,
                    "issues": [asdict(issue) for issue in result.issues],
                    "command_receipts": result.details.get("commands", []),
                }
            )
            if result.passed:
                execution_cache[execution_key] = result
            return result

        with ThreadPoolExecutor(max_workers=2) as executor:
            semantic_future = executor.submit(run_semantic)
            execution_future = executor.submit(run_execution)
            semantic = semantic_future.result()
            execution = execution_future.result()
        return semantic, execution

    @staticmethod
    def _is_infrastructure_failure(result: VerificationResult) -> bool:
        return bool(result.details.get("stage_error")) or result.failure_class in {
            *INFRASTRUCTURE_FAILURES,
            "unknown",
        }

    def _repairable(
        self,
        semantic: VerificationResult,
        execution: VerificationResult,
    ) -> tuple[bool, str]:
        failed = [item for item in (semantic, execution) if not item.passed]
        for result in failed:
            if result.failure_class in NON_REPAIRABLE_FAILURES:
                return False, f"non-repairable failure: {result.failure_class}"
            error_issues = [issue for issue in result.issues if issue.severity == "error"]
            if not error_issues:
                return False, f"{result.stage} has no actionable error issue"
            for issue in error_issues:
                if not issue.retryable:
                    return False, f"non-retryable issue: {issue.code}"
                targets = set(issue.repair_target)
                if "context" in targets or "environment" in targets:
                    return False, f"issue requires non-model repair: {issue.code}"
                if "question" in targets and not self.config.repair.allow_question_edits:
                    return False, f"question edit is forbidden: {issue.code}"
                if "answer" in targets and not self.config.repair.allow_answer_edits:
                    return False, f"answer edit is forbidden: {issue.code}"
                if "cot" in targets and not self.config.repair.allow_cot_edits:
                    return False, f"cot edit is forbidden: {issue.code}"
        return True, "repairable"

    def _repair_payload(
        self,
        sample: QASample,
        semantic: VerificationResult,
        execution: VerificationResult,
    ) -> dict[str, Any]:
        return {
            "sample": {
                "sample_id": sample.id,
                "repo": sample.repo,
                "task_type": sample.task_type,
                "question": sample.question,
                "answer": sample.answer,
                "cot": sample.cot,
                "seed_context": sample.seed_context,
            },
            "message1": semantic.to_dict(),
            "message2": execution.to_dict(),
            "edit_policy": {
                "allow_question_edits": self.config.repair.allow_question_edits,
                "allow_answer_edits": self.config.repair.allow_answer_edits,
                "allow_cot_edits": self.config.repair.allow_cot_edits,
                "immutable_fields": [
                    "repo",
                    "seed_context",
                    "validation",
                    "held_out_tests",
                    "provenance",
                ],
            },
        }

    def _apply_repair(
        self,
        sample: QASample,
        semantic: VerificationResult,
        execution: VerificationResult,
    ) -> dict[str, Any]:
        payload = self._repair_payload(sample, semantic, execution)
        parsed = self.repair_llm.complete_json(
            system_prompt=REPAIR_SYSTEM_PROMPT,
            payload=payload,
            schema_name="code_qa_repair_v1",
            schema=REPAIR_SCHEMA,
        )
        _inline_validate("repair response", REPAIR_SCHEMA, parsed)
        validate_contract("repair_result", parsed)

        if parsed["question"] is not None and not self.config.repair.allow_question_edits:
            raise RepairPolicyError("Repair model attempted a forbidden question edit")
        if parsed["answer"] is not None and not self.config.repair.allow_answer_edits:
            raise RepairPolicyError("Repair model attempted a forbidden answer edit")
        if parsed["cot"] is not None and not self.config.repair.allow_cot_edits:
            raise RepairPolicyError("Repair model attempted a forbidden CoT edit")

        before = {
            "question": sample.question,
            "answer": copy.deepcopy(sample.answer),
            "cot": sample.cot,
        }
        changed: list[str] = []
        if parsed["question"] is not None and parsed["question"] != sample.question:
            sample.question = parsed["question"].strip()
            changed.append("question")
        if parsed["answer"] is not None and parsed["answer"] != sample.answer:
            if not isinstance(parsed["answer"], dict):
                raise ContractError("Repair answer must be an object")
            sample.answer = copy.deepcopy(parsed["answer"])
            changed.append("answer")
        if parsed["cot"] is not None and parsed["cot"].strip() != (sample.cot or ""):
            sample.cot = parsed["cot"].strip()
            changed.append("cot")

        if not changed:
            raise RepairPolicyError("Repair made no progress")
        if "answer" in changed and "cot" not in changed:
            raise RepairPolicyError("An answer edit must include an aligned CoT edit")
        validate_contract("retained_qa", sample.to_contract())
        return {
            "response": parsed,
            "changed_fields": changed,
            "before_sha256": fingerprint(before),
            "after_sha256": fingerprint(
                {"question": sample.question, "answer": sample.answer, "cot": sample.cot}
            ),
            "input_sha256": fingerprint(payload),
            "response_sha256": fingerprint(parsed),
        }

    def _accepted_result(
        self,
        sample: QASample,
        attempts: list[AttemptRecord],
        *,
        input_fingerprint: str,
    ) -> SampleResult:
        last = attempts[-1]
        final_sample = {
            "schema_version": "code-qa-final-v1",
            "sample_id": sample.id,
            "repo": sample.repo,
            "source_event_id": sample.source_event_id,
            "task_type": sample.task_type,
            "question": sample.question,
            "answer": sample.answer,
            "cot": sample.cot,
            "seed_context": sample.seed_context,
            "provenance": sample.provenance,
            "verification": {
                "semantic": last.llm_verification.to_dict(),
                "execution": last.execution_verification.to_dict(),
            },
            "attempt_count": len(attempts),
            "metadata": {
                **sample.metadata,
                "pipeline_policy_version": PIPELINE_POLICY_VERSION,
                "pipeline_policy_sha256": self.policy_fingerprint,
            },
        }
        validate_contract("final_sample", final_sample)
        return SampleResult(
            id=sample.id,
            status="accepted",
            sample=final_sample,
            attempts=attempts,
            input_fingerprint=input_fingerprint,
            config_fingerprint=self.policy_fingerprint,
        )

    def _terminal_result(
        self,
        sample: QASample,
        attempts: list[AttemptRecord],
        *,
        input_fingerprint: str,
        status: str,
        reason: str,
    ) -> SampleResult:
        validate_contract("retained_qa", sample.to_contract())
        return SampleResult(
            id=sample.id,
            status=status,  # type: ignore[arg-type]
            sample=sample.to_contract(),
            attempts=attempts,
            input_fingerprint=input_fingerprint,
            config_fingerprint=self.policy_fingerprint,
            rejection_reason=reason,
        )

    def run_sample(self, sample: QASample, *, force: bool = False) -> SampleResult:
        validate_contract("retained_qa", sample.to_contract())
        input_fingerprint = fingerprint(sample.to_contract())
        sample_dir = self._sample_dir(sample, input_fingerprint)
        result_path = sample_dir / "result.json"
        if not force:
            cached = self._load_cached_result(
                result_path,
                input_fingerprint=input_fingerprint,
            )
            if cached is not None:
                return cached

        sample_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(sample_dir / "input.json", sample.to_contract())
        try:
            self._ensure_cot(sample, sample_dir=sample_dir)
        except Exception as exc:
            result = self._terminal_result(
                sample,
                [],
                input_fingerprint=input_fingerprint,
                status="infrastructure_failed",
                reason=f"CoT stage failed: {type(exc).__name__}: {exc}",
            )
            atomic_write_json(result_path, result.to_dict())
            return result

        attempts: list[AttemptRecord] = []
        execution_cache: dict[str, VerificationResult] = {}
        for attempt_index in range(self.config.repair.max_attempts + 1):
            semantic, execution = self._verify_once(
                sample,
                execution_cache=execution_cache,
            )
            attempt = AttemptRecord(
                attempt=attempt_index,
                sample=sample.to_contract(),
                llm_verification=semantic,
                execution_verification=execution,
                passed=semantic.passed and execution.passed,
            )
            attempts.append(attempt)
            attempt_path = sample_dir / f"attempt-{attempt_index:03d}.json"
            atomic_write_json(attempt_path, attempt.to_dict())

            if attempt.passed:
                result = self._accepted_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                )
                atomic_write_json(result_path, result.to_dict())
                return result

            if self._is_infrastructure_failure(semantic) or self._is_infrastructure_failure(
                execution
            ):
                result = self._terminal_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                    status="infrastructure_failed",
                    reason="A semantic or execution stage encountered infrastructure failure.",
                )
                atomic_write_json(result_path, result.to_dict())
                return result

            repairable, reason = self._repairable(semantic, execution)
            if not repairable:
                result = self._terminal_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                    status="rejected",
                    reason=reason,
                )
                atomic_write_json(result_path, result.to_dict())
                return result
            if attempt_index >= self.config.repair.max_attempts:
                result = self._terminal_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                    status="rejected",
                    reason=(
                        f"Exceeded {self.config.repair.max_attempts} repair attempt(s)"
                    ),
                )
                atomic_write_json(result_path, result.to_dict())
                return result

            try:
                repair = self._apply_repair(sample, semantic, execution)
                attempt.repair = repair
                atomic_write_json(attempt_path, attempt.to_dict())
            except RepairPolicyError as exc:
                attempt.repair = {
                    "status": "policy_rejected",
                    "error": f"{type(exc).__name__}: {exc}",
                }
                atomic_write_json(attempt_path, attempt.to_dict())
                result = self._terminal_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                    status="rejected",
                    reason=f"Repair policy violation: {exc}",
                )
                atomic_write_json(result_path, result.to_dict())
                return result
            except Exception as exc:
                attempt.repair = {
                    "status": "stage_failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
                atomic_write_json(attempt_path, attempt.to_dict())
                result = self._terminal_result(
                    sample,
                    attempts,
                    input_fingerprint=input_fingerprint,
                    status="infrastructure_failed",
                    reason=f"Repair stage failed: {type(exc).__name__}: {exc}",
                )
                atomic_write_json(result_path, result.to_dict())
                return result

        raise AssertionError("repair loop terminated without a result")

    def run_file(
        self,
        input_path: Path,
        *,
        limit: int | None = None,
        force: bool = False,
    ) -> list[SampleResult]:
        input_path = input_path.resolve()
        rows = list(iter_jsonl(input_path))
        if limit is not None:
            if limit < 1:
                raise ValueError("limit must be positive")
            rows = rows[:limit]
        samples: list[QASample] = []
        ids: set[str] = set()
        for line_number, record in rows:
            sample = normalize_record(
                record,
                config=self.config,
                input_path=input_path,
                line_number=line_number,
            )
            validate_contract("retained_qa", sample.to_contract())
            if sample.id in ids:
                raise ValueError(f"Duplicate sample id {sample.id!r} in {input_path}")
            ids.add(sample.id)
            samples.append(sample)

        input_sha256 = hashlib.sha256(input_path.read_bytes()).hexdigest()
        manifest = {
            "pipeline_policy_version": PIPELINE_POLICY_VERSION,
            "pipeline_policy_sha256": self.policy_fingerprint,
            "created_at_utc": _utc_now(),
            "input_path": str(input_path),
            "input_sha256": input_sha256,
            "selected_count": len(samples),
            "workers": self.config.workers,
            "config": self.config.fingerprint_payload(),
        }
        atomic_write_json(self.config.output_dir / "run_manifest.json", manifest)

        indexed: dict[int, SampleResult] = {}
        if self.config.workers == 1:
            for index, sample in enumerate(samples):
                indexed[index] = self.run_sample(sample, force=force)
        else:
            with ThreadPoolExecutor(max_workers=self.config.workers) as executor:
                futures = {
                    executor.submit(self.run_sample, sample, force=force): index
                    for index, sample in enumerate(samples)
                }
                for future in as_completed(futures):
                    indexed[futures[future]] = future.result()
        results = [indexed[index] for index in range(len(samples))]

        accepted = [item.sample for item in results if item.status == "accepted"]
        rejected = [item.to_dict() for item in results if item.status == "rejected"]
        infrastructure = [
            item.to_dict() for item in results if item.status == "infrastructure_failed"
        ]
        atomic_write_jsonl(self.config.output_dir / "final_samples.jsonl", accepted)
        atomic_write_jsonl(self.config.output_dir / "rejected_samples.jsonl", rejected)
        atomic_write_jsonl(
            self.config.output_dir / "infrastructure_failures.jsonl",
            infrastructure,
        )
        counts = Counter(item.status for item in results)
        summary = {
            "pipeline_policy_version": PIPELINE_POLICY_VERSION,
            "pipeline_policy_sha256": self.policy_fingerprint,
            "completed_at_utc": _utc_now(),
            "input_count": len(results),
            "status_counts": dict(sorted(counts.items())),
            "total_verification_attempts": sum(len(item.attempts) for item in results),
            "accepted_output": str(
                (self.config.output_dir / "final_samples.jsonl").resolve()
            ),
        }
        atomic_write_json(self.config.output_dir / "run_summary.json", summary)
        return results
