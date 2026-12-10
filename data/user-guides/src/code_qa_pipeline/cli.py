from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .adapters import normalize_record
from .contracts import ContractError, validate_contract
from .execution import (
    ExecutionFailure,
    MockExecutionVerifier,
    RepositoryExecutionVerifier,
    create_execution_verifier,
)
from .llm import LLMError, create_llm
from .models import PipelineConfig, ProviderConfig, QASample
from .pipeline import CodeQAPipeline, PIPELINE_POLICY_VERSION
from .user_guide import generate_user_guide_cot
from .user_guide_pipeline import (
    UserGuideKLayoutPipeline,
    UserGuidePipelineConfig,
    normalize_blueprint_record,
)
from .utils import fingerprint, iter_jsonl, read_json


class CLIError(RuntimeError):
    pass


def _emit(value: dict[str, Any], *, stream: Any | None = None) -> None:
    if stream is None:
        stream = sys.stdout
    json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
    stream.write("\n")


def load_config(path: Path) -> PipelineConfig:
    resolved = path.expanduser().resolve()
    value = read_json(resolved)
    validate_contract("pipeline_config", value)
    return PipelineConfig.from_dict(value, base_dir=resolved.parent)


def load_user_guide_config(path: Path) -> tuple[ProviderConfig, int]:
    resolved = path.expanduser().resolve()
    value = read_json(resolved)
    validate_contract("user_guide_cot_config", value)
    return ProviderConfig.from_dict(value["provider"]), int(value.get("workers", 1))


def load_user_guide_pipeline_config(path: Path) -> UserGuidePipelineConfig:
    resolved = path.expanduser().resolve()
    value = read_json(resolved)
    validate_contract("user_guide_pipeline_config", value)
    return UserGuidePipelineConfig.from_dict(value, base_dir=resolved.parent)


def load_blueprint_samples(input_path: Path) -> list[Any]:
    resolved = input_path.expanduser().resolve()
    samples = []
    ids: set[str] = set()
    for line_number, record in iter_jsonl(resolved):
        sample = normalize_blueprint_record(
            record,
            input_path=resolved,
            line_number=line_number,
        )
        if sample.sample_id in ids:
            raise CLIError(f"Duplicate sample_id {sample.sample_id!r} in {resolved}")
        ids.add(sample.sample_id)
        samples.append(sample)
    if not samples:
        raise CLIError(f"Input contains no records: {resolved}")
    return samples


def load_samples(input_path: Path, config: PipelineConfig) -> list[QASample]:
    resolved = input_path.expanduser().resolve()
    result: list[QASample] = []
    ids: set[str] = set()
    for line_number, record in iter_jsonl(resolved):
        sample = normalize_record(
            record,
            config=config,
            input_path=resolved,
            line_number=line_number,
        )
        validate_contract("retained_qa", sample.to_contract())
        if sample.id in ids:
            raise CLIError(f"Duplicate sample id {sample.id!r} in {resolved}")
        ids.add(sample.id)
        result.append(sample)
    if not result:
        raise CLIError(f"Input contains no records: {resolved}")
    return result


def _provider_check(
    role: str,
    provider: ProviderConfig,
    *,
    allow_mock: bool,
) -> dict[str, Any]:
    if provider.protocol == "mock":
        if not allow_mock:
            raise CLIError(
                f"Provider {role!r} uses mock mode; pass --allow-mock only for tests"
            )
        return {"role": role, "protocol": "mock", "status": "test_only"}
    if not provider.base_url.strip() or not provider.model.strip():
        raise CLIError(f"Provider {role!r} requires non-empty base_url and model")
    if not provider.api_key_env:
        raise CLIError(f"Provider {role!r} requires api_key_env")
    if not os.environ.get(provider.api_key_env):
        raise CLIError(
            f"Provider {role!r} is missing environment variable {provider.api_key_env!r}"
        )
    return {
        "role": role,
        "protocol": provider.protocol,
        "base_url": provider.base_url,
        "model": provider.model,
        "api_key_env": provider.api_key_env,
        "credential_present": True,
    }


def _execution_check(
    validation: dict[str, Any],
    *,
    allow_mock: bool,
    check_repository: bool,
) -> dict[str, Any]:
    verifier = create_execution_verifier(validation)
    if isinstance(verifier, MockExecutionVerifier):
        if not allow_mock:
            raise CLIError(
                "Execution uses mock mode; pass --allow-mock only for tests"
            )
        return {
            "mode": "mock",
            "status": "test_only",
            "repository_checked": False,
        }
    if not isinstance(verifier, RepositoryExecutionVerifier):
        raise CLIError(f"Unsupported execution verifier: {type(verifier).__name__}")
    details = verifier.preflight(check_repository=check_repository)
    details["repository_checked"] = check_repository
    return details


def preflight(
    config: PipelineConfig,
    *,
    samples: list[QASample] | None,
    allow_mock: bool,
) -> dict[str, Any]:
    providers = [
        _provider_check("cot", config.cot_provider, allow_mock=allow_mock),
        _provider_check("judge", config.judge_provider, allow_mock=allow_mock),
        _provider_check("repair", config.repair_provider, allow_mock=allow_mock),
    ]

    profiles: list[dict[str, Any]] = []
    if samples is not None:
        seen: set[str] = set()
        for sample in samples:
            profile_key = fingerprint(sample.validator)
            if profile_key in seen:
                continue
            seen.add(profile_key)
            details = _execution_check(
                sample.validator,
                allow_mock=allow_mock,
                check_repository=str(sample.validator.get("mode", "docker")) != "mock",
            )
            profiles.append(
                {
                    "profile_sha256": profile_key,
                    "sample_id": sample.id,
                    "details": details,
                }
            )
    else:
        raw_profiles = [config.validation_defaults, *config.repo_overrides.values()]
        seen = set()
        for validation in raw_profiles:
            profile_key = fingerprint(validation)
            if profile_key in seen:
                continue
            seen.add(profile_key)
            check_repository = bool(
                validation.get("repo_path") and validation.get("base_commit")
            )
            profiles.append(
                {
                    "profile_sha256": profile_key,
                    "details": _execution_check(
                        validation,
                        allow_mock=allow_mock,
                        check_repository=check_repository,
                    ),
                }
            )

    return {
        "status": "passed",
        "pipeline_policy_version": PIPELINE_POLICY_VERSION,
        "providers": providers,
        "execution_profiles": profiles,
        "input_sample_count": len(samples) if samples is not None else None,
    }


def _add_common(parser: argparse.ArgumentParser, *, input_required: bool) -> None:
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--input", required=input_required, type=Path)
    parser.add_argument(
        "--allow-mock",
        action="store_true",
        help="Permit mock model/execution adapters for deterministic tests only.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="user-guide-qa-cot",
        description="Generate and verify KLayout User Guide QA answers with CoT.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate-input", help="Validate config and input JSONL.")
    _add_common(validate, input_required=True)

    check = subparsers.add_parser("preflight", help="Check providers, Docker, image, and repos.")
    _add_common(check, input_required=False)

    run = subparsers.add_parser("run", help="Run the complete finalization pipeline.")
    _add_common(run, input_required=True)
    run.add_argument("--limit", type=int)
    run.add_argument("--force", action="store_true")

    guide = subparsers.add_parser(
        "generate-user-guide-cot",
        help="Add evidence-grounded CoT summaries to user-guide QA JSONL.",
    )
    guide.add_argument("--config", required=True, type=Path)
    guide.add_argument("--input", required=True, type=Path)
    guide.add_argument("--output", required=True, type=Path)
    guide.add_argument("--force", action="store_true")
    guide.add_argument(
        "--allow-mock",
        action="store_true",
        help="Permit the mock CoT provider for deterministic tests only.",
    )

    validate_guide = subparsers.add_parser(
        "validate-user-guide-input",
        help="Validate blueprint-qa-v1 KLayout input for the full pipeline.",
    )
    validate_guide.add_argument("--config", required=True, type=Path)
    validate_guide.add_argument("--input", required=True, type=Path)

    run_guide = subparsers.add_parser(
        "run-user-guide-pipeline",
        help="Generate KLayout Answer/CoT, run Docker then Sol, and repair once.",
    )
    run_guide.add_argument("--config", required=True, type=Path)
    run_guide.add_argument("--input", required=True, type=Path)
    run_guide.add_argument("--limit", type=int)
    rerun_mode = run_guide.add_mutually_exclusive_group()
    rerun_mode.add_argument("--force", action="store_true")
    rerun_mode.add_argument(
        "--retry-infrastructure",
        action="store_true",
        help=(
            "Retry only matching cached infrastructure_failed samples while reusing "
            "all valid stage artifacts."
        ),
    )
    run_guide.add_argument(
        "--reuse-generation-from",
        type=Path,
        help=(
            "Reuse compatible Q-only generation artifacts from an earlier pipeline "
            "output directory while rerunning Docker, Verify, and Repair."
        ),
    )
    run_guide.add_argument(
        "--allow-mock",
        action="store_true",
        help="Permit mock providers and software validation for deterministic tests only.",
    )
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.command == "generate-user-guide-cot":
        provider, workers = load_user_guide_config(args.config)
        provider_report = _provider_check("cot", provider, allow_mock=args.allow_mock)
        result = generate_user_guide_cot(
            args.input,
            args.output,
            create_llm(provider, role="cot"),
            workers=workers,
            force=args.force,
        )
        _emit({"status": "completed", "provider": provider_report, **result})
        return 0

    if args.command in {"validate-user-guide-input", "run-user-guide-pipeline"}:
        config = load_user_guide_pipeline_config(args.config)
        samples = load_blueprint_samples(args.input)
        if args.command == "validate-user-guide-input":
            _emit(
                {
                    "status": "passed",
                    "input": str(args.input.expanduser().resolve()),
                    "sample_count": len(samples),
                    "sample_ids_sha256": fingerprint(
                        [sample.sample_id for sample in samples]
                    ),
                    "software": "KLayout",
                }
            )
            return 0

        if args.limit is not None and args.limit < 1:
            raise CLIError("--limit must be positive")
        providers = [
            _provider_check(
                "generation", config.generation_provider, allow_mock=args.allow_mock
            ),
            _provider_check("judge", config.judge_provider, allow_mock=args.allow_mock),
        ]
        if config.max_repair_attempts:
            providers.append(
                _provider_check("repair", config.repair_provider, allow_mock=args.allow_mock)
            )
        if config.software_validation.get("enabled", False) and config.software_validation.get("mode") == "mock" and not args.allow_mock:
            raise CLIError(
                "software_validation uses mock mode; pass --allow-mock only for tests"
            )
        pipeline = UserGuideKLayoutPipeline(config)
        validation_report = pipeline.preflight()
        results = pipeline.run_file(
            args.input,
            limit=args.limit,
            force=args.force,
            reuse_generation_from=args.reuse_generation_from,
            retry_infrastructure=args.retry_infrastructure,
        )
        counts: dict[str, int] = {}
        for result in results:
            status = str(result["status"])
            counts[status] = counts.get(status, 0) + 1
        _emit(
            {
                "status": "completed",
                "providers": providers,
                "software_validation": validation_report,
                "output_dir": str(config.output_dir.resolve()),
                "status_counts": dict(sorted(counts.items())),
            }
        )
        return 3 if counts.get("infrastructure_failed", 0) else 0

    config = load_config(args.config)
    samples = load_samples(args.input, config) if args.input is not None else None

    if args.command == "validate-input":
        assert samples is not None
        _emit(
            {
                "status": "passed",
                "config": str(args.config.expanduser().resolve()),
                "input": str(args.input.expanduser().resolve()),
                "sample_count": len(samples),
                "sample_ids_sha256": fingerprint([sample.id for sample in samples]),
            }
        )
        return 0

    report = preflight(config, samples=samples, allow_mock=args.allow_mock)
    if args.command == "preflight":
        _emit(report)
        return 0

    assert args.command == "run" and samples is not None
    if args.limit is not None and args.limit < 1:
        raise CLIError("--limit must be positive")
    pipeline = CodeQAPipeline(config)
    results = pipeline.run_file(args.input, limit=args.limit, force=args.force)
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    _emit(
        {
            "status": "completed",
            "preflight": report["status"],
            "output_dir": str(config.output_dir.resolve()),
            "status_counts": dict(sorted(counts.items())),
        }
    )
    return 3 if counts.get("infrastructure_failed", 0) else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (CLIError, ContractError, ExecutionFailure, LLMError, OSError, ValueError) as exc:
        _emit(
            {
                "status": "error",
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
            stream=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
