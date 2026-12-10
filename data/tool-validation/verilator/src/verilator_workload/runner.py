"""Verilator workload runner: executes a run plan against Verilator.

Follows the software-validation workload contract:
- input: /workspace/input/run.json (plan) + /workspace/input/dataset/ (sources)
- output: /workspace/output/workload-result.json + /workspace/output/native/case-<n>/
- status:  /workspace/status/ (reserved)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

RUN_SCHEMA = "zhiman.eval/verilator-run/1.0"
WORKLOAD_RESULT_SCHEMA = "zhiman.eval/verilator-workload-result/1.1"
TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
SUPPORTED_SUFFIXES = {".v", ".sv"}
TB_PATTERNS = ("tb_", "_tb")
# shell metacharacters rejected in command-sequence mode (model output = command)
SHELL_META_RE = re.compile(r"""[;&|`$()<>{}'"\\]""")


class InputError(ValueError):
    """The mounted run plan is malformed or references unsafe input."""


def load_plan(path: Path) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read run plan {path}: {error}") from error
    if plan.get("schema") != RUN_SCHEMA:
        raise InputError(f"unsupported run schema: {plan.get('schema')!r}")
    if plan.get("benchmark") != "verilator-verification":
        raise InputError(f"unsupported benchmark: {plan.get('benchmark')!r}")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InputError("run plan must contain at least one case")
    return plan


def resolve_source(dataset_root: Path, value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise InputError("case source must be a non-empty relative path")
    relative = Path(value)
    if relative.is_absolute():
        raise InputError("case source must be relative to the dataset directory")
    root = dataset_root.resolve()
    source = (root / relative).resolve()
    try:
        source.relative_to(root)
    except ValueError as error:
        raise InputError(f"case source escapes the dataset directory: {value}") from error
    if not source.is_file():
        raise InputError(f"case source does not exist: {value}")
    if source.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise InputError(f"case source must end in .v or .sv: {value}")
    return source


def resolve_sources(dataset_root: Path, values: object) -> list[Path]:
    if not isinstance(values, list) or not values:
        raise InputError("case files must be a non-empty list of relative paths")
    return [resolve_source(dataset_root, value) for value in values]


def validate_commands(commands: object) -> list[str]:
    if not isinstance(commands, list) or not commands:
        raise InputError("case commands must be a non-empty list of strings")
    cleaned: list[str] = []
    for index, raw in enumerate(commands):
        if not isinstance(raw, str) or not raw.strip():
            raise InputError(f"command {index} must be a non-empty string")
        line = raw.strip()
        if line.startswith("#"):
            continue
        if not re.match(r"^(?:[A-Za-z0-9_./-]*/)?verilator(?: .*)?$", line):
            raise InputError(f"command {index} must start with 'verilator': {line!r}")
        if SHELL_META_RE.search(line):
            raise InputError(f"command {index} contains forbidden shell metacharacter: {line!r}")
        cleaned.append(line)
    if not cleaned:
        raise InputError("commands file contains no runnable commands")
    return cleaned


def timeout_seconds() -> int:
    raw = os.getenv("VERILATOR_TIMEOUT_SECONDS", "120")
    try:
        value = int(raw)
    except ValueError as error:
        raise InputError("VERILATOR_TIMEOUT_SECONDS must be an integer") from error
    if value < 1 or value > 3600:
        raise InputError("VERILATOR_TIMEOUT_SECONDS must be between 1 and 3600")
    return value


def _detect_top(files: list[Path], testbench: Path | None) -> str | None:
    """Auto-detect a top module for C++ model compilation."""
    search = ([testbench] if testbench else []) + files
    for source in search:
        text = source.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^\s*module\s+([A-Za-z_][A-Za-z0-9_$]*)", text, re.MULTILINE)
        if match:
            return match.group(1)
    return None


def _work_tmp() -> tempfile.TemporaryDirectory:
    """Executable scratch dir: noexec /tmp (tmpfs) cannot run Verilated binaries,
    so verilator build products live under the writable output mount when set."""
    base = os.environ.get("VERILATOR_WORK_TMP")
    if base:
        Path(base).mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix="verilator-workload-", dir=base)
    return tempfile.TemporaryDirectory(prefix="verilator-workload-")


def _run(cmd: list[str], timeout: int, log_path: Path, cwd: Path | None = None) -> tuple[int, Path]:
    try:
        completed = subprocess.run(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        log_path.write_text(
            f"command timed out after {timeout}s\n{(error.stdout or b'').decode(errors='replace') if isinstance(error.stdout, bytes) else (error.stdout or '')}",
            encoding="utf-8",
        )
        return 124, log_path
    log_path.write_text(
        f"$ {shlex.join(cmd)}\n{completed.stdout}",
        encoding="utf-8",
    )
    return completed.returncode, log_path


def run_hdl_case(
    case: dict[str, Any],
    index: int,
    dataset_root: Path,
    native_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    case_id = case.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise InputError(f"case {index} must have a non-empty caseId")
    top = case.get("top")
    if top is not None and (not isinstance(top, str) or not TOP_RE.fullmatch(top)):
        raise InputError(f"case {case_id}: invalid top module {top!r}")
    sources = resolve_sources(dataset_root, case.get("files") or case.get("source") and [case["source"]])
    testbench: Path | None = None
    if case.get("tb"):
        testbench = resolve_source(dataset_root, case["tb"])

    artifact_dir = native_dir / f"case-{index:06d}"
    artifact_dir.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    status = "FAILED"
    error: str | None = None
    lint_rc = build_rc = sim_rc = None

    with _work_tmp() as temporary:
        work = Path(temporary)
        controlled: list[str] = []
        for source in sources:
            shutil.copyfile(source, work / source.name)
            controlled.append(source.name)
        tb_name = ""
        if testbench is not None:
            shutil.copyfile(testbench, work / testbench.name)
            tb_name = testbench.name

        lint_log = artifact_dir / "lint.log"
        lint_cmd = ["verilator", "--lint-only", "-Wall", "-Wno-fatal", "--timing", *controlled]
        if tb_name:
            lint_cmd.append(tb_name)
        lint_rc, _ = _run(lint_cmd, timeout, lint_log, cwd=work)
        if lint_rc != 0:
            status = "FAILED"
            error = "lint failed"
        else:
            detected = _detect_top([work / name for name in controlled],
                                   work / tb_name if tb_name else None)
            top_module = top or detected
            if not top_module:
                error = "cannot detect top module"
            else:
                build_log = artifact_dir / "build.log"
                build_cmd = ["verilator", "--binary", "--timing", "-Wno-fatal", "--trace-fst",
                             "--top-module", top_module, *controlled]
                if tb_name:
                    build_cmd.append(tb_name)
                build_rc, _ = _run(build_cmd, timeout, build_log, cwd=work)
                executable = work / "obj_dir" / f"V{top_module}"
                if build_rc == 0 and executable.is_file():
                    if testbench is not None:
                        # Simulation is explicitly opt-in through the run plan.
                        sim_log = artifact_dir / "sim.log"
                        sim_rc, _ = _run([str(executable)], timeout, sim_log, cwd=work)
                        if sim_rc == 0:
                            status = "PASSED"
                        else:
                            error = f"simulation failed (rc={sim_rc})"
                    else:
                        status = "PASSED"
                else:
                    error = f"C++ build failed (rc={build_rc})"
    result = {
        "caseId": case_id,
        "status": status,
        "error": error,
        "validation_level": "submitted_tests" if testbench is not None else "compile_execution",
        "semantic_validation": "submitted_tests" if testbench is not None else "not_performed",
        "top": top or None,
        "lint_rc": lint_rc,
        "build_rc": build_rc,
        "sim_rc": sim_rc,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    if status != "PASSED":
        timed_out = lint_rc == 124 or build_rc == 124 or sim_rc == 124
        result["failure"] = {
            "category": "timeout" if timed_out else "code_error",
            "domain": "transient" if timed_out else "answer",
            "type": "validation_timeout" if timed_out else "submitted_test_failure" if sim_rc not in (None, 0) else "hdl_compile_error",
            "retryable": timed_out,
            "responsible_party": "platform" if timed_out else "answer",
            "summary": error or "Verilator failed to compile the submitted HDL.",
            "evidence": [error or "Verilator compilation failed."],
            "recommended_route": "retry_validation" if timed_out else "repair_answer",
        }
    return result


def run_commands_case(
    case: dict[str, Any],
    index: int,
    dataset_root: Path,
    native_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    case_id = case.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise InputError(f"case {index} must have a non-empty caseId")
    commands = validate_commands(case.get("commands"))
    artifact_dir = native_dir / f"case-{index:06d}"
    artifact_dir.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    status = "FAILED"
    error: str | None = None
    fail_index = 0
    fail_rc: int | None = None

    with _work_tmp() as temporary:
        work = Path(temporary)
        for source in dataset_root.iterdir():
            if source.is_file():
                shutil.copy2(source, work / source.name)
        for cmd_index, command in enumerate(commands, start=1):
            log_path = artifact_dir / f"cmd-{cmd_index}.log"
            words = command.split()
            rc, _ = _run(words, timeout, log_path, cwd=work)
            if rc != 0:
                fail_index = cmd_index
                fail_rc = rc
                error = f"command {cmd_index} failed (rc={rc})"
                break
        if fail_index == 0:
            status = "PASSED"
    result = {
        "caseId": case_id,
        "status": status,
        "error": error,
        "validation_level": "compile_execution",
        "semantic_validation": "not_performed",
        "commands": len(commands),
        "fail_index": fail_index,
        "fail_rc": fail_rc,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    if status != "PASSED":
        timed_out = fail_rc == 124
        result["failure"] = {
            "category": "timeout" if timed_out else "code_error",
            "domain": "transient" if timed_out else "answer",
            "type": "validation_timeout" if timed_out else "verilator_command_error",
            "retryable": timed_out,
            "responsible_party": "platform" if timed_out else "answer",
            "summary": error or "A submitted Verilator command failed.",
            "evidence": [error or "Verilator command failed."],
            "recommended_route": "retry_validation" if timed_out else "repair_answer",
        }
    return result


def execute(plan_path: Path, dataset_path: Path, output_path: Path) -> dict[str, Any]:
    plan = load_plan(plan_path)
    dataset_root = dataset_path.resolve()
    native_root = output_path / "native"
    native_root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    case_results: list[dict[str, Any]] = []
    timeout = timeout_seconds()
    for index, case in enumerate(plan["cases"]):
        if not isinstance(case, dict):
            raise InputError(f"case {index} must be an object")
        if case.get("commands") is not None:
            result = run_commands_case(case, index, dataset_root, native_root, timeout)
        else:
            result = run_hdl_case(case, index, dataset_root, native_root, timeout)
        case_results.append(result)
    passed = sum(1 for result in case_results if result["status"] == "PASSED")
    ran_tests = any(result.get("semantic_validation") == "submitted_tests" for result in case_results)
    summary = {
        "schema": WORKLOAD_RESULT_SCHEMA,
        "outcome": "PASS" if passed == len(case_results) else "FAIL",
        "validationLevel": "submitted_tests" if ran_tests else "compile_execution",
        "semanticValidation": "submitted_tests" if ran_tests else "not_performed",
        "summary": {"total": len(case_results), "passed": passed, "failed": len(case_results) - passed},
        "cases": case_results,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    failed = next((result for result in case_results if result["status"] != "PASSED"), None)
    if failed is not None:
        summary["failure"] = failed["failure"]
    (output_path / "workload-result.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
