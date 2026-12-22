#!/usr/bin/env bash
# Create or update the trace store's indexes over Quickwit's REST API.
# Called by walter/deploy.sh; safe to run by hand on Walter:
#   sudo /srv/traces/apply.sh --configs /srv/traces --state /var/lib/spark-traces --url http://<backend wg ip>:7280
#
#   apply.sh --configs DIR --state DIR [--url http://127.0.0.1:7280] [--wait SECONDS]
#
#   DIR/indexes/<index_id>.yaml          one per index
#
# Idempotent:
#   index absent            -> created
#   index present, config   -> PUT (replaces the whole config; old splits keep their old mapping,
#     differs from the         nothing is reindexed; Quickwit refuses an update it cannot apply and
#     last one applied         the index then stays as it was)
# "Last applied" is a sha256 per config under the state dir.
# After an update Quickwit keeps validating incoming documents with the OLD mapping until it
# restarts, so this script prints "restart-needed" as its last line when it updated an index
# (walter/deploy.sh then restarts the quickwit container).
#
# Exit codes: 0 everything applied or unchanged, 3 at least one problem (each on stderr), 2 usage.
set -euo pipefail

URL=http://127.0.0.1:7280 CONFIGS="" STATE="" WAIT=180
while (($#)); do
  case $1 in
    --url) URL=${2:?}; shift ;;
    --configs) CONFIGS=${2:?}; shift ;;
    --state) STATE=${2:?}; shift ;;
    --wait) WAIT=${2:?}; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "apply: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
[[ -d $CONFIGS/indexes && -n $STATE ]] || { echo "usage: apply.sh --configs DIR --state DIR [--url URL]" >&2; exit 2; }
mkdir -p "$STATE"
OUT=$(mktemp); trap 'rm -f "$OUT"' EXIT

problems=0 updated=0
info() { printf '    %s\n' "$*"; }
problem() { problems=$((problems + 1)); printf '!!  %s\n' "$*" >&2; }

qw() {   # METHOD PATH [YAML_FILE] -> http code on stdout, body in $OUT
  local args=(-sS -o "$OUT" -w '%{http_code}' --max-time 60 --noproxy '*' -X "$1")
  [[ -n ${3:-} ]] && args+=(-H 'content-type: application/yaml' --data-binary "@$3")
  curl "${args[@]}" "$URL$2" 2>/dev/null || true
}
qw_error() { head -c 400 "$OUT" 2>/dev/null | tr '\n' ' '; }
sum_of() { sha256sum "$1" | cut -d' ' -f1; }
applied() { cat "$STATE/$1.sha256" 2>/dev/null || true; }
mark() { sum_of "$2" >"$STATE/$1.sha256"; }

for ((i = 0; i < WAIT; i += 2)); do
  [[ $(qw GET /health/readyz) == 200 ]] && break
  sleep 2
done
[[ $(qw GET /health/readyz) == 200 ]] || { problem "Quickwit is not ready on $URL after $WAIT s; nothing applied"; exit 3; }

for cfg in "$CONFIGS"/indexes/*.yaml; do
  id=$(basename "$cfg" .yaml)
  grep -qx "index_id: $id" "$cfg" || { problem "$cfg: index_id does not match the file name"; continue; }
  code=$(qw GET "/api/v1/indexes/$id")
  if [[ $code == 404 ]]; then
    code=$(qw POST /api/v1/indexes "$cfg")
    if [[ $code == 200 ]]; then info "created index $id"; mark "$id" "$cfg"
    else problem "index $id: create failed (HTTP $code): $(qw_error)"; fi
  elif [[ $code != 200 ]]; then
    problem "index $id: lookup failed (HTTP $code): $(qw_error)"
  elif [[ $(applied "$id") == "$(sum_of "$cfg")" ]]; then
    info "index $id unchanged"
  else
    code=$(qw PUT "/api/v1/indexes/$id" "$cfg")
    if [[ $code == 200 ]]; then info "updated index $id"; mark "$id" "$cfg"; updated=1
    else problem "index $id: config changed but Quickwit refused the update (HTTP $code): $(qw_error)"; fi
  fi
done

((problems == 0)) || exit 3
((updated == 0)) || echo "restart-needed"
