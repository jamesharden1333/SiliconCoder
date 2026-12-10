from __future__ import annotations
import json, re, shutil, subprocess, tempfile, time
from pathlib import Path
class InputError(ValueError): pass
def execute(source: Path, output: Path) -> dict:
    if source.suffix.lower() != ".mag": raise InputError("input must end in .mag")
    if not source.is_file() or not source.read_bytes().startswith(b"magic\n"): raise InputError("input is not a Magic database")
    if source.stat().st_size > 64*1024*1024: raise InputError("layout exceeds 64 MiB")
    text=source.read_text(errors="replace")
    if any(token in text for token in ("<< checkpaint >>","<< error_p >>","<< error_s >>")): raise InputError("layout contains persisted error layers")
    output.mkdir(parents=True,exist_ok=True); gds=output/"layout.gds"; log=output/"magic.log"
    started=time.monotonic()
    with tempfile.TemporaryDirectory(dir="/tmp",prefix="magic-") as temporary:
        job=Path(temporary); local_source=job/"layout.mag"; local_gds=job/"layout.gds"
        shutil.copy2(source,local_source)
        script=f'''tech load scmos\nload {local_source}\nselect top cell\ndrc check\nset n [drc list count total]\nputs "DRC_COUNT=$n"\ngds write {local_gds}\nquit -noprompt\n'''
        proc=subprocess.run(["magic","-dnull","-noconsole"],input=script,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120,check=False)
        log.write_text(proc.stdout)
        match=re.search(r"DRC_COUNT=(\d+)",proc.stdout)
        if proc.returncode != 0 or not match: raise RuntimeError(f"Magic failed with status {proc.returncode}")
        count=int(match.group(1))
        if count: raise RuntimeError(f"Magic reported {count} DRC errors")
        if not local_gds.is_file() or local_gds.stat().st_size==0: raise RuntimeError("Magic did not produce GDS")
        readback=f'''tech load scmos\ngds read {local_gds}\nselect top cell\nputs "GDS_READBACK_OK"\nquit -noprompt\n'''
        checked=subprocess.run(["magic","-dnull","-noconsole"],input=readback,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120,check=False)
        if checked.returncode != 0 or "GDS_READBACK_OK" not in checked.stdout or "Error" in checked.stdout:
            raise RuntimeError("exported GDS failed independent Magic read-back")
        shutil.copy2(local_gds,gds)
    report={"schema":"zhiman.eval/magic-drc-report/1.0","status":"passed","technology":"scmos","drcErrors":0,"artifact":"layout.gds","bytes":gds.stat().st_size,"readBack":True}
    (output/"drc-report.json").write_text(json.dumps(report,indent=2)+"\n")
    result={"schema":"zhiman.eval/magic-workload-result/1.0","phase":"SUCCEEDED","outcome":"PASS","benchmark":"magic-layout-drc","dataset":"magic-layout-files","summary":{"total":1,"passed":1,"failed":0},"durationMs":round((time.monotonic()-started)*1000),"caseResults":"drc-report.json"}
    (output/"workload-result.json").write_text(json.dumps(result,indent=2)+"\n"); return result
