from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal


JSON = dict[str, Any]


@dataclass(slots=True)
class Issue:
    code: str
    message: str
    severity: Literal["info", "warning", "error"] = "error"
    evidence: list[str] = field(default_factory=list)
    repair_target: list[str] = field(default_factory=list)
    retryable: bool = False

    @classmethod
    def from_dict(cls, value: JSON) -> "Issue":
        return cls(
            code=str(value.get("code", "unspecified")),
            message=str(value.get("message", "")),
            severity=str(value.get("severity", "error")),  # type: ignore[arg-type]
            evidence=[str(item) for item in value.get("evidence", [])],
            repair_target=[str(item) for item in value.get("repair_target", [])],
            retryable=bool(value.get("retryable", False)),
        )


@dataclass(slots=True)
class VerificationResult:
    stage: Literal["llm_verify", "execution_verify"]
    passed: bool
    summary: str
    failure_class: str | None = None
    issues: list[Issue] = field(default_factory=list)
    details: JSON = field(default_factory=dict)
    cached: bool = False

    @classmethod
    def from_dict(cls, value: JSON) -> "VerificationResult":
        return cls(
            stage=str(value["stage"]),  # type: ignore[arg-type]
            passed=bool(value["passed"]),
            summary=str(value.get("summary", "")),
            failure_class=(
                str(value["failure_class"])
                if value.get("failure_class") is not None
                else None
            ),
            issues=[Issue.from_dict(item) for item in value.get("issues", [])],
            details=dict(value.get("details", {})),
            cached=bool(value.get("cached", False)),
        )

    def to_dict(self) -> JSON:
        return asdict(self)


@dataclass(slots=True)
class QASample:
    id: str
    repo: str
    question: str
    answer: JSON
    seed_context: JSON
    validator: JSON
    task_type: str = "unknown"
    source_event_id: str | None = None
    cot: str | None = None
    metadata: JSON = field(default_factory=dict)
    provenance: JSON = field(default_factory=dict)
    upstream_validation: JSON = field(default_factory=dict)
    source_record: JSON = field(default_factory=dict)

    def to_payload(self) -> JSON:
        return {
            "id": self.id,
            "repo": self.repo,
            "source_event_id": self.source_event_id,
            "task_type": self.task_type,
            "question": self.question,
            "answer": self.answer,
            "cot": self.cot,
            "seed_context": self.seed_context,
            "validator": self.validator,
            "metadata": self.metadata,
            "provenance": self.provenance,
            "upstream_validation": self.upstream_validation,
        }

    def to_contract(self) -> JSON:
        return {
            "schema_version": "code-qa-retained-v1",
            "sample_id": self.id,
            "repo": self.repo,
            "source_event_id": self.source_event_id,
            "task_type": self.task_type,
            "question": self.question,
            "answer": self.answer,
            "seed_context": self.seed_context,
            "validation": self.validator,
            "provenance": self.provenance,
            "upstream_validation": self.upstream_validation,
            "metadata": self.metadata,
            "cot": self.cot,
        }


@dataclass(slots=True)
class AttemptRecord:
    attempt: int
    sample: JSON
    llm_verification: VerificationResult
    execution_verification: VerificationResult
    passed: bool
    repair: JSON | None = None

    def to_dict(self) -> JSON:
        return {
            "attempt": self.attempt,
            "sample": self.sample,
            "llm_verification": self.llm_verification.to_dict(),
            "execution_verification": self.execution_verification.to_dict(),
            "passed": self.passed,
            "repair": self.repair,
        }


@dataclass(slots=True)
class SampleResult:
    id: str
    status: Literal["accepted", "rejected", "infrastructure_failed"]
    sample: JSON
    attempts: list[AttemptRecord]
    input_fingerprint: str
    config_fingerprint: str
    rejection_reason: str | None = None

    def to_dict(self) -> JSON:
        return {
            "id": self.id,
            "status": self.status,
            "sample": self.sample,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "input_fingerprint": self.input_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "rejection_reason": self.rejection_reason,
        }

    @classmethod
    def from_dict(cls, value: JSON) -> "SampleResult":
        attempts = []
        for item in value.get("attempts", []):
            attempts.append(
                AttemptRecord(
                    attempt=int(item["attempt"]),
                    sample=dict(item["sample"]),
                    llm_verification=VerificationResult.from_dict(item["llm_verification"]),
                    execution_verification=VerificationResult.from_dict(
                        item["execution_verification"]
                    ),
                    passed=bool(item["passed"]),
                    repair=item.get("repair"),
                )
            )
        return cls(
            id=str(value["id"]),
            status=str(value["status"]),  # type: ignore[arg-type]
            sample=dict(value["sample"]),
            attempts=attempts,
            input_fingerprint=str(value["input_fingerprint"]),
            config_fingerprint=str(value["config_fingerprint"]),
            rejection_reason=value.get("rejection_reason"),
        )


@dataclass(slots=True)
class ProviderConfig:
    protocol: Literal["chat_completions", "responses", "mock"]
    base_url: str = ""
    model: str = ""
    api_key_env: str | None = None
    timeout_seconds: int = 120
    max_retries: int = 3
    temperature: float = 0.0
    response_format: Literal["json_schema", "json_object"] = "json_schema"
    accepted_models: list[str] = field(default_factory=list)
    max_completion_tokens: int | None = None
    reasoning_effort: Literal["low", "medium", "high", "max"] | None = None
    user_agent: str | None = None

    @classmethod
    def from_dict(cls, value: JSON) -> "ProviderConfig":
        return cls(
            protocol=str(value.get("protocol", "mock")),  # type: ignore[arg-type]
            base_url=str(value.get("base_url", "")),
            model=str(value.get("model", "")),
            api_key_env=value.get("api_key_env"),
            timeout_seconds=int(value.get("timeout_seconds", 120)),
            max_retries=int(value.get("max_retries", 3)),
            temperature=float(value.get("temperature", 0.0)),
            response_format=str(value.get("response_format", "json_schema")),  # type: ignore[arg-type]
            accepted_models=[str(item) for item in value.get("accepted_models", [])],
            max_completion_tokens=(
                int(value["max_completion_tokens"])
                if value.get("max_completion_tokens") is not None
                else None
            ),
            reasoning_effort=(
                str(value["reasoning_effort"])  # type: ignore[arg-type]
                if value.get("reasoning_effort") is not None
                else None
            ),
            user_agent=(
                str(value["user_agent"])
                if value.get("user_agent") is not None
                else None
            ),
        )


@dataclass(slots=True)
class RepairConfig:
    max_attempts: int = 3
    allow_question_edits: bool = False
    allow_answer_edits: bool = True
    allow_cot_edits: bool = True
    reuse_execution_if_answer_unchanged: bool = True

    @classmethod
    def from_dict(cls, value: JSON) -> "RepairConfig":
        return cls(
            max_attempts=int(value.get("max_attempts", 3)),
            allow_question_edits=bool(value.get("allow_question_edits", False)),
            allow_answer_edits=bool(value.get("allow_answer_edits", True)),
            allow_cot_edits=bool(value.get("allow_cot_edits", True)),
            reuse_execution_if_answer_unchanged=bool(
                value.get("reuse_execution_if_answer_unchanged", True)
            ),
        )


@dataclass(slots=True)
class PipelineConfig:
    cot_provider: ProviderConfig
    judge_provider: ProviderConfig
    repair_provider: ProviderConfig
    repair: RepairConfig = field(default_factory=RepairConfig)
    validation_defaults: JSON = field(default_factory=dict)
    repo_overrides: dict[str, JSON] = field(default_factory=dict)
    output_dir: Path = Path("outputs/run")
    workers: int = 1

    @classmethod
    def from_dict(cls, value: JSON, *, base_dir: Path | None = None) -> "PipelineConfig":
        providers = value.get("providers", {})
        output = Path(value.get("output_dir", "outputs/run"))
        if base_dir is not None and not output.is_absolute():
            output = (base_dir / output).resolve()
        validation_defaults = dict(value.get("validation", {}))
        repo_overrides = {
            str(key): dict(item) for key, item in value.get("repo_overrides", {}).items()
        }
        if base_dir is not None:
            for settings in [validation_defaults, *repo_overrides.values()]:
                for path_key in ("repo_path", "patch_root"):
                    raw_path = settings.get(path_key)
                    if raw_path and not Path(str(raw_path)).is_absolute():
                        settings[path_key] = str((base_dir / str(raw_path)).resolve())
        return cls(
            cot_provider=ProviderConfig.from_dict(providers.get("cot", {"protocol": "mock"})),
            judge_provider=ProviderConfig.from_dict(
                providers.get("judge", {"protocol": "mock"})
            ),
            repair_provider=ProviderConfig.from_dict(
                providers.get("repair", {"protocol": "mock"})
            ),
            repair=RepairConfig.from_dict(value.get("repair", {})),
            validation_defaults=validation_defaults,
            repo_overrides=repo_overrides,
            output_dir=output,
            workers=max(1, int(value.get("workers", 1))),
        )

    def fingerprint_payload(self) -> JSON:
        result = asdict(self)
        result["output_dir"] = str(self.output_dir)
        for provider_name in ("cot_provider", "judge_provider", "repair_provider"):
            provider = result[provider_name]
            # The environment variable name is policy; the secret value is never part of config.
            provider.pop("api_key", None)
        return result
