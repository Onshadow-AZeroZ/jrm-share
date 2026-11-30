ARG WORKER_BASE=python:3.13-slim-trixie
FROM ${WORKER_BASE}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 JRM_WORK=/work XDG_CONFIG_HOME=/run/jasna-config
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates libzstd1 libgl1 libglib2.0-0t64 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 jrm && useradd --no-log-init -u 10001 -g 10001 -m jrm \
    && mkdir /work && chown 10001:10001 /work && chmod 0700 /work
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && python -c 'import ensurepip,pathlib,shutil; shutil.rmtree(pathlib.Path(ensurepip.__file__).parent / "_bundled", ignore_errors=True)'
COPY jrmshare/ jrmshare/
USER 10001:10001
CMD ["python","-m","jrmshare.worker"]
