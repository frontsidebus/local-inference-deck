# shellcheck shell=bash
# Covenant (edge) secrets. Sourced by `scripts/gen-secrets.sh covenant` (or by
# covenant/deploy.sh when gen-secrets.sh is absent). Runs ON the edge host as root.
#
# Contract: never overwrite an existing secret; never print a secret value.
# Honors:  DESTDIR (stage under a prefix, for local tests)
#          DRY_RUN=1 (only report what would be created)
#
#   path                                 mode / owner     how
#   /etc/oauth2-proxy/cookie-secret      0600 root:root   32 random bytes, URL-safe base64 (44 chars, no newline)
#   /etc/oauth2-proxy/client-secret      0600 root:root   NOT generated: comes from Pocket-ID when the OIDC
#                                                         client is created (see covenant/README.md)
#   /etc/oauth2-proxy-digest/cookie-secret  0600 root:root   ditto; the digest oauth2-proxy instance (opt-in:
#                                                         only when SPARK_DIGEST_HOST is set)
#   /etc/oauth2-proxy-digest/client-secret  0600 root:root   NOT generated: from Pocket-ID for the digest OIDC client
#   /etc/oauth2-proxy-traces/cookie-secret  0600 root:root   ditto; the traces oauth2-proxy instance (opt-in:
#                                                         only when SPARK_TRACES_HOST is set)
#   /etc/oauth2-proxy-traces/client-secret  0600 root:root   NOT generated: from Pocket-ID for the traces OIDC client
#   /etc/oauth2-proxy-harness/cookie-secret 0600 root:root   ditto; the web harness oauth2-proxy instance (opt-in:
#                                                         only when SPARK_HARNESS_HOST is set)
#   /etc/oauth2-proxy-harness/client-secret 0600 root:root   NOT generated: from Pocket-ID for the harness OIDC client
#   /etc/oauth2-proxy-wisp/cookie-secret    0600 root:root   ditto; the WISP oauth2-proxy instance (opt-in:
#                                                         only when SPARK_WISP_HOST is set)
#   /etc/oauth2-proxy-wisp/client-secret    0600 root:root   NOT generated: from Pocket-ID for the WISP OIDC client
#   /etc/nginx-secrets/harness-edge-auth.conf 0600 root:root NOT generated: the web harness's shared edge secret, as
#                                                         one nginx proxy_set_header line. The value is generated
#                                                         on Walter (/srv/harness/secrets/app/edge-auth) and stored
#                                                         here by covenant/deploy.sh --set-edge-auth (stdin, a pipe)
#   /etc/wireguard/privatekey            0600 root:root   wg genkey
#   /etc/wireguard/publickey             0644 root:root   wg pubkey < privatekey (not secret; give it to the backend)

_cov_root=${DESTDIR:-}
_cov_dry=${DRY_RUN:-0}
# Digest gate: opt-in. covenant/deploy.sh exports SPARK_DIGEST_HOST from site.env; a standalone
# `gen-secrets.sh covenant` reads it from the site env gen-secrets resolved (GS_SITE_ENV), else
# <repo>/site.env when this file is sourced directly (value only, nothing else is kept).
_cov_digest=${SPARK_DIGEST_HOST:-}
_cov_env=${GS_SITE_ENV:-${REPO:+$REPO/site.env}}
if [[ -z $_cov_digest && -n $_cov_env && -r $_cov_env ]]; then
  # shellcheck disable=SC1090
  _cov_digest=$(set +u; . "$_cov_env" >/dev/null 2>&1; printf '%s' "${SPARK_DIGEST_HOST:-}")
fi
# Traces gate: opt-in, resolved the same way.
_cov_traces=${SPARK_TRACES_HOST:-}
if [[ -z $_cov_traces && -n $_cov_env && -r $_cov_env ]]; then
  # shellcheck disable=SC1090
  _cov_traces=$(set +u; . "$_cov_env" >/dev/null 2>&1; printf '%s' "${SPARK_TRACES_HOST:-}")
fi
# Web harness gate: opt-in, resolved the same way.
_cov_harness=${SPARK_HARNESS_HOST:-}
if [[ -z $_cov_harness && -n $_cov_env && -r $_cov_env ]]; then
  # shellcheck disable=SC1090
  _cov_harness=$(set +u; . "$_cov_env" >/dev/null 2>&1; printf '%s' "${SPARK_HARNESS_HOST:-}")
fi
# WISP gate: opt-in, resolved the same way.
_cov_wisp=${SPARK_WISP_HOST:-}
if [[ -z $_cov_wisp && -n $_cov_env && -r $_cov_env ]]; then
  # shellcheck disable=SC1090
  _cov_wisp=$(set +u; . "$_cov_env" >/dev/null 2>&1; printf '%s' "${SPARK_WISP_HOST:-}")
fi

_cov_note() { printf 'secrets[covenant]: %s\n' "$*" >&2; }

# _cov_put PATH MODE GENERATOR...   - create PATH from GENERATOR's stdout if absent
_cov_put() {
  local rel=$1 path=$_cov_root$1 mode=$2; shift 2
  if [[ -s $path ]]; then _cov_note "keep    $rel (exists)"; return 0; fi
  if [[ $_cov_dry == 1 ]]; then _cov_note "would create $rel (mode $mode)"; return 0; fi
  install -d -m 0755 "$(dirname "$path")"
  local tmp; tmp=$(mktemp "$(dirname "$path")/.new.XXXXXX")
  chmod "$mode" "$tmp"
  if ! "$@" >"$tmp" || [[ ! -s $tmp ]]; then rm -f "$tmp"; _cov_note "FAILED  $rel"; return 1; fi
  mv -n "$tmp" "$path"; rm -f "$tmp"
  _cov_note "created $rel (mode $mode)"
}

_cov_cookie_secret() { openssl rand -base64 32 | tr -- '+/' '-_' | tr -d '\n'; }

_cov_wg_genkey() {
  if command -v wg >/dev/null 2>&1; then wg genkey
  elif [[ -n $_cov_root ]]; then head -c 32 /dev/urandom | base64   # staging only: placeholder-quality key
  else _cov_note "wg not installed (apt-get install wireguard-tools)"; return 1; fi
}
_cov_wg_pubkey() {
  if command -v wg >/dev/null 2>&1; then wg pubkey <"$_cov_root/etc/wireguard/privatekey"
  else echo "STAGING-NO-WG-TOOLS"; fi
}

# directories (mode matters: /etc/oauth2-proxy is root:oauth2-proxy 0750 once the user exists)
if [[ $_cov_dry != 1 ]]; then
  install -d -m 0700 "$_cov_root/etc/wireguard"
  install -d -m 0750 "$_cov_root/etc/oauth2-proxy"
  [[ -n $_cov_digest ]] && install -d -m 0750 "$_cov_root/etc/oauth2-proxy-digest"
  [[ -n $_cov_traces ]] && install -d -m 0750 "$_cov_root/etc/oauth2-proxy-traces"
  [[ -n $_cov_harness ]] && install -d -m 0750 "$_cov_root/etc/oauth2-proxy-harness"
  [[ -n $_cov_wisp ]] && install -d -m 0750 "$_cov_root/etc/oauth2-proxy-wisp"
fi

_cov_put /etc/oauth2-proxy/cookie-secret 0600 _cov_cookie_secret
[[ -n $_cov_digest ]] && _cov_put /etc/oauth2-proxy-digest/cookie-secret 0600 _cov_cookie_secret
[[ -n $_cov_traces ]] && _cov_put /etc/oauth2-proxy-traces/cookie-secret 0600 _cov_cookie_secret
[[ -n $_cov_harness ]] && _cov_put /etc/oauth2-proxy-harness/cookie-secret 0600 _cov_cookie_secret
[[ -n $_cov_wisp ]] && _cov_put /etc/oauth2-proxy-wisp/cookie-secret 0600 _cov_cookie_secret
_cov_put /etc/wireguard/privatekey       0600 _cov_wg_genkey
_cov_put /etc/wireguard/publickey        0644 _cov_wg_pubkey

if [[ -s $_cov_root/etc/oauth2-proxy/client-secret ]]; then
  _cov_note "keep    /etc/oauth2-proxy/client-secret (exists)"
else
  _cov_note "MISSING /etc/oauth2-proxy/client-secret - create the Pocket-ID OIDC client, then run"
  _cov_note "        sudo covenant/deploy.sh --set-client-secret   (reads it from stdin without echo, no trailing newline)"
  _cov_note "        oauth2-proxy stays stopped until it exists."
fi

if [[ -z $_cov_digest ]]; then :
elif [[ -s $_cov_root/etc/oauth2-proxy-digest/client-secret ]]; then
  _cov_note "keep    /etc/oauth2-proxy-digest/client-secret (exists)"
else
  _cov_note "MISSING /etc/oauth2-proxy-digest/client-secret - create the digest Pocket-ID OIDC client, then run"
  _cov_note "        sudo covenant/deploy.sh --set-client-secret --instance digest"
  _cov_note "        oauth2-proxy-digest stays stopped until it exists."
fi

if [[ -z $_cov_traces ]]; then :
elif [[ -s $_cov_root/etc/oauth2-proxy-traces/client-secret ]]; then
  _cov_note "keep    /etc/oauth2-proxy-traces/client-secret (exists)"
else
  _cov_note "MISSING /etc/oauth2-proxy-traces/client-secret - create the traces Pocket-ID OIDC client, then run"
  _cov_note "        sudo covenant/deploy.sh --set-client-secret --instance traces"
  _cov_note "        oauth2-proxy-traces stays stopped until it exists."
fi

if [[ -z $_cov_harness ]]; then :
elif [[ -s $_cov_root/etc/oauth2-proxy-harness/client-secret ]]; then
  _cov_note "keep    /etc/oauth2-proxy-harness/client-secret (exists)"
else
  _cov_note "MISSING /etc/oauth2-proxy-harness/client-secret - create the harness Pocket-ID OIDC client, then run"
  _cov_note "        sudo covenant/deploy.sh --set-client-secret --instance harness"
  _cov_note "        oauth2-proxy-harness stays stopped until it exists."
fi
if [[ -z $_cov_harness ]]; then :
elif [[ -e $_cov_root/etc/nginx-secrets/harness-edge-auth.conf ]]; then
  _cov_note "keep    /etc/nginx-secrets/harness-edge-auth.conf (exists)"
else
  _cov_note "MISSING /etc/nginx-secrets/harness-edge-auth.conf - the shared secret Walter generated. Pipe it into"
  _cov_note "        sudo covenant/deploy.sh --set-edge-auth   (docs/runbooks/harness-deploy.md; never type or paste it)"
  _cov_note "        80-harness stays on its ACME stub until it exists."
fi

if [[ -z $_cov_wisp ]]; then :
elif [[ -s $_cov_root/etc/oauth2-proxy-wisp/client-secret ]]; then
  _cov_note "keep    /etc/oauth2-proxy-wisp/client-secret (exists)"
else
  _cov_note "MISSING /etc/oauth2-proxy-wisp/client-secret - create the WISP Pocket-ID OIDC client, then run"
  _cov_note "        sudo covenant/deploy.sh --set-client-secret --instance wisp"
  _cov_note "        oauth2-proxy-wisp stays stopped until it exists."
fi

unset -f _cov_note _cov_put _cov_cookie_secret _cov_wg_genkey _cov_wg_pubkey
unset _cov_root _cov_dry _cov_digest _cov_traces _cov_harness _cov_wisp _cov_env
