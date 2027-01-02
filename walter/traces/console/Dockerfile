# Traces console - Starlette/uvicorn/httpx, no build step for the front end.
# Build context is this directory:  docker build -t walter-traces-console:local .
# Base pinned by digest (python:3.13-alpine, the same as the digest and telemetry apps), dependencies by
# version and wheel hash.
ARG BASE=python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e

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
