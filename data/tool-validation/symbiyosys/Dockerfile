ARG YOSYS_IMAGE=local/yosys-workload:0.67
FROM ${YOSYS_IMAGE}
ARG SBY_COMMIT=b1a1e98cba941ec8433f8dc27f416cd7bb7f14be
ARG SBY_SHA256=bd2d73f34a5e58c64cbb4d421172c756d918ff8a2220cd0300328cf14d5e085d
ARG WORKLOAD_VERSION=v0.68-b1a1e98
LABEL org.opencontainers.image.title="SymbiYosys evaluation workload" \
      org.opencontainers.image.source="https://github.com/YosysHQ/sby" \
      org.opencontainers.image.licenses="ISC"
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates curl make python3 python3-click z3 \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 -o /tmp/sby.tar.gz "https://github.com/YosysHQ/sby/archive/${SBY_COMMIT}.tar.gz" \
    && echo "${SBY_SHA256}  /tmp/sby.tar.gz" | sha256sum -c - \
    && mkdir /tmp/sby && tar -xzf /tmp/sby.tar.gz --strip-components=1 -C /tmp/sby \
    && make -C /tmp/sby install && rm -rf /tmp/sby /tmp/sby.tar.gz
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY symbiyosys/tool.json /opt/eval/tool.json
COPY symbiyosys/image-manifest.json /opt/eval/image-manifest.json
COPY symbiyosys/workload.yaml /opt/eval/workload.yaml
COPY symbiyosys/examples /opt/eval/examples
ENV PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && sby --version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
