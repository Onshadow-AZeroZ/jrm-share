FROM --platform=$BUILDPLATFORM node:22-bookworm-slim AS ui
WORKDIR /web
COPY web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web/tsconfig.json web/index.html ./
COPY web/src/ src/
RUN npm run build

FROM python:3.13-slim-trixie
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 JRM_DATA=/data JRM_MEDIA=/media JRM_WEB=/app/web/dist
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends ffmpeg ca-certificates libzstd1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 jrm && useradd --no-log-init -u 10001 -g 10001 -m jrm \
    && mkdir -p /data /media && chown 10001:10001 /data && chmod 0700 /data
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && python -c 'import ensurepip,pathlib,shutil; shutil.rmtree(pathlib.Path(ensurepip.__file__).parent / "_bundled", ignore_errors=True)'
COPY jrmshare/ jrmshare/
COPY --from=ui /web/dist/ web/dist/
ARG JRM_RELEASE_VERSION=1.1.0
COPY deploy/client/acr.compose.yaml compose.yaml
RUN sed -i "s/:1\.1\.0}/:${JRM_RELEASE_VERSION}}/g" compose.yaml
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","uvicorn","jrmshare.client:app","--host","0.0.0.0","--port","8080","--no-access-log"]
