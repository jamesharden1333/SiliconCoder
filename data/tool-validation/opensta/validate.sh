#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=opensta SOFTWARE_LABEL=OpenSTA IMAGE_ENV=OPENSTA_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/opensta-workload:orfs-26Q2 VERSION=3.1.0-orfs26Q2 \
TIMEOUT_ENV=OPENSTA_TIMEOUT_SECONDS DEFAULT_TIMEOUT=300 MEMORY=2g CPUS=2 TMPFS=1g \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
