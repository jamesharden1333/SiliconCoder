#!/usr/bin/env python3
"""Normalize tool-specific validation artifacts into the CLI result contract."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCHEMA = "zhiman.eval/software-validation-result/1.2"
LEGACY_SCHEMAS = {
    "zhiman.eval/software-validation-result/1.0",
    "zhiman.eval/software-validation-result/1.1",
}
PASS = {"pass", "passed", "success", "succeeded"}
FAIL = {"fail", "failed", "error", "errored"}
SKIP = {"skip", "skipped", "disabled", "not_run", "not-run"}


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def normalized_status(value: Any, fallback: str = "failed") -> str:
    status = str(value or "").strip().lower()
    if status in PASS:
        return "passed"
    if status in SKIP:
        return "skipped"
    if status in FAIL:
        return "failed"
    return fallback


def error_message(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for key in ("message", "error", "reason", "stderr"):
            if value.get(key):
                return str(value[key]).strip()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def case_to_test(case: dict[str, Any], index: int) -> dict[str, Any]:
    message = error_message(
        case.get("error") or case.get("message") or case.get("failure")
    )
    test: dict[str, Any] = {
        "name": str(
            case.get("caseId")
            or case.get("name")
            or case.get("id")
            or f"case-{index:06d}"
        ),
        "status": normalized_status(case.get("status") or case.get("outcome")),
    }
    duration = case.get("duration_ms", case.get("durationMs"))
    if isinstance(duration, (int, float)) and duration >= 0:
        test["duration_ms"] = int(duration)
    if message:
        test["message"] = message[:4096]
    artifacts = case.get("artifacts")
    if isinstance(artifacts, dict):
        test["artifacts"] = artifacts
    return test


def tests_from_xunit(path: Path) -> list[dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    root = ET.parse(path).getroot()
    for index, case in enumerate(root.iter("testcase")):
        failure = next(iter(case.findall("failure") + case.findall("error")), None)
        skipped = next(iter(case.findall("skipped")), None)
        status = (
            "failed"
            if failure is not None
            else "skipped"
            if skipped is not None
            else "passed"
        )
        name = case.attrib.get("name") or f"case-{index:06d}"
        classname = case.attrib.get("classname")
        test: dict[str, Any] = {
            "name": f"{classname}.{name}" if classname else name,
            "status": status,
        }
        try:
            test["duration_ms"] = round(float(case.attrib.get("time", "0")) * 1000)
        except ValueError:
            pass
        node = failure if failure is not None else skipped
        if node is not None:
            message = node.attrib.get("message") or (node.text or "").strip()
            if message:
                test["message"] = message[:4096]
        tests.append(test)
    return tests


def load_tests(root: Path, workload: dict[str, Any]) -> list[dict[str, Any]]:
    embedded = workload.get("cases")
    if isinstance(embedded, list):
        return [
            case_to_test(case, index)
            for index, case in enumerate(embedded)
            if isinstance(case, dict)
        ]

    relative = workload.get("caseResults")
    if not isinstance(relative, str) or not relative:
        return []
    path = (root / relative).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return []
    if not path.is_file():
        return []
    try:
        if path.suffix.lower() == ".xml":
            return tests_from_xunit(path)
        if path.suffix.lower() == ".jsonl":
            cases = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            tests: list[dict[str, Any]] = []
            for index, case in enumerate(cases):
                if not isinstance(case, dict):
                    continue
                artifacts = case.get("artifacts")
                xunit = artifacts.get("xunit") if isinstance(artifacts, dict) else None
                xunit_path = (
                    (root / xunit).resolve() if isinstance(xunit, str) else None
                )
                if xunit_path is not None:
                    try:
                        xunit_path.relative_to(root.resolve())
                    except ValueError:
                        xunit_path = None
                if xunit_path is not None and xunit_path.is_file():
                    expanded = tests_from_xunit(xunit_path)
                    case_name = str(case.get("caseId") or f"case-{index:06d}")
                    for test in expanded:
                        test["name"] = f"{case_name}/{test['name']}"
                    tests.extend(expanded)
                else:
                    tests.append(case_to_test(case, index))
            return tests
        payload = read_json(path)
        if isinstance(payload, list):
            return [
                case_to_test(case, index)
                for index, case in enumerate(payload)
                if isinstance(case, dict)
            ]
        if isinstance(payload, dict) and isinstance(payload.get("cases"), list):
            return [
                case_to_test(case, index)
                for index, case in enumerate(payload["cases"])
                if isinstance(case, dict)
            ]
    except (ET.ParseError, json.JSONDecodeError, OSError):
        return []
    return []


def diagnostics_error(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    lines = [
        line.rstrip()
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if not lines:
        return None
    message = "\n".join(lines[-20:])[-4096:]
    error: dict[str, Any] = {"type": "validation_error", "message": message}
    python_locations = re.findall(
        r'^\s*File "([^"]+)", line (\d+)', message, re.MULTILINE
    )
    compiler_locations = re.findall(
        r"^([^:\n]+):(\d+)(?::\d+)?:\s*(?:fatal\s+)?error:", message, re.MULTILINE
    )
    if python_locations:
        error["file"], line = python_locations[-1]
        error["line"] = int(line)
    elif compiler_locations:
        error["file"], line = compiler_locations[-1]
        error["line"] = int(line)
    exception = re.search(
        r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)):\s*(.+)$", message, re.MULTILINE
    )
    if exception:
        error["type"] = exception.group(1)
    return error


def summary_from_tests(tests: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(tests),
        "passed": sum(test["status"] == "passed" for test in tests),
        "failed": sum(test["status"] == "failed" for test in tests),
        "skipped": sum(test["status"] == "skipped" for test in tests),
    }


def _failure(
    *,
    domain: str,
    failure_type: str,
    retryable: bool,
    responsible_party: str,
    summary: str,
    evidence: list[str],
    recommended_route: str,
) -> dict[str, Any]:
    bounded_evidence = [item.strip()[-1024:] for item in evidence if item.strip()]
    failure_category = "infrastructure_error"
    normalized_type = failure_type.casefold()
    if "timeout" in normalized_type:
        failure_category = "timeout"
    elif any(marker in normalized_type for marker in ("dependency", "fixture", "image", "license")):
        failure_category = "dependency_missing"
    elif domain == "answer":
        failure_category = "code_error"
    return {
        "category": failure_category,
        "domain": domain,
        "type": failure_type,
        "retryable": retryable,
        "responsible_party": responsible_party,
        "summary": summary.strip()[:2048],
        "evidence": bounded_evidence[:5] or [summary.strip()[:1024]],
        "recommended_route": recommended_route,
    }


def _preserved_failure(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    summary = str(value.get("summary") or "").strip()
    evidence = value.get("evidence")
    if not summary or not isinstance(evidence, list):
        return None
    return _failure(
        domain=str(value.get("domain") or "unknown"),
        failure_type=str(value.get("type") or "validation_error"),
        retryable=bool(value.get("retryable")),
        responsible_party=str(value.get("responsible_party") or "unknown"),
        summary=summary,
        evidence=[str(item) for item in evidence],
        recommended_route=str(value.get("recommended_route") or "manual_review"),
    )


def classify_failure(
    *,
    base: dict[str, Any],
    errors: list[dict[str, Any]],
    diagnostics_path: Path | None,
    software: str,
    exit_code: int,
) -> dict[str, Any]:
    preserved = _preserved_failure(base.get("failure"))
    if preserved is not None:
        return preserved

    messages = [str(item.get("message") or "").strip() for item in errors]
    if diagnostics_path is not None and diagnostics_path.is_file():
        messages.append(
            diagnostics_path.read_text(encoding="utf-8", errors="replace")[-4096:]
        )
    evidence = [item for item in messages if item]
    text = "\n".join(evidence).lower()

    if re.search(
        r"(?:command not found|executable file not found|no such file or directory: ['\"]docker|"
        r"docker: not found)",
        text,
    ):
        return _failure(
            domain="environment",
            failure_type="validator_dependency_missing",
            retryable=False,
            responsible_party="validator",
            summary="A required validator executable is unavailable.",
            evidence=evidence,
            recommended_route="infrastructure_blocked",
        )
    if re.search(
        r"cannot connect to the docker daemon|connection reset|tls handshake timeout|"
        r"temporary failure|connection timed out",
        text,
    ):
        return _failure(
            domain="transient",
            failure_type="validator_unavailable",
            retryable=True,
            responsible_party="platform",
            summary="The validation runtime is temporarily unavailable.",
            evidence=evidence,
            recommended_route="retry_validation",
        )
    if re.search(r"pull access denied|manifest unknown|no such image", text):
        return _failure(
            domain="environment",
            failure_type="validator_image_unavailable",
            retryable=False,
            responsible_party="validator",
            summary="The configured validator image is unavailable.",
            evidence=evidence,
            recommended_route="infrastructure_blocked",
        )
    if re.search(r"license checkout failed|license server|unable to checkout.*license", text):
        return _failure(
            domain="environment",
            failure_type="license_unavailable",
            retryable=True,
            responsible_party="validator",
            summary="The validator could not obtain a required software license.",
            evidence=evidence,
            recommended_route="retry_validation",
        )
    if re.search(r"timed out|timeout|exceeded the \d+s timeout", text):
        return _failure(
            domain="transient",
            failure_type="validation_timeout",
            retryable=True,
            responsible_party="platform",
            summary="Validation exceeded its configured time limit.",
            evidence=evidence,
            recommended_route="retry_validation",
        )

    if software.casefold() == "klayout-runset":
        if re.search(
            r"runset must be|supported runset formats|unsupported runset format|"
            r"klayout rejected or failed|syntax error|exceeded the \d+s runset timeout",
            text,
        ):
            return _failure(
                domain="answer",
                failure_type="runset_execution_error",
                retryable=False,
                responsible_party="answer",
                summary="The submitted KLayout runset failed validation or execution.",
                evidence=evidence,
                recommended_route="repair_answer",
            )
        if re.search(r"fixture|schematic\.cdl|input\.oas", text):
            return _failure(
                domain="environment",
                failure_type="validator_fixture_unavailable",
                retryable=False,
                responsible_party="validator",
                summary="The KLayout runset harness fixture is unavailable.",
                evidence=evidence,
                recommended_route="infrastructure_blocked",
            )

    if software.casefold() == "openfoam":
        if re.search(
            r"missing regular case file|input must be an openfoam case|"
            r"dynamic or external directive is not allowed|"
            r"only the incompressiblefluid solver module is allowed",
            text,
        ):
            return _failure(
                domain="answer",
                failure_type="invalid_submission",
                retryable=False,
                responsible_party="answer",
                summary="The submitted OpenFOAM case violates the validator input contract.",
                evidence=evidence,
                recommended_route="repair_answer",
            )
        if re.search(
            r"foam fatal|floating point exception|openfoam failed|"
            r"solver did not write a final u field|final field failed",
            text,
        ):
            return _failure(
                domain="answer",
                failure_type="runtime_error",
                retryable=False,
                responsible_party="answer",
                summary="The submitted OpenFOAM case failed during execution or artifact validation.",
                evidence=evidence,
                recommended_route="repair_answer",
            )

    legacy = str(base.get("schema") or "") in LEGACY_SCHEMAS or not base
    return _failure(
        domain="unknown",
        failure_type="legacy_unclassified" if legacy else "validation_error",
        retryable=False,
        responsible_party="unknown",
        summary=(
            "A legacy validation result failed without a reliable failure classification."
            if legacy
            else "Validation failed without a reliable failure classification."
        ),
        evidence=evidence or [f"{software} validation exited with status {exit_code}"],
        recommended_route="manual_review",
    )


def normalize(
    result_path: Path | None,
    diagnostics_path: Path | None,
    software: str,
    exit_code: int,
    output_directory: Path | None,
) -> dict[str, Any]:
    base: dict[str, Any] = {}
    if result_path is not None and result_path.is_file():
        payload = read_json(result_path)
        if isinstance(payload, dict):
            base = payload

    root = result_path.parent if result_path is not None else output_directory
    workload: dict[str, Any] = {}
    if root is not None:
        workload_name = base.get("workload_result")
        candidates = (
            [(root / workload_name).resolve()] if isinstance(workload_name, str) else []
        )
        candidates.append(root / "workload-result.json")
        for candidate in candidates:
            try:
                candidate.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                payload = read_json(candidate)
                if isinstance(payload, dict):
                    workload = payload
                break

    status = "succeeded" if exit_code == 0 else "failed"
    tests = load_tests(root, workload) if root is not None else []
    if not tests:
        tests = [
            {
                "name": f"{software}-validation",
                "status": "passed" if exit_code == 0 else "failed",
            }
        ]
    summary = summary_from_tests(tests)

    errors: list[dict[str, Any]] = []
    for test in tests:
        if test["status"] == "failed" and test.get("message"):
            errors.append(
                {
                    "type": "test_failure",
                    "test": test["name"],
                    "message": test["message"],
                }
            )
    if exit_code != 0 and not errors:
        diagnostic = diagnostics_error(diagnostics_path)
        if diagnostic:
            errors.append(diagnostic)
        else:
            errors.append(
                {
                    "type": "validation_error",
                    "message": f"{software} validation exited with status {exit_code}",
                }
            )

    result: dict[str, Any] = {
        "schema": SCHEMA,
        "status": status,
        "exit_code": exit_code,
        "software": str(base.get("software") or software),
        "version": str(base.get("version") or "unknown"),
        "platform": str(base.get("platform") or "linux/amd64"),
        "duration_ms": int(base.get("duration_ms") or 0),
        "validation_level": str(
            base.get("validation_level")
            or workload.get("validationLevel")
            or "compile_execution"
        ),
        "semantic_validation": str(
            base.get("semantic_validation")
            or workload.get("semanticValidation")
            or "not_performed"
        ),
        "summary": summary,
        "tests": tests,
        "errors": errors,
        "failure": (
            None
            if exit_code == 0
            else classify_failure(
                base=(
                    {**base, "failure": workload.get("failure")}
                    if isinstance(workload.get("failure"), dict)
                    and not isinstance(base.get("failure"), dict)
                    else base
                ),
                errors=errors,
                diagnostics_path=diagnostics_path,
                software=software,
                exit_code=exit_code,
            )
        ),
        "artifact": base.get("artifact"),
        "log": base.get("log"),
    }
    default_assets = base.get("default_assets", workload.get("defaultAssets"))
    if isinstance(default_assets, list):
        result["default_assets"] = [str(item) for item in default_assets]
    for metadata_field in ("scope", "top"):
        if metadata_field in base:
            result[metadata_field] = base[metadata_field]
    if output_directory is not None:
        result["output_directory"] = str(output_directory.resolve())
    if workload:
        result["workload_result"] = (
            base.get("workload_result") or "workload-result.json"
        )
    return result


def atomic_write(path: Path, result: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    os.replace(temporary, path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", type=Path)
    parser.add_argument("--diagnostics", type=Path)
    parser.add_argument("--software", required=True)
    parser.add_argument("--exit-code", required=True, type=int)
    parser.add_argument("--output-directory", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = normalize(
        args.result,
        args.diagnostics,
        args.software,
        args.exit_code,
        args.output_directory,
    )
    if args.write and args.result is not None:
        atomic_write(args.result, result)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
