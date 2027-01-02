# Web harness app - Starlette/uvicorn/httpx, no build step for the front end.
# Build context is this directory:  docker build -t walter-harness:local .
# Base pinned by digest (python:3.13-alpine, the same as the traces console, the digest and the telemetry
# apps), dependencies by version and wheel hash (requirements.txt is the traces console's file, unchanged).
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
# The whole package: the python modules, schema.sql and migrations/ (the store's migration ladder), fixtures/
# and static/ with its js/, css/ and fonts/. There is no .dockerignore next to this file and there must be
# none that names any of them; the RUN below stops the build when the copy is not complete.
COPY app/ /srv/web_harness/
# /secrets is where the named volume for UI-entered secrets is mounted: a fresh named volume takes its
# ownership and mode from this directory (10004, 0700). /state is the mount point of the state directory.
RUN addgroup -S -g 10004 harness && adduser -S -D -H -u 10004 -G harness harness \
 && mkdir -p /secrets /state \
 && chown 10004:10004 /secrets /state \
 && chmod 0700 /secrets \
 && chmod 0750 /state \
 && test -f /srv/web_harness/schema.sql \
 && test -f /srv/web_harness/migrations/001_v1.sql \
 && test -f /srv/web_harness/migrations/002_v2.sql \
 && test -f /srv/web_harness/static/index.html \
 && test -d /srv/web_harness/static/js \
 && test -d /srv/web_harness/static/css \
 && find /srv -name '__pycache__' -prune -exec rm -rf {} + \
 && python -m compileall -q /srv /venv/lib/python3.13/site-packages
USER 10004:10004
WORKDIR /srv
EXPOSE 3500
CMD ["python", "-m", "web_harness.main"]
