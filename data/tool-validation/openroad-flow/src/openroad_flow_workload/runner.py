from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

RUN_SCHEMA = "zhiman.eval/openroad-flow-run/1.0"
DESIGN_SCHEMA = "zhiman.eval/openroad-design/1.0"
CASE_RESULT_SCHEMA = "zhiman.eval/openroad-flow-case-result/1.0"
WORKLOAD_RESULT_SCHEMA = "zhiman.eval/openroad-flow-workload-result/1.0"
FLOW_ROOT = Path("/OpenROAD-flow-scripts/flow")
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
SAFE_RELATIVE_RE = re.compile(r"^[A-Za-z0-9_./+-]+$")
SUPPORTED_PLATFORMS = {"nangate45"}
DEFAULT_DIE_AREA = [0, 0, 100, 100]
DEFAULT_CORE_AREA = [10, 10, 90, 90]


class InputError(ValueError):
    """The mounted run plan or design description is malformed."""


def load_json(path: Path, description: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read {description} {path}: {error}") from error
    if not isinstance(value, dict):
        raise InputError(f"{description} must be a JSON object")
    return value


def load_plan(path: Path) -> dict[str, Any]:
    plan = load_json(path, "run plan")
    if plan.get("schema") != RUN_SCHEMA:
        raise InputError(f"unsupported run schema: {plan.get('schema')!r}")
    if plan.get("benchmark") != "openroad-rtl-to-gds":
        raise InputError(f"unsupported benchmark: {plan.get('benchmark')!r}")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InputError("run plan must contain at least one case")
    return plan


def safe_dataset_path(root: Path, value: object, description: str) -> Path:
    if not isinstance(value, str) or not value or not SAFE_RELATIVE_RE.fullmatch(value):
        raise InputError(f"{description} must be a safe non-empty relative path")
    relative = Path(value)
    if relative.is_absolute():
        raise InputError(f"{description} must be relative to the dataset directory")
    resolved_root = root.resolve()
    resolved = (resolved_root / relative).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as error:
        raise InputError(f"{description} escapes the dataset directory: {value}") from error
    return resolved


def area_value(design: dict[str, Any], key: str, default: list[int]) -> list[float | int]:
    value = design.get(key, default)
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in value)
        or any(not math.isfinite(item) for item in value)
        or value[2] <= value[0]
        or value[3] <= value[1]
    ):
        raise InputError(f"{key} must be [x_min, y_min, x_max, y_max] with finite increasing values")
    return value


def load_design(dataset_root: Path, value: object) -> tuple[Path, dict[str, Any], list[Path], Path]:
    design_root = safe_dataset_path(dataset_root, value, "case design")
    if not design_root.is_dir():
        raise InputError(f"design directory does not exist: {value}")
    design = load_json(design_root / "design.json", "design description")
    if design.get("schema") != DESIGN_SCHEMA:
        raise InputError(f"unsupported design schema: {design.get('schema')!r}")
    design_name = design.get("design_name")
    if not isinstance(design_name, str) or not IDENTIFIER_RE.fullmatch(design_name):
        raise InputError(f"invalid design_name: {design_name!r}")
    platform = design.get("platform")
    if platform not in SUPPORTED_PLATFORMS:
        raise InputError(f"unsupported platform: {platform!r}")
    files = design.get("verilog_files")
    if not isinstance(files, list) or not files:
        raise InputError("verilog_files must contain at least one source")
    sources: list[Path] = []
    for item in files:
        source = safe_dataset_path(design_root, item, "Verilog source")
        if not source.is_file() or source.suffix.lower() not in {".v", ".sv"}:
            raise InputError(f"Verilog source must be an existing .v or .sv file: {item!r}")
        sources.append(source)
    sdc = safe_dataset_path(design_root, design.get("sdc_file"), "SDC file")
    if not sdc.is_file() or sdc.suffix.lower() != ".sdc":
        raise InputError("sdc_file must reference an existing .sdc file")
    die_area = area_value(design, "die_area", DEFAULT_DIE_AREA)
    core_area = area_value(design, "core_area", DEFAULT_CORE_AREA)
    if not (
        die_area[0] <= core_area[0] < core_area[2] <= die_area[2]
        and die_area[1] <= core_area[1] < core_area[3] <= die_area[3]
    ):
        raise InputError("core_area must remain inside die_area")
    return design_root, design, sources, sdc


def timeout_seconds() -> int:
    raw = os.getenv("OPENROAD_FLOW_TIMEOUT_SECONDS", "1800")
    try:
        value = int(raw)
    except ValueError as error:
        raise InputError("OPENROAD_FLOW_TIMEOUT_SECONDS must be an integer") from error
    if value < 60 or value > 14400:
        raise InputError("OPENROAD_FLOW_TIMEOUT_SECONDS must be between 60 and 14400")
    return value


def cpu_count() -> int:
    raw = os.getenv("OPENROAD_FLOW_CPUS", "4")
    try:
        value = int(raw)
    except ValueError as error:
        raise InputError("OPENROAD_FLOW_CPUS must be an integer") from error
    if value < 1 or value > 4:
        raise InputError("OPENROAD_FLOW_CPUS must be between 1 and 4")
    return value


def write_design_config(path: Path, design: dict[str, Any], sources: list[Path], sdc: Path) -> None:
    source_list = " ".join(str(source) for source in sources)
    die_area = " ".join(str(item) for item in area_value(design, "die_area", DEFAULT_DIE_AREA))
    core_area = " ".join(str(item) for item in area_value(design, "core_area", DEFAULT_CORE_AREA))
    path.write_text(
        "\n".join(
            [
                f"export DESIGN_NAME = {design['design_name']}",
                f"export PLATFORM = {design['platform']}",
                f"export VERILOG_FILES = {source_list}",
                f"export SDC_FILE = {sdc}",
                "export ABC_AREA = 1",
                "export ADDER_MAP_FILE :=",
                f"export DIE_AREA = {die_area}",
                f"export CORE_AREA = {core_area}",
                "export PLACE_DENSITY_LB_ADDON = 0.20",
                "export TNS_END_PERCENT = 100",
                "export REMOVE_CELLS_FOR_EQY = TAPCELL*",
                "export SYNTH_REPEATABLE_BUILD = 1",
                "export PDN_TCL = /OpenROAD-flow-scripts/flow/designs/nangate45/gcd/grid_strategy-M1-M4-M7.tcl",
                "",
            ]
        ),
        encoding="utf-8",
    )


def run_case(
    case: dict[str, Any],
    index: int,
    dataset_root: Path,
    native_root: Path,
    timeout: int,
    cpus: int,
) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise InputError(f"case {index} must be an object")
    case_id = case.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise InputError(f"case {index} must have a non-empty caseId")
    _, design, sources, sdc = load_design(dataset_root, case.get("design"))
    artifact_dir = native_root / f"case-{index:06d}"
    artifact_dir.mkdir(parents=True, exist_ok=False)
    log_path = artifact_dir / "openroad-flow.log"
    final_gds = (
        artifact_dir
        / "results"
        / design["platform"]
        / design["design_name"]
        / "base"
        / "6_final.gds"
    )
    started = time.monotonic()
    status = "FAILED"
    error: str | None = None
    exit_code: int | None = None

    with tempfile.TemporaryDirectory(prefix="openroad-flow-") as temporary:
        config = Path(temporary) / "config.mk"
        write_design_config(config, design, sources, sdc)
        command = [
            "make",
            "-C",
            str(FLOW_ROOT),
            f"DESIGN_CONFIG={config}",
            f"WORK_HOME={artifact_dir}",
            "FLOW_VARIANT=base",
            f"NUM_CORES={cpus}",
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        timed_out = threading.Event()

        def terminate_on_timeout() -> None:
            timed_out.set()
            process.kill()

        timer = threading.Timer(timeout, terminate_on_timeout)
        timer.start()
        assert process.stdout is not None
        try:
            with log_path.open("w", encoding="utf-8") as log:
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    print(line, end="", flush=True)
            exit_code = process.wait()
        finally:
            timer.cancel()

        if timed_out.is_set():
            error = f"OpenROAD Flow exceeded the {timeout}s timeout"
        elif exit_code == 0 and final_gds.is_file() and final_gds.stat().st_size:
            status = "PASSED"
        elif exit_code != 0:
            error = f"OpenROAD Flow exited with status {exit_code}"
        else:
            error = "OpenROAD Flow did not produce a non-empty 6_final.gds"

    duration_ms = round((time.monotonic() - started) * 1000)
    result: dict[str, Any] = {
        "schema": CASE_RESULT_SCHEMA,
        "caseId": case_id,
        "benchmark": "openroad-rtl-to-gds",
        "dataset": "openroad-design-cases",
        "status": status,
        "score": 1 if status == "PASSED" else 0,
        "durationMs": duration_ms,
        "artifacts": {"log": str(log_path.relative_to(native_root.parent))},
        "raw": {
            "designName": design["design_name"],
            "platform": design["platform"],
            "sourceSha256": {
                source.name: hashlib.sha256(source.read_bytes()).hexdigest() for source in sources
            },
            "exitCode": exit_code,
        },
    }
    if final_gds.is_file() and final_gds.stat().st_size:
        result["artifacts"]["gds"] = str(final_gds.relative_to(native_root.parent))
    if error:
        result["error"] = error
    return result


def execute(plan_path: Path, dataset_root: Path, output_root: Path) -> dict[str, Any]:
    plan = load_plan(plan_path)
    output_root.mkdir(parents=True, exist_ok=True)
    native_root = output_root / "native"
    native_root.mkdir(exist_ok=True)
    timeout = timeout_seconds()
    cpus = cpu_count()
    results = [
        run_case(case, index, dataset_root, native_root, timeout, cpus)
        for index, case in enumerate(plan["cases"])
    ]
    (output_root / "case-results.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in results), encoding="utf-8"
    )
    passed = sum(item["status"] == "PASSED" for item in results)
    summary = {
        "schema": WORKLOAD_RESULT_SCHEMA,
        "phase": "SUCCEEDED",
        "outcome": "PASS" if passed == len(results) else "FAIL",
        "benchmark": "openroad-rtl-to-gds",
        "dataset": "openroad-design-cases",
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "caseResults": "case-results.jsonl",
    }
    (output_root / "workload-result.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    status_root = output_root.parent / "status"
    status_root.mkdir(parents=True, exist_ok=True)
    (status_root / "completed.marker").write_text("completed\n", encoding="utf-8")
    return summary
