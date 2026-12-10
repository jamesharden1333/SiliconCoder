#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
command -v jq >/dev/null
mkdir -p assembled
common=$(jq -r '.common' manifest.json)
output=$(jq -r '.output' manifest.json)
while IFS= read -r task; do
  while IFS= read -r bench; do
    target="assembled/${task}__${bench}.md"
    {
      cat "$common"
      printf '\n\n'
      cat "prompts/tasks/${task}.md"
      printf '\n\n'
      cat "prompts/benchmarks/${bench}.md"
      printf '\n\n'
      cat "$output"
      printf '\n\nREQUEST（由调用方在下一条消息提供JSON；未提供则按invalid_input拒绝）：\n'
    } > "$target"
  done < <(jq -r '.benchmarks[]' manifest.json)
done < <(jq -r '.tasks[]' manifest.json)
printf 'Assembled 18 prompts; no model invoked.\n'
