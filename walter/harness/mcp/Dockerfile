# First-party MCP servers of the web harness (mcp-traces, mcp-telemetry): one image, two processes.
# Build context is this directory:  docker build -t walter-harness-mcp:local .
# Same base digest and the same hash-pinned requirements as ../web (the traces console's file, unchanged).
# The compose file chooses the server:  python -m spark_mcp.traces  |  python -m spark_mcp.telemetry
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
COPY spark_mcp/ /srv/spark_mcp/
RUN addgroup -S -g 10005 mcp && adduser -S -D -H -u 10005 -G mcp mcp \
 && find /srv -name '__pycache__' -prune -exec rm -rf {} + \
 && python -m compileall -q /srv /venv/lib/python3.13/site-packages
USER 10005:10005
WORKDIR /srv
EXPOSE 3510 3511
CMD ["python", "-m", "spark_mcp.telemetry"]
