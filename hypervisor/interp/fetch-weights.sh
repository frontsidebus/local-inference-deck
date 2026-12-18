#!/usr/bin/env bash
# fetch-weights.sh -- download the safetensors weights and SAE files the interp container reads.
# Run as the operator (the owner of the hf directory), not root:
#   ./fetch-weights.sh            # all files
#   ./fetch-weights.sh --list     # what it would fetch, and the space it needs
#   ./fetch-weights.sh --pins     # print the list with the sha256 of every file on disk (to fill in a "-" pin)
# Resumable (curl -C -). Each file is pinned to a repo commit and checked by size and sha256.
# A sha256 of "-" is a pin not recorded yet (a new gated repo, before its first fetch): the file is still
# fetched from the pinned commit and checked by size, and the run ends with exit 3 and the line to record.
# The committed list has none. See README.md, "Weights".
#
# The Gemma repos are gated: accept the licence on each model page with your Hugging Face account, then give
# this script a token (HF_TOKEN, or ~/.cache/huggingface/token as `hf auth login` writes it). The token goes to
# curl in a header file, never on a command line.
#
# Files land in a Hugging Face hub cache layout, so the libraries find them by repo name with HF_HUB_OFFLINE=1:
#   ${INTERP_DIR}/hf/hub/models--ORG--NAME/snapshots/<commit>/<path>   and   .../refs/main
# Site key: INTERP_DIR (default /data/interp).
set -euo pipefail
umask 022   # 0644 / 0755: the container maps its own uid range (security.idmap.isolated) and needs world-read

SITE=${SITE_ENV:-$HOME/.config/deck/site.env}
site() { local v=''; [[ -r $SITE ]] && v=$(sed -n "s/^$1=//p" "$SITE" | tail -1 | sed -E 's/[[:space:]]+#.*$//' | tr -d '"'"'"); printf '%s' "${v:-${2:-}}"; }
DEST=$(site INTERP_DIR /data/interp)/hf
HUB=${HF_ENDPOINT:-https://huggingface.co}
MARGIN=$((5 * 1024 * 1024 * 1024))   # kept free on the filesystem after the download

# HF repo@commit | file (path in the repo) | bytes | sha256 ("-": not recorded yet)
# google/gemma-2-2b-it: the chat model (refusal and steering work). google/gemma-2-2b: the base model the
# Gemma Scope SAEs were trained on. gemma-scope-2b-pt-res: one residual-stream SAE (layer 12, 16k features).
WEIGHTS='
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|config.json|838|eacec6c5ca317a87ed2c46789d9705b9274db5027e7ba59da739bfae23addb55
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|generation_config.json|187|a543a5d299bc2b20c52bd87ed174f561266510b57a392e12b5b5d758d798ce05
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|model-00001-of-00002.safetensors|4988025760|532d792c9178805064170a3ec485b7dedbfccc6fd297b92c31a6091b6c7e41bf
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|model-00002-of-00002.safetensors|240691728|6d6d9ce84db398fb6e0191f91542e5da0a73da2cb695e172a24edc2146dc8d20
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|model.safetensors.index.json|24223|ada0043f3e3b2e5ab2f445cad9c0fbbf9d91ad444675e6a82b822591c63abf5a
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|special_tokens_map.json|636|baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|tokenizer.json|17525357|3f289bc05132635a8bc7aca7aa21255efd5e18f3710f43e3cdb96bcd41be4922
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|tokenizer.model|4241003|61a7b147390c64585d6c3543dd6fc636906c9af3865a5548f27f31aee1d4c8e2
google/gemma-2-2b-it@299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8|tokenizer_config.json|46996|cb32b7929c62608d46572e813112b3ad8a841fb98fdd6a4da8559e368a951c89
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|config.json|818|56ee4e528fedfe70b2fabb0704eec9f2ef94461de936928220a3d6e7fac5ef98
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|generation_config.json|168|4c8b8739d9583289c138eb8f412bdd4854b6fed6ba65ba28a323c0721c9a5973
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|model-00001-of-00003.safetensors|4992576136|1425aa066ec77e3eb79aac14a5bdea3ebcec46aa5c96cd40608c5c1fd70d193d
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|model-00002-of-00003.safetensors|4983443424|96c111d3dcdbde9271595e463b5d9f7fc4810ad8b79e736309c0a1833e6c0d35
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|model-00003-of-00003.safetensors|481381384|4e08abc64d1767fdacd2c94da7f2ec4b8c65b25b19a53e87d19dc432901b5f02
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|model.safetensors.index.json|24224|e5c6f26fbe40fc3712f4df57da9b89c58b033714316a4547d052b37f43217e8e
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|special_tokens_map.json|636|baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|tokenizer.json|17525357|3f289bc05132635a8bc7aca7aa21255efd5e18f3710f43e3cdb96bcd41be4922
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|tokenizer.model|4241003|61a7b147390c64585d6c3543dd6fc636906c9af3865a5548f27f31aee1d4c8e2
google/gemma-2-2b@c5ebcd40d208330abc697524c919956e692655cf|tokenizer_config.json|46379|bb8245b8d39a065fdf869ee4fce48db9cc491473eb7ff1b41d321fb4caf540d1
google/gemma-scope-2b-pt-res@fd571b47c1c64851e9b1989792367b9babb4af63|layer_12/width_16k/average_l0_82/params.npz|302131416|afae57c7fdfe6faace4b97d9fe9a184deb08bda8852a4c40b308cf6c72ed8384
'

rows() { printf '%s\n' "$WEIGHTS" | sed '/^$/d'; }
# out_of REPO@COMMIT FILE: where the file lives in the hub cache layout
out_of() { local repo=${1%@*} rev=${1#*@}; printf '%s/hub/models--%s/snapshots/%s/%s' "$DEST" "${repo//\//--}" "$rev" "$2"; }
# bytes still to download: a present file with the right size counts as done, a partial one for what is missing
missing_bytes() {
    local total=0 repo file size sha out have
    while IFS='|' read -r repo file size sha; do
        out=$(out_of "$repo" "$file"); have=0
        [[ -f $out ]] && have=$(stat -c %s "$out")
        ((have >= size)) || total=$((total + size - have))
    done < <(rows)
    echo "$total"
}

case ${1:-} in
    --list)
        rows | awk -F'|' '{split($1, r, "@"); printf "%-30s %7.2f GB  %s%s\n", r[1], $3 / 1e9, $2, ($4 == "-" ? "   (sha256 not recorded)" : "")}'
        echo "to download: $(awk -v b="$(missing_bytes)" 'BEGIN {printf "%.1f", b / 1e9}') GB into $DEST"
        exit 0 ;;
    --pins)
        while IFS='|' read -r repo file size sha; do
            out=$(out_of "$repo" "$file")
            if [[ -f $out && $(stat -c %s "$out") == "$size" ]]; then sha=$(sha256sum "$out" | cut -d' ' -f1); fi
            printf '%s|%s|%s|%s\n' "$repo" "$file" "$size" "$sha"
        done < <(rows)
        exit 0 ;;
    "") ;;
    *) sed -n '2,17p' "$0"; exit 2 ;;
esac
[[ $EUID -ne 0 ]] || { echo "run as the owner of $DEST, not root" >&2; exit 1; }
[[ -d $DEST && -w $DEST ]] || { echo "$DEST missing or not writable (sudo ./interp-setup.sh --apply dirs)" >&2; exit 1; }

need=$(missing_bytes)
free=$(( $(df --output=avail -B1 "$DEST" | tail -1) ))
((free >= need + MARGIN)) || {
    echo "not enough space on $(df --output=target "$DEST" | tail -1): $((need / 1000000000)) GB to download plus a 5 GB margin, $((free / 1000000000)) GB free" >&2
    exit 1
}

# The token, when there is one, goes to curl in a header file that only this user can read.
TOK=${HF_TOKEN:-}
[[ -z $TOK && -r ~/.cache/huggingface/token ]] && TOK=$(cat ~/.cache/huggingface/token)
HDR=$(mktemp); trap 'rm -f "$HDR"' EXIT
[[ -z $TOK ]] || printf 'Authorization: Bearer %s\n' "$TOK" >"$HDR"
unset TOK

rc=0 unpinned=0
while IFS='|' read -r repo file size sha; do
    out=$(out_of "$repo" "$file"); rev=${repo#*@}; name=${repo%@*}
    mkdir -p "$(dirname "$out")" "$DEST/hub/models--${name//\//--}/refs"
    printf '%s' "$rev" >"$DEST/hub/models--${name//\//--}/refs/main"
    if [[ ! -f $out || $(stat -c %s "$out") != "$size" ]]; then
        echo "fetching $name $file ($(awk -v b="$size" 'BEGIN {printf "%.2f", b / 1e9}') GB)"
        code=0
        curl -fL --retry 5 --retry-delay 10 -C - -H @"$HDR" -o "$out" -S -# "$HUB/$name/resolve/$rev/$file" || code=$?
        if ((code)); then
            echo "FAIL (download, curl exit $code) $name $file" >&2
            [[ $name != google/gemma-2-* ]] || echo "  $name is gated: accept its licence at $HUB/$name and set HF_TOKEN (or run: hf auth login)" >&2
            rc=1; continue
        fi
    fi
    if [[ $(stat -c %s "$out") != "$size" ]]; then echo "FAIL (size) $out" >&2; rc=1; continue; fi
    if [[ $sha == - ]]; then
        echo "OK (size only; sha256 not recorded) $name $file"; unpinned=$((unpinned + 1)); continue
    fi
    if echo "$sha  $out" | sha256sum -c --quiet; then echo "OK $name $file"; else echo "FAIL (sha256) $out: delete it and run again" >&2; rc=1; fi
done < <(rows)
((rc == 0)) || exit "$rc"
if ((unpinned)); then
    echo "$unpinned files have no sha256 recorded. They came from the pinned commits and have the right size." >&2
    echo "Record them: ./fetch-weights.sh --pins prints the list with each file's sha256; paste it over WEIGHTS and commit." >&2
    exit 3
fi
