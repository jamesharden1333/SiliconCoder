from __future__ import annotations
import json, os, re, shutil, subprocess, tempfile, time
from pathlib import Path
class InputError(ValueError): pass
REQUIRED=("0/U","0/p","constant/physicalProperties","constant/momentumTransport","system/blockMeshDict","system/controlDict","system/fvSchemes","system/fvSolution")
FORBIDDEN=("#codeStream","codedFixedValue","codedMixed","codedSource","systemCall","#includeFunc","#includeEtc","libs (")
def validate_case(root:Path):
 if not root.is_dir(): raise InputError("input must be an OpenFOAM case directory")
 for rel in REQUIRED:
  p=root/rel
  if not p.is_file() or p.is_symlink(): raise InputError(f"missing regular case file: {rel}")
 for p in root.rglob("*"):
  if p.is_symlink(): raise InputError("symbolic links are not allowed")
  if p.is_file():
   if p.stat().st_size>16*1024*1024: raise InputError(f"case file exceeds 16 MiB: {p.relative_to(root)}")
   text=p.read_text(errors="replace")
   for token in FORBIDDEN:
    if token in text: raise InputError(f"dynamic or external directive is not allowed: {token}")
 control=(root/"system/controlDict").read_text()
 if not re.search(r"\bsolver\s+incompressibleFluid\s*;",control): raise InputError("only the incompressibleFluid solver module is allowed")
def execute(source:Path,output:Path):
 validate_case(source); output.mkdir(parents=True,exist_ok=True); started=time.monotonic()
 with tempfile.TemporaryDirectory(dir="/tmp",prefix="openfoam-") as d:
  case=Path(d)/"case"; shutil.copytree(source,case)
  command=f'. /opt/openfoam14/etc/bashrc && blockMesh -case "{case}" && foamRun -case "{case}"'
  proc=subprocess.run(["bash","-lc",command],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=int(os.getenv("OPENFOAM_TIMEOUT_SECONDS","300")),check=False)
  (output/"openfoam.log").write_text(proc.stdout)
  if proc.returncode!=0 or "FOAM FATAL" in proc.stdout or "Floating point exception" in proc.stdout:
   tail="\n".join(proc.stdout.splitlines()[-40:])
   raise RuntimeError(f"OpenFOAM failed with status {proc.returncode}:\n{tail}")
  times=sorted((p for p in case.iterdir() if p.is_dir() and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",p.name)),key=lambda p:float(p.name))
  if len(times)<2 or not (times[-1]/"U").is_file(): raise RuntimeError("solver did not write a final U field")
  shutil.copy2(times[-1]/"U",output/"final-U")
  check=subprocess.run(["bash","-lc",f'. /opt/openfoam14/etc/bashrc && foamDictionary "{output}/final-U" -entry internalField'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,check=False)
  if check.returncode!=0: raise RuntimeError("final field failed foamDictionary read-back")
  report={"schema":"zhiman.eval/openfoam-report/1.0","status":"passed","solver":"incompressibleFluid","serial":True,"finalTime":times[-1].name,"artifact":"final-U","fieldCheck":check.stdout.strip()}
  (output/"simulation-report.json").write_text(json.dumps(report,indent=2)+"\n")
 result={"schema":"zhiman.eval/openfoam-workload-result/1.0","phase":"SUCCEEDED","outcome":"PASS","benchmark":"openfoam-case-run","dataset":"openfoam-cases","summary":{"total":1,"passed":1,"failed":0},"durationMs":round((time.monotonic()-started)*1000),"caseResults":"simulation-report.json"}; (output/"workload-result.json").write_text(json.dumps(result,indent=2)+"\n"); return result
