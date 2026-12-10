ARG RUNTIME_IMAGE=ubuntu:24.04
FROM ${RUNTIME_IMAGE}
ARG SLANG_VERSION=v11.0
ARG SLANG_SHA256=951a170e10e25e54c91565030acfdfc11c3226714ebf225a18ad4166a898d8a4
ARG WORKLOAD_VERSION=v11.0
LABEL org.opencontainers.image.title="slang evaluation workload" \
      org.opencontainers.image.source="https://github.com/MikePopoloski/slang" \
      org.opencontainers.image.licenses="MIT"
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates curl python3 \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 -o /tmp/slang.tar.gz \
      "https://github.com/MikePopoloski/slang/releases/download/${SLANG_VERSION}/slang-linux-x86_64.tar.gz" \
    && echo "${SLANG_SHA256}  /tmp/slang.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/slang.tar.gz -C /usr/local/bin \
    && chmod 0755 /usr/local/bin/slang && rm /tmp/slang.tar.gz
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY slang/tool.json /opt/eval/tool.json
COPY slang/image-manifest.json /opt/eval/image-manifest.json
COPY slang/workload.yaml /opt/eval/workload.yaml
COPY slang/examples /opt/eval/examples
ENV PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && slang --version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
