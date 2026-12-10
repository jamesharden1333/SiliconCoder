from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from openroad_flow_workload import register
from openroad_flow_workload.runner import FLOW_ROOT, InputError, execute

MANIFEST_PATH = Path("/opt/eval/image-manifest.json")


def smoke() -> int:
    with tempfile.TemporaryDirectory(prefix="openroad-smoke-") as temporary:
        work = Path(temporary)
        status = subprocess.call(
            [
                "make",
                "-C",
                str(FLOW_ROOT),
                "DESIGN_CONFIG=/opt/eval/examples/counter/design-config.mk",
                f"WORK_HOME={work}",
                "FLOW_VARIANT=base",
                "NUM_CORES=2",
                "synth",
            ]
        )
        database = work / "results/nangate45/counter/base/1_synth.odb"
        return status if status else (0 if database.is_file() and database.stat().st_size else 1)


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest":
        print(MANIFEST_PATH.read_text(encoding="utf-8"), end="")
        return 0
    if command == "smoke":
        return smoke()
    if command == "register":
        register.main(sys.argv[2:])
        return 0
    if command != "run":
        print(
            "usage: openroad-flow-workload {run [PLAN DATASET OUTPUT]|manifest|smoke|register}",
            file=sys.stderr,
        )
        return 2
    plan = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/workspace/input/run.json")
    dataset = Path(sys.argv[3]) if len(sys.argv) > 3 else Path("/workspace/input/dataset")
    output = Path(sys.argv[4]) if len(sys.argv) > 4 else Path("/workspace/output")
    try:
        summary = execute(plan, dataset, output)
    except InputError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 64
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
