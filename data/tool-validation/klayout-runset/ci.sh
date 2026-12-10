#!/usr/bin/env bash
set -euo pipefail
[ "$#" -eq 1 ] || exit 64
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd); IMAGE=$1; cd "$DIR/.."
test "$(docker image inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')" = linux/amd64
docker run --rm --platform linux/amd64 "$IMAGE" manifest | jq -e --arg v "${MANIFEST_VERSION:-}" '.image.name=="klayout-runset-workload" and ($v=="" or .image.version==$v)'
docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m "$IMAGE" smoke
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT; export KLAYOUT_RUNSET_WORKLOAD_IMAGE=$IMAGE
./klayout-runset/validate.sh --help >/dev/null 2>&1
set +e; ./klayout-runset/validate.sh >/dev/null 2>&1; a=$?; ./klayout-runset/validate.sh "$tmp/missing.drc" >/dev/null 2>&1; b=$?; ./klayout-runset/validate.sh README.md >/dev/null 2>&1; c=$?; mkdir "$tmp/full"; touch "$tmp/full/x"; ./klayout-runset/validate.sh klayout-runset/examples/minimal.drc --output "$tmp/full" >/dev/null 2>&1; d=$?; set -e
test "$a" -eq 64 && test "$b" -eq 66 && test "$c" -eq 65 && test "$d" -eq 73
mkdir "$tmp/default"; (cd "$tmp/default" && "$DIR/validate.sh" "$DIR/examples/minimal.drc" >/dev/null); out=$(find "$tmp/default" -name result.json -print -quit); jq -e '.status=="succeeded" and .log==null' "$out"; test ! -e "$(dirname "$out")/workload.log"; test -s "$(dirname "$out")/klayout-execution.log"
./klayout-runset/validate.sh klayout-runset/examples/minimal.drc --output "$tmp/explicit" >/dev/null; jq -e '.log=="workload.log"' "$tmp/explicit/result.json"; test -s "$tmp/explicit/workload.log"
./klayout-runset/validate.sh klayout-runset/examples/macro.py --output "$tmp/macro" >/dev/null; jq -e '.status=="succeeded"' "$tmp/macro/result.json"; test -s "$tmp/macro/macro-output.oas"
./klayout-runset/validate.sh klayout-runset/examples/minimal.lvs --output "$tmp/lvs" >/dev/null; jq -e '.status=="succeeded"' "$tmp/lvs/result.json"; test -s "$tmp/lvs/schematic.cdl"
set +e; ./klayout-runset/validate.sh klayout-runset/examples/invalid-syntax.drc --output "$tmp/invalid" >/dev/null 2>&1; bad=$?; set -e; test "$bad" -ne 0; jq -e '.status=="failed" and .exit_code!=0' "$tmp/invalid/result.json"
mkdir "$tmp/a" "$tmp/b"; (cd "$tmp/a" && "$DIR/validate.sh" "$DIR/examples/minimal.drc" >/dev/null)& p1=$!; (cd "$tmp/b" && "$DIR/validate.sh" "$DIR/examples/minimal.drc" >/dev/null)& p2=$!; wait "$p1"; wait "$p2"
echo "KLayout runset workload acceptance passed"
