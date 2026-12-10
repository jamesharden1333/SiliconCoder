#!/usr/bin/env bash
set -euo pipefail
exec user-guide-qa-cot generate-user-guide-cot --config "${KIMI_CONFIG:?Set KIMI_CONFIG to a provider configuration file}" "$@"
