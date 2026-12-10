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
Usage: $0 <project-directory|answer.ys> [--output <directory>]

The project must contain immutable design.v and one student answer.ys script.
EOF
    exit "${1:-64}"
}

[ "$#" -ge 1 ] || usage
INPUT=$1
shift
OUTPUT_DIR=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output)
            [ "$#" -ge 2 ] || usage
            OUTPUT_DIR=$2
            shift 2
            ;;
        -h|--help)
            usage 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage
            ;;
    esac
done

if [ -d "$INPUT" ]; then
    INPUT_DIR=$(CDPATH= cd -- "$INPUT" && pwd)
elif [ -f "$INPUT" ] && [ "$(basename -- "$INPUT")" = "answer.ys" ]; then
    INPUT_DIR=$(CDPATH= cd -- "$(dirname -- "$INPUT")" && pwd)
else
    echo "Input must be a project directory or answer.ys." >&2
    exit 65
fi

[ -s "$INPUT_DIR/design.v" ] || { echo "Missing fixture design.v." >&2; exit 66; }
[ -s "$INPUT_DIR/answer.ys" ] || { echo "Missing student answer.ys." >&2; exit 66; }

if [ -z "$OUTPUT_DIR" ]; then
    OUTPUT_DIR="./yosys-script-output-$(date +%Y%m%d-%H%M%S)-$$"
fi
if [ -d "$OUTPUT_DIR" ] && [ -n "$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
    echo "Output directory must be empty: $OUTPUT_DIR" >&2
    exit 73
fi
mkdir -p "$OUTPUT_DIR"
OUTPUT_PATH=$(CDPATH= cd -- "$OUTPUT_DIR" && pwd)

TASK_ROOT=$(mktemp -d)
trap 'rm -rf "$TASK_ROOT"' EXIT
mkdir -p "$TASK_ROOT/input"
# 整树拷贝（保留子目录，如 src/dut.v、lib/cells.v）：合同声明的 context_files
# 由物化器写入 INPUT_DIR，学生脚本按相对路径引用。
cp -r "$INPUT_DIR"/. "$TASK_ROOT/input/"
# 合同约定的产物目录：学生脚本常写 out/xxx（tee -o out/stat.txt 等），
# 容器内 /workspace/input 缺 out/ 会 Can't open output file。
mkdir -p "$TASK_ROOT/input/out"

set +e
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
    -v "$TASK_ROOT/input:/workspace/input:rw" \
    -w /workspace/input \
    --entrypoint yosys \
    "$IMAGE" -s answer.ys >"$OUTPUT_PATH/yosys.log" 2>&1
status=$?
set -e

find "$TASK_ROOT/input" -maxdepth 1 -type f \
    ! -name design.v ! -name answer.ys -print0 | while IFS= read -r -d '' artifact; do
    cp "$artifact" "$OUTPUT_PATH/$(basename -- "$artifact")"
done
# out/ 产物（stat/dump 等）一并收集，便于审计。
if find "$TASK_ROOT/input/out" -mindepth 1 -print -quit 2>/dev/null | grep -q .; then
    mkdir -p "$OUTPUT_PATH/out"
    cp -r "$TASK_ROOT/input/out/." "$OUTPUT_PATH/out/"
fi

if [ "$status" -eq 0 ] && [ -s "$OUTPUT_PATH/yosys.log" ]; then
    outcome=PASS
    validation_status=succeeded
    exit_code=0
else
    outcome=FAIL
    validation_status=failed
    exit_code=$status
fi

cat >"$OUTPUT_PATH/workload-result.json" <<EOF
{
  "schema": "zhiman.eval/yosys-script-workload-result/1.0",
  "outcome": "$outcome",
  "summary": {"total": 1, "passed": $([ "$outcome" = PASS ] && echo 1 || echo 0), "failed": $([ "$outcome" = PASS ] && echo 0 || echo 1)},
    "artifacts": {"log": "yosys.log", "generated_directory": "."}
}
EOF

cat >"$OUTPUT_PATH/result.json" <<EOF
{
  "schema": "zhiman.eval/software-validation-result/1.0",
  "status": "$validation_status",
  "exit_code": $exit_code,
  "software": "yosys-script",
  "version": "0.67",
  "scope": "project",
  "artifact": "yosys.log",
  "workload_result": "workload-result.json"
}
EOF

if [ "$exit_code" -ne 0 ]; then
    tail -120 "$OUTPUT_PATH/yosys.log" >&2 || true
    exit "$exit_code"
fi

echo "Validation succeeded."
echo "Log: $OUTPUT_PATH/yosys.log"
