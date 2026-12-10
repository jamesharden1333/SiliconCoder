#!/usr/bin/env bash
set -euo pipefail
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$DIR/../image-env.sh"
IMAGE=$(resolve_workload_image KLAYOUT_WORKLOAD_IMAGE local/klayout-workload:0.30.10 "${SOFTWARE_VALIDATION_ENV_FILE:-$DIR/../.env}")
usage(){ echo "Usage: $0 <layout.gds|layout.oas|layout.cif> [--output <directory>]" >&2; exit "${1:-64}"; }
now_ms(){ python3 -c 'import time; print(time.time_ns()//1000000)'; }
[ "$#" -gt 0 ] || usage
if [ "$#" -eq 1 ] && { [ "$1" = --help ] || [ "$1" = -h ]; }; then usage 0; fi
INPUT=$1; shift; OUTPUT=; EXPLICIT=0
while [ "$#" -gt 0 ]; do case "$1" in --output) [ "$#" -ge 2 ] && [ -z "$OUTPUT" ] && [ -n "$2" ] || usage; OUTPUT=$2; EXPLICIT=1; shift 2;; *) usage;; esac; done
[ -e "$INPUT" ] || { echo "Input not found: $INPUT" >&2; exit 66; }; [ -r "$INPUT" ] || exit 66; [ -f "$INPUT" ] || exit 65
case "${INPUT##*.}" in gds|GDS) EXT=gds;; gds2|GDS2) EXT=gds2;; oas|OAS) EXT=oas;; oasis|OASIS) EXT=oasis;; cif|CIF) EXT=cif;; *) echo "Unsupported layout format" >&2; exit 65;; esac
if [ -z "$OUTPUT" ]; then OUTPUT="./$(basename "${INPUT%.*}")-klayout-output-$(date +%Y%m%d-%H%M%S)-$$"; fi
if [ -d "$OUTPUT" ] && [ -n "$(find "$OUTPUT" -mindepth 1 -maxdepth 1 -print -quit)" ]; then echo "Output directory must be empty: $OUTPUT" >&2; exit 73; fi
if [ -e "$OUTPUT" ] && [ ! -d "$OUTPUT" ]; then exit 73; fi
mkdir -p "$OUTPUT" || exit 73; OUT=$(CDPATH= cd -- "$OUTPUT" && pwd); SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$INPUT")" && pwd); SRC="$SRC_DIR/$(basename -- "$INPUT")"
[ "$EXPLICIT" -eq 0 ] && echo "Output directory: $OUT"
started=$(now_ms)
run(){ docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 512m --cpus 1 --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m -e HOME=/tmp -v "$SRC:/workspace/input/layout.$EXT:ro" -v "$OUT:/workspace/output:rw" "$IMAGE" run "/workspace/input/layout.$EXT" /workspace/output; }
set +e
if [ "$EXPLICIT" -eq 1 ]; then run 2>&1 | tee "$OUT/workload.log"; rc=${PIPESTATUS[0]}; else run; rc=$?; fi
set -e
artifact=normalized.gds
if [ "$rc" -eq 0 ] && [ -s "$OUT/$artifact" ] && [ -s "$OUT/layout-report.json" ]; then state=succeeded; else [ "$rc" -ne 0 ] || rc=1; state=failed; artifact=; fi
[ "$EXPLICIT" -eq 1 ] && log=workload.log || log=
python3 - "$OUT/result.json" "$state" "$rc" "$(($(now_ms)-started))" "$artifact" "$log" <<'PY'
import json,pathlib,sys
p,s,r,d,a,l=sys.argv[1:]; pathlib.Path(p).write_text(json.dumps({"schema":"zhiman.eval/software-validation-result/1.0","status":s,"exit_code":int(r),"software":"klayout","version":"0.30.10","platform":"linux/amd64","duration_ms":int(d),"artifact":a or None,"log":l or None},indent=2)+"\n")
PY
exit "$rc"
