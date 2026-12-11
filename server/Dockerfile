ARG CADDY_IMAGE=caddy:2-alpine
FROM ${CADDY_IMAGE} AS gateway

FROM node:22-bookworm-slim AS ui
WORKDIR /web
COPY web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web/tsconfig.json web/index.html ./
COPY web/src/ src/
RUN npm run build

FROM python:3.13-slim-trixie AS app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 JRM_WORK=/work JRM_WEB=/app/web/dist
RUN apt-get update && apt-get install -y --no-install-recommends libzstd1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 jrm && useradd --no-log-init -u 10001 -g 10001 -m jrm \
    && install -d -m 0700 -o 10001 -g 10001 /work \
    && install -d -m 0755 -o 10001 -g 10001 /bootstrap/database /bootstrap/server /bootstrap/worker
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && python -c 'import ensurepip,pathlib,shutil; shutil.rmtree(pathlib.Path(ensurepip.__file__).parent / "_bundled", ignore_errors=True)'
FROM app AS standalone
ENV JRM_DATA=/data JRM_WORK=/data/work XDG_CONFIG_HOME=/run/jasna-config NVIDIA_DRIVER_CAPABILITIES=compute,utility,video
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        postgresql-17 ffmpeg ca-certificates libgl1 libglib2.0-0t64 tini util-linux \
    && if [ -d /etc/postgresql/17/main ]; then pg_dropcluster --stop 17 main; fi \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /data
COPY --from=gateway /usr/bin/caddy /usr/local/bin/caddy
COPY jrmshare/ jrmshare/
COPY --from=ui /web/dist/ web/dist/
VOLUME ["/data"]
EXPOSE 8443
HEALTHCHECK --interval=10s --timeout=4s --start-period=120s CMD ["python","-m","jrmshare.standalone","server","health"]
ENTRYPOINT ["/usr/bin/tini","--"]
CMD ["python","-m","jrmshare.standalone","server"]

FROM app AS compose
COPY jrmshare/ jrmshare/
COPY --from=ui /web/dist/ web/dist/
ARG JRM_RELEASE_VERSION=1.4.0
ARG JRM_WORKER_RELEASE_VERSION=1.4.0
COPY deploy/server/acr.compose.yaml compose.yaml
RUN sed -i -e "s/:server-1\.4\.0}/:server-${JRM_RELEASE_VERSION}}/g" \
    -e "s/:worker-1\.4\.0}/:worker-${JRM_WORKER_RELEASE_VERSION}}/g" compose.yaml
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","uvicorn","jrmshare.server:app","--host","0.0.0.0","--port","8080","--proxy-headers","--forwarded-allow-ips=*","--timeout-keep-alive","75","--no-access-log"]
