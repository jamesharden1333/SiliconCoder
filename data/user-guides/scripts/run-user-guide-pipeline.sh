#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$PROJECT_ROOT"


: "${USER_GUIDE_PIPELINE_CONFIG:?Set USER_GUIDE_PIPELINE_CONFIG to the production config JSON}"
: "${USER_GUIDE_PIPELINE_INPUT:?Set USER_GUIDE_PIPELINE_INPUT to final_qa_judges_pass.jsonl}"

command=(
  user-guide-qa-cot run-user-guide-pipeline
  --config "$USER_GUIDE_PIPELINE_CONFIG"
  --input "$USER_GUIDE_PIPELINE_INPUT"
  "$@"
)

if [[ $(uname -s) == Darwin ]]; then
  exec /usr/bin/caffeinate -dimsu "${command[@]}"
fi

exec "${command[@]}"
