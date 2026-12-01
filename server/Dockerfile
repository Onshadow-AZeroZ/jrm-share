FROM node:22-bookworm-slim AS ui
WORKDIR /web
COPY web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web/tsconfig.json web/index.html ./
COPY web/src/ src/
RUN npm run build

FROM python:3.13-slim-trixie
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
COPY jrmshare/ jrmshare/
COPY --from=ui /web/dist/ web/dist/
ARG JRM_RELEASE_VERSION=1.1.1
ARG JRM_WORKER_RELEASE_VERSION=1.1.0
COPY deploy/server/acr.compose.yaml compose.yaml
RUN sed -i -e "s/:server-1\.1\.1}/:server-${JRM_RELEASE_VERSION}}/g" \
    -e "s/:worker-1\.1\.0}/:worker-${JRM_WORKER_RELEASE_VERSION}}/g" compose.yaml
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","uvicorn","jrmshare.server:app","--host","0.0.0.0","--port","8080","--proxy-headers","--forwarded-allow-ips=*","--no-access-log"]
