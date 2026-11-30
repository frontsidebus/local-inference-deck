#!/usr/bin/env bash
# Moves the two files made by client-conf.sh and allow-key.sh from the operator's ~/.config/deck/ to
# /etc/wireguard/ (root 0600), where GAMING_VPN_CONF and GAMING_VPN_ALLOW_CONF name them, and shreds the
# operator's copies (README.md, Deploy).
#
#   sudo ./install-confs.sh
set -euo pipefail
[[ $EUID -eq 0 && -n ${SUDO_USER:-} && $SUDO_USER != root ]] || { echo "run with sudo from your own account" >&2; exit 2; }
src=$(getent passwd "$SUDO_USER" | cut -d: -f6)/.config/deck
install -d -o root -g root -m 700 /etc/wireguard
n=0
for f in gaming-exit.conf gaming-exit-allow.conf; do
    if [[ -f $src/$f ]]; then
        install -o root -g root -m 600 "$src/$f" "/etc/wireguard/$f"
        shred -u "$src/$f"
        echo "install-confs: /etc/wireguard/$f installed (600 root); $src/$f shredded"; n=$((n + 1))
    elif [[ -f /etc/wireguard/$f ]]; then echo "install-confs: /etc/wireguard/$f is already there (no new copy in $src)"
    else echo "install-confs: $f not found in $src or /etc/wireguard" >&2; fi
done
((n)) || exit 1
echo "install-confs: now set in site.env:"
echo "  GAMING_VPN_CONF=/etc/wireguard/gaming-exit.conf"
[[ ! -f /etc/wireguard/gaming-exit-allow.conf ]] || echo "  GAMING_VPN_ALLOW_CONF=/etc/wireguard/gaming-exit-allow.conf"
