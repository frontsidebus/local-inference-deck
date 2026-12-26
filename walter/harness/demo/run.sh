#!/usr/bin/env bash
# The local demo of the web harness (ARCHITECTURE.md, section 15.3): the real app, engine, toolbox and both
# MCP servers on loopback ports, against a scripted fake gateway and fake upstream systems. No gateway, no
# models, no network, no Docker.
#
#   run.sh            start everything, print the sign-in URL, stop everything on Ctrl-C
#   run.sh --check    start everything, run check.py (the acceptance steps of section 18), exit with its status
#
# The app starts on a copy of a version 1 database (harness-v1.sql, through prepare.py), so every start is
# also a migration, and on the checked-in model index with the demo's first-byte bound for coder-fast.
#
# Ports: gateway 47400, upstreams 47401, app 47500, mcp-traces 47510, mcp-telemetry 47511. DEMO_PORT_BASE
# (default 47400) moves all five. PYTHON (default python3) needs starlette, uvicorn and httpx.
# Everything it writes is in one temporary directory, removed on exit.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HARNESS=$(dirname "$HERE")
PYTHON=${PYTHON:-python3}
BASE=${DEMO_PORT_BASE:-47400}
MODE=${1:-}

case "$MODE" in
  ""|--check) ;;
  *) echo "usage: run.sh [--check]" >&2; exit 2 ;;
esac
case "$BASE" in
  ""|*[!0-9]*) echo "DEMO_PORT_BASE must be a port number" >&2; exit 2 ;;
esac
if [ "$BASE" -lt 1024 ] || [ "$BASE" -gt 65000 ]; then
  echo "DEMO_PORT_BASE must be between 1024 and 65000" >&2; exit 2
fi
if ! "$PYTHON" -c 'import starlette, uvicorn, httpx' 2>/dev/null; then
  echo "run.sh: $PYTHON lacks starlette, uvicorn or httpx (see web/requirements.txt)" >&2; exit 2
fi

P_GATEWAY=$BASE
P_UPSTREAMS=$((BASE + 1))
P_APP=$((BASE + 100))
P_TRACES=$((BASE + 110))
P_TELEMETRY=$((BASE + 111))
NAMES=(gateway upstreams mcp-traces mcp-telemetry app)

export PYTHONDONTWRITEBYTECODE=1   # nothing is written into the checkout
umask 077
RUN=$(mktemp -d "${TMPDIR:-/tmp}/harness-demo.XXXXXX")

cleanup() {
  trap - EXIT INT TERM
  local name pid
  for name in "${NAMES[@]}"; do
    pid=$(cat "$RUN/pids/$name.pid" 2>/dev/null || true)
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    local alive=0
    for name in "${NAMES[@]}"; do
      pid=$(cat "$RUN/pids/$name.pid" 2>/dev/null || true)
      [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=1
    done
    [ "$alive" = 0 ] && break
    sleep 0.25
  done
  for name in "${NAMES[@]}"; do
    pid=$(cat "$RUN/pids/$name.pid" 2>/dev/null || true)
    [ -n "$pid" ] && kill -9 "$pid" 2>/dev/null || true
  done
  rm -rf "$RUN"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$RUN/state" "$RUN/secrets" "$RUN/run-secrets" "$RUN/pkg" "$RUN/pids" "$RUN/logs" "$RUN/start"
chmod 750 "$RUN/state"
# the two packages under the names the images give them
ln -s "$HARNESS/web/app" "$RUN/pkg/web_harness"
ln -s "$HARNESS/mcp/spark_mcp" "$RUN/pkg/spark_mcp"

random() { "$PYTHON" -c 'import secrets; print(secrets.token_hex(32))'; }
random > "$RUN/run-secrets/edge-auth"
random > "$RUN/run-secrets/mcp-traces.token"
random > "$RUN/run-secrets/mcp-telemetry.token"
printf 'demo-key\n' > "$RUN/run-secrets/litellm-key"
# No token of the external connection yet: it shows as unconfigured (acceptance step 13). check.py installs
# one before it restarts the app in step 17; by hand: put the fake's token (see fake_upstreams.py) into
# run-secrets/mcp-ext-sectel.token and start the app again with start/app.sh.
# No metrics.token either: /metrics and /readyz answer 404 until step 25 writes one (32 characters or more).

# the demo's model index, and the version 1 database the app migrates when it starts
"$PYTHON" "$HERE/fake_gateway.py" --index "$HARNESS/model-index.toml" --write-index "$RUN/model-index.toml"
"$PYTHON" "$HERE/prepare.py" --state-dir "$RUN/state"

# launcher NAME VAR=value ... -- command ...: writes start/NAME.sh, which check.py also uses for a restart
launcher() {
  local name=$1 file
  shift
  file="$RUN/start/$name.sh"
  {
    echo '#!/usr/bin/env bash'
    printf 'cd %q\n' "$RUN"
    printf 'export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=%q\n' "$RUN/pkg"
    while [ "$1" != "--" ]; do
      printf 'export %q\n' "$1"
      shift
    done
    shift
    printf 'exec'
    printf ' %q' "$@"
    echo
  } > "$file"
}

launcher gateway -- "$PYTHON" "$HERE/fake_gateway.py" --port "$P_GATEWAY" --index "$RUN/model-index.toml"
launcher upstreams -- "$PYTHON" "$HERE/fake_upstreams.py" --port "$P_UPSTREAMS"
launcher mcp-traces \
  "BIND=127.0.0.1:$P_TRACES" "CONSOLE_URL=http://127.0.0.1:$P_UPSTREAMS/console" \
  "HARNESS_KEY_ALIAS=web-harness" "TOKEN_FILE=$RUN/run-secrets/mcp-traces.token" \
  -- "$PYTHON" -m spark_mcp.traces
launcher mcp-telemetry \
  "BIND=127.0.0.1:$P_TELEMETRY" "TELEMETRY_URL=http://127.0.0.1:$P_UPSTREAMS/telemetry" \
  "PROM_URL=http://127.0.0.1:$P_UPSTREAMS/prom" "TOKEN_FILE=$RUN/run-secrets/mcp-telemetry.token" \
  -- "$PYTHON" -m spark_mcp.telemetry
launcher app \
  "BIND=127.0.0.1:$P_APP" "STATE_DIR=$RUN/state" "SECRETS_DIR=$RUN/secrets" \
  "LITELLM_URL=http://127.0.0.1:$P_GATEWAY/v1" "LITELLM_KEY_FILE=$RUN/run-secrets/litellm-key" \
  "FALLBACK_MODEL=coder" "EDGE_AUTH_FILE=$RUN/run-secrets/edge-auth" \
  "MODEL_INDEX_FILE=$RUN/model-index.toml" "ADMIN_GROUP=harness-admins" "ADMIN_USERS=" \
  "DEV_IDENTITY=demo:admin" "HARNESS_ENGINE=native" \
  "MCP_TRACES_URL=http://127.0.0.1:$P_TRACES/mcp" "MCP_TRACES_TOKEN_FILE=$RUN/run-secrets/mcp-traces.token" \
  "MCP_TELEMETRY_URL=http://127.0.0.1:$P_TELEMETRY/mcp" \
  "MCP_TELEMETRY_TOKEN_FILE=$RUN/run-secrets/mcp-telemetry.token" \
  "EXTERNAL_MCP=sectel=http://127.0.0.1:$P_UPSTREAMS/sectel/mcp" "EXTERNAL_TOKEN_DIR=$RUN/run-secrets" \
  "EGRESS_PRIVATE_ALLOW=127.0.0.1:$P_UPSTREAMS" "METRICS_TOKEN_FILE=$RUN/run-secrets/metrics.token" \
  -- "$PYTHON" -m web_harness.main

port_of() {
  case "$1" in
    gateway) echo "$P_GATEWAY" ;; upstreams) echo "$P_UPSTREAMS" ;; app) echo "$P_APP" ;;
    mcp-traces) echo "$P_TRACES" ;; mcp-telemetry) echo "$P_TELEMETRY" ;;
  esac
}

# healthz PORT: 0 when http://127.0.0.1:PORT/healthz answers 200 (no proxy is ever used)
healthz() {
  "$PYTHON" - "$1" <<'PY'
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(f"http://127.0.0.1:{sys.argv[1]}/healthz", timeout=2) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
}

listening() {
  "$PYTHON" - "$1" <<'PY'
import socket, sys
with socket.socket() as s:
    s.settimeout(1)
    sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
}

fail() {
  echo "run.sh: $1" >&2
  local name
  for name in "${NAMES[@]}"; do
    if [ -s "$RUN/logs/$name.log" ]; then
      echo "--- last lines of $name.log" >&2
      tail -n 15 "$RUN/logs/$name.log" >&2
    fi
  done
  exit 1
}

for name in "${NAMES[@]}"; do
  if listening "$(port_of "$name")"; then
    fail "port $(port_of "$name") is already in use; set DEMO_PORT_BASE to move the demo"
  fi
done

for name in "${NAMES[@]}"; do
  bash "$RUN/start/$name.sh" >> "$RUN/logs/$name.log" 2>&1 &
  echo $! > "$RUN/pids/$name.pid"
done

for name in "${NAMES[@]}"; do
  tries=0
  until healthz "$(port_of "$name")"; do
    tries=$((tries + 1))
    if ! kill -0 "$(cat "$RUN/pids/$name.pid")" 2>/dev/null; then
      fail "$name ended while starting"
    fi
    [ "$tries" -ge 100 ] && fail "$name did not answer /healthz"
    sleep 0.2
  done
done

if [ "$MODE" = "--check" ]; then
  status=0
  "$PYTHON" "$HERE/check.py" --run-dir "$RUN" --port-base "$BASE" || status=$?
  if [ "$status" != 0 ]; then
    echo "--- last lines of app.log" >&2
    tail -n 30 "$RUN/logs/app.log" >&2 || true
  fi
  exit "$status"
fi

"$PYTHON" "$HERE/check.py" --run-dir "$RUN" --port-base "$BASE" --seed || fail "the demo could not be prepared"
cat <<EOF
The demo is running in $RUN (removed on exit; logs in logs/).

  Open  http://127.0.0.1:$P_APP/dev/login?token=$(cat "$RUN/run-secrets/edge-auth")

You are signed in as "demo", an admin. The fake model obeys directives in your text; anything else is
echoed. Things to send:

  single mode, model coder:
    !tool telemetry__telemetry_snapshot {"sections": ["status", "gpus"]}
    !tool web_search {"query": "llama.cpp latest release"}
    !slow                                   (then press stop)
  orchestrator mode, model Claude Fable 5.2. Each is ONE line: type the \n as the two characters
  backslash and n. What follows it is the worker's own line; a real line break would end the goal there.
    !delegate logs Report the health of the stack.\n!tool telemetry__telemetry_snapshot {}
    !delegate research Find the newest llama.cpp release.\n!tool web_search {"query": "llama.cpp"}
  single mode, a frontier model:
    !fallback hello                         (the budget breaker answers with local coder)
  a team (the team control of the composer), model coder. Here every directive is a line of its own:
  Shift+Enter starts a new line in the message box.
    review-panel, two lines (three reviewers, one at a time):
        Review this plan.
        !verdict approve
    draft-and-critique, three lines (the critic rejects once, then approves):
        !verdict reject
        !then
        !verdict approve
    research-map with a few items:  Find the newest release.
    review-panel with the goal !slow        (4 seconds per member, long enough to press stop)
  to watch a team in Map and Timeline: the fake model answers in milliseconds, so slow it down first, in
  another terminal (0 makes it fast again), then start any team above and press Map:
    curl -s -H 'Authorization: Bearer demo-key' -H 'Content-Type: application/json' \\
      -d '{"model": "coder", "delay_s": 2}' http://127.0.0.1:$P_GATEWAY/demo/slow
  files, single mode:
    attach a file and send;  !long 300  then "Save as file" on the answer
    !tool artifact_write {"name": "report.md", "content": "# Report"}
  files, orchestrator mode: a worker sees only the files its call names, and !delegate names none. Attach
  app.log and send this one line:
    !tool delegate {"task_type": "summarise", "goal": "Condense the log.\n!tool file_read {\"name\": \"app.log\"}", "files": ["app.log"]}
  a file for local models only: attach it and set its class to "local models only". It is sent in single
  mode on coder, or to a team under coder; a frontier model refuses it, and orchestrator mode offers only
  frontier models until an admin switches on orchestrator.allow_local (Admin, Limits and privacy).

The metrics, in another terminal. /metrics and /readyz answer 404 until a token of 32 characters or more
is in the token file; no restart is needed:
    python3 -c 'import secrets; print(secrets.token_hex(32))' > $RUN/run-secrets/metrics.token
    curl -s -H "Authorization: Bearer \$(cat $RUN/run-secrets/metrics.token)" http://127.0.0.1:$P_APP/metrics
    curl -s -H "Authorization: Bearer \$(cat $RUN/run-secrets/metrics.token)" http://127.0.0.1:$P_APP/readyz

A model that is off (game mode), in another terminal; "how" is error, hang or 429:
    curl -s -H 'Authorization: Bearer demo-key' -H 'Content-Type: application/json' \\
      -d '{"model": "coder-fast", "down": true, "how": "hang"}' http://127.0.0.1:$P_GATEWAY/demo/down
  then, in orchestrator mode:  !delegate research Find the newest release.
  To take a model away without a failed attempt, hold it first: Admin, Routing.

A third-party MCP server to onboard under Admin, Connections:
    URL http://127.0.0.1:$P_UPSTREAMS/thirdparty/mcp   header Authorization   value Bearer demo-token

Ctrl-C stops everything.
EOF

# stay until interrupted, or until one of the processes ends
while true; do
  for name in "${NAMES[@]}"; do
    if ! kill -0 "$(cat "$RUN/pids/$name.pid")" 2>/dev/null; then
      fail "$name ended"
    fi
  done
  sleep 2
done
