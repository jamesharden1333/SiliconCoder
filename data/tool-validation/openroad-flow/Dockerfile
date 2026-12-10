ARG ORFS_BASE_IMAGE=docker.io/openroad/orfs@sha256:7832ae885e62933fcbfc486fbd9133f8c3bd1206d15c96e93bfad97432947b61
FROM ${ORFS_BASE_IMAGE}

ARG WORKLOAD_VERSION=26Q2
USER root
WORKDIR /opt/openroad-flow-workload

COPY openroad-flow/pyproject.toml ./
COPY openroad-flow/src ./src
COPY openroad-flow/workload.yaml /opt/eval/workload.yaml
COPY openroad-flow/image-manifest.json /opt/eval/image-manifest.json
COPY openroad-flow/examples/counter /opt/eval/examples/counter

ENV PYTHONPATH=/opt/openroad-flow-workload/src

RUN python3 -m openroad_flow_workload.prepare_manifest \
      --manifest /opt/eval/image-manifest.json --version "${WORKLOAD_VERSION}" \
    && python3 -m openroad_flow_workload.entrypoint manifest >/dev/null \
    && python3 -m openroad_flow_workload.entrypoint smoke

USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "openroad_flow_workload.entrypoint"]
CMD ["run"]
