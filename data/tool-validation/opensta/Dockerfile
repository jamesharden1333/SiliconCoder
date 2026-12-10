ARG ORFS_IMAGE=local/openroad-flow-workload:26Q2
FROM ${ORFS_IMAGE}
ARG WORKLOAD_VERSION=3.1.0-orfs26Q2
USER root
LABEL org.opencontainers.image.title="OpenSTA evaluation workload" \
      org.opencontainers.image.source="https://github.com/The-OpenROAD-Project/OpenSTA" \
      org.opencontainers.image.licenses="GPL-3.0-only"
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY opensta/tool.json /opt/eval/tool.json
COPY opensta/image-manifest.json /opt/eval/image-manifest.json
COPY opensta/workload.yaml /opt/eval/workload.yaml
COPY opensta/examples /opt/eval/examples
ENV PATH=/OpenROAD-flow-scripts/tools/install/OpenROAD/bin:/usr/local/bin/wrapped-cc:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && sta -version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
