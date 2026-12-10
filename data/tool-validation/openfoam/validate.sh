#!/usr/bin/env bash
set -euo pipefail
D=$(CDPATH= cd -- "$(dirname -- "$0")"&&pwd);. "$D/../image-env.sh";I=$(resolve_workload_image OPENFOAM_WORKLOAD_IMAGE local/openfoam-workload:14.20260714 "${SOFTWARE_VALIDATION_ENV_FILE:-$D/../.env}");N=$D/../cli/normalize_result.py
usage(){ echo "Usage: $0 <case-directory> [--output <directory>]" >&2;exit "${1:-64}";};now(){ python3 -c 'import time;print(time.time_ns()//1000000)';}
[ "$#" -gt 0 ]||usage;if [ "$#" -eq 1 ]&&{ [ "$1" = -h ]||[ "$1" = --help ];};then usage 0;fi
IN=$1;shift;O=;E=0;while [ "$#" -gt 0 ];do case "$1" in --output)[ "$#" -ge 2 ]&&[ -z "$O" ]&&[ -n "$2" ]||usage;O=$2;E=1;shift 2;;*)usage;;esac;done
[ "${OPENFOAM_TIMEOUT_SECONDS:-300}" -ge 1 ] 2>/dev/null && [ "${OPENFOAM_TIMEOUT_SECONDS:-300}" -le 3600 ] 2>/dev/null || { echo "OPENFOAM_TIMEOUT_SECONDS must be an integer from 1 to 3600" >&2; exit 64; }
[ -e "$IN" ]||exit 66;[ -r "$IN" ]||exit 66;[ -d "$IN" ]||exit 65;[ -f "$IN/system/controlDict" ]||exit 65;[ -n "$O" ]||O="./$(basename "$IN")-openfoam-output-$(date +%Y%m%d-%H%M%S)-$$";if [ -d "$O" ]&&[ -n "$(find "$O" -mindepth 1 -maxdepth 1 -print -quit)" ];then exit 73;fi;[ ! -e "$O" ]||[ -d "$O" ]||exit 73;mkdir -p "$O"||exit 73
OO=$(CDPATH= cd -- "$O"&&pwd);II=$(CDPATH= cd -- "$IN"&&pwd);[ "$E" -eq 0 ]&&echo "Output directory: $OO";start=$(now)
run(){ docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 128 --memory 2g --cpus 2 --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m -e HOME=/tmp -e OPENFOAM_TIMEOUT_SECONDS="${OPENFOAM_TIMEOUT_SECONDS:-300}" -v "$II:/workspace/input/case:ro" -v "$OO:/workspace/output:rw" "$I" run;}
set +e;if [ "$E" -eq 1 ];then run 2>&1|tee "$OO/workload.log";rc=${PIPESTATUS[0]};else run;rc=$?;fi;set -e;a=final-U;if [ "$rc" -eq 0 ]&&[ -s "$OO/$a" ]&&[ -s "$OO/simulation-report.json" ];then s=succeeded;else [ "$rc" -ne 0 ]||rc=1;s=failed;a=;fi;[ "$E" -eq 1 ]&&l=workload.log||l=
python3 - "$OO/result.json" "$s" "$rc" "$(($(now)-start))" "$a" "$l" <<'PY'
import json,pathlib,sys
p,s,r,d,a,l=sys.argv[1:];pathlib.Path(p).write_text(json.dumps({"schema":"zhiman.eval/software-validation-result/1.0","status":s,"exit_code":int(r),"software":"openfoam","version":"14.20260714","platform":"linux/amd64","duration_ms":int(d),"artifact":a or None,"log":l or None},indent=2)+"\n")
PY
args=(--result "$OO/result.json" --software openfoam --exit-code "$rc" --output-directory "$OO" --write)
if [ -s "$OO/workload.log" ];then args+=(--diagnostics "$OO/workload.log");elif [ -s "$OO/openfoam.log" ];then args+=(--diagnostics "$OO/openfoam.log");fi
python3 "$N" "${args[@]}" >/dev/null||{ echo "Failed to normalize OpenFOAM validation result." >&2;exit 70;}
exit "$rc"
