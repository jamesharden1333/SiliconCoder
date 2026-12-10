ARG KLAYOUT_WORKLOAD_BASE=local/klayout-workload:0.30.10
FROM ${KLAYOUT_WORKLOAD_BASE}
ARG WORKLOAD_VERSION=0.30.10
ARG KLAYOUT_DEB_SHA256=SKIP
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends wget ca-certificates \
 && wget -q https://www.klayout.org/downloads/Ubuntu-24/klayout_0.30.10-1_amd64.deb -O /tmp/klayout.deb \
 && if [ "$KLAYOUT_DEB_SHA256" != "SKIP" ]; then echo "$KLAYOUT_DEB_SHA256  /tmp/klayout.deb" | sha256sum -c -; fi \
 && apt-get install -y /tmp/klayout.deb \
 && rm /tmp/klayout.deb && rm -rf /var/lib/apt/lists/* \
 && klayout -v | head -1
WORKDIR /opt/klayout-runset
COPY klayout-runset/src ./src
COPY klayout-runset/image-manifest.json /opt/eval/image-manifest.json
COPY klayout-runset/workload.yaml /opt/eval/workload.yaml
COPY klayout-runset/examples /opt/eval/examples
ENV PYTHONPATH=/opt/klayout-runset/src PYTHONDONTWRITEBYTECODE=1
RUN python3 -m klayout_runset_workload.make_fixture \
 && python3 -m klayout_runset_workload.entrypoint prepare-manifest "${WORKLOAD_VERSION}" \
 && python3 -m klayout_runset_workload.entrypoint smoke
USER 65534:65534
WORKDIR /workspace/output
ENTRYPOINT ["python3","-m","klayout_runset_workload.entrypoint"]
CMD ["run"]
