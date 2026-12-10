#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=slang SOFTWARE_LABEL=slang IMAGE_ENV=SLANG_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/slang-workload:v11.0 VERSION=v11.0 \
TIMEOUT_ENV=SLANG_TIMEOUT_SECONDS DEFAULT_TIMEOUT=120 MEMORY=1g CPUS=2 TMPFS=256m \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
