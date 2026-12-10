ARG YOSYS_IMAGE=local/yosys-workload:0.67
FROM ${YOSYS_IMAGE}
ARG EQY_COMMIT=3bee46be95fa148275f023abd524fb8358da0b17
ARG EQY_SHA256=4c04b79e2df9ea195991aef7e995bf5d7b1cc0dcd1f57b3a663f37b9e9d4683e
ARG WORKLOAD_VERSION=v0.68-3bee46b
LABEL org.opencontainers.image.title="EQY evaluation workload" \
      org.opencontainers.image.source="https://github.com/YosysHQ/eqy" \
      org.opencontainers.image.licenses="ISC"
RUN apt-get update && apt-get install --no-install-recommends -y build-essential ca-certificates curl make python3 python3-click \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 -o /tmp/eqy.tar.gz "https://github.com/YosysHQ/eqy/archive/${EQY_COMMIT}.tar.gz" \
    && echo "${EQY_SHA256}  /tmp/eqy.tar.gz" | sha256sum -c - \
    && mkdir /tmp/eqy && tar -xzf /tmp/eqy.tar.gz --strip-components=1 -C /tmp/eqy \
    && make -C /tmp/eqy install && rm -rf /tmp/eqy /tmp/eqy.tar.gz
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY eqy/tool.json /opt/eval/tool.json
COPY eqy/image-manifest.json /opt/eval/image-manifest.json
COPY eqy/workload.yaml /opt/eval/workload.yaml
COPY eqy/examples /opt/eval/examples
ENV PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && eqy --version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
