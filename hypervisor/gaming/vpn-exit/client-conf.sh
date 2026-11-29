#!/usr/bin/env bash
# The hypervisor's end of the gaming VM's VPN exit (see README.md next to this file).
#
#   client-conf.sh key KEYFILE
#       makes the client's private key in KEYFILE (mode 600) unless it exists, and prints its public key
#       (for terraform.tfvars: client_public_key)
#   client-conf.sh conf KEYFILE ENDPOINT SERVER_PUBLIC_KEY OUTFILE
#       writes the WireGuard client config that GAMING_VPN_CONF names to OUTFILE (mode 600)
#   client-conf.sh allow "ALLOW_SETTINGS" OUTFILE   (stdin: ACCESS_KEY_ID SECRET_ACCESS_KEY)
#       writes gaming-vpn-allow's config, the file GAMING_VPN_ALLOW_CONF names, to OUTFILE (mode 600);
#       ALLOW_SETTINGS is Terraform's output allow_settings
#
# Needs only openssl (no wireguard-tools). The private key is never printed.
set -euo pipefail
umask 077
DNS=${VPN_EXIT_DNS:-9.9.9.9}   # the resolver the guest's DNS is sent to; it sees the exit's address, not yours
KEYRX='^[A-Za-z0-9+/]{43}=$'
die() { echo "client-conf: $*" >&2; exit 1; }

# A WireGuard key is a raw 32-byte X25519 key in base64; openssl wraps the same bytes in DER.
pubkey() {   # KEYFILE -> public key
    local priv
    priv=$(<"$1"); [[ $priv =~ $KEYRX ]] || die "$1 does not hold a WireGuard key"
    { printf '\x30\x2e\x02\x01\x00\x30\x05\x06\x03\x2b\x65\x6e\x04\x22\x04\x20'; base64 -d <<<"$priv"; } \
        | openssl pkey -inform DER -pubout -outform DER | tail -c 32 | base64
}

case ${1:-} in
    key)
        f=${2:?usage: client-conf.sh key KEYFILE}
        if [[ ! -e $f ]]; then
            openssl genpkey -algorithm X25519 -outform DER | tail -c 32 | base64 >"$f"
            echo "client-conf: wrote a new private key to $f" >&2
        fi
        pubkey "$f" ;;
    conf)
        (($# == 5)) || die "usage: client-conf.sh conf KEYFILE ENDPOINT SERVER_PUBLIC_KEY OUTFILE"
        f=$2 ep=$3 spk=$4 out=$5
        [[ $ep =~ ^[A-Za-z0-9.-]+:[0-9]{1,5}$ ]] || die "ENDPOINT must be host:port"
        [[ $spk =~ $KEYRX ]] || die "SERVER_PUBLIC_KEY is not a WireGuard key"
        [[ $DNS =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "VPN_EXIT_DNS must be an IPv4 address"
        pubkey "$f" >/dev/null
        cat >"$out" <<CONF
[Interface]
PrivateKey = $(<"$f")
Address = 10.99.0.2/32
DNS = $DNS

[Peer]
PublicKey = $spk
Endpoint = $ep
AllowedIPs = 0.0.0.0/0
CONF
        chmod 600 "$out"
        echo "client-conf: wrote $out (mode 600)" >&2 ;;
    allow)
        (($# == 3)) || die 'usage: client-conf.sh allow "ALLOW_SETTINGS" OUTFILE  (stdin: ACCESS_KEY_ID SECRET_ACCESS_KEY)'
        out=$3
        [[ $2 =~ ^region=[a-z0-9-]+\ group_id=sg-[0-9a-f]+\ rule_id=sgr-[0-9a-f]+\ port=[0-9]+$ ]] \
            || die "ALLOW_SETTINGS must be Terraform's output allow_settings"
        read -r kid secret || die "stdin must be: ACCESS_KEY_ID SECRET_ACCESS_KEY"
        [[ $kid =~ ^[A-Z0-9]{16,128}$ && $secret =~ ^[A-Za-z0-9/+=]{40,128}$ ]] || die "stdin does not hold an access key"
        { tr ' ' '\n' <<<"$2"; printf 'access_key_id=%s\nsecret_access_key=%s\n' "$kid" "$secret"; } >"$out"
        chmod 600 "$out"
        echo "client-conf: wrote $out (mode 600)" >&2 ;;
    *) sed -n '2,13p' "$0"; exit 2 ;;
esac
