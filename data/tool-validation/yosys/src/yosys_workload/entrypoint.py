from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from yosys_workload import register
from yosys_workload.runner import InputError, execute

MANIFEST_PATH = Path("/opt/eval/image-manifest.json")


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest":
        print(MANIFEST_PATH.read_text(encoding="utf-8"), end="")
        return 0
    if command == "smoke":
        verilog_status = subprocess.call(
            [
                "yosys",
                "-q",
                "-p",
                "read_verilog /opt/eval/examples/counter.v; hierarchy -check -top counter; "
                "synth -top counter; check -assert",
            ]
        )
        if verilog_status:
            return verilog_status
        return subprocess.call(
            [
                "yosys",
                "-q",
                "-p",
                "read_slang /opt/eval/examples/counter.sv; hierarchy -check -top counter_sv; "
                "synth -top counter_sv; check -assert",
            ]
        )
    if command == "register":
        register.main(sys.argv[2:])
        return 0
    if command != "run":
        print(
            "usage: yosys-workload {run [PLAN DATASET OUTPUT]|manifest|smoke|register}",
            file=sys.stderr,
        )
        return 2
    plan = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/workspace/input/run.json")
    dataset = Path(sys.argv[3]) if len(sys.argv) > 3 else Path("/workspace/input/dataset")
    output = Path(sys.argv[4]) if len(sys.argv) > 4 else Path("/workspace/output")
    try:
        summary = execute(plan, dataset, output)
    except InputError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 64
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
