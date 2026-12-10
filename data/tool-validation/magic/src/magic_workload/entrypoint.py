from __future__ import annotations
import json,subprocess,sys,tempfile
from pathlib import Path
from . import register
from .runner import InputError,execute
M=Path("/opt/eval/image-manifest.json")
def main():
 c=sys.argv[1] if len(sys.argv)>1 else "run"
 if c=="manifest": print(M.read_text(),end=""); return 0
 if c=="prepare-manifest": d=json.loads(M.read_text()); d["image"]["version"]=sys.argv[2]; M.write_text(json.dumps(d,indent=2)+"\n"); return 0
 if c=="smoke":
  with tempfile.TemporaryDirectory(dir="/tmp") as d: return 0 if execute(Path("/opt/eval/examples/rectangle.mag"),Path(d))["outcome"]=="PASS" else 1
 if c=="register": register.main(sys.argv[2:]); return 0
 if c!="run": return 64
 try: r=execute(Path(sys.argv[2] if len(sys.argv)>2 else "/workspace/input/layout.mag"),Path(sys.argv[3] if len(sys.argv)>3 else "/workspace/output"))
 except (InputError,RuntimeError,OSError,subprocess.SubprocessError) as e: print(f"Magic validation failed: {e}",file=sys.stderr); return 1
 print(json.dumps(r)); return 0
if __name__=="__main__": raise SystemExit(main())
