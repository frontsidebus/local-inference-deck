#!/usr/bin/env bash
# fetch-models.sh -- download the GGUF files the host inference container's llama-swap.yaml expects.
# Run as the operator (the owner of the models directory), not root:
#   ./fetch-models.sh            # all files
#   ./fetch-models.sh --list     # what it would fetch, and the space it needs
# Resumable (curl -C -). Each file is pinned to a repo commit and checked by size and sha256.
# Site key: INFERENCE_MODELS_DIR (default /data/inference); files land in its gguf/ subdirectory.
set -euo pipefail
umask 022   # 0644 / 0755: the container maps its own uid range (security.idmap.isolated) and needs world-read

SITE=${SITE_ENV:-$HOME/.config/deck/site.env}
site() { local v=''; [[ -r $SITE ]] && v=$(sed -n "s/^$1=//p" "$SITE" | tail -1 | sed -E 's/[[:space:]]+#.*$//' | tr -d '"'"'"); printf '%s' "${v:-${2:-}}"; }
DEST=$(site INFERENCE_MODELS_DIR /data/inference)/gguf
MARGIN=$((5 * 1024 * 1024 * 1024))   # kept free on the filesystem after the download

# HF repo@commit | file (path in the repo) | dest subdir | bytes | sha256
MODELS='
unsloth/Qwen4-35B-A3B-GGUF@85a51187d937d87d799be9a10fa30732ee31432c|UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf|qwen4-35b-a3b|20516282464|513d029c8c267ee07c9d6742dd9958629bb73d4046604524ce3a6734b813120c
unsloth/Qwen4-35B-A3B-GGUF@85a51187d937d87d799be9a10fa30732ee31432c|UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf|qwen4-35b-a3b|11520258240|419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4
'

rows() { printf '%s\n' "$MODELS" | sed '/^$/d'; }
# bytes still to download: a present file with the right size counts as done, a partial one for what is missing
missing_bytes() {
    local total=0 repo file dir size sha out have
    while IFS='|' read -r repo file dir size sha; do
        out=$DEST/$dir/$(basename "$file"); have=0
        [[ -f $out ]] && have=$(stat -c %s "$out")
        ((have >= size)) || total=$((total + size - have))
    done < <(rows)
    echo "$total"
}

if [[ ${1:-} == --list ]]; then
    rows | awk -F'|' '{printf "%-10s %6.1f GB  %s\n", $3, $4 / 1e9, $2}'
    echo "to download: $(( $(missing_bytes) / 1000000000 )) GB into $DEST"
    exit 0
fi
[[ $EUID -ne 0 ]] || { echo "run as the models owner, not root" >&2; exit 1; }
[[ -d $DEST && -w $DEST ]] || { echo "$DEST missing or not writable (sudo inference-setup.sh --apply models)" >&2; exit 1; }

need=$(missing_bytes)
free=$(( $(df --output=avail -B1 "$DEST" | tail -1) ))
((free >= need + MARGIN)) || {
    echo "not enough space on $(df --output=target "$DEST" | tail -1): $((need / 1000000000)) GB to download plus a 5 GB margin, $((free / 1000000000)) GB free" >&2
    exit 1
}

TOK=${HF_TOKEN:-}
[[ -z $TOK && -r ~/.cache/huggingface/token ]] && TOK=$(cat ~/.cache/huggingface/token)
AUTH=()
[[ -n $TOK ]] && AUTH=(-H "Authorization: Bearer $TOK")

rc=0
while IFS='|' read -r repo file dir size sha; do
    rev=${repo#*@}; repo=${repo%@*}
    mkdir -p "$DEST/$dir"; out=$DEST/$dir/$(basename "$file")
    if [[ ! -f $out || $(stat -c %s "$out") != "$size" ]]; then
        echo "fetching $out ($((size / 1000000000)) GB)"
        curl -fL --retry 5 --retry-delay 10 -C - "${AUTH[@]}" -o "$out" -S -# "https://huggingface.co/$repo/resolve/$rev/$file" \
            || { echo "FAIL (download) $out" >&2; rc=1; continue; }
    fi
    if [[ $(stat -c %s "$out") != "$size" ]]; then echo "FAIL (size) $out" >&2; rc=1; continue; fi
    echo "checking sha256 of $out"
    if echo "$sha  $out" | sha256sum -c --quiet; then echo "OK $out"; else echo "FAIL (sha256) $out: delete it and run again" >&2; rc=1; fi
done < <(rows)
exit $rc
