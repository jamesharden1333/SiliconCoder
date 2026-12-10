# syntax=docker/dockerfile:1
ARG UBUNTU_IMAGE=docker.io/library/ubuntu@sha256:019e8eb29a85e74d64925745884f2ec79aa27e3feab36353d24656f4d6b89467
FROM ${UBUNTU_IMAGE} AS builder
ARG MAGIC_VERSION=8.3.681
ARG MAGIC_SHA256=554a0025d1d236ed715cb2e0b2e5d2292872bc0a3ff0465eb89b6aac3aedc050
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl build-essential m4 tcsh tcl-dev tk-dev libx11-dev libxext-dev libxrender-dev libxft-dev libcairo2-dev libncurses-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL --retry 3 -o magic.tar.gz "https://codeload.github.com/RTimothyEdwards/magic/tar.gz/refs/tags/${MAGIC_VERSION}" && echo "${MAGIC_SHA256}  magic.tar.gz" | sha256sum -c - && mkdir magic && tar -xzf magic.tar.gz --strip-components=1 -C magic
WORKDIR /src/magic
RUN ./configure --prefix=/opt/magic && make && make install

FROM ${UBUNTU_IMAGE}
ARG WORKLOAD_VERSION=8.3.681
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends python3 tcl tk libx11-6 libxext6 libxrender1 libxft2 libcairo2 libncurses6 && rm -rf /var/lib/apt/lists/*
COPY --from=builder /opt/magic /opt/magic
WORKDIR /opt/magic-workload
COPY magic/src ./src
COPY magic/image-manifest.json /opt/eval/image-manifest.json
COPY magic/workload.yaml /opt/eval/workload.yaml
COPY magic/examples /opt/eval/examples
ENV PATH=/opt/magic/bin:$PATH PYTHONPATH=/opt/magic-workload/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m magic_workload.entrypoint prepare-manifest "${WORKLOAD_VERSION}" && magic --version | grep -F "8.3" && HOME=/tmp python3 -m magic_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace
ENTRYPOINT ["python3","-m","magic_workload.entrypoint"]
CMD ["run"]
