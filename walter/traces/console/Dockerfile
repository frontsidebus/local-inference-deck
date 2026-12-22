# Traces console - Starlette/uvicorn/httpx, no build step for the front end.
# Build context is this directory:  docker build -t walter-traces-console:local .
# Base pinned by digest (python:3.13-alpine, the same as the digest and telemetry apps), dependencies by
# version and wheel hash.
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
COPY app/ /srv/traces_console/
RUN addgroup -S -g 10003 console && adduser -S -D -H -u 10003 -G console console \
 && python -m compileall -q /srv /venv/lib/python3.13/site-packages
USER 10003:10003
WORKDIR /srv
EXPOSE 3400
CMD ["python", "-m", "traces_console.main"]
