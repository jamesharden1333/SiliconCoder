ARG UBUNTU_IMAGE=docker.io/library/ubuntu@sha256:019e8eb29a85e74d64925745884f2ec79aa27e3feab36353d24656f4d6b89467
FROM ${UBUNTU_IMAGE}
ARG WORKLOAD_VERSION=0.30.10
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends python3=3.12.3-0ubuntu2.1 python3-venv=3.12.3-0ubuntu2.1 && rm -rf /var/lib/apt/lists/* && python3 -m venv /opt/venv
COPY klayout/requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /opt/klayout-workload
COPY klayout/src ./src
COPY klayout/image-manifest.json /opt/eval/image-manifest.json
COPY klayout/workload.yaml /opt/eval/workload.yaml
COPY klayout/examples /opt/eval/examples
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/opt/klayout-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -c 'import klayout; assert klayout.__version__ == "0.30.10"' && python3 -m klayout_workload.entrypoint prepare-manifest "${WORKLOAD_VERSION}" && python3 -m klayout_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","klayout_workload.entrypoint"]
CMD ["run"]
