#!/usr/bin/env bash
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/project"
cp "$ROOT/../data-syn/fixtures/yosys-script-basic/design.v" "$TMP/project/design.v"
cat >"$TMP/project/answer.ys" <<'EOF'
read_verilog design.v
hierarchy -check -top top
proc
opt
check -assert
EOF
"$ROOT/yosys-script/validate.sh" "$TMP/project" --output "$TMP/output"
python3 - "$TMP/output/workload-result.json" <<'PY'
import json
import sys

value = json.load(open(sys.argv[1], encoding="utf-8"))
assert value["outcome"] == "PASS"
PY
echo "ci.sh: Yosys script route passed"
