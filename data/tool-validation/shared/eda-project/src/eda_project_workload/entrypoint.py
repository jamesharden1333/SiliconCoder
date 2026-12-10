from __future__ import annotations
import json, sys, tempfile
from pathlib import Path
from eda_project_workload import register
from eda_project_workload.runner import MANIFEST, InputError, execute, load_config

def smoke() -> int:
    config = load_config()
    with tempfile.TemporaryDirectory(prefix="eda-smoke-") as temp:
        root = Path(temp); output = root / "output"
        result = execute(Path(config["example"]), output)
        return 0 if result["outcome"] == "PASS" else 1

def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest": print(MANIFEST.read_text(), end=""); return 0
    if command == "smoke": return smoke()
    if command == "register": register.main(sys.argv[2:]); return 0
    if command != "run": print("usage: workload {run [INPUT OUTPUT]|manifest|smoke|register}", file=sys.stderr); return 2
    try:
        result = execute(Path(sys.argv[2] if len(sys.argv) > 2 else "/workspace/input"),
                         Path(sys.argv[3] if len(sys.argv) > 3 else "/workspace/output"))
    except InputError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr); return 64
    print(json.dumps(result)); return 0 if result["outcome"] == "PASS" else 1

if __name__ == "__main__": raise SystemExit(main())
