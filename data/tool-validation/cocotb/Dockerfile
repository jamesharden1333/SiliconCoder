ARG UBUNTU_IMAGE=docker.io/library/ubuntu@sha256:019e8eb29a85e74d64925745884f2ec79aa27e3feab36353d24656f4d6b89467
FROM ${UBUNTU_IMAGE}

ARG WORKLOAD_VERSION=2.0.1-0.1.28
ARG DEBIAN_FRONTEND=noninteractive
LABEL org.opencontainers.image.title="cocotb evaluation workload" \
      org.opencontainers.image.licenses="BSD-3-Clause AND MIT"

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
       iverilog=12.0-2build2 libpython3.12-dev=3.12.3-1ubuntu0.15 \
       python3=3.12.3-0ubuntu2.1 python3-venv=3.12.3-0ubuntu2.1 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

COPY cocotb/requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir --only-binary=:all: --require-hashes \
      -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

WORKDIR /opt/cocotb-workload
COPY cocotb/src ./src
COPY cocotb/image-manifest.json /opt/eval/image-manifest.json
COPY cocotb/workload.yaml /opt/eval/workload.yaml
COPY cocotb/examples /opt/eval/examples
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/opt/cocotb-workload/src PYTHONDONTWRITEBYTECODE=1

RUN python3 -m cocotb_workload.entrypoint prepare-manifest "${WORKLOAD_VERSION}" \
    && python3 -m cocotb_workload.entrypoint manifest >/dev/null \
    && python3 -m cocotb_workload.entrypoint smoke

USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "cocotb_workload.entrypoint"]
CMD ["run"]
