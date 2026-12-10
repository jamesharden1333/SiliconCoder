#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=openroad SOFTWARE_LABEL=OpenROAD IMAGE_ENV=OPENROAD_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/openroad-workload:orfs-26Q2 VERSION=26Q1-2938-g0e2d771c5e-orfs26Q2 \
TIMEOUT_ENV=OPENROAD_TIMEOUT_SECONDS DEFAULT_TIMEOUT=600 MEMORY=4g CPUS=4 TMPFS=2g \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
