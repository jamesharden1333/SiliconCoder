# syntax=docker/dockerfile:1
# GHDL + VUnit VHDL validation workload.
#
# GHDL is supplied by the official fixed-release image. The linux/amd64 image
# digest is pinned so the compiler/simulator cannot move under this workload.
ARG GHDL_IMAGE=ghdl/ghdl:6.0.0-gcc-ubuntu-22.04@sha256:e7d8f3fb590a6641f76d90cf2a5be3e2946cb73f30f285e3d155e6a9e3080b5b
FROM ${GHDL_IMAGE}

ARG WORKLOAD_VERSION=6.0.0-4.7.0
ARG DEBIAN_FRONTEND=noninteractive

LABEL org.opencontainers.image.title="GHDL + VUnit evaluation workload" \
      org.opencontainers.image.source="https://github.com/zhimanai/eval-platform" \
      org.opencontainers.image.licenses="GPL-2.0-only AND MPL-2.0"

USER root
RUN apt-get update \
    && apt-get install --no-install-recommends -y python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

COPY ghdl-vunit/requirements-build.txt /tmp/requirements-build.txt
COPY ghdl-vunit/requirements-vunit.txt /tmp/requirements-vunit.txt
RUN /opt/venv/bin/pip install --no-cache-dir --require-hashes \
      -r /tmp/requirements-build.txt \
    && /opt/venv/bin/pip install --no-cache-dir --no-build-isolation --require-hashes \
      -r /tmp/requirements-vunit.txt \
    && rm /tmp/requirements-build.txt /tmp/requirements-vunit.txt

WORKDIR /opt/ghdl-vunit-workload
COPY ghdl-vunit/pyproject.toml ./
COPY ghdl-vunit/src ./src
COPY ghdl-vunit/workload.yaml /opt/eval/workload.yaml
COPY ghdl-vunit/image-manifest.json /opt/eval/image-manifest.json
COPY ghdl-vunit/examples /opt/eval/examples

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/opt/ghdl-vunit-workload/src \
    VUNIT_SIMULATOR=ghdl

# Inject the publish version and execute a real VHDL compile + VUnit simulation.
RUN python3 -m ghdl_vunit_workload.prepare_manifest \
      --manifest /opt/eval/image-manifest.json --version "${WORKLOAD_VERSION}" \
    && python3 -m ghdl_vunit_workload.entrypoint manifest >/dev/null \
    && python3 -m ghdl_vunit_workload.entrypoint smoke

USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "ghdl_vunit_workload.entrypoint"]
CMD ["run"]
