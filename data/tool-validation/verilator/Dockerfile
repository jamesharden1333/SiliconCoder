# syntax=docker/dockerfile:1
# Verilator model-output validation workload (software-validation contract)
#
# Base: official fixed-version Verilator run image (ubuntu:24.04 + verilator
# v5.026 + build-essential/g++/make + ccache + perl + python3). The official
# image is the trusted fixed-version binary package; no source build needed.
# Pin the base tag for reproducible evaluations. On restricted networks build
# with --build-arg VERILATOR_IMAGE=<internal harbor mirror>.
ARG VERILATOR_IMAGE=verilator/verilator:v5.026
FROM ${VERILATOR_IMAGE}

ARG WORKLOAD_VERSION=5.026
ARG DEBIAN_FRONTEND=noninteractive

USER root
WORKDIR /opt/verilator-workload

COPY verilator/pyproject.toml ./
COPY verilator/src ./src
COPY verilator/workload.yaml /opt/eval/workload.yaml
COPY verilator/image-manifest.json /opt/eval/image-manifest.json
COPY verilator/examples /opt/eval/examples

ENV PYTHONPATH=/opt/verilator-workload/src \
    HOME=/tmp \
    CCACHE_DIR=/tmp/ccache

# Inject version, then run manifest + real processing smoke (lint+build+sim)
RUN python3 -m verilator_workload.prepare_manifest \
      --manifest /opt/eval/image-manifest.json --version "${WORKLOAD_VERSION}" \
    && python3 -m verilator_workload.entrypoint manifest >/dev/null \
    && python3 -m verilator_workload.entrypoint smoke

# Platform contract: run as nobody, workspace dirs mounted by the host
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "verilator_workload.entrypoint"]
CMD ["run"]
