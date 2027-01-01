#!/usr/bin/env bash
# Installs the weekly update window on the hypervisor. A plan by default; --apply changes things. Undo: --remove.
#   sudo ./maintenance-setup.sh [--apply|--remove]
# Installs root-owned copies, so a user process can't change what root runs.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=plan
case ${1:-} in '') ;; --apply) MODE=apply ;; --remove) MODE=remove ;; *) sed -n '2,4p' "$0"; exit 2 ;; esac
die() { echo "!! $*" >&2; exit 1; }
run() { echo "  $*"; [[ $MODE == plan ]] || "$@"; }
OWNER=${SUDO_USER:-$(id -un)}
[[ $OWNER != root ]] || die "run it with sudo from your account"
[[ $MODE == plan || $EUID == 0 ]] || die "--$MODE needs sudo"
as_owner() { if ((EUID == 0)); then sudo -H -u "$OWNER" "$@"; else "$@"; fi; }

if [[ $MODE == remove ]]; then
  run systemctl disable --now spark-window.timer
  run systemctl --global disable spark-window-remind.timer
  run rm -f /etc/systemd/system/spark-window.{service,timer} /etc/systemd/user/spark-window-remind.{service,timer} \
      /usr/local/sbin/spark-window /etc/spark-window.json
  run systemctl daemon-reload
  [[ -e /etc/systemd/system/host-backup-walter.timer ]] && run systemctl enable --now host-backup-walter.timer
  exit 0
fi

HOME_DIR=$(getent passwd "$OWNER" | cut -d: -f6)
for f in /usr/local/sbin/host-backup /usr/local/sbin/host-patch; do [[ -x $f ]] || die "$f is missing"; done
for k in BACKEND_SSH_USER BACKEND_LAN_IP WALTER_DOMAIN; do
  grep -q "^$k=." "$HOME_DIR/.config/deck/site.env" || die "$k is missing in $HOME_DIR/.config/deck/site.env"
done
for c in git gh notify-send virsh; do command -v "$c" >/dev/null || die "$c is not installed"; done
URL=$(as_owner git -C "$HERE" remote get-url origin | sed -E 's#^git@github.com:#https://github.com/#')
[[ $URL == https://github.com/* ]] || die "origin is not on GitHub: $URL"

echo "== update window on this machine ($MODE), for $OWNER"
run install -m 0755 -o root -g root "$HERE/spark-window" /usr/local/sbin/spark-window
run install -d -m 0755 /var/lib/spark-window /etc/systemd/user
for u in spark-window.service spark-window.timer; do run install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/system/$u"; done
for u in spark-window-remind.service spark-window-remind.timer; do run install -m 0644 -o root -g root "$HERE/$u" "/etc/systemd/user/$u"; done
echo "  write /etc/spark-window.json (owner, repo)"
if [[ $MODE == apply ]]; then
  printf '{"owner": "%s", "repo": "%s"}\n' "$OWNER" "$URL" >/etc/spark-window.json; chmod 0644 /etc/spark-window.json
fi
run systemctl daemon-reload
# the window makes the full copy itself, right before the update, so the Sunday one goes
[[ -e /etc/systemd/system/host-backup-walter.timer ]] && run systemctl disable --now host-backup-walter.timer
run systemctl enable --now spark-window.timer
run systemctl --global enable spark-window-remind.timer
if [[ $MODE == apply ]]; then
  sudo -u "$OWNER" XDG_RUNTIME_DIR="/run/user/$(id -u "$OWNER")" sh -c \
    'systemctl --user daemon-reload && systemctl --user start spark-window-remind.timer' || echo "  (reminders start at the next login)"
  systemctl list-timers spark-window.timer --no-pager
else echo; echo "nothing was changed. To install: sudo $0 --apply"; fi
