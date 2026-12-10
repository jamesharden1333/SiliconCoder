from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

SUPPORTED = {".drc", ".lvs", ".rb", ".py", ".lym"}
FIXTURE_DIR = Path("/opt/eval/fixture")
FIXTURE = FIXTURE_DIR / "input.oas"
# Canonical harness-supplied inputs: decks reference these exact names, and
# the runner copies them into the working directory before execution.
HARNESS_INPUTS = ("input.oas", "schematic.cdl")
RUN_TIMEOUT_SECONDS = 60


class InputError(ValueError):
    pass


def execute(source: Path, output_root: Path) -> dict:
    if source.suffix.lower() not in SUPPORTED:
        raise InputError("supported runset formats are DRC, LVS, Ruby, Python, and LYM macros")
    if not source.is_file() or source.stat().st_size == 0:
        raise InputError("runset must be a non-empty regular file")
    if source.stat().st_size > 8 * 1024 * 1024:
        raise InputError("runset exceeds the 8 MiB limit")
    started = time.monotonic()
    output_root.mkdir(parents=True, exist_ok=True)
    for name in HARNESS_INPUTS:
        target = output_root / name
        if not target.exists():
            target.write_bytes((FIXTURE_DIR / name).read_bytes())
    argv = ["klayout", "-b", "-r", str(source), str(FIXTURE)]
    proc = subprocess.run(
        argv,
        cwd=str(output_root),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=RUN_TIMEOUT_SECONDS,
    )
    log_text = (proc.stdout or "") + (proc.stderr or "")
    log_path = output_root / "klayout-execution.log"
    log_path.write_text(
        f"$ {' '.join(argv)}\n[exit {proc.returncode}]\n{log_text[-8000:]}"
    )
    outcome = "PASS" if proc.returncode == 0 else "FAIL"
    report = {
        "schema": "zhiman.eval/klayout-runset-report/1.0",
        "status": "passed" if outcome == "PASS" else "failed",
        "sourceSha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "command": "klayout -b -r <runset> <fixture>",
        "fixture": str(FIXTURE),
        "exitCode": proc.returncode,
        "log": "klayout-execution.log",
    }
    (output_root / "execution-report.json").write_text(json.dumps(report, indent=2) + "\n")
    result = {
        "schema": "zhiman.eval/klayout-runset-workload-result/1.0",
        "phase": "SUCCEEDED" if outcome == "PASS" else "FAILED",
        "outcome": outcome,
        "benchmark": "klayout-runset-execution",
        "dataset": "drc-lvs-runset-cases",
        "summary": {
            "total": 1,
            "passed": 1 if outcome == "PASS" else 0,
            "failed": 0 if outcome == "PASS" else 1,
        },
        "durationMs": round((time.monotonic() - started) * 1000),
        "caseResults": "execution-report.json",
    }
    (output_root / "workload-result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result
