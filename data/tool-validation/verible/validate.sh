#!/usr/bin/env bash
WORKLOAD_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) \
SOFTWARE=verible SOFTWARE_LABEL=Verible IMAGE_ENV=VERIBLE_WORKLOAD_IMAGE \
DEFAULT_IMAGE=local/verible-workload:v0.0-4148-g1ea007ec VERSION=v0.0-4148-g1ea007ec \
TIMEOUT_ENV=VERIBLE_TIMEOUT_SECONDS DEFAULT_TIMEOUT=120 MEMORY=1g CPUS=2 TMPFS=256m \
exec "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/shared/eda-project/validate.sh" "$@"
