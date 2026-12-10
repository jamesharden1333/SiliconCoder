#!/usr/bin/env bash
set -euo pipefail

: "${SOFTWARE:?SOFTWARE is required}"
: "${SOFTWARE_LABEL:?SOFTWARE_LABEL is required}"
: "${IMAGE_ENV:?IMAGE_ENV is required}"
: "${DEFAULT_IMAGE:?DEFAULT_IMAGE is required}"
: "${VERSION:?VERSION is required}"
: "${TIMEOUT_ENV:?TIMEOUT_ENV is required}"

WORKLOAD_DIR=${WORKLOAD_DIR:?WORKLOAD_DIR is required}
COMMON_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../image-env.sh
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image "$IMAGE_ENV" "$DEFAULT_IMAGE" \
    "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")

usage() {
    cat >&2 <<EOF
Usage: $WORKLOAD_DIR/validate.sh <project-directory> [--output <directory>]

Validate one project with $SOFTWARE_LABEL $VERSION. The project must contain the
tool-specific entry file documented in $SOFTWARE/README.md.

  --output <directory>  explicit empty output directory (default: unique dir)
EOF
    exit "${1:-64}"
}

now_ms() {
    python3 -c 'import time; print(time.time_ns() // 1_000_000)' 2>/dev/null \
        || printf '%s000\n' "$(date +%s)"
}

[ "$#" -gt 0 ] || usage
if [ "$#" -eq 1 ] && { [ "$1" = -h ] || [ "$1" = --help ]; }; then usage 0; fi
INPUT_PATH=$1
shift
OUTPUT_DIR=
OUTPUT_EXPLICIT=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] && [ -n "$2" ] || usage
            [ -z "$OUTPUT_DIR" ] || { echo "Output directory specified more than once." >&2; exit 64; }
            OUTPUT_DIR=$2; OUTPUT_EXPLICIT=1; shift 2 ;;
        -h|--help) usage 0 ;;
        --*) echo "Unknown option: $1" >&2; usage ;;
        *) echo "Unexpected argument: $1" >&2; usage ;;
    esac
done

[ -e "$INPUT_PATH" ] || { echo "Input not found: $INPUT_PATH" >&2; exit 66; }
[ -r "$INPUT_PATH" ] || { echo "Input not readable: $INPUT_PATH" >&2; exit 66; }
[ -d "$INPUT_PATH" ] || { echo "Input must be a project directory: $INPUT_PATH" >&2; exit 65; }

TIMEOUT_VALUE=${!TIMEOUT_ENV:-$DEFAULT_TIMEOUT}
case "$TIMEOUT_VALUE" in ''|*[!0-9]*) echo "$TIMEOUT_ENV must be an integer." >&2; exit 64;; esac
[ "$TIMEOUT_VALUE" -ge 1 ] && [ "$TIMEOUT_VALUE" -le 14400 ] \
    || { echo "$TIMEOUT_ENV must be between 1 and 14400." >&2; exit 64; }

if [ -z "$OUTPUT_DIR" ]; then
    OUTPUT_DIR="./$(basename -- "$INPUT_PATH")-$SOFTWARE-output-$(date +%Y%m%d-%H%M%S)-$$"
fi
if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2; exit 73
fi
[ ! -e "$OUTPUT_DIR" ] || [ -d "$OUTPUT_DIR" ] \
    || { echo "Output path is not a directory: $OUTPUT_DIR" >&2; exit 73; }
mkdir -p "$OUTPUT_DIR" || { echo "Cannot create output directory: $OUTPUT_DIR" >&2; exit 73; }
INPUT_ROOT=$(CDPATH= cd -- "$INPUT_PATH" && pwd)
OUTPUT_ROOT=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)
[ "$OUTPUT_EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_ROOT"

STATUS_ROOT=$(mktemp -d)
trap 'rm -rf "$STATUS_ROOT"' EXIT
started_at=$(now_ms)
run_container() {
    docker run --rm --platform linux/amd64 --network none --read-only \
        --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
        --memory "$MEMORY" --cpus "$CPUS" --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,size="$TMPFS" \
        -e HOME=/tmp -e EDA_TIMEOUT_SECONDS="$TIMEOUT_VALUE" \
        -v "$INPUT_ROOT:/workspace/input:ro" \
        -v "$OUTPUT_ROOT:/workspace/output:rw" \
        -v "$STATUS_ROOT:/workspace/status:rw" \
        "$IMAGE" run /workspace/input /workspace/output
}

set +e
if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
    run_container 2>&1 | tee "$OUTPUT_ROOT/workload.log"
    container_status=${PIPESTATUS[0]}
else
    run_container
    container_status=$?
fi
set -e

duration_ms=$(($(now_ms) - started_at))
final_status=$container_status
status=failed
if [ "$container_status" -eq 0 ] && [ -s "$OUTPUT_ROOT/workload-result.json" ] \
    && grep -q '"outcome": "PASS"' "$OUTPUT_ROOT/workload-result.json"; then
    final_status=0; status=succeeded
elif [ "$container_status" -eq 0 ]; then
    final_status=1
fi
LOG_VALUE=; [ "$OUTPUT_EXPLICIT" -eq 0 ] || LOG_VALUE=workload.log
python3 - "$OUTPUT_ROOT/result.json" "$status" "$final_status" "$duration_ms" "$LOG_VALUE" \
    "$SOFTWARE" "$VERSION" <<'PY'
import json, pathlib, sys
path, status, code, duration, log, software, version = sys.argv[1:]
root = pathlib.Path(path).parent
workload_path = root / "workload-result.json"
workload = json.loads(workload_path.read_text()) if workload_path.is_file() else {}
result = {
    "schema": "zhiman.eval/software-validation-result/1.2",
    "status": status, "exit_code": int(code), "software": software,
    "version": version, "platform": "linux/amd64",
    "duration_ms": int(duration),
    "artifact": f"native/case-000000/{software}.log" if status == "succeeded" else None,
    "log": log or None,
    "workload_result": "workload-result.json" if workload_path.is_file() else None,
}
if status != "succeeded":
    result["failure"] = workload.get("failure") or {
        "domain": "answer", "type": "code_validation_failed", "retryable": False,
        "responsible_party": "answer", "summary": f"{software} rejected the submitted project.",
        "evidence": [f"validator exit code: {code}"], "recommended_route": "repair_answer",
    }
pathlib.Path(path).write_text(json.dumps(result, indent=2) + "\n")
PY
[ "$final_status" -eq 0 ] || exit "$final_status"
echo "Validation succeeded."
echo "Result: $OUTPUT_ROOT/result.json"
