from __future__ import annotations
import json, sys, tempfile
from pathlib import Path
from .runner import InputError, execute
MANIFEST=Path("/opt/eval/image-manifest.json")
def main() -> int:
    command=sys.argv[1] if len(sys.argv)>1 else "run"
    if command=="manifest": print(MANIFEST.read_text(),end=""); return 0
    if command=="prepare-manifest":
        data=json.loads(MANIFEST.read_text()); data["image"]["version"]=sys.argv[2]; MANIFEST.write_text(json.dumps(data,indent=2)+"\n"); return 0
    if command=="smoke":
        with tempfile.TemporaryDirectory(dir="/tmp") as d: return 0 if execute(Path("/opt/eval/examples/minimal.drc"),Path(d))["outcome"]=="PASS" else 1
    if command!="run": print("usage: klayout-runset-workload {run|manifest|smoke}",file=sys.stderr); return 64
    try: result=execute(Path(sys.argv[2] if len(sys.argv)>2 else "/workspace/input/runset"),Path(sys.argv[3] if len(sys.argv)>3 else "/workspace/output"))
    except (InputError,OSError,RuntimeError) as error: print(f"KLayout runset validation failed: {error}",file=sys.stderr); return 1
    print(json.dumps(result)); return 0
if __name__=="__main__": raise SystemExit(main())
