#!/usr/bin/env bash
set -euo pipefail

WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image COCOTB_WORKLOAD_IMAGE local/cocotb-workload:2.0.1-0.1.28 "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")

usage() {
    cat >&2 <<EOF
Usage: $0 <project-directory> [--output <directory>]

The project must contain project.json, HDL sources, and cocotb test modules.
EOF
    exit "${1:-64}"
}

now_ms() {
    python3 -c 'import time; print(time.time_ns() // 1_000_000)'
}

[ "$#" -gt 0 ] || usage
if [ "$#" -eq 1 ] && { [ "$1" = --help ] || [ "$1" = -h ]; }; then usage 0; fi
INPUT=$1
shift
OUTPUT=
EXPLICIT=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] || usage
            [ -z "$OUTPUT" ] && [ -n "$2" ] || usage
            OUTPUT=$2; EXPLICIT=1; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "Unknown argument: $1" >&2; usage ;;
    esac
done

[ -e "$INPUT" ] || { echo "Input not found: $INPUT" >&2; exit 66; }
[ -r "$INPUT" ] || { echo "Input not readable: $INPUT" >&2; exit 66; }
[ -d "$INPUT" ] || { echo "Input must be a cocotb project directory." >&2; exit 65; }
[ -f "$INPUT/project.json" ] || { echo "Missing project.json." >&2; exit 65; }
case "${COCOTB_TIMEOUT_SECONDS:-300}" in
    ''|*[!0-9]*) echo "COCOTB_TIMEOUT_SECONDS must be an integer from 1 to 3600." >&2; exit 64 ;;
esac
[ "${COCOTB_TIMEOUT_SECONDS:-300}" -ge 1 ] && [ "${COCOTB_TIMEOUT_SECONDS:-300}" -le 3600 ] || {
    echo "COCOTB_TIMEOUT_SECONDS must be an integer from 1 to 3600." >&2; exit 64;
}

if [ -z "$OUTPUT" ]; then
    name=$(basename -- "$INPUT")
    OUTPUT="./${name}-cocotb-output-$(date +%Y%m%d-%H%M%S)-$$"
fi
if [ -d "$OUTPUT" ] && [ -n "$(find "$OUTPUT" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT" >&2; exit 73
fi
if [ -e "$OUTPUT" ] && [ ! -d "$OUTPUT" ]; then
    echo "Output path is not a directory: $OUTPUT" >&2; exit 73
fi
mkdir -p "$OUTPUT" || exit 73
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT" && pwd)
[ "$EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_PATH"
INPUT_PATH=$(CDPATH= cd -- "$INPUT" && pwd)

started=$(now_ms)
run_container() {
    docker run --rm --platform linux/amd64 --network none --read-only \
        --cap-drop ALL --security-opt no-new-privileges --pids-limit 128 \
        --memory 1g --cpus 2 --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m -e HOME=/tmp \
        -e COCOTB_TIMEOUT_SECONDS="${COCOTB_TIMEOUT_SECONDS:-300}" \
        -v "$INPUT_PATH:/workspace/input/project:ro" \
        -v "$OUTPUT_PATH:/workspace/output:rw" "$IMAGE"
}

set +e
if [ "$EXPLICIT" -eq 1 ]; then
    run_container 2>&1 | tee "$OUTPUT_PATH/workload.log"
    rc=${PIPESTATUS[0]}
else
    run_container
    rc=$?
fi
set -e

artifact=native/case-000000/results.xml
if [ "$rc" -eq 0 ] && [ -s "$OUTPUT_PATH/$artifact" ] && python3 - "$OUTPUT_PATH/$artifact" <<'PY'
import sys, xml.etree.ElementTree as ET
r = ET.parse(sys.argv[1]).getroot()
assert r.findall('.//testcase')
assert not r.findall('.//failure') and not r.findall('.//error')
PY
then
    state=succeeded
else
    [ "$rc" -ne 0 ] || rc=1
    state=failed
    [ -s "$OUTPUT_PATH/$artifact" ] || artifact=
fi
duration=$(($(now_ms) - started))
[ "$EXPLICIT" -eq 1 ] && log=workload.log || log=
python3 - "$OUTPUT_PATH/result.json" "$state" "$rc" "$duration" "$artifact" "$log" <<'PY'
import json, pathlib, sys
path, status, rc, duration, artifact, log = sys.argv[1:]
pathlib.Path(path).write_text(json.dumps({
  "schema":"zhiman.eval/software-validation-result/1.0", "status":status,
  "exit_code":int(rc), "software":"cocotb", "version":"2.0.1+axi-0.1.28",
  "platform":"linux/amd64", "duration_ms":int(duration),
  "artifact":artifact or None, "log":log or None
}, indent=2)+"\n")
PY
exit "$rc"
