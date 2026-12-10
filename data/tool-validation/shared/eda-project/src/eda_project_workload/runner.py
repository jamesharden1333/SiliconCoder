from __future__ import annotations
import json, os, shutil, subprocess, tempfile, time
from pathlib import Path
from typing import Any

MANIFEST = Path("/opt/eval/image-manifest.json")
CONFIG = Path("/opt/eval/tool.json")

class InputError(ValueError): pass

def load_config() -> dict[str, Any]:
    return json.loads(CONFIG.read_text())

def _files(root: Path, suffixes: set[str]) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in suffixes)

def command_for(tool: str, root: Path) -> list[list[str]]:
    if tool == "verible":
        files = _files(root, {".v", ".sv", ".vh", ".svh"})
        if not files: raise InputError("project contains no Verilog/SystemVerilog source")
        names = [str(path.relative_to(root)) for path in files]
        return [["verible-verilog-syntax", *names], ["verible-verilog-lint", "--ruleset=none", *names]]
    if tool == "slang":
        files = _files(root, {".v", ".sv"})
        if not files: raise InputError("project contains no Verilog/SystemVerilog source")
        return [["slang", "--lint-only", *[str(path.relative_to(root)) for path in files]]]
    entry = {"symbiyosys": (".sby", "sby"), "eqy": (".eqy", "eqy")}.get(tool)
    if entry:
        matches = _files(root, {entry[0]})
        if len(matches) != 1: raise InputError(f"project must contain exactly one {entry[0]} file")
        return [[entry[1], "-f", str(matches[0].relative_to(root))]]
    if tool in {"opensta", "openroad"}:
        script = root / "run.tcl"
        if not script.is_file(): raise InputError("project must contain run.tcl")
        executable = "sta" if tool == "opensta" else "openroad"
        return [[executable, "-exit", "run.tcl"]]
    raise InputError(f"unsupported tool: {tool}")


def validate_project_tree(input_root: Path) -> None:
    if not input_root.is_dir():
        raise InputError("input project directory does not exist")
    entries = list(input_root.rglob("*"))
    if any(path.is_symlink() for path in entries):
        raise InputError("project must not contain symbolic links")
    source_files = [path for path in entries if path.is_file()]
    if len(source_files) > 2000:
        raise InputError("project contains more than 2000 files")
    if sum(path.stat().st_size for path in source_files) > 256 * 1024 * 1024:
        raise InputError("project exceeds the 256 MiB input limit")

def execute(input_root: Path, output_root: Path) -> dict[str, Any]:
    config = load_config(); tool = config["tool"]
    validate_project_tree(input_root)
    output_root.mkdir(parents=True, exist_ok=True)
    native = output_root / "native/case-000000"; native.mkdir(parents=True)
    work = Path(tempfile.mkdtemp(prefix=f"{tool}-project-"))
    shutil.copytree(input_root, work, dirs_exist_ok=True)
    timeout = int(os.getenv("EDA_TIMEOUT_SECONDS", str(config["timeout"])))
    log_path = native / f"{tool}.log"; started = time.monotonic(); error = None; failure = None
    try:
        with log_path.open("w") as log:
            for command in command_for(tool, work):
                log.write("$ " + " ".join(command) + "\n"); log.flush()
                result = subprocess.run(command, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                        text=True, timeout=timeout, check=False)
                if result.returncode: raise RuntimeError(f"{command[0]} exited with status {result.returncode}")
    except FileNotFoundError as exc:
        error = str(exc)
        failure = {
            "domain": "environment", "type": "validator_dependency_missing",
            "retryable": False, "responsible_party": "validator",
            "summary": f"The {tool} workload image is missing a required executable.",
            "evidence": [error], "recommended_route": "infrastructure_blocked",
        }
        with log_path.open("a") as log: log.write(f"ERROR: {error}\n")
        print(f"ERROR: {error}", flush=True)
    except (InputError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        error = str(exc)
        failure = {
            "domain": "answer", "type": "code_validation_failed",
            "retryable": False, "responsible_party": "answer",
            "summary": f"{tool} rejected the submitted project.",
            "evidence": [error], "recommended_route": "repair_answer",
        }
        with log_path.open("a") as log: log.write(f"ERROR: {error}\n")
        print(f"ERROR: {error}", flush=True)
    passed = error is None; duration = round((time.monotonic() - started) * 1000)
    case = {"schema": f"zhiman.eval/{tool}-case-result/1.0", "caseId": "project",
            "status": "PASSED" if passed else "FAILED", "score": int(passed),
            "durationMs": duration, "artifacts": {"log": f"native/case-000000/{tool}.log"}}
    if error: case["error"] = error
    if failure: case["failure"] = failure
    (output_root / "case-results.jsonl").write_text(json.dumps(case) + "\n")
    summary = {"schema": f"zhiman.eval/{tool}-workload-result/1.0", "phase": "SUCCEEDED",
               "outcome": "PASS" if passed else "FAIL", "benchmark": config["benchmark"],
               "dataset": "project-directory", "summary": {"total": 1, "passed": int(passed),
               "failed": int(not passed)}, "caseResults": "case-results.jsonl"}
    if failure: summary["failure"] = failure
    (output_root / "workload-result.json").write_text(json.dumps(summary, indent=2) + "\n")
    status_root = output_root.parent / "status"
    status_root.mkdir(parents=True, exist_ok=True)
    (status_root / "completed.marker").write_text("completed\n")
    shutil.rmtree(work, ignore_errors=True)
    return summary
