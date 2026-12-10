#!/usr/bin/env bash
set -euo pipefail
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd); . "$DIR/../image-env.sh"; IMAGE=$(resolve_workload_image MAGIC_WORKLOAD_IMAGE local/magic-vlsi-workload:8.3.681 "${SOFTWARE_VALIDATION_ENV_FILE:-$DIR/../.env}")
usage(){ echo "Usage: $0 <layout.mag> [--output <directory>]" >&2; exit "${1:-64}"; }; now(){ python3 -c 'import time;print(time.time_ns()//1000000)'; }
[ "$#" -gt 0 ] || usage; if [ "$#" -eq 1 ] && { [ "$1" = -h ] || [ "$1" = --help ]; }; then usage 0; fi
INPUT=$1; shift; OUT=; EX=0; while [ "$#" -gt 0 ]; do case "$1" in --output) [ "$#" -ge 2 ] && [ -z "$OUT" ] && [ -n "$2" ] || usage; OUT=$2; EX=1; shift 2;; *) usage;; esac; done
[ -e "$INPUT" ] || exit 66; [ -r "$INPUT" ] || exit 66; [ -f "$INPUT" ] || exit 65; case "$INPUT" in *.mag) ;; *) exit 65;; esac
[ -n "$OUT" ] || OUT="./$(basename "${INPUT%.mag}")-magic-output-$(date +%Y%m%d-%H%M%S)-$$"
if [ -d "$OUT" ] && [ -n "$(find "$OUT" -mindepth 1 -maxdepth 1 -print -quit)" ]; then exit 73; fi; [ ! -e "$OUT" ] || [ -d "$OUT" ] || exit 73; mkdir -p "$OUT" || exit 73
O=$(CDPATH= cd -- "$OUT" && pwd); I=$(CDPATH= cd -- "$(dirname -- "$INPUT")" && pwd)/$(basename -- "$INPUT"); [ "$EX" -eq 0 ] && echo "Output directory: $O"; start=$(now)
run(){ docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 512m --cpus 1 --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m -e HOME=/tmp -v "$I:/workspace/input/layout.mag:ro" -v "$O:/workspace/output:rw" "$IMAGE" run; }
set +e; if [ "$EX" -eq 1 ]; then run 2>&1 | tee "$O/workload.log"; rc=${PIPESTATUS[0]}; else run; rc=$?; fi; set -e
a=layout.gds; if [ "$rc" -eq 0 ] && [ -s "$O/$a" ] && [ -s "$O/drc-report.json" ]; then s=succeeded; else [ "$rc" -ne 0 ] || rc=1; s=failed; a=; fi; [ "$EX" -eq 1 ] && l=workload.log || l=
python3 - "$O/result.json" "$s" "$rc" "$(($(now)-start))" "$a" "$l" <<'PY'
import json,pathlib,sys
p,s,r,d,a,l=sys.argv[1:];pathlib.Path(p).write_text(json.dumps({"schema":"zhiman.eval/software-validation-result/1.0","status":s,"exit_code":int(r),"software":"magic","version":"8.3.681","platform":"linux/amd64","duration_ms":int(d),"artifact":a or None,"log":l or None},indent=2)+"\n")
PY
exit "$rc"
