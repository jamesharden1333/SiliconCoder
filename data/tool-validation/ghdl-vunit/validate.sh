#!/usr/bin/env bash
# GHDL + VUnit workload host interface (software-validation contract).
set -euo pipefail

WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../image-env.sh
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image \
    GHDL_VUNIT_WORKLOAD_IMAGE \
    local/ghdl-vunit-workload:6.0.0-4.7.0 \
    "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")
GHDL_VERSION=${GHDL_VERSION:-6.0.0}
VUNIT_VERSION=${VUNIT_VERSION:-4.7.0}

usage() {
    cat >&2 <<EOF
Usage: $0 <source.vhd|source.vhdl|project-directory> [--output <directory>] [--run-tests]

Compile VHDL-2008 sources with GHDL/VUnit dependency ordering. Tests and
testbenches may be compiled, but they are never executed as semantic oracles.

  --run-tests           explicitly execute submitted VUnit tests after compile

  --output <directory>  explicit empty output directory (default: unique dir)
EOF
    exit "${1:-64}"
}

now_ms() {
    local value
    value=$(date +%s%3N 2>/dev/null || true)
    case "$value" in
        ''|*[!0-9]*)
            if command -v python3 >/dev/null 2>&1; then
                python3 -c 'import time; print(time.time_ns() // 1_000_000)'
            else
                printf '%s000\n' "$(date +%s)"
            fi
            ;;
        *) printf '%s\n' "$value" ;;
    esac
}

if [ "$#" -lt 1 ]; then
    usage
fi
if [ "$#" -eq 1 ] && { [ "$1" = "-h" ] || [ "$1" = "--help" ]; }; then
    usage 0
fi

INPUT_PATH=$1
shift
OUTPUT_DIR=
OUTPUT_EXPLICIT=0
RUN_TESTS=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] || usage
            [ -n "$2" ] || { echo "Output directory must not be empty." >&2; exit 64; }
            [ -z "$OUTPUT_DIR" ] || { echo "Output directory specified more than once." >&2; exit 64; }
            OUTPUT_DIR=$2
            OUTPUT_EXPLICIT=1
            shift 2
            ;;
        --run-tests)
            [ "$RUN_TESTS" -eq 0 ] || { echo "--run-tests specified more than once." >&2; exit 64; }
            RUN_TESTS=1
            shift
            ;;
        -h|--help)
            usage 0
            ;;
        --*)
            echo "Unknown option: $1" >&2
            usage
            ;;
        *)
            echo "Unexpected argument: $1" >&2
            usage
            ;;
    esac
done

[ -e "$INPUT_PATH" ] || { echo "Input not found: $INPUT_PATH" >&2; exit 66; }
[ -r "$INPUT_PATH" ] || { echo "Input not readable: $INPUT_PATH" >&2; exit 66; }

MODE=file
if [ -d "$INPUT_PATH" ]; then
    MODE=directory
elif [ -f "$INPUT_PATH" ]; then
    case "$INPUT_PATH" in
        *.vhd|*.VHD|*.vhdl|*.VHDL) ;;
        *) echo "Input file must end in .vhd or .vhdl." >&2; exit 65 ;;
    esac
else
    echo "Input must be a regular VHDL file or directory: $INPUT_PATH" >&2
    exit 65
fi

TASK_ROOT=$(mktemp -d)
trap 'rm -rf "$TASK_ROOT"' EXIT
mkdir -p "$TASK_ROOT/input/dataset" "$TASK_ROOT/status"

if [ "$MODE" = "file" ]; then
    cp -- "$INPUT_PATH" "$TASK_ROOT/input/dataset/$(basename -- "$INPUT_PATH")"
else
    while IFS= read -r -d '' source; do
        relative=${source#"$INPUT_PATH"/}
        mkdir -p "$TASK_ROOT/input/dataset/$(dirname -- "$relative")"
        cp -- "$source" "$TASK_ROOT/input/dataset/$relative"
    done < <(find "$INPUT_PATH" -type f \( -iname '*.vhd' -o -iname '*.vhdl' \) -print0)
fi

set +e
python3 - "$TASK_ROOT/input/dataset" "$TASK_ROOT/input/run.json" "$RUN_TESTS" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
run_tests = sys.argv[3] == "1"
files = sorted(
    str(path.relative_to(root))
    for path in root.rglob("*")
    if path.is_file() and path.suffix.lower() in {".vhd", ".vhdl"}
)
if not files:
    raise SystemExit(65)
pathlib.Path(sys.argv[2]).write_text(
    json.dumps(
        {
            "schema": "zhiman.eval/ghdl-vunit-run/1.0" if run_tests else "zhiman.eval/ghdl-compile-run/1.0",
            "benchmark": "ghdl-vunit-tests" if run_tests else "ghdl-compile",
            "cases": [{"caseId": "vhdl-project", "files": files}],
        },
        indent=2,
    ) + "\n",
    encoding="utf-8",
)
PY
plan_status=$?
set -e
if [ "$plan_status" -eq 65 ]; then
    echo "No .vhd or .vhdl sources in input directory." >&2
    exit 65
elif [ "$plan_status" -ne 0 ]; then
    echo "Failed to prepare VHDL input." >&2
    exit "$plan_status"
fi

if [ -z "$OUTPUT_DIR" ]; then
    INPUT_NAME=$(basename -- "$INPUT_PATH")
    INPUT_STEM=${INPUT_NAME%.*}
    OUTPUT_DIR="./${INPUT_STEM}-ghdl-vunit-output-$(date +%Y%m%d-%H%M%S)-$$"
fi
if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2
    exit 73
fi
if [ -e "$OUTPUT_DIR" ] && [ ! -d "$OUTPUT_DIR" ]; then
    echo "Output path is not a directory: $OUTPUT_DIR" >&2
    exit 73
fi
mkdir -p "$OUTPUT_DIR" || { echo "Cannot create output directory: $OUTPUT_DIR" >&2; exit 73; }
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)
[ "$OUTPUT_EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_PATH"

started_at=$(now_ms)
run_container() {
    docker run --rm \
        --platform linux/amd64 \
        --network none \
        --read-only \
        --cap-drop ALL \
        --security-opt no-new-privileges \
        --pids-limit 128 \
        --memory 1g \
        --cpus 2 \
        --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
        -e HOME=/tmp \
        -e PYTHONDONTWRITEBYTECODE=1 \
        -e GHDL_VUNIT_TIMEOUT_SECONDS="${GHDL_VUNIT_TIMEOUT_SECONDS:-300}" \
        -v "$TASK_ROOT/input:/workspace/input:ro" \
        -v "$OUTPUT_PATH:/workspace/output:rw" \
        -v "$TASK_ROOT/status:/workspace/status:rw" \
        "$IMAGE"
}

set +e
if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
    run_container 2>&1 | tee "$OUTPUT_PATH/workload.log"
    container_status=${PIPESTATUS[0]}
else
    run_container
    container_status=$?
fi
set -e

duration_ms=$(($(now_ms) - started_at))
final_status=$container_status
validation_status=failed
ARTIFACT=$(find "$OUTPUT_PATH/native" -type f -name 'compile.log' -size +0c -print -quit 2>/dev/null \
    | sed "s#^$OUTPUT_PATH/##" || true)
if [ "$container_status" -eq 0 ] \
    && [ -s "$OUTPUT_PATH/workload-result.json" ] \
    && grep -q '"outcome": "PASS"' "$OUTPUT_PATH/workload-result.json" \
    && [ -n "$ARTIFACT" ] && [ -s "$OUTPUT_PATH/$ARTIFACT" ]
then
    final_status=0
    validation_status=succeeded
elif [ "$container_status" -eq 0 ]; then
    final_status=1
fi
if [ "$RUN_TESTS" -eq 1 ]; then
    XUNIT=$(find "$OUTPUT_PATH/native" -type f -name 'xunit.xml' -size +0c -print -quit 2>/dev/null || true)
    if [ -z "$XUNIT" ]; then
        validation_status=failed
        [ "$final_status" -ne 0 ] || final_status=1
    fi
fi

if [ "$final_status" -ne 0 ] && [ -d "$OUTPUT_PATH/native" ]; then
    for log_file in "$OUTPUT_PATH"/native/case-*/compile.log; do
        [ -f "$log_file" ] && { echo "--- compile.log ---" >&2; tail -80 "$log_file" >&2; }
    done 2>/dev/null || true
fi

if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then LOG_VALUE=workload.log; else LOG_VALUE=; fi
python3 - "$OUTPUT_PATH/result.json" "$validation_status" "$final_status" \
    "$duration_ms" "$ARTIFACT" "$LOG_VALUE" "$MODE" "$GHDL_VERSION" "$VUNIT_VERSION" <<'PY'
import json
import pathlib
import sys

path, status, exit_code, duration, artifact, log, scope, ghdl, vunit = sys.argv[1:]
root = pathlib.Path(path).parent
workload_path = root / "workload-result.json"
workload = json.loads(workload_path.read_text()) if workload_path.is_file() else {}
result = {
    "schema": "zhiman.eval/software-validation-result/1.0",
    "status": status,
    "exit_code": int(exit_code),
    "software": "ghdl-vunit",
    "version": f"ghdl-{ghdl}_vunit-{vunit}",
    "platform": "linux/amd64",
    "duration_ms": int(duration),
    "validation_level": workload.get("validationLevel", "compile_execution"),
    "semantic_validation": workload.get("semanticValidation", "not_performed"),
    "artifact": artifact or None,
    "log": log or None,
    "scope": scope,
    "workload_result": "workload-result.json" if workload_path.is_file() else None,
}
pathlib.Path(path).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
PY

python3 "$WORKLOAD_DIR/../cli/normalize_result.py" \
    --result "$OUTPUT_PATH/result.json" \
    --diagnostics "$OUTPUT_PATH/${ARTIFACT:-workload.log}" \
    --software ghdl-vunit \
    --exit-code "$final_status" \
    --output-directory "$OUTPUT_PATH" \
    --write >/dev/null

exit "$final_status"
