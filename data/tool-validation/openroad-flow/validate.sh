#!/usr/bin/env bash
set -euo pipefail

WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../image-env.sh
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image \
    OPENROAD_FLOW_WORKLOAD_IMAGE \
    local/openroad-flow-workload:26Q2 \
    "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")
OPENROAD_FLOW_CPUS=${OPENROAD_FLOW_CPUS:-4}
case "$OPENROAD_FLOW_CPUS" in
    1|2|3|4) ;;
    *) echo "OPENROAD_FLOW_CPUS must be an integer between 1 and 4." >&2; exit 64 ;;
esac

usage() {
    cat >&2 <<EOF
Usage: $0 <design-directory> [--output <directory>]

The design directory must contain design.json, its Verilog/SystemVerilog files,
and an SDC constraints file. The current workload supports Nangate45.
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

INPUT_DIR=$1
shift
OUTPUT_DIR=
OUTPUT_EXPLICIT=0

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
        -h|--help) usage 0 ;;
        --*) echo "Unknown option: $1" >&2; usage ;;
        *) echo "Unexpected argument: $1" >&2; usage ;;
    esac
done

[ -e "$INPUT_DIR" ] || { echo "Input not found: $INPUT_DIR" >&2; exit 66; }
[ -r "$INPUT_DIR" ] || { echo "Input not readable: $INPUT_DIR" >&2; exit 66; }
[ -d "$INPUT_DIR" ] || { echo "Input must be a design directory." >&2; exit 65; }
[ -f "$INPUT_DIR/design.json" ] || { echo "Input directory must contain design.json." >&2; exit 65; }

if [ -z "$OUTPUT_DIR" ]; then
    INPUT_NAME=$(basename -- "$INPUT_DIR")
    OUTPUT_DIR="./${INPUT_NAME}-openroad-output-$(date +%Y%m%d-%H%M%S)-$$"
fi

if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2
    exit 73
fi
mkdir -p "$OUTPUT_DIR"
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)
[ "$OUTPUT_EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_PATH"
INPUT_PATH=$(CDPATH= cd -- "$INPUT_DIR" && pwd)

TASK_ROOT=$(mktemp -d)
trap 'rm -rf "$TASK_ROOT"' EXIT
mkdir -p "$TASK_ROOT/input/dataset/design" "$TASK_ROOT/status"
cp -R "$INPUT_PATH"/. "$TASK_ROOT/input/dataset/design/"
printf '%s\n' \
    '{' \
    '  "schema": "zhiman.eval/openroad-flow-run/1.0",' \
    '  "benchmark": "openroad-rtl-to-gds",' \
    '  "cases": [' \
    '    {"caseId": "validate-sh", "design": "design"}' \
    '  ]' \
    '}' > "$TASK_ROOT/input/run.json"

started_at=$(now_ms)
run_container() {
    docker run --rm \
        --platform linux/amd64 \
        --network none \
        --read-only \
        --cap-drop ALL \
        --security-opt no-new-privileges \
        --pids-limit 512 \
        --memory 8g \
        --cpus "$OPENROAD_FLOW_CPUS" \
        --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=1g \
        -e HOME=/tmp \
        -e "OPENROAD_FLOW_CPUS=$OPENROAD_FLOW_CPUS" \
        -e "OPENROAD_FLOW_TIMEOUT_SECONDS=${OPENROAD_FLOW_TIMEOUT_SECONDS:-1800}" \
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
artifact_relative="native/case-000000/results/nangate45"
artifact_path=$(find "$OUTPUT_PATH/$artifact_relative" -type f -name 6_final.gds -print -quit 2>/dev/null || true)
artifact_json=null
if [ "$container_status" -eq 0 ] \
    && grep -q '"outcome": "PASS"' "$OUTPUT_PATH/workload-result.json" \
    && [ -s "$OUTPUT_PATH/native/case-000000/openroad-flow.log" ] \
    && [ -n "$artifact_path" ] && [ -s "$artifact_path" ]; then
    final_status=0
    validation_status=succeeded
    artifact_json="\"${artifact_path#"$OUTPUT_PATH/"}\""
elif [ "$container_status" -eq 0 ]; then
    final_status=1
fi

if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
    log_json='"workload.log"'
else
    log_json=null
fi
if [ -s "$OUTPUT_PATH/workload-result.json" ]; then
    workload_result_json='"workload-result.json"'
else
    workload_result_json=null
fi

printf '%s\n' \
    '{' \
    '  "schema": "zhiman.eval/software-validation-result/1.0",' \
    "  \"status\": \"${validation_status}\"," \
    "  \"exit_code\": ${final_status}," \
    '  "software": "openroad-flow-scripts",' \
    '  "version": "26Q2",' \
    '  "platform": "linux/amd64",' \
    "  \"duration_ms\": ${duration_ms}," \
    "  \"artifact\": ${artifact_json}," \
    "  \"log\": ${log_json}," \
    "  \"workload_result\": ${workload_result_json}" \
    '}' > "$OUTPUT_PATH/result.json"

if [ "$final_status" -ne 0 ]; then
    if [ -s "$OUTPUT_PATH/native/case-000000/openroad-flow.log" ]; then
        tail -n 200 "$OUTPUT_PATH/native/case-000000/openroad-flow.log" >&2
    fi
    echo "Validation failed." >&2
    exit "$final_status"
fi

echo "Validation succeeded."
echo "GDSII: $artifact_path"
