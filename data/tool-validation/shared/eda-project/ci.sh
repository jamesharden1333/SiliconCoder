#!/usr/bin/env bash
set -euo pipefail
: "${SOFTWARE:?}" "${IMAGE_ENV:?}" "${MEMORY:?}" "${CPUS:?}" "${TMPFS:?}"
[ "$#" -eq 1 ] || { echo "Usage: ci.sh <built-image>" >&2; exit 64; }
IMAGE=$1
WORKLOAD_DIR=${WORKLOAD_DIR:?}
cd "$WORKLOAD_DIR"
test "$(docker image inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')" = linux/amd64
docker run --rm --platform linux/amd64 "$IMAGE" manifest | jq -e \
  --arg name "$SOFTWARE-workload" '.schema=="zhiman.eval/image-manifest/1.0" and .image.name==$name'
docker run --rm --platform linux/amd64 --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --pids-limit 256 --memory "$MEMORY" --cpus "$CPUS" \
  --tmpfs /tmp:rw,nosuid,nodev,size="$TMPFS" "$IMAGE" smoke

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export "$IMAGE_ENV=$IMAGE"
./validate.sh --help >/dev/null 2>&1
set +e
./validate.sh >/dev/null 2>&1; usage=$?
./validate.sh "$tmp/missing" >/dev/null 2>&1; missing=$?
./validate.sh README.md >/dev/null 2>&1; unsupported=$?
mkdir "$tmp/nonempty"; touch "$tmp/nonempty/sentinel"
./validate.sh examples/basic --output "$tmp/nonempty" >/dev/null 2>&1; nonempty=$?
set -e
test "$usage" -eq 64 && test "$missing" -eq 66 && test "$unsupported" -eq 65 && test "$nonempty" -eq 73

mkdir "$tmp/default"
cd "$tmp/default"
"$WORKLOAD_DIR/validate.sh" "$WORKLOAD_DIR/examples/basic" >"$tmp/default.out"
default_output=$(find . -mindepth 1 -maxdepth 1 -type d -name "*-$SOFTWARE-output-*" -print -quit)
test -n "$default_output" && test -s "$default_output/result.json"
jq -e '.status=="succeeded" and .exit_code==0 and .log==null' "$default_output/result.json"
test ! -e "$default_output/workload.log"
default_artifact=$(jq -er .artifact "$default_output/result.json")
test -s "$default_output/$default_artifact"

cd "$WORKLOAD_DIR"
./validate.sh examples/basic --output "$tmp/valid" >/dev/null
jq -e '.schema=="zhiman.eval/software-validation-result/1.2" and .status=="succeeded" and .exit_code==0' "$tmp/valid/result.json"
test -s "$tmp/valid/workload-result.json"
test -s "$tmp/valid/native/case-000000/$SOFTWARE.log"
test -s "$tmp/valid/workload.log"
explicit_artifact=$(jq -er .artifact "$tmp/valid/result.json")
test -s "$tmp/valid/$explicit_artifact"

mkdir "$tmp/invalid-project"
set +e
./validate.sh "$tmp/invalid-project" --output "$tmp/invalid" >/dev/null 2>&1; invalid=$?
set -e
test "$invalid" -ne 0
jq -e '.status=="failed" and .failure.domain=="answer" and .failure.recommended_route=="repair_answer"' "$tmp/invalid/result.json"

mkdir "$tmp/a" "$tmp/b"
(cd "$tmp/a" && "$WORKLOAD_DIR/validate.sh" "$WORKLOAD_DIR/examples/basic" >/dev/null) & a=$!
(cd "$tmp/b" && "$WORKLOAD_DIR/validate.sh" "$WORKLOAD_DIR/examples/basic" >/dev/null) & b=$!
wait "$a"; wait "$b"
test -s "$(find "$tmp/a" -name result.json -print -quit)"
test -s "$(find "$tmp/b" -name result.json -print -quit)"
echo "$SOFTWARE workload acceptance passed"
