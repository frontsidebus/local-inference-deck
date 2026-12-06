#!/usr/bin/env bash
# Copies the inference container's llama-swap API key into Walter's /srv/gateway/.env as HOST_INFERENCE_KEY,
# for the optional gateway route host/qwen4 (README.md, "Through the gateway"). Run it as the operator, in
# host mode (the container must be running). It asks for your sudo password on this host; on Walter it uses
# sudo over ssh.
#
#   ./gateway-key.sh            # site values from ~/.config/deck/site.env (or $SITE_ENV): BACKEND_SSH_USER,
#                               # BACKEND_LAN_IP; read, never sourced
#
# The key travels on stdin only: it is never an argument, never printed and never written on this host.
# On Walter the .env is rewritten through a temporary file of mode 600 next to it, replacing an older
# HOST_INFERENCE_KEY line. Deploy Walter afterwards (walter/deploy.sh) so LiteLLM is recreated with it.

set -euo pipefail

CT=inference
SITE=${SITE_ENV:-$HOME/.config/deck/site.env}
die() { printf 'gateway-key: %s\n' "$*" >&2; exit 1; }
[[ -r $SITE ]] || die "cannot read $SITE (set SITE_ENV)"
site() { sed -n "s/^$1=//p" "$SITE" | tail -1 | sed -E 's/[[:space:]]+#.*$//' | tr -d '"'"'"; }
user=$(site BACKEND_SSH_USER) ip=$(site BACKEND_LAN_IP)
[[ $user =~ ^[a-z_][a-z0-9_-]*$ ]] || die "BACKEND_SSH_USER missing or malformed in $SITE"
[[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "BACKEND_LAN_IP must be an IPv4 address in $SITE"

# Runs on Walter as root with the key on stdin.
REMOTE='set -eu; umask 077; f=/srv/gateway/.env
k=$(cat)
case $k in ""|*[!A-Za-z0-9]*) echo "gateway-key: no key arrived, or it is not alphanumeric; nothing changed" >&2; exit 1 ;; esac
[ -f "$f" ] || { echo "gateway-key: no $f on Walter (deploy the gateway first)" >&2; exit 1; }
t=$(mktemp "$f.XXXXXX")
grep -v "^HOST_INFERENCE_KEY=" "$f" >"$t" || true
printf "HOST_INFERENCE_KEY=%s\n" "$k" >>"$t"
chown root:root "$t"; chmod 600 "$t"; mv "$t" "$f"
echo "gateway-key: HOST_INFERENCE_KEY set in $f on Walter"'

sudo incus exec "$CT" -- cat /etc/llama-swap/api-key \
    | ssh "$user@$ip" "sudo /bin/sh -c $(printf '%q' "$REMOTE")" \
    || die "failed (is this host mode, with $CT running?)"
echo "gateway-key: now set HOST_INFERENCE in site.env and deploy Walter"
