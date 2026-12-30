#!/usr/bin/env bash
# covenant/deploy.sh - build or converge the Covenant edge host. Run ON the edge,
# as root, from a checkout of this repo with a filled-in site.env.
#
#   sudo covenant/deploy.sh [--env FILE] [--dry-run] [--setup-lock]
#                           [--allow-bootstrap-downtime] [--staging-certs]
#   sudo covenant/deploy.sh --set-client-secret [--instance digest|traces|harness|wisp] [--force]
#   sudo covenant/deploy.sh --set-edge-auth [--force] < the secret      # web harness only
#   DESTDIR=/tmp/stage covenant/deploy.sh --env FILE   # stage files locally, run nothing
#
#   --env FILE                  site values (default: ../site.env next to covenant/). Usually the covenant
#                               slice from the workstation: bin/deck env slice covenant -o FILE
#
# Order: packages (+ sshd, unattended-upgrades, secrets) -> wireguard -> ufw ->
#        nginx base + bootstrap + certs -> full sites -> oauth2-proxy -> fail2ban
#
# Idempotent: files are only rewritten when content or mode differ, services are
# only reloaded/restarted when something they read changed, secrets are never
# overwritten, certs are only requested for names that have none.
#
#   --dry-run                   print what would change (diffs for non-secret files), change nothing
#   --setup-lock                install the Pocket-ID /setup lock (first-claim window only;
#                               the next deploy without the flag removes it)
#   --allow-bootstrap-downtime  a cert is missing while the full sites are live: allow the
#                               temporary switch to the port-80-only bootstrap site
#   --staging-certs             use the Let's Encrypt staging CA (rehearsal)
#   --set-client-secret         read the oauth2-proxy OIDC client secret from stdin (no echo),
#                               store it root 0600, restart the instance. --force to replace.
#   --instance telemetry|digest|traces|harness|wisp
#                               --set-client-secret target: /etc/oauth2-proxy(-digest|-traces|-harness|-wisp)
#                               + the matching unit (default: telemetry)
#   --set-edge-auth             read the web harness's shared edge secret from stdin (no echo; meant for a
#                               pipe from Walter's /srv/harness/secrets/app/edge-auth) and store it as the
#                               root 0600 nginx include /etc/nginx-secrets/harness-edge-auth.conf. Never
#                               prints it. --force to replace. Reloads nginx when 80-harness is live.
#
# Optional: the digest site (60-digest, its cert, the oauth2-proxy-digest instance) is opt-in and
# only deployed when SPARK_DIGEST_HOST is set in site.env (see the Digest section in README.md).
# Until its cert exists, 60-digest is linked as an ACME-only port-80 stub; the run issues the cert
# without touching the other sites and links the full site once the cert is there.
# The traces site (70-traces, its cert, the oauth2-proxy-traces instance on 127.0.0.1:4182) works
# the same way and is only deployed when SPARK_TRACES_HOST is set (walter/traces/README.md).
# The web harness site (80-harness, its cert, the oauth2-proxy-harness instance on 127.0.0.1:4183) is only
# deployed when SPARK_HARNESS_HOST is set (walter/harness/README.md). It needs one thing more than a cert:
# the shared edge secret (--set-edge-auth). Until both exist it stays on its ACME-only stub. Its host name
# must be one no other site serves: the deploy stops otherwise (docs/runbooks/harness-deploy.md, Cut-over).
# The WISP site (90-wisp, its cert, the oauth2-proxy-wisp instance on 127.0.0.1:4184) works like the traces site and
# is only deployed when SPARK_WISP_HOST is set (docs/runbooks/wisp-deploy.md).
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/.." && pwd)

ENV_FILE=$REPO/site.env
DRY_RUN=0 SETUP_LOCK=0 ALLOW_DOWNTIME=0 STAGING=0 SET_SECRET=0 SET_EDGE_AUTH=0 FORCE=0
INSTANCE=telemetry
DESTDIR=${DESTDIR:-}
# OPTION VALUE: the option needs a value that is not empty and not another option
need_value() { [[ -n ${2:-} && $2 != --* ]] || { echo "$1 needs a value" >&2; exit 2; }; }
while (($#)); do
  case $1 in
    --env) need_value "$@"; ENV_FILE=$2; shift ;;
    --dry-run) DRY_RUN=1 ;;
    --setup-lock) SETUP_LOCK=1 ;;
    --allow-bootstrap-downtime) ALLOW_DOWNTIME=1 ;;
    --staging-certs) STAGING=1 ;;
    --set-client-secret) SET_SECRET=1 ;;
    --set-edge-auth) SET_EDGE_AUTH=1 ;;
    --instance) need_value "$@"; INSTANCE=$2; shift ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,/^set -euo pipefail/{/^set -euo pipefail/!p}' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
case $INSTANCE in telemetry|digest|traces|harness|wisp) ;; *) echo "unknown --instance: $INSTANCE (telemetry, digest, traces, harness or wisp)" >&2; exit 2 ;; esac
export DESTDIR DRY_RUN

# ---------------------------------------------------------------- versions (pinned, = live)
OAUTH2_PROXY_VERSION=v7.15.5
OAUTH2_PROXY_TARBALL=oauth2-proxy-${OAUTH2_PROXY_VERSION}.linux-amd64.tar.gz
OAUTH2_PROXY_URL=https://github.com/oauth2-proxy/oauth2-proxy/releases/download/${OAUTH2_PROXY_VERSION}/${OAUTH2_PROXY_TARBALL}
OAUTH2_PROXY_TARBALL_SHA256=f63f94bf72c5f46ab002a0a275aa8b3cf19b4d828aed08a13978cb9a62c3a1fd
OAUTH2_PROXY_BINARY_SHA256=ed5063f5a655560048a594974210f1c9e4f539bbfe81a834addb6fc740f3309d

PACKAGES=(nginx certbot python3-certbot-nginx fail2ban ufw wireguard wireguard-tools
          unattended-upgrades openssl curl ca-certificates)

# site.env variables substituted into *.tmpl (explicit list: nginx's own $vars survive)
COVENANT_VARS=(SPARK_DOMAIN SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST
               LETSENCRYPT_EMAIL EDGE_WG_IP BACKEND_WG_IP WG_PORT WG_SUBNET WG_BACKEND_PUBLIC_KEY
               ADMIN_SOURCE_IPS TELEMETRY_GROUP OAUTH2_PROXY_CLIENT_ID
               WEBUI_PORT POCKETID_PORT LITELLM_PORT TELEMETRY_PORT)
# added when the digest site is on (SPARK_DIGEST_HOST set); the other three have defaults
DIGEST_VARS=(SPARK_DIGEST_HOST DIGEST_GROUP OAUTH2_PROXY_DIGEST_CLIENT_ID DIGEST_PORT)
# added when the traces site is on (SPARK_TRACES_HOST set); the other three have defaults
TRACES_VARS=(SPARK_TRACES_HOST TRACES_GROUP OAUTH2_PROXY_TRACES_CLIENT_ID TRACES_CONSOLE_PORT)
# added when the web harness site is on (SPARK_HARNESS_HOST set); the other three have defaults
HARNESS_VARS=(SPARK_HARNESS_HOST HARNESS_GROUP OAUTH2_PROXY_HARNESS_CLIENT_ID HARNESS_PORT)
# added when the WISP site is on (SPARK_WISP_HOST set); the other three have defaults
WISP_VARS=(SPARK_WISP_HOST WISP_GROUP OAUTH2_PROXY_WISP_CLIENT_ID WISP_PORT)

SITES=(00-default 20-chat 30-id 40-api 50-telemetry)
# Optional sites, SITE -> its host name. Their :443 server needs a cert that does not exist
# when the site is first enabled on a live edge, so until it does, sites-enabled/SITE points at
# an ACME-only port-80 stub (nginx/bootstrap/SITE-acme.tmpl) and the other sites stay up.
declare -A OPT_SITE_HOST=()

# ---------------------------------------------------------------- helpers
log()  { printf '\033[1m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[33m!!  %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31mxx  %s\033[0m\n' "$*" >&2; exit 1; }

# Host-affecting commands: printed under --dry-run, printed-not-run under DESTDIR.
run() {
  if ((DRY_RUN)); then printf '    + %s\n' "$*"
  elif [[ -n $DESTDIR ]]; then printf '    + (staged, not run) %s\n' "$*"
  else "$@"; fi
}
live() { ((DRY_RUN == 0)) && [[ -z $DESTDIR ]]; }

# put SRC DEST MODE [OWNER:GROUP] [secret] -> returns 0 if DEST was (or would be) changed
put() {
  local src=$1 dst=$DESTDIR$2 mode=$3 own=${4:-root:root} secret=${5:-}
  if [[ -f $dst ]] && cmp -s "$src" "$dst" && [[ $(stat -c %a "$dst") == "${mode#0}" ]]; then
    if live && [[ $(stat -c %U:%G "$dst") != "$own" ]]; then chown "$own" "$dst"; info "chown $own $2"; fi
    return 1
  fi
  info "install $2 ($mode $own)"
  if ((DRY_RUN)); then
    [[ -z $secret && -f $dst ]] && { diff -u "$dst" "$src" | sed 's/^/      /' || true; }
    return 0
  fi
  install -D -m "$mode" "$src" "$dst"
  [[ -z $DESTDIR ]] && chown "$own" "$dst"
  return 0
}

mkdir_p() {   # DIR MODE [OWNER:GROUP]
  local d=$DESTDIR$1
  ((DRY_RUN)) && { [[ -d $d ]] || info "mkdir $1 ($2)"; return 0; }
  install -d -m "$2" "$d"
  [[ -z $DESTDIR && -n ${3:-} ]] && chown "$3" "$d"
  return 0
}

symlink() {   # TARGET LINK
  local l=$DESTDIR$2
  [[ -L $l && $(readlink "$l") == "$1" ]] && return 1
  info "link $2 -> $1"
  ((DRY_RUN)) || { mkdir -p "$(dirname "$l")"; ln -sfn "$1" "$l"; }
  return 0
}

unlink_if() {   # LINK
  [[ -e $DESTDIR$1 || -L $DESTDIR$1 ]] || return 1
  info "remove $1"
  ((DRY_RUN)) || rm -f "$DESTDIR$1"
  return 0
}

service_active() { live && systemctl is-active --quiet "$1"; }

has_cert() { [[ -s $DESTDIR/etc/letsencrypt/live/$1/fullchain.pem ]]; }

# The web harness's shared edge secret as an nginx include: one proxy_set_header line, root 0600. 80-harness
# includes it in every proxied location, so the full site cannot load without it. It is outside /etc/nginx on
# purpose: step 4 archives that directory to /var/backups/covenant before every run.
EDGE_AUTH_CONF=/etc/nginx-secrets/harness-edge-auth.conf
has_edge_auth() { [[ -e $DESTDIR$EDGE_AUTH_CONF && ! -r $DESTDIR$EDGE_AUTH_CONF ]] || grep -qs '^proxy_set_header X-Harness-Edge-Auth "' "$DESTDIR$EDGE_AUTH_CONF"; }
# site_blocked SITE: prints why an optional site cannot serve yet even with its cert (empty = nothing).
site_blocked() {
  if [[ $1 == 80-harness ]] && ! has_edge_auth; then printf 'no edge secret (%s)' "$EDGE_AUTH_CONF"; fi
}

# nginx -t, then reload (or start). Live: a failed test restores /etc/nginx from the
# newest backup and stops the deploy. Otherwise the commands are only printed.
nginx_apply() {
  if live; then
    if ! nginx -t; then
      local latest; latest=$(ls -1t /var/backups/covenant/nginx-*.tar.gz | head -1)
      rm -rf /etc/nginx/sites-enabled/*; tar -C / -xzf "$latest"
      die "nginx -t failed; restored /etc/nginx from $latest (nginx not reloaded)"
    fi
    systemctl enable nginx
    if systemctl is-active --quiet nginx; then systemctl reload nginx; else systemctl start nginx; fi
  else run nginx -t; run systemctl reload nginx; fi
}

render() {   # TEMPLATE OUT
  local list; list=$(printf '${%s} ' "${COVENANT_VARS[@]}")
  mkdir -p "$(dirname "$2")"
  envsubst "$list" <"$1" >"$2"
}

# ---------------------------------------------------------------- env
[[ -f $ENV_FILE ]] || die "no site.env at $ENV_FILE (copy site.env.example, or pass --env FILE)"
set -a; # shellcheck source=/dev/null
source "$ENV_FILE"; set +a
# Digest site: opt-in. Off (SPARK_DIGEST_HOST empty) = exactly the six sites and one oauth2-proxy.
DIGEST=0
if [[ -n ${SPARK_DIGEST_HOST:-} ]]; then
  DIGEST=1
  : "${DIGEST_PORT:=3300}" "${DIGEST_GROUP:=digest-viewers}" "${OAUTH2_PROXY_DIGEST_CLIENT_ID:=digest}"
  export DIGEST_PORT DIGEST_GROUP OAUTH2_PROXY_DIGEST_CLIENT_ID
  COVENANT_VARS+=("${DIGEST_VARS[@]}")
  SITES+=(60-digest)
  OPT_SITE_HOST[60-digest]=$SPARK_DIGEST_HOST
fi
# Traces site: opt-in, like the digest. Off (SPARK_TRACES_HOST empty) = no 70-traces, no third oauth2-proxy.
TRACES=0
if [[ -n ${SPARK_TRACES_HOST:-} ]]; then
  TRACES=1
  : "${TRACES_CONSOLE_PORT:=3400}" "${TRACES_GROUP:=traces-viewers}" "${OAUTH2_PROXY_TRACES_CLIENT_ID:=traces}"
  export TRACES_CONSOLE_PORT TRACES_GROUP OAUTH2_PROXY_TRACES_CLIENT_ID
  COVENANT_VARS+=("${TRACES_VARS[@]}")
  SITES+=(70-traces)
  OPT_SITE_HOST[70-traces]=$SPARK_TRACES_HOST
  [[ $SPARK_TRACES_HOST != "${SPARK_DIGEST_HOST:-}" ]] || { echo "SPARK_TRACES_HOST and SPARK_DIGEST_HOST must differ (one cert, cookie and OIDC client per site)" >&2; exit 1; }
fi
# Web harness site: opt-in, like the other two. Off (SPARK_HARNESS_HOST empty) = no 80-harness, no fourth
# oauth2-proxy, no edge secret. One name, one site: the harness never shares a host name with a site that is
# on (two server blocks for one name, two cookies, two OIDC clients); taking over a name means giving the
# site that has it another name first.
HARNESS=0
if [[ -n ${SPARK_HARNESS_HOST:-} ]]; then
  HARNESS=1
  : "${HARNESS_PORT:=3500}" "${HARNESS_GROUP:=harness-users}" "${OAUTH2_PROXY_HARNESS_CLIENT_ID:=harness}"
  export HARNESS_PORT HARNESS_GROUP OAUTH2_PROXY_HARNESS_CLIENT_ID
  [[ $SPARK_HARNESS_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] || { echo "SPARK_HARNESS_HOST must be a host name (lower-case letters, digits, dots and dashes) or empty (off)" >&2; exit 1; }
  [[ $HARNESS_PORT == 3500 ]] || { echo "HARNESS_PORT must be 3500 (the web harness on Walter listens there and nowhere else)" >&2; exit 1; }
  for v in SPARK_DOMAIN SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST SPARK_DIGEST_HOST SPARK_TRACES_HOST; do
    [[ ${!v:-} != "$SPARK_HARNESS_HOST" ]] || { echo "SPARK_HARNESS_HOST is the name $v already serves: nothing was rendered. Give that site another name first (docs/runbooks/harness-deploy.md, Cut-over) or choose another name for the harness" >&2; exit 1; }
  done
  COVENANT_VARS+=("${HARNESS_VARS[@]}")
  SITES+=(80-harness)
  OPT_SITE_HOST[80-harness]=$SPARK_HARNESS_HOST
fi
# WISP site: opt-in, like the others. Off (SPARK_WISP_HOST empty) = no 90-wisp, no fifth oauth2-proxy.
WISP=0
if [[ -n ${SPARK_WISP_HOST:-} ]]; then
  WISP=1
  : "${WISP_PORT:=3600}" "${WISP_GROUP:=wisp-users}" "${OAUTH2_PROXY_WISP_CLIENT_ID:=wisp}"
  export WISP_PORT WISP_GROUP OAUTH2_PROXY_WISP_CLIENT_ID
  # the name is also compared with a browser's Origin header, which is always lower case
  [[ $SPARK_WISP_HOST =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] || { echo "SPARK_WISP_HOST must be a host name (lower-case letters, digits, dots and dashes) or empty (off)" >&2; exit 1; }
  [[ $WISP_PORT == 3600 ]] || { echo "WISP_PORT must be 3600 (WISP on Walter listens there and nowhere else)" >&2; exit 1; }
  for v in SPARK_DOMAIN SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST SPARK_DIGEST_HOST SPARK_TRACES_HOST SPARK_HARNESS_HOST; do
    [[ ${!v:-} != "$SPARK_WISP_HOST" ]] || { echo "SPARK_WISP_HOST is the name $v already serves: nothing was rendered. Choose another name for WISP" >&2; exit 1; }
  done
  COVENANT_VARS+=("${WISP_VARS[@]}")
  SITES+=(90-wisp)
  OPT_SITE_HOST[90-wisp]=$SPARK_WISP_HOST
fi
for v in "${COVENANT_VARS[@]}"; do [[ -n ${!v:-} ]] || die "$v is empty in $ENV_FILE"; done
if ((SET_SECRET)) && [[ $INSTANCE == digest && $DIGEST == 0 ]]; then
  die "--instance digest: the digest site is off (set SPARK_DIGEST_HOST in $ENV_FILE)"
fi
if ((SET_SECRET)) && [[ $INSTANCE == traces && $TRACES == 0 ]]; then
  die "--instance traces: the traces site is off (set SPARK_TRACES_HOST in $ENV_FILE)"
fi
if ((SET_SECRET)) && [[ $INSTANCE == harness && $HARNESS == 0 ]]; then
  die "--instance harness: the web harness site is off (set SPARK_HARNESS_HOST in $ENV_FILE)"
fi
if ((SET_SECRET)) && [[ $INSTANCE == wisp && $WISP == 0 ]]; then
  die "--instance wisp: the WISP site is off (set SPARK_WISP_HOST in $ENV_FILE)"
fi
if ((SET_EDGE_AUTH)) && [[ $HARNESS == 0 ]]; then
  die "--set-edge-auth: the web harness site is off (set SPARK_HARNESS_HOST in $ENV_FILE)"
fi
command -v envsubst >/dev/null || die "envsubst missing (apt-get install gettext-base)"
if live; then [[ $EUID -eq 0 ]] || die "run as root (or use --dry-run / DESTDIR=)"; fi

OAUTH2_DIR=/etc/oauth2-proxy
OAUTH2_DIGEST_DIR=/etc/oauth2-proxy-digest
OAUTH2_TRACES_DIR=/etc/oauth2-proxy-traces
OAUTH2_HARNESS_DIR=/etc/oauth2-proxy-harness
OAUTH2_WISP_DIR=/etc/oauth2-proxy-wisp

# ---------------------------------------------------------------- --set-client-secret
if ((SET_SECRET)); then
  live || die "--set-client-secret only runs on the edge host"
  if [[ $INSTANCE == digest ]]; then O2P_DIR=$OAUTH2_DIGEST_DIR; O2P_UNIT=oauth2-proxy-digest
  elif [[ $INSTANCE == traces ]]; then O2P_DIR=$OAUTH2_TRACES_DIR; O2P_UNIT=oauth2-proxy-traces
  elif [[ $INSTANCE == harness ]]; then O2P_DIR=$OAUTH2_HARNESS_DIR; O2P_UNIT=oauth2-proxy-harness
  elif [[ $INSTANCE == wisp ]]; then O2P_DIR=$OAUTH2_WISP_DIR; O2P_UNIT=oauth2-proxy-wisp
  else O2P_DIR=$OAUTH2_DIR; O2P_UNIT=oauth2-proxy; fi
  f=$O2P_DIR/client-secret
  [[ -s $f && $FORCE -eq 0 ]] && die "$f exists; pass --force to replace it"
  read -rsp "oauth2-proxy client secret (from Pocket-ID): " s; echo
  [[ -n $s ]] || die "empty secret"
  install -d -m 0750 -o root -g oauth2-proxy "$O2P_DIR" 2>/dev/null || install -d -m 0750 "$O2P_DIR"
  (umask 077; printf '%s' "$s" >"$f.new"); unset s
  chown root:root "$f.new"; chmod 0600 "$f.new"; mv "$f.new" "$f"
  info "stored $f (root 0600)"
  systemctl restart "$O2P_UNIT" && systemctl --no-pager --lines=0 status "$O2P_UNIT"
  exit 0
fi

# ---------------------------------------------------------------- --set-edge-auth
# The value is generated once on Walter (scripts/secrets.d/walter.sh) and must be the same here. It arrives
# on stdin, is checked for shape, and goes straight into the include file: never an argument, never printed,
# never in a file outside /etc/nginx-secrets.
if ((SET_EDGE_AUTH)); then
  ((DRY_RUN == 0)) || die "--set-edge-auth writes a secret: it does not run under --dry-run"
  f=$DESTDIR$EDGE_AUTH_CONF        # DESTDIR: staged for a local test, nothing reloaded
  [[ -s $f && $FORCE -eq 0 ]] && die "$EDGE_AUTH_CONF exists; pass --force to replace it"
  read -rsp "web harness edge secret (the content of /srv/harness/secrets/app/edge-auth on Walter): " s || true
  [[ -t 0 ]] && echo
  s=${s//[[:space:]]/}
  [[ -n $s ]] || die "empty secret"
  # what the app accepts (32+ printable characters) narrowed to what is safe inside an nginx quoted string
  [[ $s =~ ^[A-Za-z0-9_-]{32,256}$ ]] || { unset s; die "not an edge secret: expected 32 to 256 characters of [A-Za-z0-9_-] (Walter generates 64 hex digits)"; }
  if live; then install -d -m 0700 -o root -g root "$(dirname "$f")"; else install -d -m 0700 "$(dirname "$f")"; fi
  (umask 077; printf 'proxy_set_header X-Harness-Edge-Auth "%s";\n' "$s" >"$f.new"); unset s
  if live; then chown root:root "$f.new"; fi
  chmod 0600 "$f.new"; mv "$f.new" "$f"
  info "stored $EDGE_AUTH_CONF (root 0600)"
  if ! live; then info "(staged under $DESTDIR: nginx not touched)"
  elif [[ $(readlink /etc/nginx/sites-enabled/80-harness 2>/dev/null) == /etc/nginx/sites-available/80-harness ]]; then
    nginx -t && systemctl reload nginx && info "nginx reloaded"
  else
    info "80-harness is not live yet: run covenant/deploy.sh to link it"
  fi
  exit 0
fi

BUILD=$(mktemp -d); trap 'rm -rf "$BUILD"' EXIT
log "Rendering templates into a private build dir"
((DIGEST)) || info "digest: off (SPARK_DIGEST_HOST is empty in site.env); skipping 60-digest, its cert and oauth2-proxy-digest"
((TRACES)) || info "traces: off (SPARK_TRACES_HOST is empty in site.env); skipping 70-traces, its cert and oauth2-proxy-traces"
((HARNESS)) || info "harness: off (SPARK_HARNESS_HOST is empty in site.env); skipping 80-harness, its cert, its edge secret and oauth2-proxy-harness"
((WISP)) || info "wisp: off (SPARK_WISP_HOST is empty in site.env); skipping 90-wisp, its cert and oauth2-proxy-wisp"
while IFS= read -r -d '' t; do
  rel=${t#"$HERE"/}
  [[ $DIGEST == 0 && $rel == *digest* ]] && continue   # 60-digest, oauth2-proxy-digest.{cfg,service}
  [[ $TRACES == 0 && $rel == *traces* ]] && continue   # 70-traces, oauth2-proxy-traces.{cfg,service}
  # 80-harness, 80-harness-acme, oauth2-proxy-harness.{cfg,service}: by file name, not by path
  [[ $HARNESS == 0 && ${rel##*/} =~ ^(80-harness(-acme)?|oauth2-proxy-harness\.(cfg|service))\.tmpl$ ]] && continue
  # 90-wisp, 90-wisp-acme, oauth2-proxy-wisp.{cfg,service}: by file name, like the harness
  [[ $WISP == 0 && ${rel##*/} =~ ^(90-wisp(-acme)?|oauth2-proxy-wisp\.(cfg|service))\.tmpl$ ]] && continue
  render "$t" "$BUILD/${rel%.tmpl}"
done < <(find "$HERE" -name '*.tmpl' -print0)
mkdir -p "$BUILD/nginx/snippets"
"$HERE/scripts/setup-lock.sh" render-snippet "$BUILD/nginx/snippets/pocketid-setup-lock.conf"
((SETUP_LOCK)) && "$HERE/scripts/setup-lock.sh" patch-site "$BUILD/nginx/sites-available/30-id"
if grep -rl '\${[A-Z_]*}' "$BUILD"; then die "unrendered \${VARS} left (see files above)"; fi

# ================================================================ 1. packages + base
log "1/7 packages, sshd, unattended-upgrades, secrets"
missing=()
for p in "${PACKAGES[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || missing+=("$p"); done
if ((${#missing[@]})); then
  run apt-get update
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
else info "all packages present"; fi

if put "$HERE/apt/apt.conf.d/20auto-upgrades" /etc/apt/apt.conf.d/20auto-upgrades 0644; then :; fi
if put "$HERE/ssh/sshd_config.d/10-hardening.conf" /etc/ssh/sshd_config.d/10-hardening.conf 0644; then
  run sshd -t
  run systemctl reload ssh
fi
run systemctl enable --now unattended-upgrades

# The secrets spec reads the optional sites' host names from the same env file as this run (a full site.env or the
# `bin/deck env slice covenant` slice), never from another site.env it might find.
if live && [[ -x $REPO/scripts/gen-secrets.sh ]]; then
  "$REPO/scripts/gen-secrets.sh" covenant --site-env "$ENV_FILE"
else
  # shellcheck disable=SC2034  # read by the sourced secrets spec
  GS_SITE_ENV=$ENV_FILE
  # shellcheck source=../scripts/secrets.d/covenant.sh
  source "$REPO/scripts/secrets.d/covenant.sh"
fi

# ================================================================ 2. wireguard
log "2/7 wireguard (wg0)"
[[ $WG_BACKEND_PUBLIC_KEY == CHANGEME ]] && { live && die "set WG_BACKEND_PUBLIC_KEY in site.env"; warn "WG_BACKEND_PUBLIC_KEY is CHANGEME"; }
keyf=$DESTDIR/etc/wireguard/privatekey
if [[ -s $keyf ]]; then
  ( umask 077; k=$(<"$keyf"); c=$(<"$BUILD/wireguard/wg0.conf"); printf '%s\n' "${c//@WG_PRIVATE_KEY@/$k}" >"$BUILD/wireguard/wg0.conf.final" )
else
  cp "$BUILD/wireguard/wg0.conf" "$BUILD/wireguard/wg0.conf.final"   # dry-run on a fresh host
fi
mkdir_p /etc/wireguard 0700
if put "$BUILD/wireguard/wg0.conf.final" /etc/wireguard/wg0.conf 0600 root:root secret; then
  if service_active wg-quick@wg0; then
    # peer/key changes apply live; an Address/ListenPort change needs a restart
    run bash -c 'wg syncconf wg0 <(wg-quick strip wg0)'
  fi
fi
rm -f "$BUILD/wireguard/wg0.conf.final"
run systemctl enable --now wg-quick@wg0
[[ -s $DESTDIR/etc/wireguard/publickey ]] && info "edge WG public key (give to the backend): /etc/wireguard/publickey"

# ================================================================ 3. ufw
log "3/7 ufw"
if live; then "$HERE/scripts/ufw.sh"; else "$HERE/scripts/ufw.sh" --dry-run | sed 's/^/    /'; fi

# ================================================================ 4. nginx base, bootstrap, certs
log "4/7 nginx base + TLS certs"
NGX_CHANGED=0
if live; then
  mkdir -p /var/backups/covenant
  tar -C / -czf "/var/backups/covenant/nginx-$(date -u +%Y%m%dT%H%M%SZ).tar.gz" etc/nginx 2>/dev/null || true
fi
if put "$HERE/nginx/nginx.conf" /etc/nginx/nginx.conf 0644; then NGX_CHANGED=1; fi
if put "$HERE/nginx/conf.d/phase3-http.conf" /etc/nginx/conf.d/phase3-http.conf 0644; then NGX_CHANGED=1; fi
for s in proxy-common tls-common; do
  if put "$HERE/nginx/snippets/$s.conf" "/etc/nginx/snippets/$s.conf" 0644; then NGX_CHANGED=1; fi
done
put "$HERE/letsencrypt/renewal-hooks/deploy/reload-nginx.sh" /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh 0755 || true
mkdir_p /var/www/letsencrypt 0755
# tls-common.conf includes certbot's nginx TLS params. `certbot certonly --webroot`
# never writes them (only the nginx installer does), so seed them from the package.
for pair in "certbot_nginx/_internal/tls_configs/options-ssl-nginx.conf:options-ssl-nginx.conf" \
            "certbot/ssl-dhparams.pem:ssl-dhparams.pem"; do
  src=/usr/lib/python3/dist-packages/${pair%%:*}; dst=/etc/letsencrypt/${pair##*:}
  if [[ ! -s $DESTDIR$dst ]]; then
    info "seed $dst from $src"
    if live; then install -D -m 0644 "$src" "$dst"; elif [[ -n $DESTDIR && -f $src ]] && ((DRY_RUN == 0)); then install -D -m 0644 "$src" "$DESTDIR$dst"; fi
  fi
done

# Core names: a missing cert means the port-80-only bootstrap (443 down, needs the flag on a
# live edge). Optional sites' names: a missing cert only puts that site on its ACME stub.
NAMES=("$SPARK_CHAT_HOST" "$SPARK_API_HOST" "$SPARK_ID_HOST" "$SPARK_TELEMETRY_HOST")
need=() need_opt=() opt_stub=()
for n in "${NAMES[@]}"; do has_cert "$n" || need+=("$n"); done
for s in "${SITES[@]}"; do
  n=${OPT_SITE_HOST[$s]:-}
  [[ -n $n ]] || continue
  NAMES+=("$n")
  has_cert "$n" || { need_opt+=("$n"); opt_stub+=("$s"); }
done
certs_args=(); ((STAGING)) && certs_args+=(--staging)
if ((${#need[@]})); then
  need+=("${need_opt[@]}")
  info "no cert yet for: ${need[*]}"
  if [[ -L $DESTDIR/etc/nginx/sites-enabled/00-default ]] && ((ALLOW_DOWNTIME == 0)) && live; then
    die "full sites are live but certs are missing; re-run with --allow-bootstrap-downtime
    (443 is down while the port-80-only bootstrap site issues the new certs)"
  fi
  # Bootstrap: port 80 only, ACME webroot for every name; no 443 server can load yet.
  put "$BUILD/nginx/bootstrap/00-acme-bootstrap" /etc/nginx/sites-available/00-acme-bootstrap 0644 || true
  for l in "$DESTDIR"/etc/nginx/sites-enabled/*; do [[ -e $l || -L $l ]] && unlink_if "/etc/nginx/sites-enabled/$(basename "$l")"; done
  symlink /etc/nginx/sites-available/00-acme-bootstrap /etc/nginx/sites-enabled/00-acme-bootstrap || true
  run nginx -t
  run systemctl enable nginx
  if service_active nginx; then run systemctl reload nginx; else run systemctl start nginx; fi
  if live; then "$HERE/scripts/certs.sh" "${certs_args[@]}" "${need[@]}"
  else "$HERE/scripts/certs.sh" --dry-run "${certs_args[@]}" "${need[@]}" | sed 's/^/    /'; fi
  NGX_CHANGED=1
elif ((${#need_opt[@]})); then
  # Only optional sites lack a cert: link each to its ACME-only stub, reload (every other site
  # stays up), issue. Step 5 links the full site once the cert exists.
  info "no cert yet for optional site(s): ${opt_stub[*]} (${need_opt[*]}); ACME-only stub, no downtime"
  for s in "${opt_stub[@]}"; do
    put "$BUILD/nginx/bootstrap/$s-acme" "/etc/nginx/sites-available/$s-acme" 0644 || true
    symlink "/etc/nginx/sites-available/$s-acme" "/etc/nginx/sites-enabled/$s" || true
  done
  nginx_apply
  if live; then
    "$HERE/scripts/certs.sh" "${certs_args[@]}" "${need_opt[@]}" ||
      warn "certs.sh failed for: ${need_opt[*]} (DNS? port 80?); the site(s) stay on the ACME stub"
  else "$HERE/scripts/certs.sh" --dry-run "${certs_args[@]}" "${need_opt[@]}" | sed 's/^/    /'; fi
  NGX_CHANGED=1
else
  info "certs present for all ${#NAMES[@]} names"
fi

# ================================================================ 5. full sites
log "5/7 nginx sites"
for s in "${SITES[@]}"; do
  if put "$BUILD/nginx/sites-available/$s" "/etc/nginx/sites-available/$s" 0644; then NGX_CHANGED=1; fi
  n=${OPT_SITE_HOST[$s]:-}
  if [[ -n $n ]] && ! has_cert "$n"; then
    # Optional site without its cert: never link its :443 server. A dry run shows the live outcome
    # (step 4 printed the stub + certs.sh); a live or staged run keeps (or puts) it on the stub.
    if ((DRY_RUN)); then
      info "link /etc/nginx/sites-enabled/$s -> /etc/nginx/sites-available/$s once step 4 has issued"
      info "    the cert for $n (if certbot fails, $s stays on its ACME stub; see the warning then)"
      why=$(site_blocked "$s")
      [[ -z $why ]] || info "    and once the edge secret is stored: $why; deploy.sh --set-edge-auth"
      continue
    fi
    if put "$BUILD/nginx/bootstrap/$s-acme" "/etc/nginx/sites-available/$s-acme" 0644; then NGX_CHANGED=1; fi
    if symlink "/etc/nginx/sites-available/$s-acme" "/etc/nginx/sites-enabled/$s"; then NGX_CHANGED=1; fi
    if live; then
      warn "$s: no cert for $n yet, so only its ACME stub is linked. Next: fix DNS/port 80 for $n, then
    sudo LETSENCRYPT_EMAIL=\"\$LETSENCRYPT_EMAIL\" covenant/scripts/certs.sh $n && sudo covenant/deploy.sh"
    else
      info "$s: no cert for $n under DESTDIR, so $s is staged on its ACME stub"
      info "    (add the cert, e.g. certs.sh $n on the host, then re-run deploy.sh to link the full site)"
    fi
    continue
  fi
  why=$(site_blocked "$s")
  if [[ -n $n && -n $why ]]; then
    # The cert is there and something else the :443 server needs is not (80-harness: the edge secret its
    # locations include). The site stays on, or goes back to, its ACME stub: nginx never loads a harness
    # site that would proxy without the secret, and the other sites are not affected.
    if ((DRY_RUN)); then
      info "$s: $why, so it stays on its ACME stub until: deploy.sh --set-edge-auth, then deploy.sh again"
      continue
    fi
    if put "$BUILD/nginx/bootstrap/$s-acme" "/etc/nginx/sites-available/$s-acme" 0644; then NGX_CHANGED=1; fi
    if symlink "/etc/nginx/sites-available/$s-acme" "/etc/nginx/sites-enabled/$s"; then NGX_CHANGED=1; fi
    warn "$s: $why, so only its ACME stub is linked. Next: pipe the secret from Walter into
    sudo covenant/deploy.sh --set-edge-auth   (docs/runbooks/harness-deploy.md), then sudo covenant/deploy.sh"
    continue
  fi
  if symlink "/etc/nginx/sites-available/$s" "/etc/nginx/sites-enabled/$s"; then NGX_CHANGED=1; fi
  if [[ -n $n ]] && unlink_if "/etc/nginx/sites-available/$s-acme"; then NGX_CHANGED=1; fi
done
if unlink_if /etc/nginx/sites-enabled/default; then NGX_CHANGED=1; fi
# The apex site is retired: SPARK_DOMAIN itself is not served here any more.
if unlink_if /etc/nginx/sites-enabled/10-apex; then NGX_CHANGED=1; fi
if unlink_if /etc/nginx/sites-available/10-apex; then NGX_CHANGED=1; fi
if has_cert "$SPARK_DOMAIN" && [[ " ${NAMES[*]} " != *" $SPARK_DOMAIN "* ]]; then
  warn "nothing uses the certificate of $SPARK_DOMAIN any more, and its renewal fails once the name points elsewhere.
    When nginx has been reloaded: sudo certbot delete --cert-name $SPARK_DOMAIN"
fi
if ((DIGEST == 0)) && [[ -e $DESTDIR/etc/nginx/sites-enabled/60-digest || -L $DESTDIR/etc/nginx/sites-enabled/60-digest ]]; then
  warn "digest is off but sites-enabled/60-digest is still linked (left alone; see README Digest > Rollback)"
fi
if ((TRACES == 0)) && [[ -e $DESTDIR/etc/nginx/sites-enabled/70-traces || -L $DESTDIR/etc/nginx/sites-enabled/70-traces ]]; then
  warn "traces is off but sites-enabled/70-traces is still linked (left alone; see walter/traces/README.md Rollback)"
fi
if ((HARNESS == 0)) && [[ -e $DESTDIR/etc/nginx/sites-enabled/80-harness || -L $DESTDIR/etc/nginx/sites-enabled/80-harness ]]; then
  warn "harness is off but sites-enabled/80-harness is still linked (left alone; see docs/runbooks/harness-deploy.md Rollback)"
fi
if ((WISP == 0)) && [[ -e $DESTDIR/etc/nginx/sites-enabled/90-wisp || -L $DESTDIR/etc/nginx/sites-enabled/90-wisp ]]; then
  warn "wisp is off but sites-enabled/90-wisp is still linked (left alone; see docs/runbooks/wisp-deploy.md Rollback)"
fi
if unlink_if /etc/nginx/sites-enabled/00-acme-bootstrap; then NGX_CHANGED=1; fi
if ((SETUP_LOCK)); then
  if put "$BUILD/nginx/snippets/pocketid-setup-lock.conf" /etc/nginx/snippets/pocketid-setup-lock.conf 0644; then NGX_CHANGED=1; fi
  warn "Pocket-ID setup lock is ON. Claim the admin at https://$SPARK_ID_HOST/setup, then re-deploy without --setup-lock."
elif unlink_if /etc/nginx/snippets/pocketid-setup-lock.conf; then NGX_CHANGED=1; fi
if ((NGX_CHANGED)); then nginx_apply
else info "nginx unchanged"; fi

# ================================================================ 6. oauth2-proxy
log "6/7 oauth2-proxy $OAUTH2_PROXY_VERSION"
if live && ! getent passwd oauth2-proxy >/dev/null; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin oauth2-proxy
elif ! live; then info "(ensure system user oauth2-proxy: useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin)"; fi

BIN=/usr/local/bin/oauth2-proxy
O2P_CHANGED=0
have=$( [[ -f $DESTDIR$BIN ]] && sha256sum "$DESTDIR$BIN" | cut -d' ' -f1 || echo none)
if [[ $have != "$OAUTH2_PROXY_BINARY_SHA256" ]]; then
  info "install $BIN $OAUTH2_PROXY_VERSION (have: $have)"
  if ((DRY_RUN)); then info "+ curl -fsSL $OAUTH2_PROXY_URL  (verify tarball + binary sha256)"
  else
    dl=$BUILD/dl; mkdir -p "$dl"
    curl -fsSL -o "$dl/$OAUTH2_PROXY_TARBALL" "$OAUTH2_PROXY_URL"
    echo "$OAUTH2_PROXY_TARBALL_SHA256  $dl/$OAUTH2_PROXY_TARBALL" | sha256sum -c --quiet - || die "tarball sha256 mismatch"
    tar -C "$dl" -xzf "$dl/$OAUTH2_PROXY_TARBALL"
    b=$dl/oauth2-proxy-${OAUTH2_PROXY_VERSION}.linux-amd64/oauth2-proxy
    echo "$OAUTH2_PROXY_BINARY_SHA256  $b" | sha256sum -c --quiet - || die "binary sha256 mismatch"
    install -D -m 0755 "$b" "$DESTDIR$BIN"
    O2P_CHANGED=1
  fi
fi
mkdir_p "$OAUTH2_DIR" 0750 root:oauth2-proxy
if put "$BUILD/oauth2-proxy/oauth2-proxy.cfg" "$OAUTH2_DIR/oauth2-proxy.cfg" 0640 root:oauth2-proxy; then O2P_CHANGED=1; fi
if put "$BUILD/oauth2-proxy/oauth2-proxy.service" /etc/systemd/system/oauth2-proxy.service 0644; then
  O2P_CHANGED=1; run systemctl daemon-reload
fi
run systemctl enable oauth2-proxy
if [[ -s $DESTDIR$OAUTH2_DIR/client-secret ]]; then
  if service_active oauth2-proxy; then ((O2P_CHANGED)) && run systemctl restart oauth2-proxy
  else run systemctl start oauth2-proxy; fi
else
  warn "oauth2-proxy NOT started: $OAUTH2_DIR/client-secret missing (deploy.sh --set-client-secret)"
fi

# Further instances: the digest, traces, web harness and WISP gates (same binary, own config/unit/secret dir each)
o2p_instance() {   # NAME DIR
  local name=$1 dir=$2 unit=oauth2-proxy-$1 changed=0
  mkdir_p "$dir" 0750 root:oauth2-proxy
  if put "$BUILD/oauth2-proxy/$unit.cfg" "$dir/oauth2-proxy.cfg" 0640 root:oauth2-proxy; then changed=1; fi
  if put "$BUILD/oauth2-proxy/$unit.service" "/etc/systemd/system/$unit.service" 0644; then
    changed=1; run systemctl daemon-reload
  fi
  run systemctl enable "$unit"
  if [[ -s $DESTDIR$dir/client-secret ]]; then
    if service_active "$unit"; then ((changed)) && run systemctl restart "$unit"
    else run systemctl start "$unit"; fi
  else
    warn "$unit NOT started: $dir/client-secret missing (deploy.sh --set-client-secret --instance $name)"
  fi
  return 0
}
if ((DIGEST)); then o2p_instance digest "$OAUTH2_DIGEST_DIR"; fi
if ((TRACES)); then o2p_instance traces "$OAUTH2_TRACES_DIR"; fi
if ((HARNESS)); then o2p_instance harness "$OAUTH2_HARNESS_DIR"; fi
if ((WISP)); then o2p_instance wisp "$OAUTH2_WISP_DIR"; fi

# ================================================================ 7. fail2ban
log "7/7 fail2ban"
F2B_CHANGED=0
if put "$BUILD/fail2ban/jail.local" /etc/fail2ban/jail.local 0644; then F2B_CHANGED=1; fi
if put "$HERE/fail2ban/jail.d/sshd-ubuntu.local" /etc/fail2ban/jail.d/sshd-ubuntu.local 0644; then F2B_CHANGED=1; fi
run systemctl enable fail2ban
if ((F2B_CHANGED)); then
  run fail2ban-client --test
  run systemctl restart fail2ban
fi

log "done$( ((DRY_RUN)) && echo ' (dry run: nothing changed)')$( [[ -n $DESTDIR ]] && echo " (staged under $DESTDIR)")"
