from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .answer_verification import answer_review_text, ANSWER_VERIFY_COMBINED_SYSTEM_PROMPT, ANSWER_VERIFY_SYSTEM_PROMPT, ANSWER_VERIFY_SCHEMA, validate_answer_review, validate_answer_review_input, ANSWER_VERIFY_PROMPTS, get_answer_verify_prompt, get_answer_verify_protocol, normalize_verify_software
from .contracts import ContractError, validate_contract
from .llm import QuestionOnlyReasoningLLM, StructuredLLM, create_llm
from .models import ProviderConfig
from .syntax_validation import verify_syntax
from .prompts import (
    USER_GUIDE_GENERATION_SCHEMA,
    USER_GUIDE_INITIAL_VERIFY_SYSTEM_PROMPT,
    USER_GUIDE_POST_REPAIR_VERIFY_SYSTEM_PROMPT,
    USER_GUIDE_REPAIR_SCHEMA,
    USER_GUIDE_REPAIR_SYSTEM_PROMPTS,
    USER_GUIDE_VERIFY_SCHEMA,
)
from .utils import (
    atomic_write_json,
    atomic_write_jsonl,
    fingerprint,
    iter_jsonl,
    read_json,
    safe_name,
)


logger = logging.getLogger(__name__)

PIPELINE_VERSION = "user_guide_klayout_answer_cot_v1"
ALLOWED_KLAYOUT_SUFFIXES = {".drc", ".lvs", ".rb", ".py", ".lym"}
INFRASTRUCTURE_DOMAINS = {"environment", "transient"}
INFRASTRUCTURE_ROUTES = {"infrastructure_blocked", "retry_validation"}
QUESTION_ONLY_GENERATION_STRATEGY = "question_only_exact_native_reasoning_v1"
REPAIR_KIND_CORRECTNESS = "correctness"
REPAIR_KIND_GROUNDING = "grounding"
INITIAL_SOL_CHECKS = {
    "question_requirements",
    "klayout_api_semantics",
    "answer_cot_consistency",
}
POST_REPAIR_SOL_CHECKS = INITIAL_SOL_CHECKS | {"repair_integrity"}
POST_REPAIR_MAX_COT_CHAR_DRIFT_PERCENT = 30.0
REPAIR_CONTRACT_ISSUE_TYPES = {
    "hidden_facts_leakage",
    "system_prompt_leakage",
    "repair_meta_language",
    "draft_style_loss",
    "char_length_drift",
}
_CODE_FENCE = re.compile(r"```(?P<info>[^\r\n]*)\r?\n(?P<content>.*?)```", re.DOTALL)
_FENCE_FILENAME = re.compile(
    r"\bfilename\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s`]+))",
    re.IGNORECASE,
)
_KLAYOUT_PATH = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
    r"\.(?:drc|lvs|rb|py|lym))(?![A-Za-z0-9_/-])",
    re.IGNORECASE,
)
_QUESTION_DECLARED_DEPENDENCY = re.compile(
    r"\b(?:already exists|already provided|is provided|pre-existing|preexisting|"
    r"available at)\b|(?:已经存在|已存在|已有|已经提供|已提供|预先提供)",
    re.IGNORECASE,
)
_LOAD_ERROR_PATH = re.compile(r"cannot load such file -- (?P<path>\S+)", re.IGNORECASE)
_QUESTION_DECLARED_SCOPE_BINDING = re.compile(
    r"\b(?:is\s+)?already\s+(?:available|defined|provided|bound|present)\s+"
    r"(?:in|within)\s+(?:the\s+)?(?:current\s+)?scope\b|"
    r"(?:在(?:当前)?作用域(?:中|内).{0,8}已(?:经)?(?:可用|定义|提供|绑定|存在))",
    re.IGNORECASE,
)
_UNDEFINED_RUBY_BINDING = re.compile(
    r"undefined local variable or method\s+[`'\"]"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_!?=]*)['`\"]",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bounded(value: str, limit: int = 32_768) -> str:
    if len(value) <= limit:
        return value
    half = limit // 2
    return (
        f"{value[:half]}\n... <truncated {len(value) - limit} characters> ...\n"
        f"{value[-half:]}"
    )


def _validate_inline(name: str, schema: dict[str, Any], value: Any) -> None:
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda item: list(item.absolute_path),
    )
    if not errors:
        return
    error = errors[0]
    location = ".".join(str(part) for part in error.absolute_path) or "<root>"
    raise ContractError(f"{name} response violation at {location}: {error.message}")


def _safe_relative_klayout_path(raw: str) -> str:
    value = raw.strip().replace("\\", "/")
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts:
        raise ContractError(f"Unsafe KLayout answer path: {raw!r}")
    if path.suffix.lower() not in ALLOWED_KLAYOUT_SUFFIXES:
        allowed = ", ".join(sorted(ALLOWED_KLAYOUT_SUFFIXES))
        raise ContractError(
            f"KLayout answer path {raw!r} must use one of: {allowed}"
        )
    return path.as_posix()


_MISSING = object()


def _take_case_insensitive_field(
    value: dict[str, Any], *, field: str, location: str
) -> Any:
    keys = [
        key
        for key in value
        if isinstance(key, str) and key.casefold() == field.casefold()
    ]
    if not keys:
        return _MISSING
    field_value = value[keys[0]]
    if any(value[key] != field_value for key in keys[1:]):
        raise ContractError(
            f"KLayout candidate contains conflicting {field} fields in {location}"
        )
    for key in keys:
        del value[key]
    return field_value


def _normalize_cot_fields(value: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(value)
    top_level_cot = _take_case_insensitive_field(
        normalized, field="cot", location="the top level"
    )
    answer = normalized.get("answer")
    nested_cot = (
        _take_case_insensitive_field(answer, field="cot", location="answer")
        if isinstance(answer, dict)
        else _MISSING
    )
    if top_level_cot is not _MISSING and nested_cot is not _MISSING:
        if top_level_cot != nested_cot:
            raise ContractError("KLayout candidate contains conflicting CoT fields")
        normalized["cot"] = top_level_cot
    elif top_level_cot is not _MISSING:
        normalized["cot"] = top_level_cot
    elif nested_cot is not _MISSING:
        normalized["cot"] = nested_cot
    return normalized


def _normalize_repair_fields(value: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(value)
    top_level_edits = _take_case_insensitive_field(
        normalized, field="cot_edits", location="the top level"
    )
    answer = normalized.get("answer")
    nested_edits = (
        _take_case_insensitive_field(answer, field="cot_edits", location="answer")
        if isinstance(answer, dict)
        else _MISSING
    )
    if top_level_edits is not _MISSING and nested_edits is not _MISSING:
        if top_level_edits != nested_edits:
            raise ContractError("K3 repair contains conflicting cot_edits fields")
        normalized["cot_edits"] = top_level_edits
    elif top_level_edits is not _MISSING:
        normalized["cot_edits"] = top_level_edits
    elif nested_edits is not _MISSING:
        normalized["cot_edits"] = nested_edits

    top_level_summary = _take_case_insensitive_field(
        normalized, field="change_summary", location="the top level"
    )
    answer = normalized.get("answer")
    nested_summary = (
        _take_case_insensitive_field(
            answer, field="change_summary", location="answer"
        )
        if isinstance(answer, dict)
        else _MISSING
    )
    if top_level_summary is not _MISSING and nested_summary is not _MISSING:
        if top_level_summary != nested_summary:
            raise ContractError("K3 repair contains conflicting change_summary fields")
        normalized["change_summary"] = top_level_summary
    elif top_level_summary is not _MISSING:
        normalized["change_summary"] = top_level_summary
    elif nested_summary is not _MISSING:
        normalized["change_summary"] = nested_summary
    return normalized


def _cot_paragraphs(cot: str) -> list[dict[str, Any]]:
    # Retain blank-line separators verbatim so offsets and whitespace are lossless.
    boundaries = [0, *(m.end() for m in re.finditer(r"\r?\n[ \t]*\r?\n", cot)), len(cot)]
    return [
        {"paragraph_id": f"p{index:04d}", "start": start, "text": cot[start:end]}
        for index, (start, end) in enumerate(
            ((a, b) for a, b in zip(boundaries, boundaries[1:]) if a < b), start=1
        )
    ]


def _apply_cot_edits(
    cot: str,
    edits: list[dict[str, str]],
) -> str:
    spans: list[tuple[int, int, str]] = []
    paragraphs = {p["paragraph_id"]: p for p in _cot_paragraphs(cot)}
    for index, edit in enumerate(edits, start=1):
        paragraph = paragraphs.get(edit.get("paragraph_id"))
        if paragraph is None:
            raise ContractError(f"K3 repair cot_edits[{index}] has unknown paragraph_id")
        old = edit["old"]
        new = edit["new"]
        text = paragraph["text"]
        start = text.find(old)
        # Include overlapping occurrences, e.g. "aa" in "aaa".
        if not old or start < 0 or text.find(old, start + 1) >= 0:
            raise ContractError(
                f"K3 repair cot_edits[{index}].old must occur exactly once; "
                "quote the specified original CoT paragraph exactly with unique context; "
                "Answer-only edits are not allowed"
            )
        start += paragraph["start"]
        spans.append((start, start + len(old), new))
    spans.sort()
    for previous, current in zip(spans, spans[1:]):
        if current[0] < previous[1]:
            raise ContractError("K3 repair cot_edits overlap in the original CoT")
    repaired = cot
    # Apply validated original-text spans backwards so offsets stay stable.
    for start, end, new in reversed(spans):
        repaired = repaired[:start] + new + repaired[end:]
    return repaired


def validate_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    normalized = _normalize_cot_fields(candidate)
    _validate_inline("KLayout candidate", USER_GUIDE_GENERATION_SCHEMA, normalized)
    file_value = normalized["answer"]["files"][0]
    file_value["path"] = _safe_relative_klayout_path(file_value["path"])
    file_value["content"] = file_value["content"].strip()
    normalized["cot"] = normalized["cot"].strip()
    if not file_value["content"]:
        raise ContractError("KLayout answer file is empty after trimming")
    if not normalized["cot"]:
        raise ContractError("KLayout CoT is empty after trimming")
    if "```" in file_value["content"]:
        raise ContractError("KLayout answer content must not contain Markdown fences")
    if len(file_value["content"]) > 200_000 or len(normalized["cot"]) > 200_000:
        raise ContractError("KLayout candidate field exceeds 200,000 characters")
    return normalized


def _fence_filename(info: str) -> str | None:
    match = _FENCE_FILENAME.search(info)
    if match is None:
        return None
    return next(value for value in match.groups() if value is not None)


def _strip_single_dangling_fence(value: str) -> str:
    lines = value.strip().splitlines()
    fence_indexes = [
        index for index, line in enumerate(lines) if line.lstrip().startswith("```")
    ]
    if len(fence_indexes) != 1:
        return value
    index = fence_indexes[0]
    if index == 0 or (index == len(lines) - 1 and lines[index].strip() == "```"):
        del lines[index]
        return "\n".join(lines).strip()
    return value


def _question_filename(question: str) -> str | None:
    matches = [match.group(1) for match in _KLAYOUT_PATH.finditer(question)]
    return matches[-1] if matches else None


def _default_klayout_filename(question: str, info: str, content: str) -> str:
    question_lower = question.casefold()
    if re.search(r"\b(?:drc|runset|rule deck)\b", question_lower):
        return "solution.drc"
    if re.search(r"\blvs\b", question_lower):
        return "solution.lvs"
    if re.search(r"\bruby\b", question_lower):
        return "solution.rb"
    if re.search(r"\bpython\b", question_lower):
        return "solution.py"

    language = info.strip().split(maxsplit=1)[0].casefold() if info.strip() else ""
    if language in {"drc", "lvs"}:
        return f"solution.{language}"
    if language in {"ruby", "rb"} or re.search(r"\bRBA::|\binclude\s+RBA\b", content):
        return "solution.rb"
    if language in {"python", "py"} or re.search(r"\bpya\.", content):
        return "solution.py"
    if language in {"xml", "lym"}:
        return "solution.lym"
    return "solution.drc"


def candidate_from_question_only_response(
    question: str, response: dict[str, str]
) -> dict[str, Any]:
    reasoning = response.get("reasoning_content")
    answer = response.get("answer_content")
    if not isinstance(reasoning, str) or not reasoning.strip():
        raise ContractError("Question-only generation returned no reasoning_content")
    if not isinstance(answer, str) or not answer.strip():
        raise ContractError("Question-only generation returned no answer_content")

    answer = _strip_single_dangling_fence(answer)
    blocks = list(_CODE_FENCE.finditer(answer))
    named_blocks = [
        (match, filename)
        for match in blocks
        if (filename := _fence_filename(match.group("info"))) is not None
    ]
    block_info = ""
    if len(named_blocks) == 1:
        block, filename = named_blocks[0]
        block_info = block.group("info")
        content = block.group("content")
    elif len(blocks) == 1:
        block = blocks[0]
        block_info = block.group("info")
        filename = None
        content = block.group("content")
    elif blocks:
        raise ContractError("Question-only answer contains multiple ambiguous code blocks")
    else:
        filename = None
        content = answer

    filename = filename or _question_filename(question) or _default_klayout_filename(
        question, block_info, content
    )
    return validate_candidate(
        {
            "answer": {"files": [{"path": filename, "content": content}]},
            "cot": reasoning,
        }
    )


def render_answer(candidate: dict[str, Any]) -> str:
    file_value = candidate["answer"]["files"][0]
    suffix = Path(file_value["path"]).suffix.lower()
    language = {".py": "python", ".rb": "ruby", ".lym": "xml"}.get(
        suffix, "text"
    )
    return (
        f"```{language} filename={file_value['path']}\n"
        f"{file_value['content'].rstrip()}\n```"
    )


def _evidence_documents_command(command: str, section: str, quote: str) -> bool:
    normalized_command = command.replace("\\_", "_").strip()
    if not normalized_command:
        return True
    normalized_section = section.replace("\\_", "_").strip().casefold()
    normalized_quote = quote.replace("\\_", "_").casefold()
    owner, separator, method = normalized_command.partition("#")
    term = (method if separator else owner).casefold()
    if not term:
        return True

    section_heading = normalized_section.lstrip("# \t\"'")
    if re.match(rf"{re.escape(term)}(?:\b|_)", section_heading):
        return True
    if separator and f"{owner.casefold()}#{term}" in normalized_quote:
        return True
    return bool(
        re.search(
            rf"(?:\.|#|\b){re.escape(term)}\s*\(",
            normalized_quote,
        )
    )


def normalize_evidence(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Input evidence must be an object")
    citations = value.get("citations")
    if not isinstance(citations, list) or not citations:
        raise ValueError("Input evidence.citations must be a non-empty array")
    normalized: list[dict[str, Any]] = []
    for index, citation in enumerate(citations, start=1):
        if not isinstance(citation, dict):
            raise ValueError(f"Evidence citation {index} must be an object")
        quote = citation.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError(f"Evidence citation {index} needs a non-empty quote")
        command = str(citation.get("command") or "")
        section = str(citation.get("section") or "")
        # Evidence relevance is judged by the reviewer, not lexical API matching.
        normalized.append(
            {
                "evidence_id": f"evidence-{index:03d}",
                "command": command,
                "section": section,
                "quote": quote.strip(),
                "source_uri": str(citation.get("source_uri") or ""),
            }
        )
    document = value.get("document")
    return {
        "document": copy.deepcopy(document) if isinstance(document, dict) else {},
        "citations": normalized,
    }


@dataclass(slots=True)
class BlueprintSample:
    sample_id: str
    question: str
    verified_answer: str
    evidence: dict[str, Any]
    language: str
    source_record: dict[str, Any]


def normalize_blueprint_record(
    record: dict[str, Any],
    *,
    input_path: Path,
    line_number: int,
) -> BlueprintSample:
    sample_id = record.get("sample_id") or record.get("task_id")
    if not isinstance(sample_id, str) or not sample_id.strip():
        raise ValueError(f"{input_path}:{line_number} has no sample_id")
    if record.get("schema_version") != "blueprint-qa-v1":
        raise ValueError(f"{sample_id}: schema_version must be blueprint-qa-v1")
    if str(record.get("software") or "").casefold() != "klayout":
        raise ValueError(f"{sample_id}: first pipeline version only supports KLayout")
    qa = record.get("qa")
    if not isinstance(qa, dict):
        raise ValueError(f"{sample_id}: qa must be an object")
    question = qa.get("question")
    verified_answer = qa.get("answer")
    if not isinstance(question, str) or not question.strip():
        raise ValueError(f"{sample_id}: qa.question must be non-empty text")
    if not isinstance(verified_answer, str) or not verified_answer.strip():
        raise ValueError(f"{sample_id}: qa.answer must be non-empty text")
    if record.get("qa_judge_route") != "pass":
        raise ValueError(f"{sample_id}: upstream qa_judge_route is not pass")
    code_validation = record.get("code_validation")
    if not isinstance(code_validation, dict) or code_validation.get("passed") is not True:
        raise ValueError(f"{sample_id}: upstream code_validation is not passed")
    if code_validation.get("validate_sh") != "klayout-runset/validate.sh":
        raise ValueError(
            f"{sample_id}: code_validation.validate_sh must be klayout-runset/validate.sh"
        )
    validation_profile = record.get("validation_profile")
    routes = (
        validation_profile.get("validator_route")
        if isinstance(validation_profile, dict)
        else None
    )
    if not isinstance(routes, list) or "klayout" not in {
        str(item).casefold() for item in routes
    }:
        raise ValueError(f"{sample_id}: validator_route must include klayout")
    return BlueprintSample(
        sample_id=sample_id.strip(),
        question=question.strip(),
        verified_answer=verified_answer.strip(),
        evidence=normalize_evidence(record.get("evidence")),
        language=str(qa.get("language") or "en"),
        source_record=copy.deepcopy(record),
    )


@dataclass(slots=True)
class UserGuidePipelineConfig:
    generation_provider: ProviderConfig
    judge_provider: ProviderConfig
    repair_provider: ProviderConfig
    software_validation: dict[str, Any]
    output_dir: Path
    workers: int = 1
    verification_scope: str = "answer_only"
    answer_verify_mode: str = "combined_once"
    max_repair_attempts: int = 0

    def __post_init__(self) -> None:
        if self.answer_verify_mode != "combined_once":
            raise ValueError("Only answer_verify_mode=combined_once is supported; two-stage verification was removed")

    @classmethod
    def from_dict(
        cls, value: dict[str, Any], *, base_dir: Path | None = None
    ) -> "UserGuidePipelineConfig":
        providers = value["providers"]
        validation = copy.deepcopy(value["software_validation"])
        output_dir = Path(value.get("output_dir", "outputs/user-guide-pipeline"))
        if base_dir is not None:
            if not output_dir.is_absolute():
                output_dir = (base_dir / output_dir).resolve()
            command = validation.get("command")
            if command and os.path.sep in str(command) and not Path(str(command)).is_absolute():
                validation["command"] = str((base_dir / str(command)).resolve())
        return cls(
            generation_provider=ProviderConfig.from_dict(providers["generation"]),
            judge_provider=ProviderConfig.from_dict(providers["judge"]),
            repair_provider=ProviderConfig.from_dict(providers["repair"]),
            software_validation=validation,
            output_dir=output_dir,
            workers=max(1, int(value.get("workers", 1))),
            answer_verify_mode=value.get("answer_verify_mode", "combined_once"),
            verification_scope=value.get("verification_scope", "answer_only"),
            max_repair_attempts=int(value.get("max_repair_attempts", 0)),
        )

    def fingerprint_payload(self) -> dict[str, Any]:
        result = asdict(self)
        result["output_dir"] = str(self.output_dir)
        return result


class SoftwareValidationRunner:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = copy.deepcopy(config)

    def _command(self) -> str:
        raw = str(self.config.get("command") or "software-validate")
        if os.path.sep in raw:
            path = Path(raw).expanduser().resolve()
            if not path.is_file() or not os.access(path, os.X_OK):
                raise OSError(f"software-validation command is not executable: {path}")
            return str(path)
        resolved = shutil.which(raw)
        if not resolved:
            raise OSError(f"software-validation command is not on PATH: {raw}")
        return resolved

    def preflight(self) -> dict[str, Any]:
        if self.config.get("check_mode") == "syntax_only":
            image = self.config["image"]
            subprocess.run(["docker", "image", "inspect", image], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=int(self.config.get("preflight_timeout_seconds", 30)))
            return {"mode": "cli", "check_mode": "syntax_only", "image": image}
        mode = str(self.config.get("mode", "cli"))
        if mode == "mock":
            return {"mode": "mock", "status": "test_only"}
        if mode != "cli":
            raise ValueError(f"Unsupported software_validation mode: {mode}")
        command = self._command()
        completed = subprocess.run(
            [command, "--list"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=int(self.config.get("preflight_timeout_seconds", 30)),
            check=False,
        )
        software = str(self.config.get("software", "klayout-runset"))
        available = set(completed.stdout.splitlines())
        if completed.returncode != 0 or software not in available:
            raise OSError(
                f"software-validation preflight failed for {software}: "
                f"{_bounded(completed.stderr or completed.stdout, 4000)}"
            )
        return {"mode": "cli", "command": command, "software": software}

    def _mock_result(
        self, candidate_sha256: str, attempt_dir: Path
    ) -> dict[str, Any]:
        passed = bool(self.config.get("mock_passed", True))
        failure = None
        if not passed:
            failure = {
                "category": "code_error",
                "domain": "answer",
                "type": "mock_compile_failure",
                "retryable": False,
                "responsible_party": "answer",
                "summary": str(
                    self.config.get("mock_summary", "Mock KLayout validation failed.")
                ),
                "evidence": ["mock compiler exit 1"],
                "recommended_route": "repair_answer",
            }
        raw = {
            "schema": "zhiman.eval/software-validation-result/1.2",
            "status": "succeeded" if passed else "failed",
            "exit_code": 0 if passed else 1,
            "software": "klayout-runset",
            "summary": {"total": 1, "passed": int(passed), "failed": int(not passed)},
            "tests": [],
            "errors": [],
            "failure": failure,
            "output_directory": str(attempt_dir / "software-validation"),
        }
        return self._message(candidate_sha256, raw, 0 if passed else 1, "", "")

    @staticmethod
    def _message(
        candidate_sha256: str,
        raw: dict[str, Any],
        process_returncode: int,
        stdout: str,
        stderr: str,
    ) -> dict[str, Any]:
        passed = (
            process_returncode == 0
            and raw.get("status") in {"succeeded", "passed", "success"}
            and int(raw.get("exit_code", 1)) == 0
        )
        failure = raw.get("failure") if isinstance(raw.get("failure"), dict) else None
        domain = str(failure.get("domain") or "") if failure else ""
        route = str(failure.get("recommended_route") or "") if failure else ""
        infrastructure = not passed and (
            domain in INFRASTRUCTURE_DOMAINS or route in INFRASTRUCTURE_ROUTES
        )
        repairable = not passed and not infrastructure and (
            domain == "answer" or route == "repair_answer"
        )
        if passed:
            summary = (
                "Docker syntax check passed; code was not executed and API correctness was not checked."
                if raw.get("validation_level") == "syntax_only"
                else "KLayout Docker validation passed."
            )
        elif failure:
            summary = str(failure.get("summary") or "KLayout validation failed.")
        else:
            summary = "KLayout validation failed without a classified result."
        return {
            "schema_version": "user-guide-docker-message-v1",
            "stage": "docker_verify",
            "status": "completed",
            "passed": passed,
            "candidate_sha256": candidate_sha256,
            "summary": summary,
            "failure": copy.deepcopy(failure),
            "errors": copy.deepcopy(raw.get("errors", [])),
            "infrastructure_failure": infrastructure,
            "repairable": repairable,
            "result": copy.deepcopy(raw),
            "process": {
                "returncode": process_returncode,
                "stdout_tail": _bounded(stdout),
                "stderr_tail": _bounded(stderr),
            },
        }

    def verify(
        self,
        candidate: dict[str, Any],
        *,
        attempt_dir: Path,
        candidate_sha256: str,
    ) -> dict[str, Any]:
        if str(self.config.get("mode", "cli")) == "mock":
            return self._mock_result(candidate_sha256, attempt_dir)

        software = str(self.config.get("software", "klayout-runset"))
        file_value = candidate["answer"]["files"][0]
        input_root = attempt_dir / "candidate"
        input_path = input_root / file_value["path"]
        input_path.parent.mkdir(parents=True, exist_ok=True)
        input_path.write_text(file_value["content"].rstrip() + "\n", encoding="utf-8")
        output_dir = attempt_dir / "software-validation"
        if output_dir.exists():
            shutil.rmtree(output_dir)
        if self.config.get("check_mode") == "syntax_only":
            raw = verify_syntax(input_path, output_dir, self.config["image"],
                                int(self.config.get("timeout_seconds", 600)))
            return self._message(candidate_sha256, raw, raw["exit_code"], "", "")
        command = self._command()
        argv = [command, software, str(input_path), "--output", str(output_dir)]
        timeout = int(self.config.get("timeout_seconds", 600))
        logger.info("Docker validation start sample_dir=%s", attempt_dir)
        try:
            completed = subprocess.run(
                argv,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "schema_version": "user-guide-docker-message-v1",
                "stage": "docker_verify",
                "status": "completed",
                "passed": False,
                "candidate_sha256": candidate_sha256,
                "summary": f"software-validation timed out after {timeout} seconds.",
                "failure": {
                    "domain": "transient",
                    "type": "validation_timeout",
                    "summary": f"software-validation timed out after {timeout} seconds.",
                    "evidence": [str(exc)],
                    "recommended_route": "retry_validation",
                },
                "errors": [],
                "infrastructure_failure": True,
                "repairable": False,
                "result": {},
                "process": {"returncode": None, "stdout_tail": "", "stderr_tail": ""},
            }
        try:
            raw = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            return {
                "schema_version": "user-guide-docker-message-v1",
                "stage": "docker_verify",
                "status": "completed",
                "passed": False,
                "candidate_sha256": candidate_sha256,
                "summary": f"software-validation returned invalid JSON: {exc}",
                "failure": {
                    "domain": "environment",
                    "type": "invalid_validator_protocol",
                    "summary": "software-validation did not return its JSON contract.",
                    "evidence": [_bounded(completed.stdout or completed.stderr, 4000)],
                    "recommended_route": "infrastructure_blocked",
                },
                "errors": [],
                "infrastructure_failure": True,
                "repairable": False,
                "result": {},
                "process": {
                    "returncode": completed.returncode,
                    "stdout_tail": _bounded(completed.stdout),
                    "stderr_tail": _bounded(completed.stderr),
                },
            }
        if not isinstance(raw, dict):
            raise ContractError("software-validation result must be a JSON object")
        return self._message(
            candidate_sha256,
            raw,
            completed.returncode,
            completed.stdout,
            completed.stderr,
        )


def skipped_message1(candidate_sha256: str) -> dict[str, Any]:
    return {
        "schema_version": "user-guide-llm-message-v1",
        "stage": "llm_verify",
        "status": "skipped_due_to_docker_failure",
        "review_stage": "initial",
        "passed": False,
        "candidate_sha256": candidate_sha256,
        "summary": "Sol was not called because Docker validation failed first.",
        "answer_verdict": "not_run",
        "cot_verdict": "not_run",
        "checks": [],
        "issues": [],
    }


def _normalize_question_dependency_failure(
    question: str, message2: dict[str, Any]
) -> dict[str, Any]:
    normalized = copy.deepcopy(message2)
    if normalized.get("passed"):
        return normalized
    failure = normalized.get("failure")
    if not isinstance(failure, dict):
        return normalized
    evidence = failure.get("evidence")
    if not isinstance(evidence, list):
        return normalized

    question_lower = question.casefold()
    missing_path = None
    if _QUESTION_DECLARED_DEPENDENCY.search(question):
        for item in evidence:
            if not isinstance(item, str):
                continue
            match = _LOAD_ERROR_PATH.search(item)
            if match is None:
                continue
            raw_path = match.group("path").strip("'\"").replace("\\", "/")
            relative_path = raw_path.removeprefix("/workspace/input/")
            if relative_path.casefold() in question_lower:
                missing_path = relative_path
                break

    missing_binding = None
    if _QUESTION_DECLARED_SCOPE_BINDING.search(question):
        for item in evidence:
            if not isinstance(item, str):
                continue
            match = _UNDEFINED_RUBY_BINDING.search(item)
            if match is None:
                continue
            name = match.group("name")
            if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", question):
                missing_binding = name
                break

    if missing_path is None and missing_binding is None:
        return normalized

    if missing_path is not None:
        failure_type = "question_declared_dependency_missing"
        summary = (
            f"The Question declares dependency {missing_path!r} as pre-existing, but the "
            "single-file validation harness did not materialize it."
        )
    else:
        failure_type = "question_declared_runtime_binding_missing"
        summary = (
            f"The Question declares runtime binding {missing_binding!r} as already available "
            "in scope, but the standalone validation harness did not inject it."
        )
    failure.update(
        {
            "category": "environment_error",
            "domain": "environment",
            "type": failure_type,
            "retryable": False,
            "responsible_party": "validation_harness",
            "summary": summary,
            "recommended_route": "infrastructure_blocked",
        }
    )
    normalized["summary"] = summary
    normalized["infrastructure_failure"] = True
    normalized["repairable"] = False
    return normalized


def user_guide_repair_kind(
    message1: dict[str, Any], message2: dict[str, Any]
) -> str | None:
    issues = message1.get("issues")
    if isinstance(issues, list) and any(
        isinstance(issue, dict) and issue.get("type") == "input_conflict"
        for issue in issues
    ):
        return None
    if isinstance(issues, list) and any(
        isinstance(issue, dict)
        and issue.get("type") == "unsupported_claim"
        and issue.get("target") in {"answer", "both"}
        for issue in issues
    ):
        return None
    if (
        message2.get("passed") is True
        and isinstance(issues, list)
        and issues
        and all(
            isinstance(issue, dict) and issue.get("type") == "unsupported_claim"
            for issue in issues
        )
    ):
        if all(issue.get("target") == "cot" for issue in issues):
            return REPAIR_KIND_GROUNDING
        return None
    return REPAIR_KIND_CORRECTNESS


def _repair_block_reason(
    message1: dict[str, Any], message2: dict[str, Any]
) -> str | None:
    if user_guide_repair_kind(message1, message2) is not None:
        return None
    issues = message1.get("issues")
    if isinstance(issues, list) and any(
        isinstance(issue, dict) and issue.get("type") == "input_conflict"
        for issue in issues
    ):
        return (
            "Initial Sol verification found an input conflict that candidate repair "
            "cannot resolve."
        )
    return (
        "Initial Sol verification found unsupported claims affecting Answer. "
        "Repair cannot manufacture missing guide evidence."
    )


def post_repair_length_stats(
    original_candidate: dict[str, Any], repaired_candidate: dict[str, Any]
) -> dict[str, Any]:
    original_answer = original_candidate["answer"]["files"][0]["content"]
    repaired_answer = repaired_candidate["answer"]["files"][0]["content"]
    original_cot = original_candidate["cot"]
    repaired_cot = repaired_candidate["cot"]

    def stats(original: str, repaired: str) -> dict[str, int | float]:
        original_chars = len(original)
        repaired_chars = len(repaired)
        return {
            "original_chars": original_chars,
            "repaired_chars": repaired_chars,
            "char_drift_percent": abs(repaired_chars / original_chars - 1.0) * 100.0,
        }

    cot_stats = stats(original_cot, repaired_cot)
    cot_stats["max_char_drift_percent"] = POST_REPAIR_MAX_COT_CHAR_DRIFT_PERCENT
    return {
        "answer": stats(original_answer, repaired_answer),
        "cot": cot_stats,
    }


def _validate_sol_response(
    parsed: dict[str, Any],
    candidate: dict[str, Any],
    guide_evidence: dict[str, Any],
    *,
    review_stage: str,
    repair_length_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = copy.deepcopy(parsed)
    _validate_inline("Sol verification", USER_GUIDE_VERIFY_SCHEMA, normalized)
    required_checks = (
        POST_REPAIR_SOL_CHECKS
        if review_stage == "post_repair"
        else INITIAL_SOL_CHECKS
    )
    check_names = [item["name"] for item in normalized["checks"]]
    if len(check_names) != len(set(check_names)):
        raise ContractError("Sol checks contain duplicate names")
    if set(check_names) != required_checks:
        raise ContractError(
            "Sol checks must contain exactly: " + ", ".join(sorted(required_checks))
        )

    if review_stage != "post_repair":
        for issue in normalized["issues"]:
            if issue["type"] in REPAIR_CONTRACT_ISSUE_TYPES:
                issue["type"] = "other"

    available_evidence_ids = {
        item["evidence_id"]
        for item in guide_evidence.get("citations", [])
        if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
    }
    for collection_name in ("checks", "issues"):
        for item in normalized[collection_name]:
            unknown = set(item["evidence_ids"]) - available_evidence_ids
            if unknown:
                raise ContractError(
                    f"Sol {collection_name} cites unknown evidence IDs: {sorted(unknown)}"
                )

    answer_file = candidate["answer"]["files"][0]
    candidate_text = {
        "answer": f"{answer_file['path']}\n{answer_file['content']}",
        "cot": candidate["cot"],
    }

    for issue in normalized["issues"]:
        issue_type = issue["type"]
        quote = issue["candidate_quote"]
        if issue_type in REPAIR_CONTRACT_ISSUE_TYPES and issue["evidence_ids"]:
            raise ContractError(f"Sol {issue_type} cannot cite guide evidence")
        if issue_type in {"draft_style_loss", "char_length_drift"} and issue[
            "target"
        ] != "cot":
            raise ContractError(f"Sol {issue_type} must target cot")
        if issue_type == "char_length_drift":
            if quote:
                raise ContractError("Sol char_length_drift candidate_quote must be empty")
        elif not quote and issue_type not in {"requirement_missing", "input_conflict"}:
            raise ContractError(f"Sol {issue_type} requires a candidate_quote")
        if len(quote) > 320:
            raise ContractError("Sol candidate_quote must not exceed 320 characters")

    if review_stage == "post_repair":
        if repair_length_stats is None:
            raise ContractError("Post-repair Sol validation requires length statistics")
        cot_lengths = repair_length_stats["cot"]
        drift_exceeded = (
            cot_lengths["char_drift_percent"]
            > cot_lengths["max_char_drift_percent"]
        )
        drift_issues = [
            issue
            for issue in normalized["issues"]
            if issue["type"] == "char_length_drift"
        ]
        if len(drift_issues) > 1:
            raise ContractError("Sol char_length_drift issue must not be duplicated")
        if not drift_exceeded and drift_issues:
            raise ContractError(
                "Sol char_length_drift does not match the local length threshold"
            )
        if drift_exceeded and not drift_issues:
            normalized["issues"].append(
                {
                    "target": "cot",
                    "type": "char_length_drift",
                    "message": (
                        f"CoT character drift {cot_lengths['char_drift_percent']:.2f}% "
                        f"exceeds {cot_lengths['max_char_drift_percent']:.2f}%."
                    ),
                    "candidate_quote": "",
                    "evidence_ids": [],
                }
            )
            integrity_check = next(
                item
                for item in normalized["checks"]
                if item["name"] == "repair_integrity"
            )
            integrity_check["verdict"] = "reject"
            integrity_check["reason"] = normalized["issues"][-1]["message"]
            integrity_check["evidence_ids"] = []
            normalized["cot_verdict"] = "reject"
            normalized["passed"] = False
            normalized["summary"] = (
                normalized["summary"].rstrip()
                + " Local validation rejected excessive CoT length drift."
            )

        repair_issues = [
            issue
            for issue in normalized["issues"]
            if issue["type"] in REPAIR_CONTRACT_ISSUE_TYPES
        ]
        integrity_check = next(
            item
            for item in normalized["checks"]
            if item["name"] == "repair_integrity"
        )
        if repair_issues and integrity_check["verdict"] == "pass":
            integrity_check["verdict"] = "reject"
            integrity_check["reason"] = (
                integrity_check["reason"].rstrip()
                + " Local protocol forced rejection because repair-contract issues were returned."
            )
            integrity_check["evidence_ids"] = []
        elif not repair_issues and integrity_check["verdict"] == "reject":
            raise ContractError(
                "Sol repair_integrity verdict is inconsistent with repair issues"
            )
        if integrity_check["evidence_ids"]:
            raise ContractError("Sol repair_integrity cannot cite guide evidence")

    semantic_issues = [
        issue
        for issue in normalized["issues"]
        if issue["type"] not in REPAIR_CONTRACT_ISSUE_TYPES
    ]
    consistency_check = next(
        item
        for item in normalized["checks"]
        if item["name"] == "answer_cot_consistency"
    )
    if semantic_issues and consistency_check["verdict"] == "pass":
        consistency_check["verdict"] = "reject"
        consistency_check["reason"] = (
            consistency_check["reason"].rstrip()
            + " Local protocol forced rejection because semantic issues were returned."
        )
    elif not semantic_issues and consistency_check["verdict"] == "reject":
        raise ContractError(
            "Sol answer_cot_consistency verdict is inconsistent with semantic issues"
        )

    issue_targets = {"answer": False, "cot": False}
    for issue in normalized["issues"]:
        target = issue["target"]
        for field in issue_targets:
            if target in {field, "both"}:
                issue_targets[field] = True
        quote = issue["candidate_quote"]
        if quote:
            fields = ("answer", "cot") if target == "both" else (target,)
            if not any(quote in candidate_text[field] for field in fields):
                raise ContractError(
                    f"Sol issue candidate_quote is not present in target {target!r}"
                )

    for field in ("answer", "cot"):
        rejected = normalized[f"{field}_verdict"] == "reject"
        if issue_targets[field] and not rejected:
            normalized[f"{field}_verdict"] = "reject"
        elif rejected and not issue_targets[field]:
            raise ContractError(
                f"Sol {field}_verdict is inconsistent with issue targets"
            )

    checks_reject = any(
        item["verdict"] == "reject" for item in normalized["checks"]
    )
    if checks_reject and not normalized["issues"]:
        raise ContractError("Sol rejected check requires at least one issue")
    expected_pass = (
        normalized["answer_verdict"] == "pass"
        and normalized["cot_verdict"] == "pass"
        and not checks_reject
        and not normalized["issues"]
    )
    if not expected_pass and normalized["passed"]:
        normalized["passed"] = False
    elif expected_pass and not normalized["passed"]:
        raise ContractError("Sol passed is inconsistent with field verdicts, checks, or issues")
    return normalized


class UserGuideKLayoutPipeline:
    def __init__(
        self,
        config: UserGuidePipelineConfig,
        *,
        generation_llm: QuestionOnlyReasoningLLM | None = None,
        judge_llm: StructuredLLM | None = None,
        repair_llm: StructuredLLM | None = None,
        validation_runner: SoftwareValidationRunner | None = None,
    ) -> None:
        self.config = config
        if config.verification_scope == "answer_only" and config.max_repair_attempts:
            raise ValueError("Answer-only verification requires repair disabled")
        self.generation_llm = generation_llm or create_llm(
            config.generation_provider, role="generator"
        )
        self.judge_llm = judge_llm or create_llm(config.judge_provider, role="judge")
        self.repair_llm = repair_llm
        if config.max_repair_attempts:
            self.repair_llm = repair_llm or create_llm(
                config.repair_provider, role="user_guide_repair"
            )
        self.validation_runner = validation_runner or SoftwareValidationRunner(
            config.software_validation
        )
        self.config.output_dir.mkdir(parents=True, exist_ok=True)
        self._configure_file_logging()
        self.policy_sha256 = fingerprint(
            {
                "version": PIPELINE_VERSION,
                "config": config.fingerprint_payload(),
                "prompts": {
                    "combined_verify": ANSWER_VERIFY_PROMPTS,
                    "initial_verify": ANSWER_VERIFY_SYSTEM_PROMPT if config.verification_scope == "answer_only" else USER_GUIDE_INITIAL_VERIFY_SYSTEM_PROMPT,
                    "repair": USER_GUIDE_REPAIR_SYSTEM_PROMPTS,
                    "post_repair_verify": USER_GUIDE_POST_REPAIR_VERIFY_SYSTEM_PROMPT,
                },
                "generation_strategy": QUESTION_ONLY_GENERATION_STRATEGY,
                "schemas": {
                    "generation": USER_GUIDE_GENERATION_SCHEMA,
                    "verify": ANSWER_VERIFY_SCHEMA if config.verification_scope == "answer_only" else USER_GUIDE_VERIFY_SCHEMA,
                    "repair": USER_GUIDE_REPAIR_SCHEMA,
                },
                "max_repairs": config.max_repair_attempts,
                "verification_order": self.verification_order,
            }
        )

    def _configure_file_logging(self) -> None:
        path = (self.config.output_dir / "pipeline.log").resolve()
        for handler in logger.handlers:
            if isinstance(handler, logging.FileHandler) and Path(
                handler.baseFilename
            ).resolve() == path:
                return
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

    @property
    def validation_enabled(self) -> bool:
        return bool(self.config.software_validation.get("enabled", False))

    @property
    def verification_order(self) -> list[str]:
        return ["docker", "sol"] if self.validation_enabled else ["sol"]

    def preflight(self) -> dict[str, Any]:
        if not self.validation_enabled:
            return {"status": "skipped", "reason": "Software validation disabled"}
        return self.validation_runner.preflight()

    def _sample_dir(self, sample: BlueprintSample, input_sha256: str) -> Path:
        return (
            self.config.output_dir
            / ".work"
            / safe_name(sample.sample_id)
            / input_sha256[:16]
            / self.policy_sha256[:16]
        )

    def _generation_stage_key(self, sample: BlueprintSample) -> str:
        return fingerprint(
            {
                "stage": "question_only_generation",
                "question": sample.question,
                "provider": asdict(self.config.generation_provider),
                "strategy": QUESTION_ONLY_GENERATION_STRATEGY,
            }
        )

    def _reused_generation(
        self,
        sample: BlueprintSample,
        reuse_generation_from: Path,
    ) -> tuple[dict[str, Any], Path]:
        source_root = reuse_generation_from.expanduser().resolve()
        manifest = read_json(source_root / "run_manifest.json")
        source_config = manifest.get("config")
        source_provider = (
            source_config.get("generation_provider")
            if isinstance(source_config, dict)
            else None
        )
        if source_provider != asdict(self.config.generation_provider):
            raise ContractError(
                "Reusable generation provider does not match the current configuration"
            )

        sample_root = source_root / ".work" / safe_name(sample.sample_id)
        question_sha256 = fingerprint(sample.question)
        stage_key = self._generation_stage_key(sample)
        generation_paths = sorted(
            sample_root.glob("*/*/generation.json"),
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        for source_path in generation_paths:
            try:
                artifact = read_json(source_path)
                if (
                    artifact.get("stage_key") == stage_key
                    and artifact.get("input_sha256") == question_sha256
                ):
                    return validate_candidate(artifact["candidate"]), source_path
            except (KeyError, OSError, ValueError):
                continue

        raw_paths = sorted(
            sample_root.glob("*/*/generation.raw.json"),
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        for source_path in raw_paths:
            try:
                artifact = read_json(source_path)
                source_input = read_json(source_path.parent / "input.json")
                source_question = source_input["qa"]["question"]
                response = artifact["response"]
                if (
                    artifact.get("prompt_strategy")
                    == QUESTION_ONLY_GENERATION_STRATEGY
                    and source_question == sample.question
                    and isinstance(response, dict)
                ):
                    return (
                        candidate_from_question_only_response(sample.question, response),
                        source_path,
                    )
            except (KeyError, OSError, ValueError):
                continue

        raise ContractError(
            f"No compatible reusable generation found for {sample.sample_id!r} "
            f"under {source_root}"
        )

    def _generate(
        self,
        sample: BlueprintSample,
        sample_dir: Path,
        *,
        force: bool,
        reuse_generation_from: Path | None = None,
    ) -> dict[str, Any]:
        path = sample_dir / "generation.json"
        stage_key = self._generation_stage_key(sample)
        if path.is_file() and not force:
            try:
                cached = read_json(path)
                if cached.get("stage_key") == stage_key:
                    return validate_candidate(cached["candidate"])
            except (KeyError, OSError, ValueError):
                pass
        if reuse_generation_from is not None:
            candidate, source_path = self._reused_generation(
                sample, reuse_generation_from
            )
            logger.info(
                "Question-only generation reused sample_id=%s source=%s",
                sample.sample_id,
                source_path,
            )
            atomic_write_json(
                path,
                {
                    "stage": "question_only_generation",
                    "prompt_strategy": QUESTION_ONLY_GENERATION_STRATEGY,
                    "stage_key": stage_key,
                    "input_sha256": fingerprint(sample.question),
                    "candidate_sha256": fingerprint(candidate),
                    "candidate": candidate,
                    "reused_from": {
                        "artifact": str(source_path),
                        "artifact_sha256": hashlib.sha256(
                            source_path.read_bytes()
                        ).hexdigest(),
                    },
                    "created_at_utc": _utc_now(),
                },
            )
            return candidate
        logger.info("Question-only generation start sample_id=%s", sample.sample_id)
        response = self.generation_llm.complete_question_only(
            question=sample.question,
        )
        atomic_write_json(
            sample_dir / "generation.raw.json",
            {
                "stage": "question_only_generation_raw",
                "prompt_strategy": QUESTION_ONLY_GENERATION_STRATEGY,
                "response": response,
                "created_at_utc": _utc_now(),
            },
        )
        candidate = candidate_from_question_only_response(sample.question, response)
        atomic_write_json(
            path,
            {
                "stage": "question_only_generation",
                "prompt_strategy": QUESTION_ONLY_GENERATION_STRATEGY,
                "stage_key": stage_key,
                "input_sha256": fingerprint(sample.question),
                "candidate_sha256": fingerprint(candidate),
                "candidate": candidate,
                "created_at_utc": _utc_now(),
            },
        )
        return candidate

    def _judge_answer(
        self, sample: BlueprintSample, candidate: dict[str, Any], *,
        review_stage: str, raw_path: Path | None,
    ) -> dict[str, Any]:
        if self.config.answer_verify_mode != "combined_once":
            raise ValueError("Only combined_once Answer verification is supported")
        payload = {"question": sample.question, "answer": answer_review_text(candidate["answer"]),
                   "evidence": copy.deepcopy(sample.evidence)}
        validate_answer_review_input(payload)
        software = normalize_verify_software(sample.source_record.get("software"))
        logger.info("Answer verification start sample_id=%s phase=combined", sample.sample_id)
        parsed = self.judge_llm.complete_json(
            system_prompt=get_answer_verify_prompt(software), payload=payload,
            schema_name=get_answer_verify_protocol(software), schema=ANSWER_VERIFY_SCHEMA,
        )
        if raw_path is not None:
            atomic_write_json(raw_path.with_name("message1-sol.combined.raw.json"), {
                "stage": "answer_verify_raw", "review_phase": "combined",
                "candidate_sha256": fingerprint(candidate), "input_sha256": fingerprint(payload),
                "response": parsed, "created_at_utc": _utc_now(),
            })
        validated = validate_answer_review(parsed, payload["answer"], sample.evidence, software=software)
        reviews = [{"phase": "combined", "response": copy.deepcopy(validated)}]
        result = {
            "schema_version": "user-guide-llm-message-v1", "stage": "llm_verify", "status": "completed",
            "review_stage": review_stage, "candidate_sha256": fingerprint(candidate),
            **validated, "evidence_fallback_used": False, "evidence_provided": True, "verify_mode": self.config.answer_verify_mode, "reviews": reviews,
        }
        if raw_path is not None:
            atomic_write_json(raw_path, {"stage": "answer_verify_raw", "reviews": reviews,
                "candidate_sha256": fingerprint(candidate), "created_at_utc": _utc_now()})
        return result

    def _judge(
        self,
        sample: BlueprintSample,
        candidate: dict[str, Any],
        message2: dict[str, Any],
        *,
        review_stage: str,
        original_candidate: dict[str, Any] | None = None,
        raw_path: Path | None = None,
    ) -> dict[str, Any]:
        if self.config.verification_scope == "answer_only":
            return self._judge_answer(sample, candidate, review_stage=review_stage, raw_path=raw_path)
        payload = {
            "question": sample.question,
            "candidate": copy.deepcopy(candidate),
            "guide_evidence": copy.deepcopy(sample.evidence),
            "message2": copy.deepcopy(message2),
        }
        repair_length_stats: dict[str, Any] | None = None
        if review_stage == "post_repair":
            if original_candidate is None:
                raise ContractError(
                    "Post-repair Sol verification requires the original candidate"
                )
            repair_length_stats = post_repair_length_stats(
                original_candidate, candidate
            )
            payload["original_candidate"] = copy.deepcopy(original_candidate)
            payload["repair_length_stats"] = copy.deepcopy(repair_length_stats)
            prompt = USER_GUIDE_POST_REPAIR_VERIFY_SYSTEM_PROMPT
            schema_name = "klayout_post_repair_verify_v1"
        else:
            prompt = USER_GUIDE_INITIAL_VERIFY_SYSTEM_PROMPT
            schema_name = "klayout_initial_verify_v1"
        logger.info(
            "Sol verification start sample_id=%s stage=%s",
            sample.sample_id,
            review_stage,
        )
        parsed = self.judge_llm.complete_json(
            system_prompt=prompt,
            payload=payload,
            schema_name=schema_name,
            schema=USER_GUIDE_VERIFY_SCHEMA,
        )
        if raw_path is not None:
            atomic_write_json(
                raw_path,
                {
                    "stage": "llm_verify_raw",
                    "review_stage": review_stage,
                    "candidate_sha256": fingerprint(candidate),
                    "original_candidate_sha256": (
                        fingerprint(original_candidate)
                        if original_candidate is not None
                        else None
                    ),
                    "input_sha256": fingerprint(payload),
                    "response": parsed,
                    "created_at_utc": _utc_now(),
                },
            )
        parsed = _validate_sol_response(
            parsed,
            candidate,
            sample.evidence,
            review_stage=review_stage,
            repair_length_stats=repair_length_stats,
        )
        result = {
            "schema_version": "user-guide-llm-message-v1",
            "stage": "llm_verify",
            "status": "completed",
            "review_stage": review_stage,
            "candidate_sha256": fingerprint(candidate),
            **copy.deepcopy(parsed),
        }
        if original_candidate is not None and repair_length_stats is not None:
            result["original_candidate_sha256"] = fingerprint(original_candidate)
            result["repair_length_stats"] = copy.deepcopy(repair_length_stats)
        return result

    def _verify_attempt(
        self,
        sample: BlueprintSample,
        candidate: dict[str, Any],
        *,
        attempt_dir: Path,
        review_stage: str,
        force: bool,
        original_candidate: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        candidate_sha256 = fingerprint(candidate)
        original_candidate_sha256 = (
            fingerprint(original_candidate) if original_candidate is not None else None
        )
        attempt_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(attempt_dir / "candidate.json", candidate)
        docker_path = attempt_dir / "message2-docker.json"
        message2: dict[str, Any] | None = None
        if not self.validation_enabled:
            message2 = {
                "status": "skipped",
                "passed": None,
                "candidate_sha256": candidate_sha256,
                "summary": "Software validation disabled; no Docker or execution checks ran.",
                "result": {"validation_level": "not_run"},
            }
            atomic_write_json(docker_path, message2)
        if self.validation_enabled and docker_path.is_file() and not force:
            try:
                cached = read_json(docker_path)
                if cached.get("candidate_sha256") == candidate_sha256:
                    message2 = cached
            except (OSError, ValueError):
                pass
        if message2 is None:
            message2 = self.validation_runner.verify(
                candidate,
                attempt_dir=attempt_dir,
                candidate_sha256=candidate_sha256,
            )
            message2 = _normalize_question_dependency_failure(sample.question, message2)
            atomic_write_json(docker_path, message2)

        judge_path = attempt_dir / "message1-sol.json"
        if message2.get("status") != "skipped" and not message2["passed"]:
            message1 = skipped_message1(candidate_sha256)
            atomic_write_json(judge_path, message1)
            return message1, message2

        if judge_path.is_file() and not force:
            try:
                cached = read_json(judge_path)
                if (
                    cached.get("candidate_sha256") == candidate_sha256
                    and cached.get("review_stage") == review_stage
                    and cached.get("status") == "completed"
                    and (
                        review_stage != "post_repair"
                        or cached.get("original_candidate_sha256")
                        == original_candidate_sha256
                    )
                ):
                    return cached, message2
            except (OSError, ValueError):
                pass
        message1 = self._judge(
            sample,
            candidate,
            message2,
            review_stage=review_stage,
            original_candidate=original_candidate,
            raw_path=attempt_dir / "message1-sol.raw.json",
        )
        atomic_write_json(judge_path, message1)
        return message1, message2

    def _repair(
        self,
        sample: BlueprintSample,
        candidate: dict[str, Any],
        message1: dict[str, Any],
        message2: dict[str, Any],
        *,
        sample_dir: Path,
        force: bool,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        guide_evidence = copy.deepcopy(sample.evidence)
        citations = guide_evidence.get("citations")
        if not isinstance(citations, list) or not citations:
            raise ContractError("K3 repair requires non-empty guide_evidence")
        payload = {
            "question": sample.question,
            "current_candidate": copy.deepcopy(candidate),
            "cot_paragraphs": _cot_paragraphs(candidate["cot"]),
            "guide_evidence": guide_evidence,
            "message1": copy.deepcopy(message1),
            "message2": copy.deepcopy(message2),
        }
        repair_kind = user_guide_repair_kind(message1, message2)
        if repair_kind is None:
            raise ContractError(_repair_block_reason(message1, message2) or "Repair is blocked")
        prompt = USER_GUIDE_REPAIR_SYSTEM_PROMPTS[repair_kind]
        guide_evidence_sha256 = fingerprint(guide_evidence)
        stage_key = fingerprint(
            {
                "stage": "single_repair",
                "repair_kind": repair_kind,
                "payload": payload,
                "provider": asdict(self.config.repair_provider),
                "prompt": prompt,
                "schema": USER_GUIDE_REPAIR_SCHEMA,
            }
        )
        path = sample_dir / "repair.json"
        raw_path = sample_dir / "repair.raw.json"
        if path.is_file() and not force:
            try:
                cached = read_json(path)
                if cached.get("stage_key") == stage_key:
                    repaired = validate_candidate(cached["candidate"])
                    if (
                        repair_kind == REPAIR_KIND_GROUNDING
                        and repaired["answer"] != candidate["answer"]
                    ):
                        raise ContractError("Grounding repair must not change Answer")
                    return repaired, cached
            except (KeyError, OSError, ValueError):
                pass
        parsed: dict[str, Any] | None = None
        if raw_path.is_file() and not force:
            try:
                cached_raw = read_json(raw_path)
                if cached_raw.get("stage_key") == stage_key and isinstance(
                    cached_raw.get("response"), dict
                ):
                    parsed = cached_raw["response"]
            except (OSError, ValueError):
                pass
        if parsed is None:
            logger.info(
                "Single K3 repair start sample_id=%s kind=%s",
                sample.sample_id,
                repair_kind,
            )
            parsed = self.repair_llm.complete_json(
                system_prompt=prompt,
                payload=payload,
                schema_name=f"klayout_single_{repair_kind}_repair_v1",
                schema=USER_GUIDE_REPAIR_SCHEMA,
            )
            atomic_write_json(
                raw_path,
                {
                    "stage": "single_repair_raw",
                    "repair_kind": repair_kind,
                    "stage_key": stage_key,
                    "input_sha256": fingerprint(payload),
                    "guide_evidence_sha256": guide_evidence_sha256,
                    "response": parsed,
                    "created_at_utc": _utc_now(),
                },
            )
        normalized = _normalize_repair_fields(parsed)
        summary = normalized.get("change_summary")
        if isinstance(summary, str) and len(summary) > 160:
            logger.info("Truncating repair change_summary from %d to 160 chars", len(summary))
            normalized["change_summary"] = summary[:160].rstrip()
        _validate_inline("K3 repair", USER_GUIDE_REPAIR_SCHEMA, normalized)
        repaired_cot = _apply_cot_edits(
            candidate["cot"],
            normalized["cot_edits"],
        )
        repaired = validate_candidate(
            {"answer": normalized["answer"], "cot": repaired_cot}
        )
        if (
            repair_kind == REPAIR_KIND_GROUNDING
            and repaired["answer"] != candidate["answer"]
        ):
            raise ContractError("Grounding repair must not change Answer")
        if repaired == candidate:
            raise ContractError("K3 repair made no change")
        artifact = {
            "stage": "single_repair",
            "repair_kind": repair_kind,
            "stage_key": stage_key,
            "input_sha256": fingerprint(payload),
            "guide_evidence_sha256": guide_evidence_sha256,
            "before_sha256": fingerprint(candidate),
            "after_sha256": fingerprint(repaired),
            "change_summary": normalized["change_summary"],
            "cot_edits": copy.deepcopy(normalized["cot_edits"]),
            "candidate": repaired,
            "created_at_utc": _utc_now(),
        }
        atomic_write_json(path, artifact)
        return repaired, artifact

    def _final_sample(
        self,
        sample: BlueprintSample,
        candidate: dict[str, Any],
        attempt: dict[str, Any],
        *,
        input_sha256: str,
        repair_used: bool,
    ) -> dict[str, Any]:
        final = {
            "schema_version": "user-guide-qa-cot-final-v1",
            "sample_id": sample.sample_id,
            "software": "KLayout",
            "language": sample.language,
            "question": sample.question,
            "answer": render_answer(candidate),
            "qa": {"question": sample.source_record["qa"]["question"], "answer": sample.source_record["qa"]["answer"]},
            "cot": candidate["cot"],
            "repair_used": repair_used,
            "attempt_count": 2 if repair_used else 1,
            "verification": {
                "attempt": attempt["attempt"],
                "candidate_sha256": attempt["candidate_sha256"],
                "docker_passed": None if attempt["message2"].get("status") == "skipped" else bool(attempt["message2"]["passed"]),
                "llm_passed": bool(attempt["message1"]["passed"]),
                "llm_review_stage": attempt["message1"]["review_stage"],
                "scope": self.config.verification_scope,
                "cot_verified": self.config.verification_scope != "answer_only",
            },
            "metadata": {
                "source_schema_version": sample.source_record.get("schema_version"),
                "source_task_id": sample.source_record.get("task_id"),
                "source_input_sha256": input_sha256,
                "verified_answer_sha256": fingerprint(sample.verified_answer),
                "evidence_sha256": fingerprint(sample.evidence),
                "pipeline_version": PIPELINE_VERSION,
                "pipeline_policy_sha256": self.policy_sha256,
            },
        }
        validate_contract("user_guide_final_sample", final)
        return final

    @staticmethod
    def _attempt(
        index: int,
        candidate: dict[str, Any],
        message1: dict[str, Any],
        message2: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "attempt": index,
            "candidate": copy.deepcopy(candidate),
            "candidate_sha256": fingerprint(candidate),
            "message1": copy.deepcopy(message1),
            "message2": copy.deepcopy(message2),
            "passed": bool(message1["passed"] and (message2.get("status") == "skipped" or message2["passed"])),
        }

    def _terminal(
        self,
        sample: BlueprintSample,
        *,
        status: str,
        input_sha256: str,
        attempts: list[dict[str, Any]],
        reason: str,
        final_sample: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": "user-guide-qa-cot-result-v1",
            "sample_id": sample.sample_id,
            "status": status,
            "reason": reason,
            "input_sha256": input_sha256,
            "pipeline_policy_sha256": self.policy_sha256,
            "attempts": attempts,
            "final_sample": final_sample,
            "completed_at_utc": _utc_now(),
        }

    def run_sample(
        self,
        sample: BlueprintSample,
        *,
        force: bool = False,
        reuse_generation_from: Path | None = None,
        retry_infrastructure: bool = False,
    ) -> dict[str, Any]:
        started_at = _utc_now()
        started = time.monotonic()
        result = self._run_sample(
            sample,
            force=force,
            reuse_generation_from=reuse_generation_from,
            retry_infrastructure=retry_infrastructure,
        )
        if "timing" not in result:
            result["timing"] = {
                "started_at_utc": started_at,
                "completed_at_utc": _utc_now(),
                "duration_seconds": round(time.monotonic() - started, 3),
            }
            result_path = self._sample_dir(sample, fingerprint(sample.source_record)) / "result.json"
            atomic_write_json(result_path, result)
        return result

    def _run_sample(
        self,
        sample: BlueprintSample,
        *,
        force: bool = False,
        reuse_generation_from: Path | None = None,
        retry_infrastructure: bool = False,
    ) -> dict[str, Any]:
        if force and retry_infrastructure:
            raise ValueError("force and retry_infrastructure are mutually exclusive")
        input_sha256 = fingerprint(sample.source_record)
        sample_dir = self._sample_dir(sample, input_sha256)
        result_path = sample_dir / "result.json"
        if result_path.is_file() and not force:
            try:
                cached = read_json(result_path)
                if (
                    cached.get("input_sha256") == input_sha256
                    and cached.get("pipeline_policy_sha256") == self.policy_sha256
                ):
                    if not (
                        retry_infrastructure
                        and cached.get("status") == "infrastructure_failed"
                    ):
                        return cached
                    logger.info(
                        "Retrying cached infrastructure failure sample_id=%s",
                        sample.sample_id,
                    )
            except (OSError, ValueError):
                pass
        sample_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(sample_dir / "input.json", sample.source_record)
        logger.info("Pipeline sample start sample_id=%s", sample.sample_id)
        try:
            candidate = self._generate(
                sample,
                sample_dir,
                force=force,
                reuse_generation_from=reuse_generation_from,
            )
        except ContractError as exc:
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=[],
                reason=f"Question-only generation was invalid: {exc}",
            )
            atomic_write_json(result_path, result)
            return result
        except Exception as exc:
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=[],
                reason=f"Question-only generation failed: {type(exc).__name__}: {exc}",
            )
            atomic_write_json(result_path, result)
            return result

        attempts: list[dict[str, Any]] = []
        try:
            message1, message2 = self._verify_attempt(
                sample,
                candidate,
                attempt_dir=sample_dir / "attempt-000",
                review_stage="initial",
                force=force,
            )
        except Exception as exc:
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=[],
                reason=f"Initial verification failed technically: {type(exc).__name__}: {exc}",
            )
            atomic_write_json(result_path, result)
            return result
        first = self._attempt(0, candidate, message1, message2)
        attempts.append(first)
        atomic_write_json(sample_dir / "attempt-000.json", first)
        if first["passed"]:
            final = self._final_sample(
                sample,
                candidate,
                first,
                input_sha256=input_sha256,
                repair_used=False,
            )
            result = self._terminal(
                sample,
                status="accepted",
                input_sha256=input_sha256,
                attempts=attempts,
                reason="Initial Docker and Sol verification passed." if self.validation_enabled else "Initial Sol verification passed; software validation skipped.",
                final_sample=final,
            )
            atomic_write_json(result_path, result)
            return result
        if message2.get("infrastructure_failure"):
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=message2["summary"],
            )
            atomic_write_json(result_path, result)
            return result
        if message2.get("status") != "skipped" and not message2["passed"] and not message2.get("repairable"):
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=attempts,
                reason="Docker failure was not classified as an answer repair.",
            )
            atomic_write_json(result_path, result)
            return result

        if self.config.max_repair_attempts == 0:
            failed_message = message2 if message2.get("status") != "skipped" and not message2["passed"] else message1
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=f"Initial verification failed; repair disabled: {failed_message['summary']}",
            )
            atomic_write_json(result_path, result)
            return result

        repair_block_reason = _repair_block_reason(message1, message2)
        if repair_block_reason is not None:
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=repair_block_reason,
            )
            atomic_write_json(result_path, result)
            return result

        try:
            repaired, repair_artifact = self._repair(
                sample,
                candidate,
                message1,
                message2,
                sample_dir=sample_dir,
                force=force,
            )
            first["repair"] = repair_artifact
            atomic_write_json(sample_dir / "attempt-000.json", first)
        except ContractError as exc:
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=f"Single repair was invalid: {exc}",
            )
            atomic_write_json(result_path, result)
            return result
        except Exception as exc:
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=f"Single repair failed technically: {type(exc).__name__}: {exc}",
            )
            atomic_write_json(result_path, result)
            return result

        try:
            second_message1, second_message2 = self._verify_attempt(
                sample,
                repaired,
                attempt_dir=sample_dir / "attempt-001",
                review_stage="post_repair",
                force=force,
                original_candidate=candidate,
            )
        except Exception as exc:
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=f"Post-repair verification failed technically: {type(exc).__name__}: {exc}",
            )
            atomic_write_json(result_path, result)
            return result
        second = self._attempt(1, repaired, second_message1, second_message2)
        attempts.append(second)
        atomic_write_json(sample_dir / "attempt-001.json", second)
        if second["passed"]:
            final = self._final_sample(
                sample,
                repaired,
                second,
                input_sha256=input_sha256,
                repair_used=True,
            )
            result = self._terminal(
                sample,
                status="accepted",
                input_sha256=input_sha256,
                attempts=attempts,
                reason="Single repair passed Docker and final Sol verification.",
                final_sample=final,
            )
        elif second_message2.get("infrastructure_failure"):
            result = self._terminal(
                sample,
                status="infrastructure_failed",
                input_sha256=input_sha256,
                attempts=attempts,
                reason=second_message2["summary"],
            )
        else:
            result = self._terminal(
                sample,
                status="rejected",
                input_sha256=input_sha256,
                attempts=attempts,
                reason="The repaired candidate failed its final Docker/Sol verification.",
            )
        atomic_write_json(result_path, result)
        return result

    def run_file(
        self,
        input_path: Path,
        *,
        limit: int | None = None,
        force: bool = False,
        reuse_generation_from: Path | None = None,
        retry_infrastructure: bool = False,
    ) -> list[dict[str, Any]]:
        started_at = _utc_now()
        started = time.monotonic()
        if force and retry_infrastructure:
            raise ValueError("force and retry_infrastructure are mutually exclusive")
        resolved_input = input_path.expanduser().resolve()
        samples: list[BlueprintSample] = []
        ids: set[str] = set()
        for line_number, record in iter_jsonl(resolved_input):
            sample = normalize_blueprint_record(
                record,
                input_path=resolved_input,
                line_number=line_number,
            )
            if sample.sample_id in ids:
                raise ValueError(f"Duplicate sample_id {sample.sample_id!r}")
            ids.add(sample.sample_id)
            samples.append(sample)
            if limit is not None and len(samples) >= limit:
                break
        if not samples:
            raise ValueError(f"Input contains no records: {resolved_input}")
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive")

        manifest = {
            "pipeline_version": PIPELINE_VERSION,
            "pipeline_policy_sha256": self.policy_sha256,
            "input_path": str(resolved_input),
            "input_file_sha256": hashlib.sha256(resolved_input.read_bytes()).hexdigest(),
            "selected_count": len(samples),
            "workers": self.config.workers,
            "verification_order": self.verification_order,
            "max_repair_attempts": self.config.max_repair_attempts,
            "reuse_generation_from": (
                str(reuse_generation_from.expanduser().resolve())
                if reuse_generation_from is not None
                else None
            ),
            "retry_infrastructure": retry_infrastructure,
            "created_at_utc": _utc_now(),
            "config": self.config.fingerprint_payload(),
        }
        atomic_write_json(self.config.output_dir / "run_manifest.json", manifest)
        indexed: dict[int, dict[str, Any]] = {}
        if self.config.workers == 1:
            for index, sample in enumerate(samples):
                indexed[index] = self.run_sample(
                    sample,
                    force=force,
                    reuse_generation_from=reuse_generation_from,
                    retry_infrastructure=retry_infrastructure,
                )
        else:
            with ThreadPoolExecutor(max_workers=self.config.workers) as executor:
                futures = {
                    executor.submit(
                        self.run_sample,
                        sample,
                        force=force,
                        reuse_generation_from=reuse_generation_from,
                        retry_infrastructure=retry_infrastructure,
                    ): index
                    for index, sample in enumerate(samples)
                }
                for future in as_completed(futures):
                    indexed[futures[future]] = future.result()
        results = [indexed[index] for index in range(len(samples))]
        accepted = [
            item["final_sample"] for item in results if item["status"] == "accepted"
        ]
        rejected = [item for item in results if item["status"] == "rejected"]
        infrastructure = [
            item for item in results if item["status"] == "infrastructure_failed"
        ]
        source_qa = {sample.sample_id: sample.source_record["qa"] for sample in samples}
        for item in accepted:
            golden = source_qa[item["sample_id"]]
            item["qa"] = {"question": golden["question"], "answer": golden["answer"]}
        atomic_write_json(self.config.output_dir / "final_samples.json", accepted)
        atomic_write_jsonl(self.config.output_dir / "final_samples.jsonl", accepted)
        atomic_write_jsonl(self.config.output_dir / "rejected_samples.jsonl", rejected)
        atomic_write_jsonl(
            self.config.output_dir / "infrastructure_failures.jsonl", infrastructure
        )
        counts = Counter(item["status"] for item in results)
        atomic_write_jsonl(
            self.config.output_dir / "sample_timings.jsonl",
            [
                {"sample_id": item["sample_id"], "status": item["status"],
                 "reason": item["reason"], **item["timing"]}
                for item in results
            ],
        )
        atomic_write_json(
            self.config.output_dir / "run_summary.json",
            {
                "pipeline_version": PIPELINE_VERSION,
                "pipeline_policy_sha256": self.policy_sha256,
                "input_count": len(results),
                "max_repair_attempts": self.config.max_repair_attempts,
                "started_at_utc": started_at,
                "duration_seconds": round(time.monotonic() - started, 3),
                "status_counts": dict(sorted(counts.items())),
                "repair_used_count": sum(
                    bool(item.get("final_sample", {}).get("repair_used"))
                    for item in results
                    if isinstance(item.get("final_sample"), dict)
                ),
                "completed_at_utc": _utc_now(),
            },
        )
        logger.info("Pipeline run complete counts=%s", dict(counts))
        return results
