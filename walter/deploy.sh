#!/usr/bin/env bash
# walter/deploy.sh -- build or update Walter (backend VM) from this repo. Idempotent.
#
# Usage (on Walter, from a checkout of this repo, with ../site.env filled in):
#   sudo walter/deploy.sh [options]
#
#   --dry-run          print what would change; write nothing outside a temp dir
#   --destdir DIR      install files under DIR instead of / and skip every system action
#                      (apt, users, mounts, systemctl, docker, ufw). For local tests:
#                        walter/deploy.sh --destdir /tmp/walter-root            # stage files + secrets
#                        walter/deploy.sh --destdir /tmp/walter-root --dry-run  # diff against a staged root
#   --site-env FILE    site values (default: ../site.env next to this repo's walter/)
#   --skip-packages    do not apt-get install / pin the NVIDIA, Docker and tool packages
#   --no-start         install and enable, but do not start units or compose stacks
#   --with-hermes      also configure Hermes Agent for BACKEND_SSH_USER (needs Hermes installed)
#   --rebuild          rebuild the telemetry, digest, traces console, web harness and WISP images even when their build
#                      inputs are unchanged
#
# Optional components (off unless site.env turns them on):
#   digest             walter/digest: on when SPARK_DIGEST_HOST is set. Off: no /srv/digest, no 3300
#                      firewall rules, no stack; deploy prints one "digest: off" line.
#   traces             walter/traces (Quickwit trace store + its console + gateway tracing + Grafana data source):
#                      on when SPARK_TRACES_HOST is set. Off: no /srv/traces, no 7280 or 3400 firewall rules, no
#                      spark_traces hook in the gateway, no Grafana plugin; deploy prints one "traces: off" line.
#   harness            walter/harness (the web harness: app, its two MCP servers, optionally SearXNG): on when
#                      SPARK_HARNESS_HOST is set. Off: no /srv/harness, no 3500 firewall rule, no probe, no scrape
#                      job, no backup step, no stack; deploy prints one "harness: off" line. HARNESS_SEARXNG adds the
#                      search service.
#   wisp               walter/wisp (the WISP voice assistant and its speech synthesis): on when SPARK_WISP_HOST is
#                      set. Off: no /srv/wisp, no 3600 firewall rule, no stack; deploy prints one "wisp: off" line.
#                      Its source is not in this repo: without /srv/wisp/src/core, or without its gateway key, the
#                      stack is installed but not started, with a warning.
#   offsite backups    walter/backup/OFFSITE.md: on when RESTIC_BUCKET is set (not empty, not CHANGEME).
#                      Off: the offsite script, units, timer and IAM policy are not rendered, offsite-setup
#                      is not run, RESTORE.md says offsite is not configured; one "offsite: off" line.
#
# Restarts and rebuilds happen only when needed: nvidia-persistenced is restarted only when its drop-in
# changed; the telemetry and digest images are rebuilt (docker compose up -d --build) only when their
# compose.yaml or build/ tree differs from the last build (content hash in /srv/<stack>/.build-hash).
# Docs (*.md, *.example) are installed but never force-recreate a stack or count toward a build hash.
#
# Order: render -> packages -> users -> /models mount -> llama-swap binary -> files (llama-swap config last,
#        after the model containers' egress rule and llama-net) ->
#        env files -> gen-secrets -> systemd units + firewall -> (offsite backups) -> (traces: Quickwit + indexes) ->
#        gateway -> keys -> webui -> monitoring -> telemetry -> (digest: key copy + stack) ->
#        (traces console: key copy + build) -> (harness: key copy + build) -> (wisp: key copy + build) ->
#        (hermes). Never deletes anything; never overwrites a secret.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/.." && pwd)

# ---- pinned as live -------------------------------------------------------------------
LLAMA_SWAP_VERSION=260
LLAMA_SWAP_URL="https://github.com/mostlygeek/llama-swap/releases/download/v${LLAMA_SWAP_VERSION}/llama-swap_${LLAMA_SWAP_VERSION}_linux_amd64.tar.gz"
LLAMA_SWAP_SHA256=1392a6cdb3fec96845d091254b43ed42768082ed9c511e5708ed4a1d1ba95101   # the extracted binary
NVIDIA_DRIVER_PKG=nvidia-driver-580             # live: 580.178.04-0ubuntu0.24.04.1 (Ubuntu archive, DKMS)
NVIDIA_CTK_VERSION=1.20.1-1                     # nvidia-container-toolkit (NVIDIA apt repo)
# Grafana data source plugin for the trace store (traces on only): the release zip, sha256 of the zip as
# downloaded. Installed UNMODIFIED: Grafana 13 checks every file against the plugin's signed MANIFEST.txt and
# refuses a plugin with a file removed ("modified signature"), so the other platforms' binaries stay.
# plugin.json grafanaDependency: >=12.2.5 (monitoring runs grafana 13.2.3).
QW_PLUGIN_ID=quickwit-quickwit-datasource
QW_PLUGIN_VERSION=0.6.3
QW_PLUGIN_URL="https://github.com/quickwit-oss/quickwit-datasource/releases/download/v${QW_PLUGIN_VERSION}/${QW_PLUGIN_ID}-${QW_PLUGIN_VERSION}.zip"
QW_PLUGIN_SHA256=0d5b7ef8298e7b421613dda3d84185fde80a595ba3ff75d0d22e9dcb17bdd18f
GRAFANA_PLUGINS_DIR=/var/lib/spark-grafana-plugins
TRACES_UID=10002                               # the quickwit container's user (walter/traces/compose.yaml)
TRACES_CONSOLE_UID=10003                       # the traces console's user (walter/traces/console/Dockerfile)
HARNESS_UID=10004                              # the web harness app's user (walter/harness/web/Dockerfile)
HARNESS_MCP_UID=10005                          # its MCP servers' user (walter/harness/mcp/Dockerfile)
WISP_UID=10006                                 # WISP's user (walter/wisp/compose.yaml)
APT_PKGS=(docker.io docker-compose-v2 wireguard-tools ufw xfsprogs zstd jq curl python3 python3-yaml gettext-base iptables rsync dpkg-repack)

# ---- options -------------------------------------------------------------------------
DRY=0 DESTDIR="" SITE_ENV_FILE="$REPO/site.env" SKIP_PKGS=0 NO_START=0 WITH_HERMES=0 REBUILD=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --dry-run) DRY=1 ;;
    --destdir) [[ -n ${2:-} && $2 != --* ]] || { echo "deploy: --destdir needs a directory" >&2; exit 2; }
               DESTDIR=$(realpath -m "$2"); shift ;;
    --site-env) [[ -n ${2:-} && $2 != --* ]] || { echo "deploy: --site-env needs a file" >&2; exit 2; }
                SITE_ENV_FILE=$(realpath "$2"); shift ;;
    --skip-packages) SKIP_PKGS=1 ;;
    --no-start) NO_START=1 ;;
    --with-hermes) WITH_HERMES=1 ;;
    --rebuild) REBUILD=1 ;;
    -h|--help) sed -n '2,/^set -euo pipefail/{/^set -euo pipefail/!p}' "$0"; exit 0 ;;
    *) echo "deploy: unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
LIVE=1; [[ -n $DESTDIR || $DRY == 1 ]] && LIVE=0   # LIVE = touching the real system

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'deploy: %s\n' "$*" >&2; exit 1; }

# run CMD... : execute only when acting on the real system
run() {
  if [[ $DRY == 1 ]]; then say "  would run: $*"
  elif [[ -n $DESTDIR ]]; then say "  skip (destdir): $*"
  else "$@"; fi
}

[[ -f $SITE_ENV_FILE ]] || die "site env not found: $SITE_ENV_FILE"
if [[ $LIVE == 1 && $EUID -ne 0 ]]; then die "run as root (or use --dry-run / --destdir)"; fi
set -a; . "$SITE_ENV_FILE"; set +a
for v in BACKEND_WG_IP EDGE_WG_IP EDGE_PUBLIC_IP WG_PORT WG_SUBNET MODELS_DIR MODELS_FS_UUID \
         BACKEND_SSH_USER BACKEND_LAN_IF GATEWAY_DOCKER_SUBNET SPARK_CHAT_HOST SPARK_ID_HOST; do
  [[ -n ${!v:-} ]] || die "$v is empty in $SITE_ENV_FILE"
done
for v in MODELS_FS_UUID WG_EDGE_PUBLIC_KEY; do
  if [[ ${!v} == CHANGEME ]]; then
    [[ $LIVE == 1 ]] && die "set $v in $SITE_ENV_FILE"
    warn "$v is CHANGEME (ok for a test run)"
  fi
done

# Optional digest app (walter/digest): opt-in, on only when SPARK_DIGEST_HOST is set. With it off,
# nothing digest-related is rendered, installed, opened in the firewall or started.
DIGEST=0; [[ -n ${SPARK_DIGEST_HOST:-} ]] && DIGEST=1
if [[ $DIGEST == 1 && ${DIGEST_PORT:-3300} != 3300 ]]; then
  die "DIGEST_PORT must be 3300 (walter/digest/compose.yaml and the firewall templates use 3300)"
fi
if [[ $DIGEST == 1 ]]; then
  case " ${HARNESS_KEYS:-} " in
    *" digest "*) ;;
    *) warn "digest is on but 'digest' is not in HARNESS_KEYS: provision-keys.py will not create its LiteLLM key" ;;
  esac
fi

# Optional trace store (walter/traces): opt-in, on only when SPARK_TRACES_HOST is set. With it off, nothing
# traces-related is rendered, installed, opened in the firewall or started, and the gateway and monitoring
# files render exactly as they did before the feature existed.
TRACES=0; [[ -n ${SPARK_TRACES_HOST:-} ]] && TRACES=1
if [[ $TRACES == 1 && ${TRACES_PORT:-7280} != 7280 ]]; then
  die "TRACES_PORT must be 7280 (walter/traces/compose.yaml, the gateway and the firewall templates use 7280)"
fi
if [[ $TRACES == 1 && ${TRACES_CONSOLE_PORT:-3400} != 3400 ]]; then
  die "TRACES_CONSOLE_PORT must be 3400 (walter/traces/compose.yaml and the firewall templates use 3400)"
fi
if [[ $TRACES == 1 ]]; then
  case " ${HARNESS_KEYS:-} " in
    *" traces-console "*) ;;
    *) warn "traces is on but 'traces-console' is not in HARNESS_KEYS: the console starts without its LiteLLM key, so its question box (natural-language search) is off" ;;
  esac
fi
: "${TRACES_RETENTION_DAYS:=90}"
if [[ $TRACES == 1 && ! $TRACES_RETENTION_DAYS =~ ^[1-9][0-9]{0,3}$ ]]; then
  die "TRACES_RETENTION_DAYS must be a number of days (1-9999) in $SITE_ENV_FILE"
fi

# Optional web harness (walter/harness): opt-in, on only when SPARK_HARNESS_HOST is set. With it off, nothing
# harness-related is rendered, installed, opened in the firewall, probed, backed up or started, and every other
# file renders exactly as it did before the component existed. The values the app would refuse at start are
# refused here, before anything changes.
HARNESS=0; [[ -n ${SPARK_HARNESS_HOST:-} ]] && HARNESS=1
HARNESS_SEARCH=0
if [[ $HARNESS == 1 ]]; then
  [[ $SPARK_HARNESS_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] \
    || die "SPARK_HARNESS_HOST must be a host name (lower-case letters, digits, dots and dashes) or empty (off) in $SITE_ENV_FILE"
  [[ ${HARNESS_PORT:-3500} == 3500 ]] \
    || die "HARNESS_PORT must be 3500 (walter/harness/compose.yaml and the firewall templates use 3500)"
  # One name, one site: the harness never shares a host name with a site that is on. Taking a name over from
  # another site (the chat name from Open WebUI) means giving that site another name first.
  for v in SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST SPARK_DIGEST_HOST SPARK_TRACES_HOST; do
    [[ ${!v:-} != "$SPARK_HARNESS_HOST" ]] \
      || die "SPARK_HARNESS_HOST is the name $v already serves: give that site another name first (docs/runbooks/harness-deploy.md, Cut-over) or choose another name for the harness"
  done
  : "${HARNESS_ADMIN_GROUP:=harness-admins}"
  [[ $HARNESS_ADMIN_GROUP =~ ^[A-Za-z0-9._-]{1,64}$ ]] \
    || die "HARNESS_ADMIN_GROUP must be a group name of letters, digits, '.', '_' and '-' in $SITE_ENV_FILE"
  for w in ${HARNESS_ADMINS:-}; do
    [[ $w =~ ^[A-Za-z0-9._@+-]{1,96}$ ]] \
      || die "HARNESS_ADMINS holds a user id outside [A-Za-z0-9._@+-]{1,96} (space-separated ids, as the edge sends them) in $SITE_ENV_FILE"
  done
  hx_slugs=" "
  for w in ${HARNESS_EXTERNAL_MCP:-}; do
    [[ $w =~ ^([a-z0-9][a-z0-9-]{0,31})=https://[A-Za-z0-9._~:/?#@!%+,=-]+$ ]] \
      || die "HARNESS_EXTERNAL_MCP must be space-separated slug=https-url pairs (slug: lower-case letters, digits, dashes) in $SITE_ENV_FILE"
    [[ $hx_slugs != *" ${BASH_REMATCH[1]} "* ]] || die "HARNESS_EXTERNAL_MCP names the slug '${BASH_REMATCH[1]}' twice in $SITE_ENV_FILE"
    hx_slugs+="${BASH_REMATCH[1]} "
  done
  [[ -n ${HARNESS_SEARXNG:-} && $HARNESS_SEARXNG != CHANGEME ]] && HARNESS_SEARCH=1
  if [[ ${FRONTIER_GATEWAY:-} != 1 ]]; then
    warn "harness is on but FRONTIER_GATEWAY is not \"1\": the app uses the gateway's orchestrator key, which provision-keys.py creates only with the frontier routes on. Without /srv/gateway/keys/orchestrator.key the app starts and every model call fails"
  fi
fi

# Optional voice assistant (walter/wisp): opt-in, on only when SPARK_WISP_HOST is set. With it off, nothing
# WISP-related is rendered, installed, opened in the firewall or started, and every other file renders exactly as it
# did before the component existed.
WISP=0; [[ -n ${SPARK_WISP_HOST:-} ]] && WISP=1
if [[ $WISP == 1 ]]; then
  [[ $SPARK_WISP_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] \
    || die "SPARK_WISP_HOST must be a host name (lower-case letters, digits, dots and dashes) or empty (off) in $SITE_ENV_FILE"
  [[ ${WISP_PORT:-3600} == 3600 ]] \
    || die "WISP_PORT must be 3600 (walter/wisp/compose.yaml and the firewall templates use 3600)"
  for v in SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST SPARK_DIGEST_HOST SPARK_TRACES_HOST SPARK_HARNESS_HOST; do
    [[ ${!v:-} != "$SPARK_WISP_HOST" ]] || die "SPARK_WISP_HOST is the name $v already serves: choose another name for WISP"
  done
  case " ${HARNESS_KEYS:-} " in
    *" wisp "*) ;;
    *) warn "wisp is on but 'wisp' is not in HARNESS_KEYS: provision-keys.py will not create its LiteLLM key" ;;
  esac
fi

# Optional offsite backups (walter/backup/OFFSITE.md): on only when RESTIC_BUCKET is set. CHANGEME counts
# as off (older site.env files used it to get past the render before empty was supported).
OFFSITE=0; [[ -n ${RESTIC_BUCKET:-} && $RESTIC_BUCKET != CHANGEME ]] && OFFSITE=1

# Optional sandbox-key sync and kill switch (walter/sandbox-key/README.md): on when SANDBOX_KEY_SECRET is set.
SANDBOXKEY=0; [[ -n ${SANDBOX_KEY_SECRET:-} && $SANDBOX_KEY_SECRET != CHANGEME ]] && SANDBOXKEY=1

# Optional pilot route host/qwen4 (hypervisor/inference/README.md, "Through the gateway"): on when HOST_INFERENCE
# is set. The gateway then needs the host container's API key, which only the operator can copy over, so a
# live deploy stops here, before it changes anything, while the key is missing.
if [[ -n ${HOST_INFERENCE:-} && $HOST_INFERENCE != CHANGEME ]]; then
  hk_env=${DESTDIR:-}/srv/gateway/.env
  if [[ -e $hk_env && ! -r $hk_env ]]; then :   # a dry run without root cannot tell
  elif ! grep -qsE '^HOST_INFERENCE_KEY=.+' "$hk_env" || grep -qs '^HOST_INFERENCE_KEY=CHANGEME$' "$hk_env"; then
    hint="HOST_INFERENCE is set but /srv/gateway/.env has no HOST_INFERENCE_KEY (copy it from the hypervisor: hypervisor/inference/README.md, Through the gateway)"
    [[ $LIVE == 1 ]] && die "$hint"
    warn "$hint"
  fi
fi

# Research fallback sends requests to a paid provider: it needs the frontier routes.
if [[ -n ${RESEARCH_FALLBACK_KEYS:-} && ${FRONTIER_GATEWAY:-} != 1 ]]; then
  die 'RESEARCH_FALLBACK_KEYS is set but FRONTIER_GATEWAY is not "1": the stand-in for the local models in research mode is a frontier route (site.env)'
fi

# Optional PAID frontier routes (walter/README.md, "Frontier routes"): on when FRONTIER_GATEWAY is "1". LiteLLM
# then reads the provider keys from /srv/gateway/frontier.env, a root 0600 file only the operator can make.
# deploy.sh never creates, changes, prints or removes it: it checks that the three variables are there (grep -q,
# names only), and a live deploy stops here, before it changes anything, while the file or one of them is missing.
# The switch costs money, so unlike the other switches only "1" turns it on: any other non-empty value is refused
# (render.sh would treat "0" or "false" as on).
if [[ -n ${FRONTIER_GATEWAY:-} && $FRONTIER_GATEWAY != CHANGEME ]]; then
  [[ $FRONTIER_GATEWAY == 1 ]] \
    || die 'FRONTIER_GATEWAY must be "1" (on) or empty (off) in site.env: any other non-empty value, "0" included, would turn the paid frontier routes on'
  [[ ${FRONTIER_MONTHLY_USD:-} =~ ^[0-9]+(\.[0-9]+)?$ && ! ${FRONTIER_MONTHLY_USD} =~ ^[0.]+$ ]] \
    || die "FRONTIER_GATEWAY is on: FRONTIER_MONTHLY_USD must be a positive number of USD in site.env (the orchestrator key's monthly budget)"
  if [[ -n ${RESEARCH_FALLBACK_KEYS:-} ]]; then
    [[ ${RESEARCH_FALLBACK_USD:-} =~ ^[0-9]+(\.[0-9]+)?$ && ! ${RESEARCH_FALLBACK_USD} =~ ^[0.]+$ ]] \
      || die "RESEARCH_FALLBACK_KEYS is set: RESEARCH_FALLBACK_USD must be a positive number of USD in site.env (each named key's budget for the paid stand-in in research mode)"
    for n in $RESEARCH_FALLBACK_KEYS; do
      [[ " ${HARNESS_KEYS:-} ${SPARK_USERS:-} " == *" $n "* ]] \
        || die "RESEARCH_FALLBACK_KEYS names '$n', which is in neither HARNESS_KEYS nor SPARK_USERS (site.env)"
    done
  fi
  fr_env=${DESTDIR:-}/srv/gateway/frontier.env fr_missing=""
  if [[ -e $fr_env && ! -r $fr_env ]]; then :   # a dry run without root cannot tell
  elif [[ ! -f $fr_env ]]; then fr_missing="the file does not exist"
  else
    for v in ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY; do
      if ! grep -qsE "^$v=.+" "$fr_env" || grep -qsE "^$v=[\"']?(CHANGEME)?[\"']?\$" "$fr_env"; then fr_missing+=" $v"; fi
    done
    [[ -z $fr_missing ]] || fr_missing="no value for:$fr_missing"
    if [[ -n $(find "$fr_env" -maxdepth 0 -perm /077 2>/dev/null) ]]; then
      warn "/srv/gateway/frontier.env is readable by group or others: chmod 600 it (deploy does not change this file)"
    fi
  fi
  if [[ -n $fr_missing ]]; then
    hint="FRONTIER_GATEWAY is on but /srv/gateway/frontier.env is not ready ($fr_missing). Create it as root, mode 600, with ANTHROPIC_API_KEY, OPENAI_API_KEY and GEMINI_API_KEY (walter/README.md, Frontier routes)"
    [[ $LIVE == 1 ]] && die "$hint"
    warn "$hint"
  fi
fi

T=$DESTDIR   # target root prefix
USER_HOME=$(getent passwd "$BACKEND_SSH_USER" | cut -d: -f6 || true)
USER_HOME=${USER_HOME:-/home/$BACKEND_SSH_USER}

# ---- 1. render ----------------------------------------------------------------------
step "render templates"
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/walter-render.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT
COMPONENTS=(base wireguard llama-swap models maya gateway webui monitoring telemetry backup update-check maintenance firewall hermes)
[[ $DIGEST == 1 ]] && COMPONENTS+=(digest)
[[ $SANDBOXKEY == 1 ]] && COMPONENTS+=(sandbox-key)
[[ $TRACES == 1 ]] && COMPONENTS+=(traces)
[[ $HARNESS == 1 ]] && COMPONENTS+=(harness)
[[ $WISP == 1 ]] && COMPONENTS+=(wisp)
for d in "${COMPONENTS[@]}"; do
  rx=()   # offsite off: skip its files (the IAM policy template needs RESTIC_BUCKET)
  [[ $d == backup && $OFFSITE == 0 ]] && rx=(-x 'spark-offsite*' -x 'offsite-*')
  [[ $d == sandbox-key ]] && rx=(-x 'terraform' -x '*.tf' -x '*.hcl' -x '*.example')   # run from a workstation, not installed
  "$REPO/scripts/render.sh" -e "$SITE_ENV_FILE" "${rx[@]}" "$HERE/$d" "$STAGE/$d"
done
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} +
if [[ $DIGEST == 0 ]]; then
  # The firewall templates carry the digest rules between "# >>> digest" and "# <<< digest";
  # drop those blocks so the installed scripts are exactly what they were before the digest app.
  sed -i '/^# >>> digest/,/^# <<< digest/d' "$STAGE"/firewall/*.sh
  say "  digest: off (SPARK_DIGEST_HOST is empty in site.env); skipping walter/digest, its firewall rules and its stack"
fi
if [[ $TRACES == 0 ]]; then
  # Same for the traces rules, and the Grafana data source and dashboard that need the trace store.
  sed -i '/^# >>> traces/,/^# <<< traces/d' "$STAGE"/firewall/*.sh
  rm -f "$STAGE/monitoring/grafana/provisioning/datasources/quickwit.yaml" \
        "$STAGE/monitoring/grafana/provisioning/dashboards/json/spark-traces.json"
  say "  traces: off (SPARK_TRACES_HOST is empty in site.env); skipping walter/traces, its firewall rules, the gateway trace hook and the Grafana data source"
else
  # The index configs carry "period: 90 days"; the retention is site-tunable (TRACES_RETENTION_DAYS).
  for f in "$STAGE"/traces/indexes/*.yaml; do
    sed -i -E "s/^(  period: )90 days\$/\\1${TRACES_RETENTION_DAYS} days/" "$f"
    grep -qx "  period: ${TRACES_RETENTION_DAYS} days" "$f" || die "${f##*/}: no 'period: 90 days' line to apply TRACES_RETENTION_DAYS to"
  done
fi
if [[ $HARNESS == 0 ]]; then
  # Same for the harness rule. Its probe target, its scrape job (with the token mount and the alert) and its
  # backup step are @@if SPARK_HARNESS_HOST@@ blocks.
  sed -i '/^# >>> harness/,/^# <<< harness/d' "$STAGE"/firewall/*.sh
  say "  harness: off (SPARK_HARNESS_HOST is empty in site.env); skipping walter/harness, its firewall rule and its stack"
elif [[ $TRACES == 0 ]]; then
  say "  harness: SPARK_TRACES_HOST is empty, so its trace tools (the mcp-traces server) are not rendered"
fi
if [[ $WISP == 0 ]]; then
  # Same for WISP: its rules, and in docker-user-rules.sh a second block with the no-egress chain of its bridge.
  sed -i '/^# >>> wisp/,/^# <<< wisp/d' "$STAGE"/firewall/*.sh
  say "  wisp: off (SPARK_WISP_HOST is empty in site.env); skipping walter/wisp, its firewall rules and its stack"
fi
if [[ $OFFSITE == 0 ]]; then
  say "  offsite: off (RESTIC_BUCKET is empty or CHANGEME in site.env); skipping the offsite script, units, timer, IAM policy and credentials; RESTORE.md says offsite is not configured"
fi
if [[ $SANDBOXKEY == 0 ]]; then
  say "  sandbox-key: off (SANDBOX_KEY_SECRET is empty in site.env); skipping walter/sandbox-key"
fi
# Images the update window installed before the repo's pin caught up (walter/maintenance/pins.py)
if [[ -e $T/var/lib/spark-maintenance/overrides.json ]]; then
  python3 "$HERE/maintenance/pins.py" overlay "$STAGE" --overrides "$T/var/lib/spark-maintenance/overrides.json" \
    || die "cannot apply the update window's image pins (/var/lib/spark-maintenance/overrides.json)"
fi
if [[ $LIVE == 1 && $DRY == 0 ]] && systemctl is-active -q spark-maintenance.service spark-maintenance-resume.service 2>/dev/null; then
  die "the update window is running (spark-maintenance status): deploy when it is done"
fi
say "  rendered to $STAGE"

# ---- install helpers -----------------------------------------------------------------
declare -A CHANGED=()   # tag -> non-empty when a runtime file in that group changed (restart/recreate trigger)
declare -A DOCS=()      # tag -> installed paths of docs that changed in that group (reported, no trigger)

# is_doc PATH: docs-only files. They are installed like any other file, but a change to one never restarts,
# recreates or rebuilds anything (CHANGED is not set, build_hash skips them). Safe because no stack
# bind-mounts a single doc file (walter/tests/test_deploy.py checks every compose.yaml), and a change inside
# a bind-mounted directory is visible to the container without a recreate. *.example: the stacks read the
# real .env, which env_from_example creates only when absent.
is_doc() {
  case ${1##*/} in *.md|*.example) return 0 ;; esac
  return 1
}

# install_file SRC DEST MODE OWNER GROUP [TAG]
install_file() {
  local src=$1 dest=$T$2 mode=$3 owner=$4 group=$5 tag=${6:-}
  local state=new
  if [[ -e $dest ]]; then
    if [[ ! -r $dest ]]; then state="unreadable"
    elif cmp -s "$src" "$dest"; then state=same; fi
  fi
  case $state in
    same) return 0 ;;
    *) say "  $(printf '%-8s' "$state") $2" ;;
  esac
  if [[ -n $tag ]]; then
    if is_doc "$2"; then DOCS[$tag]+=" $2"; else CHANGED[$tag]+=" $2"; fi
  fi
  [[ $DRY == 1 ]] && return 0
  install -d -m 0755 "$(dirname "$dest")"
  if [[ $EUID -eq 0 ]]; then install -m "$mode" -o "$owner" -g "$group" "$src" "$dest"
  else install -m "$mode" "$src" "$dest"; fi
}

# install_tree SRCDIR DESTDIR MODE OWNER GROUP TAG   (every file, same mode)
install_tree() {
  local src=$1 dst=$2 f rel
  while IFS= read -r -d '' f; do
    rel=${f#"$src"/}
    install_file "$f" "$dst/$rel" "$3" "$4" "$5" "$6"
  done < <(find "$src" -type f -print0 | sort -z)
}

mkdir_p() { # PATH MODE OWNER GROUP
  [[ $DRY == 1 ]] && { [[ -d $T$1 ]] || say "  mkdir    $1 ($2 $3:$4)"; return 0; }
  install -d -m "$2" "$T$1"
  [[ $EUID -eq 0 ]] && chown "$3:$4" "$T$1"
  return 0
}

# Model containers (walter/README.md "Model container hardening"): they join this network, and
# firewall/docker-user-rules.sh drops every new connection from its bridge (no egress).
LLAMA_NET=llama-net LLAMA_BRIDGE=br-llama LLAMA_UID=10010
ensure_llama_net() {
  if [[ $LIVE == 0 ]]; then say "  would ensure docker network $LLAMA_NET (bridge $LLAMA_BRIDGE, icc off)"; return 0; fi
  if ! docker info >/dev/null 2>&1; then
    say "  docker is not running yet: $LLAMA_NET is created after docker starts"; return 0
  fi
  if docker network inspect "$LLAMA_NET" >/dev/null 2>&1; then
    local br
    br=$(docker network inspect -f '{{index .Options "com.docker.network.bridge.name"}}' "$LLAMA_NET")
    [[ $br == "$LLAMA_BRIDGE" ]] || die "docker network $LLAMA_NET uses bridge '$br', not $LLAMA_BRIDGE, so the egress rule would miss it: stop llama-swap, docker network rm $LLAMA_NET, re-run"
    say "  docker network $LLAMA_NET present (bridge $LLAMA_BRIDGE)"
  else
    docker network create --driver bridge --label spark.role=llama-models \
      -o com.docker.network.bridge.name="$LLAMA_BRIDGE" -o com.docker.network.bridge.enable_icc=false \
      "$LLAMA_NET" >/dev/null
    say "  created docker network $LLAMA_NET (bridge $LLAMA_BRIDGE)"
  fi
}

# The model containers run as uid $LLAMA_UID, which owns nothing: every model file must be world-readable
# (fetch-models.sh writes 0644 files and 0755 dirs; this fixes copies made with another umask).
models_world_readable() {
  local d=$T$MODELS_DIR/gguf n
  [[ -d $d ]] || return 0
  n=$(find "$d" \( \( -type d ! -perm -o=rx \) -o \( -type f ! -perm -o=r \) \) -print 2>/dev/null | wc -l)
  ((n == 0)) && { say "  model files readable by uid $LLAMA_UID"; return 0; }
  if [[ $DRY == 1 ]]; then say "  would chmod o+rX $n paths under $MODELS_DIR/gguf (model containers run as uid $LLAMA_UID)"
  else
    find "$d" \( \( -type d ! -perm -o=rx \) -o \( -type f ! -perm -o=r \) \) -print0 | xargs -0r chmod o+rX
    say "  chmod o+rX $n paths under $MODELS_DIR/gguf (model containers run as uid $LLAMA_UID)"
  fi
}

# render_llama_config: /etc/llama-swap/config.yaml from the base (the rendered template) and the lab registry,
# with the staged agent (walter/models/spark-model-agent). Fails the deploy on an invalid registry rather than
# installing a config without its lab entries. Prints a line only when config.yaml changes.
render_llama_config() {
  local agent=(env SPARK_MODEL_BASE="$S/llama-swap/config.yaml" SPARK_MODEL_CONFIG="$T/etc/llama-swap/config.yaml"
               SPARK_MODEL_MODELS_DIR="$T$MODELS_DIR" SPARK_MODEL_ENV_FILE="$S/models/agent.env"
               SPARK_MODEL_LLAMA_SWAP="$T/usr/local/bin/llama-swap" SPARK_MODEL_API_KEY_FILE="$T/etc/llama-swap/api-key"
               OMP_NUM_THREADS=1 python3 -IB "$S/models/spark-model-agent")
  [[ $LIVE == 1 ]] || agent=("${agent[0]}" SPARK_MODEL_LLAMA_SWAP_URL=off "${agent[@]:1}")
  if [[ $DRY == 1 ]]; then
    local st
    st=$("${agent[@]}" render --json | python3 -c 'import json,sys; d=json.load(sys.stdin); print("new" if d["changed"] else "same")') \
      || die "spark-model-agent render failed (see above): fix $MODELS_DIR/registry.yaml; config.yaml left alone"
    [[ $st == same ]] || say "  new      /etc/llama-swap/config.yaml (base + lab registry; diff: sudo spark-model-agent render)"
  else
    local out
    out=$("${agent[@]}" render --apply) || die "spark-model-agent render --apply failed (see above); config.yaml left alone"
    [[ -z $out ]] || say "${out//$T\//\/}"
  fi
}

# install_grafana_plugin: the Quickwit data source plugin for the monitoring Grafana, into GRAFANA_PLUGINS_DIR
# (mounted read-only; Grafana downloads nothing at runtime). Pinned zip, sha256-verified, unpacked unmodified.
# The marker with the installed sha256 sits NEXT TO the plugin dir: a file added inside it would break the
# plugin's signature check.
install_grafana_plugin() {
  local dir=$GRAFANA_PLUGINS_DIR marker=$GRAFANA_PLUGINS_DIR/.$QW_PLUGIN_ID.sha256
  mkdir_p "$dir" 0755 root root
  if [[ $(cat "$T$marker" 2>/dev/null) == "$QW_PLUGIN_SHA256" && -f $T$dir/$QW_PLUGIN_ID/plugin.json ]]; then
    say "  grafana plugin $QW_PLUGIN_ID $QW_PLUGIN_VERSION present"; return 0
  fi
  if [[ $LIVE == 0 ]]; then
    say "  would download $QW_PLUGIN_URL, verify sha256 $QW_PLUGIN_SHA256 and unpack it into $dir"; return 0
  fi
  local tmp; tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/plugin.zip" "$QW_PLUGIN_URL" || { rm -rf "$tmp"; die "could not download $QW_PLUGIN_URL"; }
  echo "$QW_PLUGIN_SHA256  $tmp/plugin.zip" | sha256sum -c --quiet || { rm -rf "$tmp"; die "grafana plugin sha256 mismatch"; }
  mkdir "$tmp/x"; python3 -I -m zipfile -e "$tmp/plugin.zip" "$tmp/x"
  [[ -f $tmp/x/$QW_PLUGIN_ID/plugin.json ]] || { rm -rf "$tmp"; die "grafana plugin zip: unexpected layout"; }
  find "$tmp/x" -type d -exec chmod 0755 {} +
  find "$tmp/x" -type f -exec chmod 0644 {} +
  chmod 0755 "$tmp/x/$QW_PLUGIN_ID"/gpx_*              # zipfile drops the mode bits
  rm -rf "${dir:?}/$QW_PLUGIN_ID"
  cp -r "$tmp/x/$QW_PLUGIN_ID" "$dir/$QW_PLUGIN_ID"
  chown -R root:root "$dir/$QW_PLUGIN_ID"
  printf '%s\n' "$QW_PLUGIN_SHA256" >"$marker"
  rm -rf "$tmp"
  CHANGED[monitoring]+=" $dir/$QW_PLUGIN_ID"
  say "  installed grafana plugin $QW_PLUGIN_ID $QW_PLUGIN_VERSION into $dir"
}

# env_from_example DIR NAME : DIR/NAME.example -> DIR/NAME (0600) only if NAME is absent;
# if present, report drift of non-secret keys (never modified).
env_from_example() {
  local ex=$T$1/$2.example f=$T$1/$2
  if [[ ! -e $f ]]; then
    say "  create   $1/$2 from $2.example (secrets filled by gen-secrets)"
    [[ $DRY == 1 ]] && return 0
    install -m 0600 "$ex" "$f"
    return 0
  fi
  [[ -r $f ]] || { say "  unreadable $1/$2 (run as root to check drift)"; return 0; }
  [[ -r $ex ]] || ex=$STAGE/$3   # dry run: compare with the freshly rendered example
  python3 - "$ex" "$f" "$1/$2" <<'PY'
import sys
def parse(p):
    d = {}
    for l in open(p):
        l = l.rstrip("\n")
        if l and not l.lstrip().startswith("#") and "=" in l:
            k, v = l.split("=", 1); d[k] = v
    return d
ex, cur, name = parse(sys.argv[1]), parse(sys.argv[2]), sys.argv[3]
for k, v in ex.items():
    if k not in cur:
        print("  DRIFT    %s: %s missing (add it from the .example)" % (name, k))
    elif v != "CHANGEME" and "CHANGEME" not in v and cur[k] != v:
        print("  DRIFT    %s: %s differs from the .example (kept; edit by hand if intended)" % (name, k))
PY
}

# ---- 2. packages ---------------------------------------------------------------------
step "packages"
if [[ $SKIP_PKGS == 1 ]]; then say "  skipped (--skip-packages)"
else
  run apt-get update -q
  run apt-get install -y -q "${APT_PKGS[@]}"
  if ! dpkg-query -W -f '${Status}' "$NVIDIA_DRIVER_PKG" 2>/dev/null | grep -q installed; then
    run apt-get install -y -q "$NVIDIA_DRIVER_PKG"
    say "  NOTE: a new NVIDIA driver needs a reboot before llama-swap/dcgm can use the GPUs"
  fi
  if [[ ! -f /etc/apt/sources.list.d/nvidia-container-toolkit.list ]]; then
    run sh -c 'curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg'
    run sh -c 'curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | sed "s#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#" > /etc/apt/sources.list.d/nvidia-container-toolkit.list'
    run apt-get update -q
  fi
  run apt-get install -y -q "nvidia-container-toolkit=$NVIDIA_CTK_VERSION" "nvidia-container-toolkit-base=$NVIDIA_CTK_VERSION" \
      "libnvidia-container-tools=$NVIDIA_CTK_VERSION" "libnvidia-container1=$NVIDIA_CTK_VERSION"
  if ! grep -qs '"nvidia"' /etc/docker/daemon.json; then
    run nvidia-ctk runtime configure --runtime=docker   # adds the "nvidia" runtime (compose uses runtime: nvidia)
    CHANGED[docker]=1
  fi
fi

# ---- 3. users ------------------------------------------------------------------------
step "users"
if id llamaswap >/dev/null 2>&1; then say "  llamaswap exists"
else
  # Same IDs as live (uid 995 / gid 987) when free, so restored tarballs keep ownership (RESTORE.md).
  ids=()
  getent group 987 >/dev/null || { run groupadd --system --gid 987 llamaswap; ids=(--gid 987); }
  getent passwd 995 >/dev/null || ids+=(--uid 995)
  [[ ${ids[*]} == *--gid* ]] || ids+=(--user-group)
  run useradd --system "${ids[@]}" --home-dir /var/lib/llama-swap --shell /usr/sbin/nologin llamaswap
fi
for u in llamaswap "$BACKEND_SSH_USER"; do
  if id -nG "$u" 2>/dev/null | grep -qw docker; then :; else run usermod -aG docker "$u"; fi
done

# ---- 4. /models (XFS by UUID, nofail) ------------------------------------------------
step "models disk ($MODELS_DIR)"
FSTAB_LINE=$(cat "$STAGE/base/fstab-models")
if awk -v m="$MODELS_DIR" '$1 !~ /^#/ && $2 == m {f=1} END {exit !f}' "$T/etc/fstab" 2>/dev/null; then
  grep -qsF "UUID=$MODELS_FS_UUID" "$T/etc/fstab" || warn "/etc/fstab already mounts $MODELS_DIR with a different source; left alone"
  say "  fstab entry present"
else
  say "  add fstab: $FSTAB_LINE"
  if [[ $DRY == 0 ]]; then
    [[ -n $T ]] && install -d "$T/etc"
    [[ -f $T/etc/fstab ]] && cp -p "$T/etc/fstab" "$T/etc/fstab.bak-$(date +%Y%m%d-%H%M%S)"
    printf '%s\n' "$FSTAB_LINE" >>"$T/etc/fstab"
  fi
fi
mkdir_p "$MODELS_DIR" 0755 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"
if [[ $LIVE == 1 ]] && ! mountpoint -q "$MODELS_DIR"; then
  systemctl daemon-reload
  mount "$MODELS_DIR" || warn "could not mount $MODELS_DIR (is the disk attached and XFS-formatted? see README)"
  chown "$BACKEND_SSH_USER:$BACKEND_SSH_USER" "$MODELS_DIR"
fi
mkdir_p "$MODELS_DIR/gguf" 0775 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"
mkdir_p "$MODELS_DIR/backups" 0700 root root
# Lab models (walter/models/README.md): spark-model-agent (root) downloads into quarantine/ (never mounted) and
# promotes into gguf/lab/ (inside the read-only model mount). Both are root-owned so only the agent writes there.
mkdir_p "$MODELS_DIR/quarantine" 0700 root root
mkdir_p "$MODELS_DIR/gguf/lab" 0755 root root
models_world_readable   # backups/ stays 0700 root and is never mounted into a model container

# ---- 5. llama-swap binary ------------------------------------------------------------
step "llama-swap v$LLAMA_SWAP_VERSION"
if [[ -x $T/usr/local/bin/llama-swap ]] && echo "$LLAMA_SWAP_SHA256  $T/usr/local/bin/llama-swap" | sha256sum -c --quiet 2>/dev/null; then
  say "  binary present, sha256 ok"
elif [[ $LIVE == 1 ]]; then
  tmp=$(mktemp -d); curl -fsSL "$LLAMA_SWAP_URL" | tar -xz -C "$tmp" llama-swap
  echo "$LLAMA_SWAP_SHA256  $tmp/llama-swap" | sha256sum -c --quiet || die "llama-swap sha256 mismatch"
  install -m 0755 -o root -g root "$tmp/llama-swap" /usr/local/bin/llama-swap; rm -rf "$tmp"
  CHANGED[llama-swap-unit]=1; say "  installed /usr/local/bin/llama-swap"
else
  say "  would download $LLAMA_SWAP_URL and verify sha256 $LLAMA_SWAP_SHA256"
fi

# ---- 6. files ------------------------------------------------------------------------
step "files"
S=$STAGE
mkdir_p /etc/llama-swap 0750 root llamaswap
mkdir_p /var/lib/llama-swap 0755 llamaswap llamaswap
mkdir_p /srv 0755 root root
mkdir_p /srv/webui 0750 root root
mkdir_p /srv/gateway/keys 0700 root root
mkdir_p /srv/monitoring/secrets 0700 root root
mkdir_p /srv/telemetry/secrets 0700 root root
if [[ $DIGEST == 1 ]]; then
  mkdir_p /srv/digest 0755 root root
  mkdir_p /srv/digest/secrets 0700 root root
  mkdir_p /srv/digest/state 0750 10001 10001
fi
if [[ $TRACES == 1 ]]; then
  mkdir_p /srv/traces 0755 root root
  # the console's gateway key lives here; the console's group may enter it (it is mounted as a directory)
  mkdir_p /srv/traces/secrets 0750 root "$TRACES_CONSOLE_UID"
  mkdir_p /var/lib/spark-traces 0755 root root              # apply.sh state: the last applied index configs
  # The trace data: full prompts and responses. Only the quickwit container's uid may enter it. It is outside
  # /srv and $MODELS_DIR/backups on purpose: neither spark-backup nor the offsite copy includes it.
  mkdir_p "$MODELS_DIR/traces" 0700 "$TRACES_UID" "$TRACES_UID"
fi
if [[ $HARNESS == 1 ]]; then
  mkdir_p /srv/harness 0755 root root
  mkdir_p /srv/harness/config 0755 root root
  mkdir_p /srv/harness/config/log-source 0755 root root   # the operator's files; deploy never writes or removes one
  # conversations (SQLite), the user salt and the tool registry: the app's uid and nobody else
  mkdir_p /srv/harness/state 0750 "$HARNESS_UID" "$HARNESS_UID"
  # each container's group may enter its own directory (mounted as a directory, read-only); nobody else may
  mkdir_p /srv/harness/secrets 0700 root root
  mkdir_p /srv/harness/secrets/app 0750 root "$HARNESS_UID"
  mkdir_p /srv/harness/secrets/mcp 0750 root "$HARNESS_MCP_UID"
  if [[ $HARNESS_SEARCH == 1 ]]; then mkdir_p /srv/harness/secrets/searxng 0700 root root; fi
fi
if [[ $WISP == 1 ]]; then
  mkdir_p /srv/wisp 0755 root root
  mkdir_p /srv/wisp/state 0700 "$WISP_UID" "$WISP_UID"     # devices.json: names, owners, token hashes
  mkdir_p /srv/wisp/secrets 0750 root "$WISP_UID"          # its gateway key (mounted as a directory, read-only)
  # /srv/wisp/src is the operator's: deploy never creates, writes or removes it
fi

install_file "$S/base/nvidia-persistenced.service.d/override.conf" /etc/systemd/system/nvidia-persistenced.service.d/override.conf 0644 root root persistenced
# wg0.conf holds the private key once gen-secrets has filled it: compare with the key masked.
if [[ -r $T/etc/wireguard/wg0.conf ]] && cmp -s "$S/wireguard/wg0.conf" \
     <(sed -E 's/^(PrivateKey[[:space:]]*=[[:space:]]*).*/\1@WG_PRIVATE_KEY@/' "$T/etc/wireguard/wg0.conf"); then :
else
  [[ -e $T/etc/wireguard/wg0.conf ]] && CHANGED[wg]=1
  mkdir_p /etc/wireguard 0700 root root
  install_file "$S/wireguard/wg0.conf" /etc/wireguard/wg0.conf 0600 root root
fi
install_file "$S/llama-swap/llama-swap.service" /etc/systemd/system/llama-swap.service    0644 root root llama-swap-unit
install_file "$S/llama-swap/spark-docker-run.sh" /usr/local/sbin/spark-docker-run.sh      0755 root root
install_file "$S/llama-swap/fetch-models.sh"    "$MODELS_DIR/fetch-models.sh"             0755 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"

# Project Maya lab engine (walter/maya/README.md): the run config (root-owned, mounted read-only), the fetch script and
# the container's writable data dir (packs, log) with links to the GGUFs, which the engine opens at <pack>/.. under
# the container's /models/gguf path (GLM only: the DeepSeek pack records the GGUFs' own /models/gguf path, and
# /data/empty is its pack step's --vision dir). The image itself is built and loaded by hand (README.md), and packing
# is a step of its own; the lab-glm-5.3-flash and lab-deepseek-v4.1-flash entries fail to start until both are done.
MAYA_GLM_SHARDS=(GLM-5.3-Flash-Maya-S24-IQ2_XXS_S-0000{1,2,3}-of-00003.gguf)
mkdir_p /etc/maya 0755 root root
install_file "$S/maya/glm-5.3-flash.json"       /etc/maya/glm-5.3-flash.json              0644 root root
install_file "$S/maya/deepseek-v4.1-flash.json" /etc/maya/deepseek-v4.1-flash.json      0644 root root
install_file "$S/maya/fetch.sh"                 "$MODELS_DIR/maya-fetch.sh"               0755 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"
for d in "" /glm /glm/Maya-S24 /ds4 /ds4/Maya-S /empty /logs; do mkdir_p "$MODELS_DIR/maya-data$d" 0750 "$LLAMA_UID" "$LLAMA_UID"; done
for f in "${MAYA_GLM_SHARDS[@]}"; do
  link=$T$MODELS_DIR/maya-data/glm/Maya-S24/$f want=/models/gguf/maya/glm-5.3-flash/Maya-S24/$f
  [[ $(readlink "$link" 2>/dev/null) == "$want" ]] && continue
  if [[ $DRY == 1 ]]; then say "  would link $MODELS_DIR/maya-data/glm/Maya-S24/$f -> $want"
  else ln -sfn "$want" "$link"; say "  linked   $MODELS_DIR/maya-data/glm/Maya-S24/$f"; fi
done

install_file "$S/gateway/compose.yaml"          /srv/gateway/compose.yaml                 0644 root root gateway
install_file "$S/gateway/litellm.yaml"          /srv/gateway/litellm.yaml                 0644 root root gateway
install_file "$S/gateway/hooks/spark_hooks.py"  /srv/gateway/hooks/spark_hooks.py         0644 root root gateway
if [[ $TRACES == 1 ]]; then
  install_file "$S/gateway/hooks/spark_traces.py" /srv/gateway/hooks/spark_traces.py      0644 root root gateway
fi
install_file "$S/gateway/.env.example"          /srv/gateway/.env.example                 0644 root root
install_file "$S/gateway/provision-keys.py"     /srv/gateway/provision-keys.py            0700 root root

install_file "$S/webui/compose.yaml"            /srv/webui/compose.yaml                   0644 root root webui
install_file "$S/webui/.env.example"            /srv/webui/.env.example                   0644 root root
install_file "$S/webui/pocket-id.env.example"   /srv/webui/pocket-id.env.example          0644 root root
install_tree "$S/webui/theme"                   /srv/webui/theme                          0644 root root webui-theme
install_file "$S/webui/pocketid-bootstrap.py"   /srv/webui/pocketid-bootstrap.py          0700 root root

for f in compose.yaml README.md blackbox/blackbox.yml prometheus/prometheus.yml llamaswap-sd/llamaswap_sd.py; do
  install_file "$S/monitoring/$f" "/srv/monitoring/$f" 0644 root root monitoring
done
# The dashboard generator is not mounted into any container (its output is under grafana/provisioning): no tag.
install_file "$S/monitoring/grafana/build_spark_overview.py" /srv/monitoring/grafana/build_spark_overview.py 0644 root root
install_tree "$S/monitoring/prometheus/rules" /srv/monitoring/prometheus/rules 0644 root root monitoring
install_tree "$S/monitoring/grafana/provisioning" /srv/monitoring/grafana/provisioning 0644 root root monitoring

install_file "$S/telemetry/compose.yaml"        /srv/telemetry/compose.yaml               0644 root root telemetry
install_file "$S/telemetry/README.md"           /srv/telemetry/README.md                  0644 root root telemetry
install_tree "$S/telemetry/build"               /srv/telemetry/build                      0644 root root telemetry

if [[ $DIGEST == 1 ]]; then
  install_file "$S/digest/compose.yaml"         /srv/digest/compose.yaml                  0644 root root digest
  install_file "$S/digest/README.md"            /srv/digest/README.md                     0644 root root digest
  install_tree "$S/digest/build"                /srv/digest/build                         0644 root root digest
fi

if [[ $TRACES == 1 ]]; then
  install_file "$S/traces/compose.yaml"         /srv/traces/compose.yaml                  0644 root root traces
  install_file "$S/traces/quickwit.yaml"        /srv/traces/quickwit.yaml                 0644 root root traces
  install_file "$S/traces/README.md"            /srv/traces/README.md                     0644 root root traces
  install_tree "$S/traces/console"              /srv/traces/console                       0644 root root traces-console
  install_file "$S/traces/apply.sh"             /srv/traces/apply.sh                      0755 root root
  # not mounted into the container: apply.sh sends them to Quickwit's API (no tag, no recreate)
  install_tree "$S/traces/indexes"              /srv/traces/indexes                       0644 root root ""
  # The dashboard generator is not mounted into any container: no tag.
  install_file "$S/monitoring/grafana/build_spark_traces.py" /srv/monitoring/grafana/build_spark_traces.py 0644 root root
  install_grafana_plugin
fi

if [[ $HARNESS == 1 ]]; then
  # compose.yaml and the two build contexts carry the tag that rebuilds; what is bind-mounted read-only into a
  # running container (the model index, SearXNG's settings) carries the tag that only recreates.
  install_file "$S/harness/compose.yaml"        /srv/harness/compose.yaml                 0644 root root harness
  install_file "$S/harness/README.md"           /srv/harness/README.md                    0644 root root harness
  install_tree "$S/harness/web"                 /srv/harness/build/web                    0644 root root harness
  install_tree "$S/harness/mcp"                 /srv/harness/build/mcp                    0644 root root harness
  install_file "$S/harness/model-index.toml"    /srv/harness/config/model-index.toml      0644 root root harness-config
  if [[ $HARNESS_SEARCH == 1 ]]; then
    # one settings file for staging and production: it reads no site value
    install_file "$S/harness/staging/searxng/settings.yml" /srv/harness/config/searxng/settings.yml 0644 root root harness-config
  fi
fi

if [[ $WISP == 1 ]]; then
  install_file "$S/wisp/compose.yaml"           /srv/wisp/compose.yaml                    0644 root root wisp
  install_file "$S/wisp/README.md"              /srv/wisp/README.md                       0644 root root wisp
fi

install_file "$S/backup/spark-backup.sh"        /usr/local/sbin/spark-backup.sh           0750 root root
install_file "$S/backup/spark-backup-restore-test.sh" /usr/local/sbin/spark-backup-restore-test.sh 0750 root root
install_file "$S/backup/spark-backup.service"   /etc/systemd/system/spark-backup.service  0644 root root units
install_file "$S/backup/spark-backup.timer"     /etc/systemd/system/spark-backup.timer    0644 root root units
install_file "$S/backup/RESTORE.md"             "$MODELS_DIR/backups/RESTORE.md"          0600 root root

install_file "$S/update-check/spark-update-check.py" /usr/local/sbin/spark-update-check.py 0750 root root
install_file "$S/update-check/spark-update-check.service" /etc/systemd/system/spark-update-check.service 0644 root root units
install_file "$S/update-check/spark-update-check.timer" /etc/systemd/system/spark-update-check.timer 0644 root root units
install_file "$S/update-check/90-spark-updates" /etc/update-motd.d/90-spark-updates      0755 root root
install_file "$S/update-check/README.md"        /var/lib/spark-update-check/README.md     0644 root root
install_file "$S/maintenance/spark_maintenance.py" /usr/local/sbin/spark-maintenance      0750 root root
install_file "$S/maintenance/pins.py"           /usr/local/lib/spark-maintenance/pins.py  0644 root root
install_file "$S/maintenance/README.md"         /usr/local/lib/spark-maintenance/README.md 0644 root root
install_file "$S/maintenance/config.json"       /etc/spark-maintenance/config.json        0644 root root
install_file "$S/maintenance/spark-maintenance.service" /etc/systemd/system/spark-maintenance.service 0644 root root units
install_file "$S/maintenance/spark-maintenance-resume.service" /etc/systemd/system/spark-maintenance-resume.service 0644 root root units
install_file "$S/maintenance/52spark-unattended-upgrades" /etc/apt/apt.conf.d/52spark-unattended-upgrades 0644 root root
mkdir_p /var/lib/spark-maintenance 0755 root root

if [[ $SANDBOXKEY == 1 ]]; then
  install_file "$S/sandbox-key/spark-sandbox-key.py"      /usr/local/sbin/spark-sandbox-key.py              0750 root root
  install_file "$S/sandbox-key/spark-sandbox-key.service" /etc/systemd/system/spark-sandbox-key.service 0644 root root units
  install_file "$S/sandbox-key/spark-sandbox-key.timer"   /etc/systemd/system/spark-sandbox-key.timer   0644 root root units
  install_file "$S/sandbox-key/README.md"                 /var/lib/spark-sandbox-key/README.md              0644 root root
fi

install_file "$S/firewall/docker-user-rules.sh" /usr/local/sbin/docker-user-rules.sh      0755 root root fw-docker

# spark-model-agent: the only writer of lab state (registry, gguf/lab, quarantine, rendered config), run as root
# by the operator through one sudoers line (walter/models/README.md "Access").
mkdir_p /usr/local/lib/spark-model 0755 root root
install_tree "$S/models/lib"                    /usr/local/lib/spark-model                0644 root root ""
install_file "$S/models/spark-model-agent"      /usr/local/sbin/spark-model-agent         0755 root root
mkdir_p /etc/spark-model 0755 root root
install_file "$S/models/agent.env"              /etc/spark-model/agent.env                0644 root root
if [[ $LIVE == 1 ]] && ! visudo -cqf "$S/models/sudoers-spark-model"; then
  die "walter/models/sudoers-spark-model.tmpl does not pass visudo -c; not installing it"
fi
# Not install_file: its `install -d -m 0755` would loosen /etc/sudoers.d (0750 on Ubuntu).
SUDOERS_D=/etc/sudoers.d SUDOERS_F=/etc/sudoers.d/spark-model
if [[ -e $T$SUDOERS_F && ! -r $T$SUDOERS_F ]]; then say "  unreadable $SUDOERS_F (run as root to compare)"
elif [[ -e $T$SUDOERS_F ]] && cmp -s "$S/models/sudoers-spark-model" "$T$SUDOERS_F"; then :
else
  say "  new      $SUDOERS_F"
  if [[ $DRY == 0 ]]; then
    [[ -d $T$SUDOERS_D ]] || install -d -m 0750 "$T$SUDOERS_D"
    if [[ $EUID -eq 0 ]]; then install -m 0440 -o root -g root "$S/models/sudoers-spark-model" "$T$SUDOERS_F"
    else install -m 0440 "$S/models/sudoers-spark-model" "$T$SUDOERS_F"; fi
  fi
fi
install_file "$S/firewall/docker-user-rules.service" /etc/systemd/system/docker-user-rules.service 0644 root root units
install_file "$S/firewall/ufw-rules.sh"         /usr/local/sbin/ufw-rules.sh              0755 root root fw-ufw

# llama-swap's config last: --watch-config reloads it at once and restarts the loaded models, which then join
# llama-net. So the network and its no-egress rule must already exist (step 9 re-applies both).
if [[ -n ${CHANGED[fw-docker]:-} ]]; then run /usr/local/sbin/docker-user-rules.sh; fi
ensure_llama_net
# config.yaml = the rendered template (installed as config.base.yaml) + the ENABLED lab models of the site-local
# registry ($MODELS_DIR/registry.yaml) and their matrix sets, rendered by spark-model-agent (walter/models/README.md).
# So a plain deploy keeps every lab entry, and with no registry (or none enabled) config.yaml is exactly the
# template, as before. The agent writes only when the content differs (llama-swap's --watch-config reloads on any
# mtime change), atomically, keeping config.yaml.prev, after llama-swap -validate.
install_file "$S/llama-swap/config.yaml"        /etc/llama-swap/config.base.yaml          0640 root llamaswap
render_llama_config

# ---- 7. env files ----------------------------------------------------------------------
step "env files"
env_from_example /srv/gateway .env gateway/.env.example
env_from_example /srv/webui .env webui/.env.example
env_from_example /srv/webui pocket-id.env webui/pocket-id.env.example

# ---- 8. secrets ------------------------------------------------------------------------
step "secrets (scripts/gen-secrets.sh walter)"
gs_args=(walter --site-env "$SITE_ENV_FILE"); [[ $DRY == 1 ]] && gs_args+=(--dry-run); [[ -n $DESTDIR ]] && gs_args+=(--destdir "$DESTDIR")
"$REPO/scripts/gen-secrets.sh" "${gs_args[@]}"

# ---- 9. systemd units + firewall ---------------------------------------------------------
step "systemd + firewall"
run systemctl daemon-reload
run systemctl enable nvidia-persistenced.service wg-quick@wg0.service docker-user-rules.service docker.service \
    llama-swap.service spark-backup.timer spark-update-check.timer spark-maintenance-resume.service
run /usr/local/sbin/ufw-rules.sh
if [[ $NO_START == 0 ]]; then
  # Restart the GPU persistence daemon only when its drop-in changed in this run; otherwise just make sure it runs.
  if [[ -n ${CHANGED[persistenced]:-} ]]; then run systemctl restart nvidia-persistenced.service
  else run systemctl start nvidia-persistenced.service; fi
  if [[ -n ${CHANGED[wg]:-} ]]; then run systemctl restart wg-quick@wg0.service
  else run systemctl start wg-quick@wg0.service; fi
  if [[ -n ${CHANGED[fw-docker]:-} ]]; then run systemctl restart docker-user-rules.service
  else run systemctl start docker-user-rules.service; fi
  if [[ -n ${CHANGED[docker]:-} ]]; then run systemctl restart docker.service; else run systemctl start docker.service; fi
  ensure_llama_net   # first deploy: docker was not running at the files step
  if [[ -n ${CHANGED[llama-swap-unit]:-} ]]; then run systemctl restart llama-swap.service
  else run systemctl start llama-swap.service; fi   # config.yaml changes: llama-swap --watch-config reloads itself
  run systemctl start spark-backup.timer spark-update-check.timer
  maya_image=$(sed -n 's/^ *"maya-image": *"\(.*\)"$/\1/p' "$S/llama-swap/config.yaml")
  if [[ -n $maya_image ]] && ! docker image inspect "$maya_image" >/dev/null 2>&1; then
    warn "image $maya_image is not loaded: lab-glm-5.3-flash and lab-deepseek-v4.1-flash cannot start (build and load it: walter/maya/README.md)"
  fi
  if ! compgen -G "$T$MODELS_DIR/gguf/*/*.gguf" >/dev/null; then
    warn "no GGUF files under $MODELS_DIR/gguf yet: run $MODELS_DIR/fetch-models.sh as $BACKEND_SSH_USER (see walter/models.md)"
  fi
fi

# ---- 9b. offsite backups (optional: restic to S3, walter/backup/OFFSITE.md) ---------------
if [[ $OFFSITE == 0 ]]; then
  step "offsite backups: off (RESTIC_BUCKET empty or CHANGEME)"
elif [[ -n $DESTDIR ]]; then
  step "offsite backups: skipped (--destdir)"
elif [[ $DRY == 0 && ! -s /etc/spark-restic/aws.env ]]; then
  step "offsite backups"; warn "RESTIC_BUCKET is set but /etc/spark-restic/aws.env is missing: see walter/backup/OFFSITE.md section 1"
else
  step "offsite backups (walter/backup/offsite-setup.sh)"
  os_args=(--site-env "$SITE_ENV_FILE"); [[ $DRY == 1 ]] && os_args+=(--dry-run); [[ $NO_START == 1 ]] && os_args+=(--no-start)
  "$HERE/backup/offsite-setup.sh" "${os_args[@]}" 2>&1 | sed 's/^/  /'
fi

# ---- 9c. sandbox key: push to AWS Secrets Manager + kill switch (optional, walter/sandbox-key) ----
# The timer's runs and the provision-keys run below do not depend on each other's order: both read the
# marker, both are idempotent, and a sync that finds the gateway down is retried a minute later.
if [[ $SANDBOXKEY == 0 ]]; then
  step "sandbox key: off (SANDBOX_KEY_SECRET empty)"
  if [[ -z $DESTDIR && -e /etc/systemd/system/spark-sandbox-key.timer ]]; then
    run systemctl disable --now spark-sandbox-key.timer   # the kill switch is no longer watched; a marker stays
  fi
elif [[ -n $DESTDIR ]]; then
  step "sandbox key: skipped (--destdir)"
elif [[ $DRY == 0 && ! -s /etc/spark-sandbox-key/aws.env ]]; then
  step "sandbox key"; warn "SANDBOX_KEY_SECRET is set but /etc/spark-sandbox-key/aws.env is missing: see walter/sandbox-key/README.md"
else
  step "sandbox key (spark-sandbox-key.timer: every minute)"
  run systemctl enable spark-sandbox-key.timer
  [[ $NO_START == 0 ]] && run systemctl start spark-sandbox-key.timer
fi

# ---- 10. compose stacks, in dependency order ---------------------------------------------
# compose_up DIR TAG...: --force-recreate when a runtime file of the stack changed in this run (bind-mounted
# configs are not noticed by `up -d` alone), otherwise a no-op `up -d`. Docs (is_doc) never recreate.
# Prints `force-recreate: yes|no (<why>)`.
compose_up() {
  local dir=$1 recreate=() files="" docs="" t; shift
  for t in "$@"; do files+=${CHANGED[$t]:-}; docs+=${DOCS[$t]:-}; done
  if [[ -n $files ]]; then
    recreate=(--force-recreate); say "  force-recreate: yes (changed in this run:$files)"
  elif [[ -n $docs ]]; then say "  force-recreate: no (only docs changed:$docs)"
  else say "  force-recreate: no (no stack file changed in this run)"; fi
  run docker compose -f "$dir/compose.yaml" up -d "${recreate[@]}" "${EXTRA_UP[@]}" "${UP_SERVICES[@]}"
}
UP_SERVICES=()   # compose_up starts the whole stack unless this names services (the traces stack: two steps)
MORE_TAGS=()     # compose_build_up: further tags whose change recreates the stack without rebuilding it
# build_hash DIR [SUB]: sha256 over the stack's build inputs as installed (compose.yaml + every non-doc file
# under SUB, default build/, path and content), i.e. what `docker compose build` sees. Docs are skipped so a
# README change does not rebuild; no build/ tree has ever held one, so existing .build-hash markers stay valid.
build_hash() {
  local sub=${2:-build}
  [[ -d $T$1/$sub && -f $T$1/compose.yaml ]] || { echo none; return 0; }
  (cd "$T$1" && find compose.yaml "$sub" -type f ! -name '*.md' ! -name '*.example' -print0 | LC_ALL=C sort -z \
     | xargs -0 sha256sum) | sha256sum | cut -c1-64
}
# compose_build_up DIR TAG [SUB]: compose_up with --build only when the build inputs changed in this run, differ
# from the last successful build (DIR/.build-hash), have no marker yet, or --rebuild was given. A plain
# `up -d --build` gives the image a new ID even when every layer is cached, which recreates the container.
compose_build_up() {
  local dir=$1 tag=$2 want have="" why=""
  want=$(build_hash "$dir" "${3:-build}")
  [[ -r $T$dir/.build-hash ]] && have=$(<"$T$dir/.build-hash")
  if [[ $REBUILD == 1 ]]; then why="--rebuild"
  elif [[ -n ${CHANGED[$tag]:-} ]]; then why="compose.yaml or build/ changed in this run:${CHANGED[$tag]}"
  elif [[ -z $have ]]; then why="no $dir/.build-hash yet (first run with build tracking)"
  elif [[ $have != "$want" ]]; then why="build inputs differ from the last build ($dir/.build-hash)"
  fi
  if [[ -n $why ]]; then say "  rebuild: yes ($why)"; EXTRA_UP+=(--build)
  else say "  rebuild: no (build inputs unchanged since the last build${DOCS[$tag]:+; docs changed:${DOCS[$tag]}})"; fi
  compose_up "$dir" "$tag" "${MORE_TAGS[@]}"
  if [[ -n $why && $DRY == 0 && $want != none ]]; then   # only after a successful up (set -e)
    printf '%s\n' "$want" >"$T$dir/.build-hash"; chmod 0644 "$T$dir/.build-hash"
  fi
}
if [[ $NO_START == 1 ]]; then step "compose stacks: skipped (--no-start)"
else
  if [[ $TRACES == 1 ]]; then
    # Before the gateway, so its trace hook finds Quickwit. Never fatal: a trace store that does not come up
    # must not stop the gateway, the UI or anything else from deploying (the hook drops traces meanwhile).
    # Quickwit only here: the console is built and started last (it wants the key provision-keys makes).
    step "traces (Quickwit)"; EXTRA_UP=(); UP_SERVICES=(quickwit)
    if ! compose_up /srv/traces traces; then warn "traces stack failed to start (docker compose -f /srv/traces/compose.yaml logs)"; fi
    UP_SERVICES=()
    step "trace indexes (retention $TRACES_RETENTION_DAYS days)"
    if [[ $LIVE == 1 ]]; then
      rc=0
      out=$(/srv/traces/apply.sh --configs /srv/traces --state /var/lib/spark-traces --url "http://$BACKEND_WG_IP:7280") || rc=$?
      [[ -z $out ]] || say "$out"
      if [[ $rc != 0 ]]; then warn "trace indexes not applied (rc $rc): run /srv/traces/apply.sh by hand once Quickwit is up (walter/traces/README.md)"
      elif [[ $out == *restart-needed* ]]; then
        # Quickwit validates incoming documents with the old mapping until it restarts
        docker compose -f /srv/traces/compose.yaml restart quickwit || warn "could not restart quickwit after the index update"
      fi
    else say "  would apply /srv/traces/indexes/*.yaml with /srv/traces/apply.sh (create, or update when changed)"; fi
  elif [[ -e $T/srv/traces/compose.yaml ]]; then
    say "  traces: off, but /srv/traces/compose.yaml exists (left alone; walter/traces/README.md, Rollback)"
  fi
  step "gateway (Postgres + LiteLLM)";   EXTRA_UP=(--wait); compose_up /srv/gateway gateway
  step "LiteLLM keys (HARNESS_KEYS, SPARK_USERS)"
  if [[ $LIVE == 1 ]]; then
    # provision-keys may rewrite the Open WebUI connections (keys, LAB_WEBUI): recreate it if so
    webui_env_before=$(sha256sum /srv/webui/.env 2>/dev/null || true)
    /srv/gateway/provision-keys.py
    if [[ $(sha256sum /srv/webui/.env 2>/dev/null || true) != "$webui_env_before" ]]; then
      CHANGED[webui]+=" /srv/webui/.env(provision-keys)"
    fi
  else python3 "$S/gateway/provision-keys.py" --dry-run ${DESTDIR:+--root "$DESTDIR"} 2>&1 | sed 's/^/  /' || true; fi
  step "webui (Pocket-ID + Open WebUI)"; EXTRA_UP=(--wait); compose_up /srv/webui webui webui-theme
  step "monitoring";                     EXTRA_UP=(); compose_up /srv/monitoring monitoring
  step "telemetry";                      EXTRA_UP=(); compose_build_up /srv/telemetry telemetry
  if [[ $DIGEST == 1 ]]; then
    step "digest key"
    if [[ -f $T/srv/gateway/keys/digest.key ]]; then
      case " ${HARNESS_KEYS:-} " in
        *" digest "*) ;;
        *) warn "digest key present but 'digest' is not in HARNESS_KEYS (site.env)" ;;
      esac
      if [[ -e $T/srv/digest/secrets/digest-litellm-key ]]; then
        say "  keep     /srv/digest/secrets/digest-litellm-key (exists)"
      elif [[ $DRY == 1 ]]; then
        say "  would copy /srv/gateway/keys/digest.key -> /srv/digest/secrets/digest-litellm-key (0440 root:10001)"
      else
        mkdir_p /srv/digest/secrets 0700 root root
        install -m 0440 "$T/srv/gateway/keys/digest.key" "$T/srv/digest/secrets/digest-litellm-key"
        [[ $EUID -eq 0 ]] && chown root:10001 "$T/srv/digest/secrets/digest-litellm-key"
        say "  create   /srv/digest/secrets/digest-litellm-key (copy of /srv/gateway/keys/digest.key)"
      fi
    else
      warn "digest key missing: /srv/gateway/keys/digest.key (is 'digest' in HARNESS_KEYS?)"
    fi
    if [[ -f $T/srv/digest/secrets/digest-litellm-key ]]; then
      step "digest"; EXTRA_UP=(); compose_build_up /srv/digest digest
    elif [[ $DRY == 1 && -f $T/srv/gateway/keys/digest.key ]]; then
      say "  would start digest (key copy pending)"
    else
      warn "digest not started: key missing"
    fi
  fi
  if [[ $TRACES == 1 ]]; then
    # The console's own gateway key (key alias traces-console, local models only), copied like the digest's.
    # Without it the console still starts: only its question box is off.
    step "traces console key"
    if [[ -f $T/srv/gateway/keys/traces-console.key ]]; then
      if [[ -e $T/srv/traces/secrets/traces-console-litellm-key ]]; then
        say "  keep     /srv/traces/secrets/traces-console-litellm-key (exists)"
      elif [[ $DRY == 1 ]]; then
        say "  would copy /srv/gateway/keys/traces-console.key -> /srv/traces/secrets/traces-console-litellm-key (0440 root:$TRACES_CONSOLE_UID)"
      else
        mkdir_p /srv/traces/secrets 0750 root "$TRACES_CONSOLE_UID"
        install -m 0440 "$T/srv/gateway/keys/traces-console.key" "$T/srv/traces/secrets/traces-console-litellm-key"
        [[ $EUID -eq 0 ]] && chown "root:$TRACES_CONSOLE_UID" "$T/srv/traces/secrets/traces-console-litellm-key"
        say "  create   /srv/traces/secrets/traces-console-litellm-key (copy of /srv/gateway/keys/traces-console.key)"
        CHANGED[traces-console]+=" /srv/traces/secrets/traces-console-litellm-key"   # read at start: recreate
      fi
    else
      say "  no /srv/gateway/keys/traces-console.key ('traces-console' is not in HARNESS_KEYS): the console's question box stays off"
    fi
    step "traces console"; EXTRA_UP=(); UP_SERVICES=(console)
    compose_build_up /srv/traces traces-console console
    UP_SERVICES=()
  fi
  if [[ $HARNESS == 1 ]]; then
    # The app's gateway key is the orchestrator key (frontier routes, its budget and breaker), shared on purpose:
    # a copy the app's group may read. Unlike the digest's and the console's, the copy follows the source, so a
    # rotated key reaches the app on the next deploy. Without it the stack still starts and model calls fail.
    step "harness key (a copy of the gateway's orchestrator key)"
    hk_src=/srv/gateway/keys/orchestrator.key hk_dst=/srv/harness/secrets/app/litellm-key
    if [[ -d $T/srv/gateway/keys && ! -x $T/srv/gateway/keys ]]; then
      say "  unreadable /srv/gateway/keys (run as root to check the key copy)"
    elif [[ -f $T$hk_src ]]; then
      if [[ -e $T$hk_dst ]] && { [[ ! -r $T$hk_dst ]] || cmp -s "$T$hk_src" "$T$hk_dst"; }; then
        say "  keep     $hk_dst (same as $hk_src)"
      elif [[ $DRY == 1 ]]; then
        say "  would copy $hk_src -> $hk_dst (0440 root:$HARNESS_UID)"
      else
        hk_verb=create; [[ -e $T$hk_dst ]] && hk_verb=update
        mkdir_p /srv/harness/secrets/app 0750 root "$HARNESS_UID"
        install -m 0440 "$T$hk_src" "$T$hk_dst"
        [[ $EUID -eq 0 ]] && chown "root:$HARNESS_UID" "$T$hk_dst"
        say "  $(printf '%-8s' "$hk_verb") $hk_dst (copy of $hk_src)"
        CHANGED[harness-config]+=" $hk_dst"   # read at start: recreate
      fi
    else
      warn "harness: $hk_src is missing (FRONTIER_GATEWAY must be \"1\" for provision-keys.py to create it): the app starts, and every model call fails until the key exists and deploy has run again"
    fi
    step "harness"; EXTRA_UP=(); MORE_TAGS=(harness-config)
    compose_build_up /srv/harness harness
    MORE_TAGS=()
  elif [[ -e $T/srv/harness/compose.yaml ]]; then
    say "  harness: off, but /srv/harness/compose.yaml exists (left alone; docs/runbooks/harness-deploy.md, Rollback)"
  fi
  if [[ $WISP == 1 ]]; then
    # WISP's own gateway key (alias wisp, local aliases only). The copy follows the source, as for the harness.
    step "wisp key"
    wk_src=/srv/gateway/keys/wisp.key wk_dst=/srv/wisp/secrets/litellm-key wisp_missing=""
    if [[ -d $T/srv/gateway/keys && ! -x $T/srv/gateway/keys ]]; then
      say "  unreadable /srv/gateway/keys (run as root to check the key copy)"
    elif [[ -f $T$wk_src ]]; then
      if [[ -e $T$wk_dst ]] && { [[ ! -r $T$wk_dst ]] || cmp -s "$T$wk_src" "$T$wk_dst"; }; then
        say "  keep     $wk_dst (same as $wk_src)"
      elif [[ $DRY == 1 ]]; then
        say "  would copy $wk_src -> $wk_dst (0440 root:$WISP_UID)"
      else
        wk_verb=create; [[ -e $T$wk_dst ]] && wk_verb=update
        install -m 0440 "$T$wk_src" "$T$wk_dst"
        [[ $EUID -eq 0 ]] && chown "root:$WISP_UID" "$T$wk_dst"
        say "  $(printf '%-8s' "$wk_verb") $wk_dst (copy of $wk_src)"
        CHANGED[wisp-config]+=" $wk_dst"   # read at start: recreate
      fi
    elif [[ ! -e $T$wk_dst ]]; then
      wisp_missing=" its gateway key ($wk_src: is 'wisp' in HARNESS_KEYS?)"
    else
      say "  keep     $wk_dst ($wk_src does not exist)"
    fi
    # The source, put there by the operator: a tree (core/) and the commit it came from (COMMIT). Everything from
    # here on only warns: WISP must not stop a deploy of the rest of the host.
    step "wisp"
    [[ -f $T/srv/wisp/src/core/Dockerfile ]] || wisp_missing+="${wisp_missing:+ and} its source (/srv/wisp/src/core/Dockerfile)"
    if [[ -n $wisp_missing ]]; then
      warn "wisp not started: missing$wisp_missing. See docs/runbooks/wisp-deploy.md, step 4, then deploy again"
    else
      wisp_commit=$(head -c 64 "$T/srv/wisp/src/COMMIT" 2>/dev/null | tr -d '\n\0' || true)
      if [[ ! $wisp_commit =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
        warn "wisp: /srv/wisp/src/COMMIT does not hold a commit id, so what is deployed cannot be named (docs/runbooks/wisp-deploy.md, step 4)"
        wisp_commit=unknown
      fi
      say "  source commit: $wisp_commit"
      # Not `if ! compose_build_up`: that would switch set -e off inside it, and a failed build would be recorded
      # as done in .build-hash.
      set +e
      ( set -e; EXTRA_UP=(); MORE_TAGS=(wisp-config); compose_build_up /srv/wisp wisp src/core )
      rc=$?
      set -e
      if [[ $rc != 0 ]]; then
        warn "wisp failed to build or start (rc $rc); the rest of the deploy is not affected (docker compose -f /srv/wisp/compose.yaml logs)"
      elif [[ $DRY == 0 && $(cat "$T/srv/wisp/DEPLOYED_COMMIT" 2>/dev/null) != "$wisp_commit" ]]; then
        printf '%s\n' "$wisp_commit" >"$T/srv/wisp/DEPLOYED_COMMIT"; chmod 0644 "$T/srv/wisp/DEPLOYED_COMMIT"
        say "  recorded /srv/wisp/DEPLOYED_COMMIT"
      fi
    fi
  elif [[ -e $T/srv/wisp/compose.yaml ]]; then
    say "  wisp: off, but /srv/wisp/compose.yaml exists (left alone; docs/runbooks/wisp-deploy.md, Rollback)"
  fi
fi

# ---- 11. Hermes Agent on Walter (optional) ------------------------------------------------
if [[ $WITH_HERMES == 1 ]]; then
  step "hermes (user $BACKEND_SSH_USER)"
  H=$USER_HOME
  install_file "$S/hermes/hermes-spark" "$H/.local/bin/hermes-spark" 0755 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"
  mkdir_p "$H/.config/spark" 0700 "$BACKEND_SSH_USER" "$BACKEND_SSH_USER"
  if [[ -s $T$H/.config/spark/hermes.key ]]; then say "  keep     ~/.config/spark/hermes.key"
  elif [[ -s $T/srv/gateway/keys/hermes.key ]]; then
    say "  create   ~/.config/spark/hermes.key (copy of /srv/gateway/keys/hermes.key)"
    if [[ $DRY == 0 ]]; then
      install -m 0600 "$T/srv/gateway/keys/hermes.key" "$T$H/.config/spark/hermes.key"
      [[ $EUID -eq 0 ]] && chown "$BACKEND_SSH_USER:$BACKEND_SSH_USER" "$T$H/.config/spark/hermes.key"
    fi
  else warn "/srv/gateway/keys/hermes.key missing (is 'hermes' in HARNESS_KEYS?)"; fi
  HPY=$T$H/.hermes/hermes-agent/venv/bin/python
  if [[ -f $T$H/.hermes/config.yaml && -x $HPY ]]; then
    if [[ $DRY == 1 || -n $DESTDIR ]]; then say "  would merge hermes/config.spark.yaml into ~/.hermes/config.yaml"
    else
      rc=0; runuser -u "$BACKEND_SSH_USER" -- "$HPY" "$HERE/hermes/merge-config.py" "$S/hermes/config.spark.yaml" "$H/.hermes/config.yaml" || rc=$?
      case $rc in 0) ;; 10) say "  ~/.hermes/config.yaml up to date" ;; *) warn "hermes config merge failed ($rc)" ;; esac
    fi
  else
    warn "Hermes not installed for $BACKEND_SSH_USER; install tag v2026.9.24 (see README), then re-run with --with-hermes"
  fi
fi

step "done"
cat <<EOF
Next steps (see walter/README.md):
  - Edge: put /etc/wireguard/publickey into site.env WG_BACKEND_PUBLIC_KEY and deploy covenant.
  - Models: sudo -u $BACKEND_SSH_USER $MODELS_DIR/fetch-models.sh
  - Pocket-ID: claim the admin at https://$SPARK_ID_HOST/setup, then sudo /srv/webui/pocketid-bootstrap.py [--users FILE]
  - Optional Hermes connection in Open WebUI: put the workstation's API_SERVER_KEY in /srv/webui/hermes-gateway.key
    (root 0600) and re-run deploy (provision-keys fills OPENAI_API_KEYS).
EOF
if [[ $HARNESS == 1 ]]; then
  cat <<EOF
  - Web harness: the edge must hold the same shared secret as /srv/harness/secrets/app/edge-auth. Deliver it
    once, through a pipe and never through a terminal or a file in a checkout, then deploy covenant
    (docs/runbooks/harness-deploy.md, steps 5 and 6).
EOF
fi
