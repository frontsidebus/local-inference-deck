#!/usr/bin/env bash
# Makes (or replaces) the access key of the exit's allow user and writes gaming-vpn-allow's config, the
# file GAMING_VPN_ALLOW_CONF names (see README.md, Allow list and Deploy step 6).
#
#   ./allow-key.sh [OUTFILE]      default OUTFILE: ~/.config/deck/gaming-exit-allow.conf (mode 600)
#
# Run it in this directory, after terraform apply, with your own AWS login. A user may hold two access
# keys: keys it already has are listed and, after a question, deleted first (the new key replaces them).
# The secret is printed nowhere; it goes straight into OUTFILE.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
out=${1:-$HOME/.config/deck/gaming-exit-allow.conf}
die() { echo "allow-key: $*" >&2; exit 1; }

user=$(terraform output -raw allow_user) || die "no Terraform output allow_user: run terraform apply first"
settings=$(terraform output -raw allow_settings)
[[ $user =~ ^[A-Za-z0-9+=,.@_-]{1,64}$ ]] || die "unexpected user name from Terraform"

old=$(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text)
if [[ -n $old && $old != None ]]; then
    echo "allow-key: $user already has these access keys:"
    for k in $old; do
        used=$(aws iam get-access-key-last-used --access-key-id "$k" --query 'AccessKeyLastUsed.LastUsedDate' --output text)
        echo "  ...${k: -4}   last used: ${used/None/never}"
    done
    read -r -p "allow-key: delete them and make a new one? [y/N] " r
    [[ $r == [yY]* ]] || die "nothing changed"
    for k in $old; do aws iam delete-access-key --user-name "$user" --access-key-id "$k"; done
fi

install -d -m 700 "$(dirname "$out")"
aws iam create-access-key --user-name "$user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text \
    | ./client-conf.sh allow "$settings" "$out"
echo "allow-key: done. Next: sudo ./install-confs.sh"
