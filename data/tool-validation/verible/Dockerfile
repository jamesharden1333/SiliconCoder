ARG RUNTIME_IMAGE=ubuntu:24.04
FROM ${RUNTIME_IMAGE}
ARG VERIBLE_VERSION=v0.0-4148-g1ea007ec
ARG VERIBLE_SHA256=5198d7980e5c8e039ad371fd963dfec375aacac1ea80cfa530804b945132ab10
ARG WORKLOAD_VERSION=v0.0-4148-g1ea007ec
LABEL org.opencontainers.image.title="Verible evaluation workload" \
      org.opencontainers.image.source="https://github.com/chipsalliance/verible" \
      org.opencontainers.image.licenses="Apache-2.0"
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates curl python3 \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 -o /tmp/verible.tar.gz \
      "https://github.com/chipsalliance/verible/releases/download/${VERIBLE_VERSION}/verible-${VERIBLE_VERSION}-linux-static-x86_64.tar.gz" \
    && echo "${VERIBLE_SHA256}  /tmp/verible.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/verible.tar.gz --strip-components=1 -C /usr/local \
    && chmod 0755 /usr/local/bin /usr/local/bin/verible-* \
    && rm /tmp/verible.tar.gz
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY verible/tool.json /opt/eval/tool.json
COPY verible/image-manifest.json /opt/eval/image-manifest.json
COPY verible/workload.yaml /opt/eval/workload.yaml
COPY verible/examples /opt/eval/examples
ENV PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && verible-verilog-syntax --version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
