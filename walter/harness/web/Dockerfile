# Web harness app - Starlette/uvicorn/httpx, no build step for the front end.
# Build context is this directory:  docker build -t walter-harness:local .
# Base pinned by digest (python:3.13-alpine, the same as the traces console, the digest and the telemetry
# apps), dependencies by version and wheel hash (requirements.txt is the traces console's file, unchanged).
ARG BASE=python:3.13-alpine@sha256:79e7a9b9ff1cbceff819f856fb374477792a5967759d94df266de7b7b4120e6f

FROM ${BASE} AS build
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /venv \
 && /venv/bin/pip install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
 && find /venv -name '__pycache__' -prune -exec rm -rf {} + \
 && rm -rf /venv/lib/python3.13/site-packages/pip* /venv/bin/pip*

FROM ${BASE}
ENV PATH=/venv/bin:$PATH PYTHONPATH=/srv PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /venv /venv
COPY app/ /srv/web_harness/
# /secrets is where the named volume for UI-entered secrets is mounted: a fresh named volume takes its
# ownership and mode from this directory (10004, 0700). /state is the mount point of the state directory.
RUN addgroup -S -g 10004 harness && adduser -S -D -H -u 10004 -G harness harness \
 && mkdir -p /secrets /state \
 && chown 10004:10004 /secrets /state \
 && chmod 0700 /secrets \
 && chmod 0750 /state \
 && find /srv -name '__pycache__' -prune -exec rm -rf {} + \
 && python -m compileall -q /srv /venv/lib/python3.13/site-packages
USER 10004:10004
WORKDIR /srv
EXPOSE 3500
CMD ["python", "-m", "web_harness.main"]
