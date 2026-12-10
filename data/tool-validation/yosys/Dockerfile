# syntax=docker/dockerfile:1
ARG YOSYS_BASE_IMAGE=ubuntu:24.04
FROM ${YOSYS_BASE_IMAGE}

ARG WORKLOAD_VERSION=0.67
USER root
ARG CAD_RELEASE=2026-09-10
ARG CAD_SHA256=2c4f7d8b0154d34ac90ed1eb2515d90c9ba138a87293e3e0ad008ddd0dd3f47e
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl python3 libstdc++6 \
    && curl -fsSL --retry 3 "https://github.com/YosysHQ/oss-cad-suite-build/releases/download/${CAD_RELEASE}/oss-cad-suite-linux-x64-$(echo "${CAD_RELEASE}" | tr -d -).tgz" -o /tmp/cad.tgz \
    && echo "${CAD_SHA256}  /tmp/cad.tgz" | sha256sum -c - \
    && tar -xzf /tmp/cad.tgz -C /opt && rm -rf /tmp/cad.tgz /var/lib/apt/lists/*
ENV PATH="/opt/oss-cad-suite/bin:${PATH}"
WORKDIR /opt/yosys-workload

COPY yosys/pyproject.toml ./
COPY yosys/src ./src
COPY yosys/workload.yaml /opt/eval/workload.yaml
COPY yosys/image-manifest.json /opt/eval/image-manifest.json
COPY yosys/examples/counter.v /opt/eval/examples/counter.v
COPY yosys/examples/counter.sv /opt/eval/examples/counter.sv

ENV PYTHONPATH=/opt/yosys-workload/src

RUN python3 -m yosys_workload.prepare_manifest \
      --manifest /opt/eval/image-manifest.json --version "${WORKLOAD_VERSION}" \
    && python3 -m yosys_workload.entrypoint manifest >/dev/null \
    && python3 -m yosys_workload.entrypoint smoke

USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "yosys_workload.entrypoint"]
CMD ["run"]
