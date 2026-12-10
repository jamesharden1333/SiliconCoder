from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .runner import InputError, execute

MANIFEST = Path("/opt/eval/image-manifest.json")


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest":
        print(MANIFEST.read_text(), end="")
        return 0
    if command == "prepare-manifest":
        data = json.loads(MANIFEST.read_text())
        data["image"]["version"] = sys.argv[2]
        MANIFEST.write_text(json.dumps(data, indent=2) + "\n")
        return 0
    if command == "smoke":
        with tempfile.TemporaryDirectory(prefix="cocotb-smoke-") as value:
            result = execute(Path("/opt/eval/examples/stream-loopback"), Path(value))
            print(json.dumps(result))
            if result["outcome"] != "PASS":
                log = Path(value) / "native/case-000000/cocotb.log"
                if log.is_file():
                    print(log.read_text(errors="replace"), file=sys.stderr)
            return 0 if result["outcome"] == "PASS" else 1
    if command == "register":
        from .register import main as register_main
        return register_main()
    if command != "run":
        print("usage: cocotb-workload {run|manifest|smoke|register}", file=sys.stderr)
        return 64
    project = Path(os.getenv("COCOTB_PROJECT_PATH", "/workspace/input/project"))
    output = Path("/workspace/output")
    try:
        signal.signal(signal.SIGALRM, lambda _signum, _frame: (_ for _ in ()).throw(TimeoutError("cocotb task timed out")))
        signal.alarm(int(os.getenv("COCOTB_TIMEOUT_SECONDS", "300")))
        result = execute(project, output)
        signal.alarm(0)
    except (InputError, RuntimeError, OSError, ET.ParseError, TimeoutError) as error:
        print(f"cocotb validation failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0 if result["outcome"] == "PASS" else 1
if __name__ == "__main__":
    raise SystemExit(main())
