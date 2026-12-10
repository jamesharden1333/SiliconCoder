#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=eqy SOFTWARE_LABEL=EQY IMAGE_ENV=EQY_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/eqy-workload:3bee46b VERSION=v0.68-3bee46b \
TIMEOUT_ENV=EQY_TIMEOUT_SECONDS DEFAULT_TIMEOUT=300 MEMORY=2g CPUS=2 TMPFS=1g \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
