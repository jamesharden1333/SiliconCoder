ARG ORFS_IMAGE=local/openroad-flow-workload:26Q2
FROM ${ORFS_IMAGE}
ARG WORKLOAD_VERSION=26Q1-2938-g0e2d771c5e-orfs26Q2
USER root
LABEL org.opencontainers.image.title="OpenROAD evaluation workload" \
      org.opencontainers.image.source="https://github.com/The-OpenROAD-Project/OpenROAD" \
      org.opencontainers.image.licenses="BSD-3-Clause"
WORKDIR /opt/eda-workload
COPY shared/eda-project/src ./src
COPY openroad/tool.json /opt/eval/tool.json
COPY openroad/image-manifest.json /opt/eval/image-manifest.json
COPY openroad/workload.yaml /opt/eval/workload.yaml
COPY openroad/examples /opt/eval/examples
ENV PATH=/OpenROAD-flow-scripts/tools/install/OpenROAD/bin:/usr/local/bin/wrapped-cc:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONPATH=/opt/eda-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m eda_project_workload.prepare_manifest --manifest /opt/eval/image-manifest.json --version "$WORKLOAD_VERSION" \
    && openroad -version && python3 -m eda_project_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","eda_project_workload.entrypoint"]
CMD ["run"]
