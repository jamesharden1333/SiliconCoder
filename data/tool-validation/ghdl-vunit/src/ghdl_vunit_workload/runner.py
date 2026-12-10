"""Compile mounted VHDL-2008 sources without judging test semantics."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

RUN_SCHEMAS = {"zhiman.eval/ghdl-compile-run/1.0", "zhiman.eval/ghdl-vunit-run/1.0"}
BENCHMARKS = {"ghdl-compile", "ghdl-vunit-tests"}
CASE_RESULT_SCHEMA = "zhiman.eval/ghdl-compile-case-result/1.0"
WORKLOAD_RESULT_SCHEMA = "zhiman.eval/ghdl-compile-workload-result/1.0"
SUPPORTED_SUFFIXES = {".vhd", ".vhdl"}


class InputError(ValueError):
    """The mounted run plan is malformed or references unsafe input."""


def load_plan(path: Path) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read run plan {path}: {error}") from error
    if not isinstance(plan, dict) or plan.get("schema") not in RUN_SCHEMAS:
        raise InputError(f"unsupported run schema: {getattr(plan, 'get', lambda _key: None)('schema')!r}")
    if plan.get("benchmark") not in BENCHMARKS:
        raise InputError(f"unsupported benchmark: {plan.get('benchmark')!r}")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InputError("run plan must contain at least one case")
    return plan


def resolve_source(dataset_root: Path, value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise InputError("source must be a non-empty relative path")
    relative = Path(value)
    if relative.is_absolute():
        raise InputError("source must be relative to the dataset directory")
    root = dataset_root.resolve()
    source = (root / relative).resolve()
    try:
        source.relative_to(root)
    except ValueError as error:
        raise InputError(f"source escapes the dataset directory: {value}") from error
    if not source.is_file():
        raise InputError(f"source does not exist: {value}")
    if source.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise InputError(f"source must end in .vhd or .vhdl: {value}")
    return source


def resolve_sources(dataset_root: Path, values: object) -> list[Path]:
    if not isinstance(values, list) or not values:
        raise InputError("case files must be a non-empty list")
    sources = [resolve_source(dataset_root, value) for value in values]
    if len({source.resolve() for source in sources}) != len(sources):
        raise InputError("case files must not contain duplicates")
    return sources


def timeout_seconds() -> int:
    raw = os.getenv("GHDL_VUNIT_TIMEOUT_SECONDS", "300")
    try:
        value = int(raw)
    except ValueError as error:
        raise InputError("GHDL_VUNIT_TIMEOUT_SECONDS must be an integer") from error
    if value < 1 or value > 3600:
        raise InputError("GHDL_VUNIT_TIMEOUT_SECONDS must be between 1 and 3600")
    return value


def inspect_xunit(path: Path) -> tuple[int, int]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as error:
        raise RuntimeError(f"cannot read VUnit xUnit report: {error}") from error
    testcases = root.findall(".//testcase")
    failures = root.findall(".//failure") + root.findall(".//error")
    if not testcases:
        raise RuntimeError("VUnit xUnit report contains no test cases")
    return len(testcases), len(failures)


def run_case(
    case: dict[str, Any], index: int, dataset_root: Path, native_root: Path, timeout: int,
    run_tests: bool = False,
) -> dict[str, Any]:
    case_id = case.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise InputError(f"case {index} must have a non-empty caseId")
    sources = resolve_sources(dataset_root, case.get("files"))
    artifact_dir = native_root / f"case-{index:06d}"
    artifact_dir.mkdir(parents=True, exist_ok=False)
    log = artifact_dir / "compile.log"
    report = artifact_dir / "xunit.xml"
    output = artifact_dir / "vunit-output"
    relative_sources = [str(source.relative_to(dataset_root.resolve())) for source in sources]
    command = [
        sys.executable,
        "-m",
        "ghdl_vunit_workload.vunit_driver",
        "--source-root",
        str(dataset_root.resolve()),
        "--output-path",
        str(output),
    ]
    for source in relative_sources:
        command.extend(["--source", source])
    if run_tests:
        command.extend(["--run-tests", "--xunit-xml", str(report)])

    started = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
        exit_code = completed.returncode
        diagnostics = completed.stdout
    except subprocess.TimeoutExpired as error:
        timed_out = True
        exit_code = 124
        captured = error.stdout or ""
        diagnostics = captured.decode(errors="replace") if isinstance(captured, bytes) else captured
        diagnostics += f"\nGHDL compilation exceeded the {timeout}s timeout\n"
    log.write_text("$ " + " ".join(command) + "\n" + diagnostics, encoding="utf-8")
    print(diagnostics, end="" if diagnostics.endswith("\n") else "\n", flush=True)

    tests = failures = 0
    report_error = None
    if run_tests and exit_code == 0:
        try:
            tests, failures = inspect_xunit(report)
        except RuntimeError as error:
            report_error = str(error)
    passed = exit_code == 0 and (not run_tests or (tests > 0 and failures == 0 and report_error is None))
    error_message = None
    if not passed:
        if timed_out:
            error_message = f"GHDL compilation exceeded the {timeout}s timeout"
        elif exit_code != 0:
            action = "GHDL/VUnit" if run_tests else "GHDL compilation"
            error_message = f"{action} exited with status {exit_code}"
        else:
            error_message = report_error or f"VUnit reported {failures} failed tests"
    result: dict[str, Any] = {
        "schema": CASE_RESULT_SCHEMA,
        "caseId": case_id,
        "benchmark": "ghdl-vunit-tests" if run_tests else "ghdl-compile",
        "dataset": "vhdl-compile-cases",
        "status": "PASSED" if passed else "FAILED",
        "score": 1 if passed else 0,
        "validation_level": "submitted_tests" if run_tests else "compile_execution",
        "semantic_validation": "submitted_tests" if run_tests else "not_performed",
        "durationMs": round((time.monotonic() - started) * 1000),
        "artifacts": {"log": str(log.relative_to(native_root.parent))},
        "raw": {
            "exitCode": exit_code,
            "tests": tests,
            "failures": failures,
            "sourceSha256": {
                relative: hashlib.sha256(source.read_bytes()).hexdigest()
                for relative, source in zip(relative_sources, sources)
            },
        },
    }
    if report.is_file() and report.stat().st_size:
        result["artifacts"]["xunit"] = str(report.relative_to(native_root.parent))
    if error_message:
        result["error"] = error_message
        result["failure"] = {
            "category": "timeout" if timed_out else "code_error",
            "domain": "transient" if timed_out else "answer",
            "type": "validation_timeout" if timed_out else "vunit_test_failure" if run_tests and exit_code == 0 else "vhdl_compile_error",
            "retryable": timed_out,
            "responsible_party": "platform" if timed_out else "answer",
            "summary": error_message,
            "evidence": [diagnostics.strip()[-1024:] or error_message],
            "recommended_route": "retry_validation" if timed_out else "repair_answer",
        }
    return result


def execute(plan_path: Path, dataset_root: Path, output_root: Path) -> dict[str, Any]:
    plan = load_plan(plan_path)
    dataset_root = dataset_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    native_root = output_root / "native"
    native_root.mkdir(exist_ok=True)
    timeout = timeout_seconds()
    results: list[dict[str, Any]] = []
    for index, case in enumerate(plan["cases"]):
        if not isinstance(case, dict):
            raise InputError(f"case {index} must be an object")
        run_tests = bool(case.get("runTests")) or plan.get("benchmark") == "ghdl-vunit-tests"
        results.append(run_case(case, index, dataset_root, native_root, timeout, run_tests))
    (output_root / "case-results.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in results), encoding="utf-8"
    )
    passed = sum(item["status"] == "PASSED" for item in results)
    ran_tests = any(result["benchmark"] == "ghdl-vunit-tests" for result in results)
    summary = {
        "schema": WORKLOAD_RESULT_SCHEMA,
        "phase": "SUCCEEDED" if passed == len(results) else "FAILED",
        "outcome": "PASS" if passed == len(results) else "FAIL",
        "benchmark": "ghdl-vunit-tests" if ran_tests else "ghdl-compile",
        "dataset": "vhdl-compile-cases",
        "validationLevel": "submitted_tests" if ran_tests else "compile_execution",
        "semanticValidation": "submitted_tests" if ran_tests else "not_performed",
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "caseResults": "case-results.jsonl",
    }
    failed = next((result for result in results if result["status"] != "PASSED"), None)
    if failed is not None:
        summary["failure"] = failed["failure"]
    (output_root / "workload-result.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    status_root = output_root.parent / "status"
    status_root.mkdir(parents=True, exist_ok=True)
    (status_root / "completed.marker").write_text("completed\n", encoding="utf-8")
    return summary
