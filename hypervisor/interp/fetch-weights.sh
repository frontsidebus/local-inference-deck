#!/usr/bin/env bash
# fetch-weights.sh -- download the safetensors weights and SAE files the interp container reads.
# Run as the operator (the owner of the hf directory), not root:
#   ./fetch-weights.sh            # all files
#   ./fetch-weights.sh --list     # what it would fetch, and the space it needs
#   ./fetch-weights.sh --pins     # print the list with the sha256 of every file on disk (to fill in a "-" pin)
#   ./fetch-weights.sh --check-hub  # compare every file on disk with the Hub's own record of its pinned commit
# Resumable (curl -C -). Each file is pinned to a repo commit and checked by size and sha256.
# A sha256 of "-" is a pin not recorded yet (a new gated repo, before its first fetch): the file is still
# fetched from the pinned commit and checked by size, and the run ends with exit 3 and the line to record.
# The committed list has none. See README.md, "Weights".
#
# The Gemma model repos are gated: accept the licence on each model page with your Hugging Face account, then give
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
# google/gemma-3-12b-it: the 12B chat model, 24.4 GB at bfloat16, for both cards together (it does not fit one).
# gemma-scope-2-12b-it: one residual-stream SAE trained on that chat model (layer 24 of 48, 65k features).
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
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|added_tokens.json|35|50b2f405ba56a26d4913fd772089992252d7f942123cc0a034d96424221ba946
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|chat_template.json|1615|fe16baf728db49457cde32802cd7efc0ac8a7a9877dbe22fe3322b2d9dc6ccd9
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|config.json|916|39172c4124d3470341bbbb25f2926fd97edf68f0fe3a9fa4cde6acb9b7ed2cc6
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|generation_config.json|215|fd9324becc53c4be610db39e13a613006f09fd6ef71a95fb6320dc33157490a3
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model-00001-of-00005.safetensors|4979902192|4847447e92599833e8dbaa3067cd201c3bb5c052efa91f11ba891e43234f7832
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model-00002-of-00005.safetensors|4931296592|891bd54eed03cba9ee1e705533a02a8217fcc29f356e4a1f53e5fd0d178883ad
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model-00003-of-00005.safetensors|4931296656|7cee411d9d57324e50ce064a192cc5a858276d508611b12fc599e0c9767112e0
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model-00004-of-00005.safetensors|4931296656|8bc75a29a730c9e743cad013feda3b0991a913fafe787c58a1c6e20afad97723
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model-00005-of-00005.safetensors|4601000928|ed14bd4908c98fed9f61e8cd410167e0846de9abd78e0452ab092072e5d9252d
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|model.safetensors.index.json|108605|788cc42a1a92835df62d9a3791f47105f63504c7c404637a73288e9b11bc7b82
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|preprocessor_config.json|570|f688d6bb20c5017601c4011de7ca656da8485b540b05013efdaf986c0fcc918d
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|processor_config.json|70|3ffd5f11778dc73e2b69b3c00535e4121e1badf7018136263cd17b5b34fbaa53
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|special_tokens_map.json|662|2f7b0adf4fb469770bb1490e3e35df87b1dc578246c5e7e6fc76ecf33213a397
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|tokenizer.json|33384568|4667f2089529e8e7657cfb6d1c19910ae71ff5f28aa7ab2ff2763330affad795
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|tokenizer.model|4689074|1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c
google/gemma-3-12b-it@96b6f1eccf38110c56df3a15bffe176da04bfd80|tokenizer_config.json|1156999|bfe25c2735e395407beb78456ea9a6984a1f00d8c16fa04a8b75f2a614cf53e1
google/gemma-scope-2-12b-it@4c419f1ba0be8b7754d4151d4f26c23b92a9029e|resid_post/layer_24_width_65k_l0_medium/config.json|248|928d7a50db32e7ad21831dede2c062ba5b32f3f4a439b265a17b6c5313838b85
google/gemma-scope-2-12b-it@4c419f1ba0be8b7754d4151d4f26c23b92a9029e|resid_post/layer_24_width_65k_l0_medium/params.safetensors|2013805952|de69d5a13d68085e4ee00d6675e98a97f16428623f80d6cc637b0dbdb0b59f5f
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

# The token, when there is one, goes to curl in a header file that only this user can read.
TOK=${HF_TOKEN:-}
[[ -z $TOK && -r ~/.cache/huggingface/token ]] && TOK=$(cat ~/.cache/huggingface/token)
HDR=$(mktemp); trap 'rm -f "$HDR"' EXIT
[[ -z $TOK ]] || printf 'Authorization: Bearer %s\n' "$TOK" >"$HDR"
unset TOK

# check_hub: ask the Hub what each pinned commit holds (paths-info: the sha256 of an LFS file, the git blob id of
# any other file) and compare the files on disk with that. It is a second source next to the pins in this
# script, which for a gated repo were first recorded from a download. The Hub masks a gated repo's sha256
# values for a caller without access, so this needs the token.
check_hub() {
    local repo rc=0 name rev info
    while read -r repo; do
        name=${repo%@*} rev=${repo#*@}
        info=$(rows | awk -F'|' -v r="$repo" '$1 == r {print $2}' | python3 -I -c '
import json, sys
print(json.dumps({"paths": [line.rstrip("\n") for line in sys.stdin]}))' \
            | curl -fsS -m 60 -H @"$HDR" -H 'Content-Type: application/json' -d @- "$HUB/api/models/$name/paths-info/$rev") \
            || { echo "FAIL (no answer from the Hub; a gated repo needs HF_TOKEN and an accepted licence) $name" >&2; rc=1; continue; }
        while IFS='|' read -r file kind want; do
            out=$(out_of "$repo" "$file")
            if [[ ! -f $out ]]; then echo "FAIL (not on disk) $name $file" >&2; rc=1; continue; fi
            case $kind in
                sha256) have=$(sha256sum "$out" | cut -d' ' -f1) ;;
                git) have=$(git hash-object "$out") ;;
                masked) echo "FAIL (the Hub hides this hash: no token, or no access to $name) $file" >&2; rc=1; continue ;;
                *) echo "FAIL (the Hub has no such file at $rev) $name $file" >&2; rc=1; continue ;;
            esac
            if [[ $have == "$want" ]]; then echo "OK ($kind) $name $file"; else echo "FAIL ($kind differs from the Hub) $out" >&2; rc=1; fi
        done < <(FILES=$(rows | awk -F'|' -v r="$repo" '$1 == r {print $2}') python3 -I -c '
import json, os, re, sys
got = {e["path"]: e for e in json.load(sys.stdin)}
for path in os.environ["FILES"].splitlines():
    e = got.get(path)
    if e is None: print(f"{path}|missing|"); continue
    oid = (e.get("lfs") or {}).get("oid")
    if oid is None: print(path + "|git|" + e["oid"])
    elif re.fullmatch("[0-9a-f]{64}", oid): print(f"{path}|sha256|{oid}")
    else: print(f"{path}|masked|")' <<<"$info")
    done < <(rows | cut -d'|' -f1 | sort -u)
    return "$rc"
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
    --check-hub) check_hub; exit ;;
    "") ;;
    *) sed -n '2,18p' "$0"; exit 2 ;;
esac
[[ $EUID -ne 0 ]] || { echo "run as the owner of $DEST, not root" >&2; exit 1; }
[[ -d $DEST && -w $DEST ]] || { echo "$DEST missing or not writable (sudo ./interp-setup.sh --apply dirs)" >&2; exit 1; }

need=$(missing_bytes)
free=$(( $(df --output=avail -B1 "$DEST" | tail -1) ))
((free >= need + MARGIN)) || {
    echo "not enough space on $(df --output=target "$DEST" | tail -1): $((need / 1000000000)) GB to download plus a 5 GB margin, $((free / 1000000000)) GB free" >&2
    exit 1
}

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
            [[ $name != google/gemma-[0-9]-* ]] || echo "  $name is gated: accept its licence at $HUB/$name and set HF_TOKEN (or run: hf auth login)" >&2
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
