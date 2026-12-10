#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=symbiyosys SOFTWARE_LABEL=SymbiYosys IMAGE_ENV=SYMBIYOSYS_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/symbiyosys-workload:b1a1e98 VERSION=v0.68-b1a1e98 \
TIMEOUT_ENV=SYMBIYOSYS_TIMEOUT_SECONDS DEFAULT_TIMEOUT=300 MEMORY=2g CPUS=2 TMPFS=1g \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
