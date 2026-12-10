from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

RUN_SCHEMA = "zhiman.eval/yosys-run/1.0"
CASE_RESULT_SCHEMA = "zhiman.eval/yosys-case-result/1.0"
WORKLOAD_RESULT_SCHEMA = "zhiman.eval/yosys-workload-result/1.1"
TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
SUPPORTED_SUFFIXES = {".v": "read_verilog", ".sv": "read_slang"}


class InputError(ValueError):
    """The mounted run plan is malformed or references unsafe input."""


def load_plan(path: Path) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read run plan {path}: {error}") from error
    if plan.get("schema") != RUN_SCHEMA:
        raise InputError(f"unsupported run schema: {plan.get('schema')!r}")
    if plan.get("benchmark") != "yosys-synthesis":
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


def timeout_seconds() -> int:
    raw = os.getenv("YOSYS_TIMEOUT_SECONDS", "120")
    try:
        value = int(raw)
    except ValueError as error:
        raise InputError("YOSYS_TIMEOUT_SECONDS must be an integer") from error
    if value < 1 or value > 3600:
        raise InputError("YOSYS_TIMEOUT_SECONDS must be between 1 and 3600")
    return value


def run_case(
    case: dict[str, Any],
    index: int,
    dataset_root: Path,
    native_root: Path,
    timeout: int,
) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise InputError(f"case {index} must be an object")
    case_id = case.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise InputError(f"case {index} must have a non-empty caseId")
    top = case.get("top")
    if top is not None and (not isinstance(top, str) or not TOP_RE.fullmatch(top)):
        raise InputError(f"case {case_id}: invalid top module {top!r}")
    source = resolve_source(dataset_root, case.get("source"))
    frontend = SUPPORTED_SUFFIXES[source.suffix.lower()]
    artifact_dir = native_root / f"case-{index:06d}"
    artifact_dir.mkdir(parents=True, exist_ok=False)
    log_path = artifact_dir / "yosys.log"
    netlist_path = artifact_dir / "netlist.v"
    started = time.monotonic()
    status = "FAILED"
    error: str | None = None
    exit_code: int | None = None
    timed_out = False

    with tempfile.TemporaryDirectory(prefix="yosys-workload-") as temporary:
        controlled_source = Path(temporary) / f"design{source.suffix.lower()}"
        shutil.copyfile(source, controlled_source)
        hierarchy = f"hierarchy -check -top {top}" if top else "hierarchy -check"
        synthesis = f"synth -top {top}" if top else "synth"
        script = (
            f"{frontend} {controlled_source}; "
            f"{hierarchy}; {synthesis}; check -assert; "
            f"write_verilog -noattr {netlist_path}"
        )
        engine = os.environ.get("YOSYS_ENGINE", "yosys")
        environment = os.environ.copy()
        if engine == "yowasp-yosys":
            environment["YOWASP_MOUNT"] = f"/input={temporary}:/output={artifact_dir.resolve()}"
            script = script.replace("read_slang ", "read_slang --threads 1 ", 1)
            script = script.replace(str(controlled_source), "/input/" + controlled_source.name)
            script = script.replace(str(netlist_path), "/output/netlist.v")
        try:
            completed = subprocess.run(
                [engine, "-p", script], env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
                check=False,
            )
            exit_code = completed.returncode
            log_path.write_text(completed.stdout, encoding="utf-8")
            if completed.returncode == 0 and netlist_path.is_file() and netlist_path.stat().st_size:
                status = "PASSED"
            elif completed.returncode != 0:
                error = f"yosys exited with status {completed.returncode}"
            else:
                error = "yosys did not produce a non-empty netlist"
        except subprocess.TimeoutExpired as expired:
            timed_out = True
            output = expired.stdout or ""
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            log_path.write_text(output, encoding="utf-8")
            error = f"yosys exceeded the {timeout}s timeout"

    duration_ms = round((time.monotonic() - started) * 1000)
    result: dict[str, Any] = {
        "schema": CASE_RESULT_SCHEMA,
        "caseId": case_id,
        "benchmark": "yosys-synthesis",
        "dataset": "hdl-synthesis-cases",
        "status": status,
        "validation_level": "compile_execution",
        "semantic_validation": "not_performed",
        "score": 1 if status == "PASSED" else 0,
        "durationMs": duration_ms,
        "artifacts": {
            "log": str(log_path.relative_to(native_root.parent)),
            **(
                {"netlist": str(netlist_path.relative_to(native_root.parent))}
                if netlist_path.is_file() and netlist_path.stat().st_size
                else {}
            ),
        },
        "raw": {
            "sourceSha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "scope": "top" if top else "file",
            "top": top,
            "frontend": frontend,
            "exitCode": exit_code,
        },
    }
    if error:
        result["error"] = error
        result["failure"] = {
            "category": "timeout" if timed_out else "code_error",
            "domain": "transient" if timed_out else "answer",
            "type": "validation_timeout" if timed_out else "synthesis_error",
            "retryable": timed_out,
            "responsible_party": "platform" if timed_out else "answer",
            "summary": error,
            "evidence": [error],
            "recommended_route": "retry_validation" if timed_out else "repair_answer",
        }
    return result


def execute(plan_path: Path, dataset_root: Path, output_root: Path) -> dict[str, Any]:
    plan = load_plan(plan_path)
    output_root.mkdir(parents=True, exist_ok=True)
    native_root = output_root / "native"
    native_root.mkdir(exist_ok=True)
    timeout = timeout_seconds()
    results = [
        run_case(case, index, dataset_root, native_root, timeout)
        for index, case in enumerate(plan["cases"])
    ]
    case_results_path = output_root / "case-results.jsonl"
    case_results_path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in results),
        encoding="utf-8",
    )
    passed = sum(item["status"] == "PASSED" for item in results)
    summary = {
        "schema": WORKLOAD_RESULT_SCHEMA,
        "phase": "SUCCEEDED",
        "outcome": "PASS" if passed == len(results) else "FAIL",
        "validationLevel": "compile_execution",
        "semanticValidation": "not_performed",
        "benchmark": "yosys-synthesis",
        "dataset": "hdl-synthesis-cases",
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "caseResults": "case-results.jsonl",
    }
    failed = next((result for result in results if result["status"] != "PASSED"), None)
    if failed is not None:
        summary["failure"] = failed["failure"]
    (output_root / "workload-result.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    status_root = output_root.parent / "status"
    status_root.mkdir(parents=True, exist_ok=True)
    (status_root / "completed.marker").write_text("completed\n", encoding="utf-8")
    return summary
