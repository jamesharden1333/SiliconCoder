from __future__ import annotations

import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCHEMA = "zhiman.eval/cocotb-project/1.0"
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SOURCE_SUFFIXES = {".v", ".sv", ".vhd", ".vhdl"}


class InputError(ValueError):
    pass


def _relative_file(root: Path, value: Any, suffixes: set[str]) -> Path:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise InputError("project paths must be non-empty relative paths")
    path = (root / value).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as error:
        raise InputError(f"path escapes project: {value}") from error
    if not path.is_file() or path.suffix.lower() not in suffixes:
        raise InputError(f"missing or unsupported project file: {value}")
    return path


def load_project(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read project.json: {error}") from error
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise InputError("unsupported project schema")
    top = data.get("top")
    language = data.get("language")
    sources = data.get("sources")
    modules = data.get("testModules")
    if not isinstance(top, str) or not NAME.fullmatch(top):
        raise InputError("top must be a Verilog/VHDL identifier")
    if language not in {"verilog", "systemverilog", "vhdl"}:
        raise InputError("language must be verilog, systemverilog, or vhdl")
    if not isinstance(sources, list) or not sources:
        raise InputError("sources must be a non-empty list")
    if not isinstance(modules, list) or not modules or not all(isinstance(x, str) and NAME.fullmatch(x) for x in modules):
        raise InputError("testModules must contain Python module names")
    source_paths = [_relative_file(root, item, SOURCE_SUFFIXES) for item in sources]
    for module in modules:
        _relative_file(root, module + ".py", {".py"})
    return {"top": top, "language": language, "sources": source_paths, "modules": modules}


def inspect_xunit(path: Path) -> tuple[int, int]:
    root = ET.parse(path).getroot()
    cases = root.findall(".//testcase")
    failures = root.findall(".//failure") + root.findall(".//error")
    if not cases:
        raise RuntimeError("cocotb results contain no tests")
    return len(cases), len(failures)


def execute(project_root: Path, output_root: Path) -> dict[str, Any]:
    from cocotb_tools.runner import get_runner

    project = load_project(project_root)
    output_root.mkdir(parents=True, exist_ok=True)
    native = output_root / "native/case-000000"
    native.mkdir(parents=True)
    result_xml = native / "results.xml"
    simulator_log = native / "cocotb.log"
    build_dir = native / "sim-build"
    started = time.monotonic()
    old_path = list(sys.path)
    sys.path.insert(0, str(project_root.resolve()))
    try:
        runner = get_runner("icarus")
        sources = project["sources"]
        kwargs: dict[str, Any] = {"hdl_toplevel": project["top"], "build_dir": build_dir, "always": True, "log_file": simulator_log}
        if project["language"] == "vhdl":
            kwargs["vhdl_sources"] = sources
        else:
            kwargs["verilog_sources"] = sources
            kwargs["timescale"] = ("1ns", "1ps")
            if project["language"] == "systemverilog":
                kwargs["build_args"] = ["-g2012"]
        try:
            runner.build(**kwargs)
            runner.test(
                hdl_toplevel=project["top"], test_module=project["modules"],
                build_dir=build_dir, test_dir=native, results_xml=str(result_xml),
                log_file=simulator_log,
            )
        except BaseException:
            if simulator_log.is_file():
                print(simulator_log.read_text(errors="replace"), file=sys.stderr)
            raise
        total, failed = inspect_xunit(result_xml)
        passed = total - failed
        outcome = "PASS" if failed == 0 else "FAIL"
    finally:
        sys.path[:] = old_path
    summary = {
        "schema": "zhiman.eval/cocotb-workload-result/1.0",
        "phase": "SUCCEEDED", "outcome": outcome,
        "benchmark": "cocotb-simulation", "dataset": "cocotb-projects",
        "summary": {"total": total, "passed": passed, "failed": failed},
        "durationMs": round((time.monotonic() - started) * 1000),
        "caseResults": "native/case-000000/results.xml",
    }
    (output_root / "workload-result.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary
