# syntax=docker/dockerfile:1
ARG UBUNTU_IMAGE=docker.io/library/ubuntu@sha256:019e8eb29a85e74d64925745884f2ec79aa27e3feab36353d24656f4d6b89467
FROM ${UBUNTU_IMAGE} AS package
ARG OPENFOAM_DEB_SHA256=901e23926da833f0515969c563b258639ffbdee7f26270452c3384b3f689d30f
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/* && curl -fsSL --retry 3 -o /tmp/openfoam.deb https://dl.openfoam.org/ubuntu/dists/noble/main/binary-amd64/openfoam14_20260714_amd64.deb && echo "${OPENFOAM_DEB_SHA256}  /tmp/openfoam.deb" | sha256sum -c - && dpkg-deb -x /tmp/openfoam.deb /unpacked
FROM ${UBUNTU_IMAGE}
ARG WORKLOAD_VERSION=14.20260714
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends bash python3 libreadline8t64 libopenmpi3t64 openmpi-bin zlib1g libxt6 && rm -rf /var/lib/apt/lists/*
COPY --from=package /unpacked/opt/openfoam14 /opt/openfoam14
WORKDIR /opt/openfoam-workload
COPY openfoam/src ./src
COPY openfoam/image-manifest.json /opt/eval/image-manifest.json
COPY openfoam/workload.yaml /opt/eval/workload.yaml
COPY openfoam/examples /opt/eval/examples
ENV PYTHONPATH=/opt/openfoam-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m openfoam_workload.entrypoint prepare-manifest "${WORKLOAD_VERSION}" && bash -lc '. /opt/openfoam14/etc/bashrc && foamRun -help >/dev/null' && HOME=/tmp python3 -m openfoam_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","openfoam_workload.entrypoint"]
CMD ["run"]
