"""Container entrypoint for run, manifest, smoke, and registration."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from ghdl_vunit_workload import register
from ghdl_vunit_workload.runner import InputError, execute

MANIFEST_PATH = Path("/opt/eval/image-manifest.json")
EXAMPLE_PATH = Path("/opt/eval/examples/counter")


def _smoke() -> int:
    # The GCC backend executes an elaborated binary. Prefer a writable
    # /workspace mount so a hardened noexec /tmp remains noexec; the generic
    # publisher has a normal executable /tmp and falls back there.
    workspace = Path("/workspace")
    temporary_parent = workspace if workspace.is_dir() and os.access(workspace, os.W_OK) else None
    with tempfile.TemporaryDirectory(
        prefix="ghdl-vunit-smoke-", dir=temporary_parent
    ) as temporary:
        root = Path(temporary)
        plan = root / "run.json"
        plan.write_text(
            json.dumps(
                {
                    "schema": "zhiman.eval/ghdl-compile-run/1.0",
                    "benchmark": "ghdl-compile",
                    "cases": [
                        {
                            "caseId": "counter",
                            "files": ["counter.vhd", "tb_counter.vhd"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        workspace = root / "workspace"
        output = workspace / "output"
        (workspace / "status").mkdir(parents=True)
        summary = execute(plan, EXAMPLE_PATH, output)
        log = output / "native/case-000000/compile.log"
        return 0 if summary["outcome"] == "PASS" and log.is_file() and log.stat().st_size else 1


def main() -> int:
    import sys

    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest":
        print(MANIFEST_PATH.read_text(encoding="utf-8"), end="")
        return 0
    if command == "smoke":
        return _smoke()
    if command == "register":
        register.main(sys.argv[2:])
        return 0
    if command != "run":
        print(
            "usage: ghdl-vunit-workload {run [PLAN DATASET OUTPUT]|manifest|smoke|register}",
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
    return 0 if summary["outcome"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
