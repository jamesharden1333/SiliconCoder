#!/usr/bin/env bash
set -euo pipefail

WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../image-env.sh
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image \
    YOSYS_WORKLOAD_IMAGE \
    local/yosys-workload:0.67 \
    "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")

usage() {
    cat >&2 <<EOF
Usage: $0 <design.v|design.sv> [output-directory] [--output <directory>] [--top <module>]

By default, validate the complete source file and create a unique output directory.
Use --top only to restrict synthesis to a specific module hierarchy.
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

SOURCE_FILE=$1
shift
OUTPUT_DIR=
OUTPUT_EXPLICIT=0
TOP_MODULE=

while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] || usage
            [ -n "$2" ] || {
                echo "Output directory must not be empty." >&2
                exit 64
            }
            [ -z "$OUTPUT_DIR" ] || {
                echo "Output directory was specified more than once." >&2
                exit 64
            }
            OUTPUT_DIR=$2
            OUTPUT_EXPLICIT=1
            shift 2
            ;;
        --top)
            [ "$#" -ge 2 ] || usage
            [ -n "$2" ] || {
                echo "Top module must not be empty." >&2
                exit 64
            }
            [ -z "$TOP_MODULE" ] || {
                echo "Top module was specified more than once." >&2
                exit 64
            }
            TOP_MODULE=$2
            shift 2
            ;;
        -h|--help)
            usage 0
            ;;
        --*)
            echo "Unknown option: $1" >&2
            usage
            ;;
        *)
            [ -z "$OUTPUT_DIR" ] || {
                echo "Unexpected argument: $1" >&2
                usage
            }
            OUTPUT_DIR=$1
            OUTPUT_EXPLICIT=1
            shift
            ;;
    esac
done

if [ ! -f "$SOURCE_FILE" ]; then
    echo "Input file not found: $SOURCE_FILE" >&2
    exit 66
fi

if [ -n "$TOP_MODULE" ]; then
    case "$TOP_MODULE" in
        [A-Za-z_]* ) ;;
        *)
            echo "Top module must be a valid Verilog identifier." >&2
            exit 64
            ;;
    esac
    case "$TOP_MODULE" in
        *[!A-Za-z0-9_$]*)
            echo "Top module must be a valid Verilog identifier." >&2
            exit 64
            ;;
    esac
fi

case "$SOURCE_FILE" in
    *.v) CONTROLLED_SOURCE=design.v ;;
    *.sv) CONTROLLED_SOURCE=design.sv ;;
    *)
        echo "Input file must end in .v or .sv." >&2
        exit 65
        ;;
esac

if [ -z "$OUTPUT_DIR" ]; then
    SOURCE_NAME=$(basename -- "$SOURCE_FILE")
    SOURCE_STEM=${SOURCE_NAME%.*}
    OUTPUT_DIR="./${SOURCE_STEM}-yosys-output-$(date +%Y%m%d-%H%M%S)-$$"
fi

if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2
    exit 73
fi
mkdir -p "$OUTPUT_DIR"
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)
[ "$OUTPUT_EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_PATH"
SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$SOURCE_FILE")" && pwd)
SOURCE_PATH=${SOURCE_DIR}/$(basename -- "$SOURCE_FILE")

TASK_ROOT=$(mktemp -d)
trap 'rm -rf "$TASK_ROOT"' EXIT
mkdir -p "$TASK_ROOT/input/dataset" "$TASK_ROOT/status"
cp "$SOURCE_PATH" "$TASK_ROOT/input/dataset/$CONTROLLED_SOURCE"

{
    printf '%s\n' \
        '{' \
        '  "schema": "zhiman.eval/yosys-run/1.0",' \
        '  "benchmark": "yosys-synthesis",' \
        '  "cases": [' \
        '    {' \
        '      "caseId": "validate-sh",'
    if [ -n "$TOP_MODULE" ]; then
        printf '      "source": "%s",\n' "$CONTROLLED_SOURCE"
        printf '      "top": "%s"\n' "$TOP_MODULE"
    else
        printf '      "source": "%s"\n' "$CONTROLLED_SOURCE"
    fi
    printf '%s\n' '    }' '  ]' '}'
} > "$TASK_ROOT/input/run.json"

started_at=$(now_ms)
run_container() {
    if [[ ${YOSYS_ENGINE:-} == yowasp-yosys ]]; then
        PYTHONPATH="$WORKLOAD_DIR/src" python3 -m yosys_workload.entrypoint run \
            "$TASK_ROOT/input/run.json" "$TASK_ROOT/input/dataset" "$OUTPUT_PATH"
        return
    fi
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
ARTIFACT_PATH="$OUTPUT_PATH/native/case-000000/netlist.v"
ARTIFACT_JSON=null
if [ "$container_status" -eq 0 ] \
    && grep -q '"outcome": "PASS"' "$OUTPUT_PATH/workload-result.json" \
    && [ -s "$OUTPUT_PATH/native/case-000000/yosys.log" ] \
    && [ -s "$ARTIFACT_PATH" ]; then
    final_status=0
    validation_status=succeeded
    ARTIFACT_JSON='"native/case-000000/netlist.v"'
elif [ "$container_status" -eq 0 ]; then
    final_status=1
fi

if [ -n "$TOP_MODULE" ]; then
    SCOPE=top
    TOP_JSON="\"${TOP_MODULE}\""
else
    SCOPE=file
    TOP_JSON=null
fi
if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
    LOG_JSON='"workload.log"'
else
    LOG_JSON=null
fi
if [ -s "$OUTPUT_PATH/workload-result.json" ]; then
    WORKLOAD_RESULT_JSON='"workload-result.json"'
else
    WORKLOAD_RESULT_JSON=null
fi

engine_version=0.67
engine_platform=linux/amd64
if [[ ${YOSYS_ENGINE:-} == yowasp-yosys ]]; then
    engine_version=$(python3 -c 'from importlib.metadata import version; print(version("yowasp-yosys"))')
    engine_platform=wasm32-wasi
fi

printf '%s\n' \
    '{' \
    '  "schema": "zhiman.eval/software-validation-result/1.0",' \
    "  \"status\": \"${validation_status}\"," \
    "  \"exit_code\": ${final_status}," \
    '  "software": "yosys",' \
    "  \"version\": \"${engine_version}\"," \
    "  \"platform\": \"${engine_platform}\"," \
    "  \"duration_ms\": ${duration_ms}," \
    '  "validation_level": "compile_execution",' \
    '  "semantic_validation": "not_performed",' \
    "  \"scope\": \"${SCOPE}\"," \
    "  \"top\": ${TOP_JSON}," \
    "  \"artifact\": ${ARTIFACT_JSON}," \
    "  \"log\": ${LOG_JSON}," \
    "  \"workload_result\": ${WORKLOAD_RESULT_JSON}" \
    '}' > "$OUTPUT_PATH/result.json"

python3 "$WORKLOAD_DIR/../cli/normalize_result.py" \
    --result "$OUTPUT_PATH/result.json" \
    --diagnostics "$OUTPUT_PATH/native/case-000000/yosys.log" \
    --software yosys \
    --exit-code "$final_status" \
    --output-directory "$OUTPUT_PATH" \
    --write >/dev/null

if [ "$final_status" -ne 0 ]; then
    if [ -s "$OUTPUT_PATH/native/case-000000/yosys.log" ]; then
        cat "$OUTPUT_PATH/native/case-000000/yosys.log" >&2
    fi
    if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
        echo "Validation failed; see $OUTPUT_PATH/workload.log" >&2
    else
        echo "Validation failed; diagnostics were written to stderr." >&2
    fi
    exit "$final_status"
fi

echo "Validation succeeded."
echo "Netlist: $OUTPUT_PATH/native/case-000000/netlist.v"
