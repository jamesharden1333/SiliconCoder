#!/usr/bin/env bash
# Verilator workload validate.sh - host interface (software-validation contract)
#
# Usage: ./validate.sh <input-path-or-directory> [--output <dir>] [--top <module>] [--run-tests]
#
#   <input>           a .v/.sv file, or a directory containing model output
#                     (.sv/.v sources, optional tb_*.sv testbenches, and
#                     optional commands.txt for command-sequence mode)
#   --output <dir>    explicit output directory (must be empty); default is a
#                     unique "<name>-verilator-output-<ts>-<pid>" directory
#   --top <module>    restrict validation to a specific top module (HDL mode)
#
# Exit codes: 0 success; 64 usage; 65 unsupported input; 66 missing/unreadable;
# 73 unsafe output directory; other nonzero for validation/container failure.
set -euo pipefail

WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../image-env.sh
. "$WORKLOAD_DIR/../image-env.sh"
IMAGE=$(resolve_workload_image \
    VERILATOR_WORKLOAD_IMAGE \
    local/verilator-workload:5.026 \
    "${SOFTWARE_VALIDATION_ENV_FILE:-$WORKLOAD_DIR/../.env}")
VERILATOR_VERSION=${VERILATOR_VERSION:-5.026}

usage() {
    cat >&2 <<EOF
Usage: $0 <design.v|design.sv|directory> [--output <directory>] [--top <module>] [--run-tests]

Validate Verilog/SystemVerilog model output with Verilator lint and C++ model
compilation, or execute a model-generated verilator command sequence. Submitted
testbenches are compiled by default. Use --run-tests to explicitly execute one
submitted tb_*/\*_tb testbench; this is optional evidence, not hidden semantics.

  --output <directory>  explicit empty output directory (default: unique dir)
  --top <module>        restrict validation to a specific top module (HDL mode)
  --run-tests           execute one submitted tb_*/\*_tb testbench after compile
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
TOP_MODULE=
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
        --top)
            [ "$#" -ge 2 ] || usage
            [ -n "$2" ] || { echo "Top module must not be empty." >&2; exit 64; }
            [ -z "$TOP_MODULE" ] || { echo "Top module specified more than once." >&2; exit 64; }
            TOP_MODULE=$2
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
            [ -z "$OUTPUT_DIR" ] || { echo "Unexpected argument: $1" >&2; usage; }
            OUTPUT_DIR=$1
            OUTPUT_EXPLICIT=1
            shift
            ;;
    esac
done

# ---------- input validation ----------
[ -e "$INPUT_PATH" ] || { echo "Input not found: $INPUT_PATH" >&2; exit 66; }
[ -r "$INPUT_PATH" ] || { echo "Input not readable: $INPUT_PATH" >&2; exit 66; }

if [ -n "$TOP_MODULE" ]; then
    case "$TOP_MODULE" in
        [A-Za-z_]*) ;;
        *) echo "Top module must be a valid Verilog identifier." >&2; exit 64 ;;
    esac
    case "$TOP_MODULE" in
        *[!A-Za-z0-9_$]*)
            echo "Top module must be a valid Verilog identifier." >&2; exit 64 ;;
    esac
fi

TASK_ROOT=$(mktemp -d)
trap 'rm -rf "$TASK_ROOT"' EXIT
mkdir -p "$TASK_ROOT/input/dataset" "$TASK_ROOT/status"

MODE=file
if [ -d "$INPUT_PATH" ]; then
    MODE=directory
    INPUT_DIR=$INPUT_PATH
else
    INPUT_DIR=$(dirname -- "$INPUT_PATH")
fi

# ---------- build run plan ----------
if [ "$MODE" = "directory" ] && [ -f "$INPUT_DIR/commands.txt" ]; then
    [ "$RUN_TESTS" -eq 0 ] || { echo "--run-tests is unavailable with commands.txt mode." >&2; exit 64; }
    # command-sequence mode: model produced a verilator command list
    cp "$INPUT_DIR/commands.txt" "$TASK_ROOT/input/commands.txt"
    {
        printf '%s\n' \
            '{' \
            '  "schema": "zhiman.eval/verilator-run/1.0",' \
            '  "benchmark": "verilator-verification",' \
            '  "cases": [' \
            '    {' \
            '      "caseId": "command-sequence",' \
            '      "commands": ['
        first=1
        while IFS= read -r line || [ -n "$line" ]; do
            line=$(echo "$line" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
            [ -z "$line" ] && continue
            case "$line" in \#*) continue ;; esac
            if [ "$first" -eq 1 ]; then first=0; else printf ',\n'; fi
            printf '        %s' "$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$line")"
        done < "$INPUT_DIR/commands.txt"
        [ "$first" -eq 1 ] && { echo "commands.txt contains no runnable commands." >&2; exit 65; }
        printf '\n      ]\n    }\n  ]\n}\n'
    } > "$TASK_ROOT/input/run.json"
    cp "$INPUT_DIR"/*.v "$INPUT_DIR"/*.sv "$TASK_ROOT/input/dataset/" 2>/dev/null || true
else
    # HDL mode: file or directory of sources (+ optional testbenches)
    if [ "$MODE" = "directory" ]; then
        SOURCES=$(ls "$INPUT_DIR"/*.v "$INPUT_DIR"/*.sv 2>/dev/null || true)
        [ -n "$SOURCES" ] || { echo "No .v/.sv sources in input directory." >&2; exit 65; }
        CASE_ID=design-directory
    else
        case "$INPUT_PATH" in
            *.v|*.sv) ;;
            *) echo "Input file must end in .v or .sv." >&2; exit 65 ;;
        esac
        SOURCES=$INPUT_PATH
        CASE_ID=$(basename -- "$INPUT_PATH")
        CASE_ID=${CASE_ID%.*}
    fi
    # copy sources; testbenches auto-detected by runner (tb_* / *_tb)
    for source in $SOURCES; do
        cp "$source" "$TASK_ROOT/input/dataset/"
    done
    TESTBENCH=
    if [ "$RUN_TESTS" -eq 1 ]; then
        [ "$MODE" = "directory" ] || { echo "--run-tests requires a directory containing design and testbench files." >&2; exit 64; }
        for source in $SOURCES; do
            name=$(basename -- "$source")
            stem=${name%.*}
            case "$stem" in tb_*|*_tb)
                [ -z "$TESTBENCH" ] || { echo "--run-tests requires exactly one tb_*/\*_tb testbench." >&2; exit 64; }
                TESTBENCH=$name
                ;;
            esac
        done
        [ -n "$TESTBENCH" ] || { echo "--run-tests could not find a tb_*/\*_tb testbench." >&2; exit 64; }
    fi
    {
        printf '%s\n' \
            '{' \
            '  "schema": "zhiman.eval/verilator-run/1.0",' \
            '  "benchmark": "verilator-verification",' \
            '  "cases": [' \
            '    {' \
            '      "caseId": "'"$CASE_ID"'",'
        if [ "$MODE" = "directory" ]; then
            printf '      "files": ['
            first=1
            for source in $SOURCES; do
                [ "$(basename -- "$source")" = "$TESTBENCH" ] && continue
                [ "$first" -eq 1 ] || printf ', '
                first=0
                printf '%s' "$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$(basename -- "$source")")"
            done
            printf ']'
        else
            printf '      "source": %s' "$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$(basename -- "$INPUT_PATH")")"
        fi
        if [ -n "$TESTBENCH" ]; then
            printf ',\n      "tb": "%s"' "$TESTBENCH"
        fi
        if [ -n "$TOP_MODULE" ]; then
            printf ',\n      "top": "%s"' "$TOP_MODULE"
        fi
        printf '\n    }\n  ]\n}\n'
    } > "$TASK_ROOT/input/run.json"
fi

# ---------- output directory ----------
if [ -z "$OUTPUT_DIR" ]; then
    INPUT_NAME=$(basename -- "$INPUT_PATH")
    INPUT_STEM=${INPUT_NAME%.*}
    OUTPUT_DIR="./${INPUT_STEM}-verilator-output-$(date +%Y%m%d-%H%M%S)-$$"
fi
if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2
    exit 73
fi
mkdir -p "$OUTPUT_DIR"
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)
[ "$OUTPUT_EXPLICIT" -eq 0 ] && echo "Output directory: $OUTPUT_PATH"

# ---------- isolated container execution ----------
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
        -e VERILATOR_TIMEOUT_SECONDS="${VERILATOR_TIMEOUT_SECONDS:-120}" \
        -e VERILATOR_WORK_TMP=/workspace/output/.tmp \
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
ARTIFACT=$(find "$OUTPUT_PATH/native" -type f -name '*.log' -size +0c -print -quit 2>/dev/null \
    | sed "s#^$OUTPUT_PATH/##" || true)
if [ "$container_status" -eq 0 ] \
    && [ -f "$OUTPUT_PATH/workload-result.json" ] \
    && grep -q '"outcome": "PASS"' "$OUTPUT_PATH/workload-result.json" \
    && [ -n "$ARTIFACT" ] \
    && [ -s "$OUTPUT_PATH/$ARTIFACT" ]; then
    final_status=0
    validation_status=succeeded
elif [ "$container_status" -eq 0 ]; then
    final_status=1
fi

# replay tool-native diagnostics to stderr on failure (the live stream only
# carries the summary JSON; useful errors live in the artifact logs)
if [ "$final_status" -ne 0 ] && [ -d "$OUTPUT_PATH/native" ]; then
    for log_file in "$OUTPUT_PATH"/native/case-*/lint.log "$OUTPUT_PATH"/native/case-*/build.log \
                    "$OUTPUT_PATH"/native/case-*/sim.log "$OUTPUT_PATH"/native/case-*/cmd-*.log; do
        [ -f "$log_file" ] && { echo "--- $(basename "$log_file") ---" >&2; tail -40 "$log_file" >&2; }
    done 2>/dev/null || true
fi

# ---------- result.json ----------
SCOPE=file
[ "$MODE" = "directory" ] && SCOPE=directory
if [ -n "$TOP_MODULE" ]; then
    TOP_JSON="\"${TOP_MODULE}\""
else
    TOP_JSON=null
fi
if [ "$OUTPUT_EXPLICIT" -eq 1 ]; then
    LOG_JSON='"workload.log"'
else
    LOG_JSON='null'
fi
if [ "$validation_status" = "succeeded" ]; then
    STATUS_JSON='"succeeded"'
else
    STATUS_JSON='"failed"'
fi
if [ "$RUN_TESTS" -eq 1 ]; then
    VALIDATION_LEVEL=submitted_tests
    SEMANTIC_VALIDATION=submitted_tests
else
    VALIDATION_LEVEL=compile_execution
    SEMANTIC_VALIDATION=not_performed
fi
if [ -s "$OUTPUT_PATH/workload-result.json" ]; then
    WORKLOAD_RESULT_JSON='"workload-result.json"'
else
    WORKLOAD_RESULT_JSON=null
fi
if [ -z "$ARTIFACT" ]; then
    ARTIFACT_JSON=null
else
    ARTIFACT_JSON="\"$ARTIFACT\""
fi
{
    printf '%s\n' \
        '{' \
        '  "schema": "zhiman.eval/software-validation-result/1.0",' \
        '  "status": '"$STATUS_JSON", \
        '  "exit_code": '"$final_status", \
        '  "software": "verilator",' \
        '  "version": "'"$VERILATOR_VERSION"'",' \
        '  "platform": "linux/amd64",' \
        '  "duration_ms": '"$duration_ms", \
        '  "validation_level": "'"$VALIDATION_LEVEL"'",' \
        '  "semantic_validation": "'"$SEMANTIC_VALIDATION"'",' \
        '  "artifact": '"$ARTIFACT_JSON", \
        '  "log": '"$LOG_JSON", \
        '  "scope": "'"$SCOPE"'",' \
        '  "top": '"$TOP_JSON", \
        '  "workload_result": '"$WORKLOAD_RESULT_JSON"
    printf '%s\n' '}'
} > "$OUTPUT_PATH/result.json"

python3 "$WORKLOAD_DIR/../cli/normalize_result.py" \
    --result "$OUTPUT_PATH/result.json" \
    --diagnostics "$OUTPUT_PATH/${ARTIFACT:-workload.log}" \
    --software verilator \
    --exit-code "$final_status" \
    --output-directory "$OUTPUT_PATH" \
    --write >/dev/null

exit "$final_status"
