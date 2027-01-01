#!/usr/bin/env bash
# Host inference pilot (Phase 3): the root side of hypervisor/inference (see README.md next to this file).
#
#   sudo ./inference-setup.sh                      # plan: show current state, change nothing
#   sudo ./inference-setup.sh --apply              # apply the steps in order, asking before each
#   sudo ./inference-setup.sh --apply helper       # apply only the named steps
#   --yes skips the per-step questions. --site-env FILE: site values (default: the invoking user's
#   ~/.config/deck/site.env; keys GAMING_GPU_PCI, INFERENCE_MODELS_DIR, and BACKEND_LAN_IP, HYPERVISOR_BRIDGE_IP
#   for the gateway step; read, never sourced).
#
# Steps (in this order; `gateway` and `research` are optional and run only when they are named):
#   headless   /etc/modprobe.d: nvidia_drm and nvidia_modeset never load on the host. The host uses the
#              NVIDIA driver for compute only; a DRM device would let the desktop open the card, and an open
#              card cannot be given back to vfio-pci
#   helper     /usr/local/sbin/inference-gpu, /etc/inference-gpu.conf, inference-gpu.service (never enabled)
#              and a polkit rule that lets the libvirt group start and stop that one unit (gpu-mode host);
#              /usr/local/sbin/inference-serving (read-only: the serving identity of the container's models)
#              with a sudoers rule that lets the operator run that one program
#   incus      Incus, current release, from the upstream package repository (pkgs.zabbly.com, key pinned by
#              fingerprint), and a "dir" storage pool. No Incus network is created
#   models     ${INFERENCE_MODELS_DIR}/gguf, owned by the operator (fill it with ./fetch-models.sh)
#   container  the unprivileged container "inference": no network device, isolated id map, GPU1 through the
#              host driver, the models directory read-only, llama-swap and llama-server as native binaries
#              (pinned by sha256), reachable from the host only at 127.0.0.1:18080. A new container comes
#              from the pinned base image (IMAGE_FPR), of which a copy is kept in /var/lib/inference/image.
#              llama.cpp goes to /opt/llama.cpp/<build>-<16 hex of its tree hash>, so a cmd names its bytes
#   gateway    optional: lets Walter's LiteLLM gateway reach the container. nft table inet inference_api_guard
#              (only Walter reaches port 18080 on the bridge address), loaded at boot by
#              inference-api-guard.service and added to the 5-minute nft-guard-check; then a second proxy
#              device on the container, listening on HYPERVISOR_BRIDGE_IP:18080. The guard comes first, and
#              inference-gpu refuses to start the container without it
#   research   optional: research mode's second card (gpu-mode research). /etc/research-gpu.conf names GPU0,
#              the host's other NVIDIA card, and no container; research-gpu.service (never enabled) runs the
#              same inference-gpu helper with it; a polkit rule lets the libvirt group start and stop that
#              one unit. Needs the helper step first
#
# It never touches Walter, the gaming VM, GRUB or the boot-time vfio-pci binding, never binds a GPU and never
# starts the container for use: `gpu-mode host` does that. Run it in AI mode (GPU1 on vfio-pci).
# Files it overwrites are copied to /root/inference-setup-<time>/ first, with a log of the run; each step
# prints its undo.

set -euo pipefail

CT=inference
POOL=default
API_PORT=18080                 # host loopback -> the container's llama-swap
MEM_GIB=32                     # container RAM cap (page cache of the model files is charged to it)
RUN_UID=10010                  # llama-swap's and llama-server's uid and gid inside the container
# The base image, by fingerprint: the images: server's ubuntu/24.04 (amd64, default variant) build that the
# pilot's gates ran on. That server keeps a build for about 3 days, so the step keeps its own copy.
IMAGE_FPR=aebceae7c77268784509011eef38d6cfbc3b3e7fd36302c3514621b57657e219
IMAGE_KEEP=/var/lib/inference/image
HEADLESS=/etc/modprobe.d/inference-nvidia-headless.conf
HELPER=/usr/local/sbin/inference-gpu
HELPER_CONF=/etc/inference-gpu.conf
UNIT=inference-gpu.service
UNIT_FILE=/etc/systemd/system/$UNIT
POLKIT=/etc/polkit-1/rules.d/50-inference-gpu.rules
RES_CONF=/etc/research-gpu.conf
RES_UNIT=research-gpu.service
RES_UNIT_FILE=/etc/systemd/system/$RES_UNIT
RES_POLKIT=/etc/polkit-1/rules.d/50-research-gpu.rules
SERVING=/usr/local/sbin/inference-serving
LIBDIR=/usr/local/lib/inference
SUDOERS=/etc/sudoers.d/inference-serving
GUARD_NFT=/etc/inference-api-guard.nft
GUARD_UNIT=inference-api-guard.service
GUARD_CHECK=/usr/local/sbin/nft-guard-check      # the security script's 5-minute guard check, when installed
ZABBLY_KEY=/etc/apt/keyrings/zabbly.asc
ZABBLY_SRC=/etc/apt/sources.list.d/zabbly-incus-stable.sources
ZABBLY_FPR=4EFC590696CB15B87C73A3AD82CC8797C838DCFD     # pkgs.zabbly.com/key.asc, read 2026-12-04
# Pins. llama.cpp: the first builds with qwen4_moe are b12969 and later (#33626). CUDA 12.8 build: it runs on
# the host's 580 driver; the 13.5 build needs a newer driver branch.
LLAMA_BUILD=b12994
LLAMA_URL=https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_BUILD
LLAMA_TGZ=llama-$LLAMA_BUILD-bin-ubuntu-cuda-12.8-x64.tar.gz
LLAMA_SHA256=259aa6ab7e8afce61b9b3b12f1dd68e5805b317b573e7d50b82e538e15e7b6ba
CUDART_TGZ=cudart-llama-$LLAMA_BUILD-bin-ubuntu-cuda-12.8-x64.tar.gz
CUDART_SHA256=ea63987935015a63f68731095065bce3e09f9424d373ae4461cbb36765c14a28
# The tree hash (treehash.py) of the install directory: the llama.cpp archive's files plus the CUDA runtime's
# libraries. Its first 16 hex digits are in the directory's name, which llama-swap.yaml must match.
LLAMA_TREE_SHA256=1966bee254f9efd970449a16d962888d1620cb97a7c328baaf3f52191456edf7
LLAMA_DIR=$LLAMA_BUILD-${LLAMA_TREE_SHA256:0:16}
# Same llama-swap as Walter (walter/deploy.sh): keep the two in step.
LLAMA_SWAP_VERSION=260
LLAMA_SWAP_URL="https://github.com/mostlygeek/llama-swap/releases/download/v${LLAMA_SWAP_VERSION}/llama-swap_${LLAMA_SWAP_VERSION}_linux_amd64.tar.gz"
LLAMA_SWAP_SHA256=1392a6cdb3fec96845d091254b43ed42768082ed9c511e5708ed4a1d1ba95101   # the extracted binary
HERE=$(dirname "$(readlink -f "$0")")

DEFAULT_STEPS=(headless helper incus models container)
ALL_STEPS=("${DEFAULT_STEPS[@]}" gateway research)        # gateway, research: only when named

APPLY=0 YES=0 STEPS=() SITE=
while (($#)); do
    case $1 in
        --apply) APPLY=1 ;;
        --yes) YES=1 ;;
        --site-env) SITE=${2:?--site-env needs a file}; shift ;;
        -h|--help) sed -n '2,42p' "$0"; exit 0 ;;
        *) [[ " ${ALL_STEPS[*]} " == *" $1 "* ]] || { echo "unknown step: $1" >&2; exit 2; }
           STEPS+=("$1") ;;
    esac
    shift
done
((${#STEPS[@]})) || STEPS=("${DEFAULT_STEPS[@]}")

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 2; }
U=${SUDO_USER:-}
[[ -n $U && $U != root ]] || { echo "run via sudo from your own account (SUDO_USER owns the models directory)" >&2; exit 2; }
UHOME=$(getent passwd "$U" | cut -d: -f6)

SITE=${SITE:-$UHOME/.config/deck/site.env}
[[ -r $SITE ]] || { echo "cannot read $SITE (pass --site-env FILE)" >&2; exit 2; }
site() { local v; v=$(sed -n "s/^$1=//p" "$SITE" | tail -1 | sed -E 's/[[:space:]]+#.*$//' | tr -d '"'"'"); printf '%s' "${v:-${2:-}}"; }
read -ra GPU_PCI <<<"$(site GAMING_GPU_PCI '0000:03:00.0 0000:03:00.1')"   # the card gpu-mode hands around
GPU=${GPU_PCI[0]}
MODELS=$(site INFERENCE_MODELS_DIR /data/inference)
[[ $GPU =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.0$ ]] || { echo "GAMING_GPU_PCI: the first address must be the card's .0 function (got '$GPU')" >&2; exit 2; }
[[ $MODELS =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "INFERENCE_MODELS_DIR must be an absolute path (got '$MODELS')" >&2; exit 2; }

if ((APPLY)); then
    BK=/root/inference-setup-$(date +%Y%m%d-%H%M%S)
    install -d -m 700 "$BK"
    # tee ignores Ctrl-C/hangup so the last lines (and the failure message) still reach the log.
    exec > >(trap '' INT HUP; exec tee -a "$BK/run.log") 2>&1
    TEEPID=$!
fi
WORK=
PROVISIONING=       # the container, while the container step has it running without its GPU
on_exit() {
    local rc=$?
    if [[ -n $PROVISIONING ]]; then
        # A failed run must not leave the container running: the next run would take it for host mode and refuse.
        echo "!! stopping $PROVISIONING: it was left half provisioned and has no GPU device. Fix the cause and run the container step again." >&2
        incus stop "$PROVISIONING" --timeout 60 >/dev/null 2>&1 || incus stop "$PROVISIONING" --force >/dev/null 2>&1 || true
    fi
    ((rc == 0)) || echo "!! stopped (rc=$rc) during step: ${CUR:-none}; later steps were not run" >&2
    [[ -z $WORK ]] || rm -rf "$WORK"
    if [[ -n ${TEEPID:-} ]]; then exec >&- 2>&-; wait "$TEEPID" 2>/dev/null || true; fi
}
trap on_exit EXIT

hdr()  { printf '\n=== %s\n' "$*"; }
ok()   { printf '  ok:   %s\n' "$*"; }
todo() { printf '  todo: %s\n' "$*"; }
note() { printf '  note: %s\n' "$*"; }
die()  { printf '  !! %s\n' "$*" >&2; exit 1; }
run() {
    if ((APPLY)); then printf '  run: '; printf ' %q' "$@"; echo; "$@"
    else printf '  would run:'; printf ' %q' "$@"; echo; fi
}
backup() {
    ((APPLY)) || return 0
    [[ -e $1 ]] || return 0
    install -d -m 700 "$BK/files$(dirname "$1")"
    cp -a "$1" "$BK/files$1"
    printf '  backup: %s -> %s\n' "$1" "$BK/files$1"
}
confirm() {
    ((APPLY)) || return 0
    ((YES)) && return 0
    local r=
    if ! read -r -p "  apply step '$CUR'? [y/N] " r </dev/tty; then
        echo "  !! no terminal to ask on; re-run from a terminal, or add --yes" >&2; exit 2
    fi
    [[ $r == [yY]* ]] || { note "skipped"; return 1; }
}
# put FILE MODE <<content: installs the text on stdin as FILE (root:root) when it differs.
put() {
    local f=$1 mode=$2 new
    new=$(cat)
    if [[ -f $f && $(cat "$f") == "$new" && $(stat -c %a "$f") == "$mode" ]]; then ok "$f is current"; return 0; fi
    if ((APPLY)); then
        backup "$f"
        printf '%s\n' "$new" | install -m "$mode" -o root -g root /dev/stdin "$f"
        ok "wrote $f"
    else todo "write $f (mode $mode)"; fi
}
gpu_driver() { local l; l=$(readlink "/sys/bus/pci/devices/$GPU/driver" 2>/dev/null) || { echo none; return; }; basename "$l"; }
ct_state() { incus list -f csv -c s "^$CT\$" 2>/dev/null | head -1; }
# fetch URL SHA256 OUT: download and check, or die.
fetch() {
    curl -fsSL --retry 3 -o "$3" "$1" || die "download failed: $1"
    echo "$2  $3" | sha256sum -c --quiet || die "sha256 mismatch: $1"
}

# ---------------------------------------------------------------------------------------------
step_headless() {
    hdr "headless: the host loads nvidia and nvidia_uvm only"
    lsmod | grep -E '^nvidia_(drm|modeset) ' >/dev/null && note "nvidia_drm or nvidia_modeset is loaded right now; it goes away at the next reboot"
    confirm || return 0
    put "$HEADLESS" 644 <<'EOF'
# hypervisor/inference (inference-setup.sh): the host uses the NVIDIA driver for compute only.
# Without a DRM device the desktop never opens the card, so it can always be handed back to vfio-pci.
install nvidia_drm /bin/false
install nvidia_modeset /bin/false
EOF
    note "undo: rm $HEADLESS"
}

step_helper() {
    hdr "helper: inference-gpu, its unit and the polkit rule; inference-serving and its sudoers rule"
    local swapcmd=$HERE/../../walter/models/lib/swapcmd.py sudoers
    [[ -r $HERE/inference-gpu && -r $HERE/$UNIT ]] || die "inference-gpu or $UNIT missing next to this script"
    [[ -r $HERE/inference-serving && -r $HERE/treehash.py && -r $swapcmd ]] \
        || die "inference-serving, treehash.py or walter/models/lib/swapcmd.py missing: run this from a full checkout"
    getent group libvirt >/dev/null || die "no group libvirt"
    [[ $U =~ ^[a-z_][a-z0-9_-]*$ ]] || die "user name '$U' does not fit a sudoers rule"
    sudoers="# hypervisor/inference (inference-setup.sh): $U may run inference-serving, and nothing else through this
# rule, as root without a password. It is read-only and takes no path from its arguments. The eval gate reads
# the serving identity of the container's models with it. env_reset and no SETENV: the caller cannot pass
# INFERENCE_* or PYTHON* variables.
Defaults!$SERVING env_reset, !setenv
$U ALL=(root) NOPASSWD: $SERVING"
    printf '%s\n' "$sudoers" | visudo -cqf - || die "the sudoers rule does not pass visudo -c; not installing it"
    confirm || return 0
    put "$HELPER" 755 <"$HERE/inference-gpu"
    put "$HELPER_CONF" 644 <<EOF
# Written by inference-setup.sh (hypervisor/inference). Read by $HELPER, never sourced.
GPU=$GPU
CONTAINER=$CT
EOF
    put "$UNIT_FILE" 644 <"$HERE/$UNIT"
    put "$POLKIT" 644 <<EOF
// hypervisor/inference (inference-setup.sh): gpu-mode runs as the operator, without sudo.
// Members of group libvirt may start and stop $UNIT, and nothing else.
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "$UNIT" &&
        (action.lookup("verb") == "start" || action.lookup("verb") == "stop") &&
        subject.isInGroup("libvirt")) {
        return polkit.Result.YES;
    }
});
EOF
    run systemctl daemon-reload
    note "the unit has no [Install] section: it never starts at boot"
    run install -d -m 755 -o root -g root "$LIBDIR"
    put "$LIBDIR/treehash.py" 644 <"$HERE/treehash.py"
    put "$LIBDIR/swapcmd.py" 644 <"$swapcmd"
    put "$SERVING" 755 <"$HERE/inference-serving"
    put "$SUDOERS" 440 <<<"$sudoers"
    note "then, as $U: sudo -n $SERVING    (the cmd hash per model; add --json for the eval gate's record)"
    note "undo: rm $HELPER $HELPER_CONF $UNIT_FILE $POLKIT $SERVING $SUDOERS; rm -r $LIBDIR; systemctl daemon-reload"
}

# The host's one other NVIDIA display controller (.0 function): GPU0, which Walter has outside research mode.
other_gpu() {
    local d found=()
    for d in "${SYSFS:-/sys}"/bus/pci/devices/*; do
        [[ $(cat "$d/vendor" 2>/dev/null) == 0x10de && $(cat "$d/class" 2>/dev/null) == 0x03* ]] || continue
        [[ $(basename "$d") == "$GPU" ]] || found+=("$(basename "$d")")
    done
    ((${#found[@]} == 1)) || die "expected one NVIDIA card besides $GPU, found ${#found[@]} (${found[*]:-none})"
    printf '%s' "${found[0]}"
}

step_research() {
    hdr "research: GPU0's config, $RES_UNIT and its polkit rule (gpu-mode research)"
    local gpu0
    gpu0=$(other_gpu)
    [[ $gpu0 =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.0$ ]] || die "GPU0's address '$gpu0' is not a .0 function"
    [[ -r $HERE/$RES_UNIT ]] || die "$RES_UNIT missing next to this script"
    grep -q 'no container in \$CONF' "$HELPER" 2>/dev/null \
        || { todo "install the newer inference-gpu first: sudo $0 --apply helper"; ((!APPLY)) || die "$HELPER is missing or cannot run without a container"; }
    getent group libvirt >/dev/null || die "no group libvirt"
    ok "GPU0 is $gpu0 (GPU1 is $GPU)"
    confirm || return 0
    put "$RES_CONF" 644 <<EOF
# Written by inference-setup.sh (hypervisor/inference, step research). Read by $HELPER through
# $RES_UNIT, never sourced. No container: the helper only moves the card.
GPU=$gpu0
CONTAINER=
EOF
    put "$RES_UNIT_FILE" 644 <"$HERE/$RES_UNIT"
    put "$RES_POLKIT" 644 <<EOF
// hypervisor/inference (inference-setup.sh, step research): gpu-mode runs as the operator, without sudo.
// Members of group libvirt may start and stop $RES_UNIT, and nothing else.
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "$RES_UNIT" &&
        (action.lookup("verb") == "start" || action.lookup("verb") == "stop") &&
        subject.isInGroup("libvirt")) {
        return polkit.Result.YES;
    }
});
EOF
    run systemctl daemon-reload
    note "the unit has no [Install] section: it never starts at boot"
    note "undo: rm $RES_CONF $RES_UNIT_FILE $RES_POLKIT; systemctl daemon-reload"
}

step_incus() {
    hdr "incus: current release from pkgs.zabbly.com, storage pool '$POOL'"
    if command -v incus >/dev/null; then ok "incus $(incus version 2>/dev/null | sed -n 's/^Client version: //p') installed"
    else todo "install incus from the upstream repository (Ubuntu 24.04 itself ships 6.0 LTS)"; fi
    confirm || return 0
    if ! command -v incus >/dev/null; then
        if ((APPLY)); then
            WORK=${WORK:-$(mktemp -d)}
            curl -fsSL -o "$WORK/zabbly.asc" https://pkgs.zabbly.com/key.asc || die "could not download the repository key"
            local fpr
            fpr=$(gpg --show-keys --with-colons "$WORK/zabbly.asc" | awk -F: '$1 == "fpr" {print $10; exit}')
            [[ $fpr == "$ZABBLY_FPR" ]] || die "repository key fingerprint is $fpr, expected $ZABBLY_FPR; not installing it"
            install -d -m 755 /etc/apt/keyrings
            install -m 644 "$WORK/zabbly.asc" "$ZABBLY_KEY"
            ok "key $ZABBLY_FPR -> $ZABBLY_KEY"
        else todo "download the repository key, check fingerprint $ZABBLY_FPR, install it as $ZABBLY_KEY"; fi
        put "$ZABBLY_SRC" 644 <<EOF
Enabled: yes
Types: deb
URIs: https://pkgs.zabbly.com/incus/stable
Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")
Components: main
Architectures: $(dpkg --print-architecture)
Signed-By: $ZABBLY_KEY
EOF
        run apt-get update
        run apt-get install -y incus
    fi
    if ((APPLY)); then
        if incus storage show "$POOL" >/dev/null 2>&1; then ok "storage pool $POOL exists"
        else run incus storage create "$POOL" dir; fi
        ok "incus $(incus version | sed -n 's/^Server version: //p') (server)"
    else todo "incus storage create $POOL dir (if missing). No incus network: the container has no NIC"; fi
    note "Incus now updates with the host's apt upgrades: add it to the host update routine"
    note "undo: apt-get purge incus; rm $ZABBLY_SRC $ZABBLY_KEY"
}

step_models() {
    hdr "models: $MODELS/gguf (owner $U, world-readable)"
    local fs free
    if [[ -d $MODELS/gguf ]]; then ok "$MODELS/gguf exists ($(stat -c '%a %U:%G' "$MODELS/gguf"))"; else todo "create $MODELS/gguf"; fi
    fs=$(df --output=target "$(dirname "$MODELS")" | tail -1); free=$(df --output=avail -BG "$(dirname "$MODELS")" | tail -1 | tr -dc 0-9)
    note "$fs has ${free} GiB free; the pilot model needs 32 GB plus a 5 GB margin (./fetch-models.sh --list)"
    confirm || return 0
    run install -d -m 755 -o "$U" -g "$U" "$MODELS" "$MODELS/gguf"
    note "then, as $U: $HERE/fetch-models.sh"
    note "undo: rm -r $MODELS"
}

image_local() { incus image info "$IMAGE_FPR" >/dev/null 2>&1; }
# kept_image: when $IMAGE_KEEP holds exactly the pinned image, print its file or files (metadata first).
# The fingerprint of an image is the sha256 of its one file, or of its metadata and root files in that order.
kept_image() {
    local f=() x
    for x in "$IMAGE_KEEP"/*; do if [[ -f $x ]]; then f+=("$x"); fi; done
    sum() { cat "$@" | sha256sum | cut -d' ' -f1; }
    if ((${#f[@]} == 1)) && [[ $(sum "${f[0]}") == "$IMAGE_FPR" ]]; then printf '%s\n' "${f[0]}"
    elif ((${#f[@]} == 2)) && [[ $(sum "${f[0]}" "${f[1]}") == "$IMAGE_FPR" ]]; then printf '%s\n' "${f[0]}" "${f[1]}"
    elif ((${#f[@]} == 2)) && [[ $(sum "${f[1]}" "${f[0]}") == "$IMAGE_FPR" ]]; then printf '%s\n' "${f[1]}" "${f[0]}"
    else return 1; fi
}
# ensure_image: the pinned image in the local store, from the store itself, else the kept copy, else the server.
ensure_image() {
    local files=()
    if image_local; then ok "image ${IMAGE_FPR:0:12} is in the local store"; return 0; fi
    mapfile -t files < <(kept_image || true)
    if ((${#files[@]})); then run incus image import "${files[@]}"
    else
        run incus image copy "images:$IMAGE_FPR" local: \
            || die "image $IMAGE_FPR is not in the local store, not kept in $IMAGE_KEEP, and the image server no longer has it. Review a current images:ubuntu/24.04 build and move IMAGE_FPR to it (README, The pins)"
    fi
    image_local || die "image $IMAGE_FPR is still not in the local store"
}
# keep_image: a copy of the pinned image outside Incus's store, where a cached image expires after 10 unused days.
keep_image() {
    if kept_image >/dev/null; then ok "a copy of image ${IMAGE_FPR:0:12} is kept in $IMAGE_KEEP"; return 0; fi
    if ! image_local; then
        note "image ${IMAGE_FPR:0:12} is neither in the local store nor kept in $IMAGE_KEEP: $CT keeps working, but a new container could not be created from the pin"
        return 0
    fi
    rm -rf "$IMAGE_KEEP"
    install -d -m 700 -o root -g root "$IMAGE_KEEP"
    if (cd "$IMAGE_KEEP" && incus image export "$IMAGE_FPR" >/dev/null) && kept_image >/dev/null; then
        ok "kept a copy of image ${IMAGE_FPR:0:12} in $IMAGE_KEEP ($(du -sh "$IMAGE_KEEP" | cut -f1))"
    else
        rm -rf "$IMAGE_KEEP"
        note "!! could not keep a copy of image ${IMAGE_FPR:0:12}: the export failed or its files do not hash to the fingerprint"
    fi
}

step_container() {
    hdr "container: $CT (unprivileged, no network, GPU $GPU, native llama-swap + llama-server $LLAMA_BUILD)"
    command -v incus >/dev/null || { todo "needs incus (step incus)"; ((APPLY)) && die "incus is not installed"; return 0; }
    local st; st=$(ct_state)
    [[ $st != RUNNING ]] || die "$CT is running (host mode). Run ai-mode first: this step restarts it without the GPU."
    [[ $(gpu_driver) == vfio-pci ]] || die "$GPU is on '$(gpu_driver)', not vfio-pci: run this step in AI mode"
    [[ -d $MODELS/gguf ]] || die "$MODELS/gguf does not exist (step models)"
    local base
    if [[ -n $st ]]; then
        ok "$CT exists ($st); its binaries and config are refreshed"
        base=$(incus config get "$CT" volatile.base_image 2>/dev/null || true)
        if [[ $base == "$IMAGE_FPR" ]]; then ok "$CT was created from the pinned image ${IMAGE_FPR:0:12}"
        else note "$CT was created from image ${base:-unknown}, not the pinned ${IMAGE_FPR:0:12}: delete and re-create it to move it to the pin"; fi
    else todo "create $CT from image $IMAGE_FPR"; fi
    confirm || return 0
    if ! ((APPLY)); then
        todo "keep a copy of the pinned image in $IMAGE_KEEP (if there is none)"
        todo "download and check llama.cpp $LLAMA_BUILD (cuda 12.8), its CUDA runtime and llama-swap v$LLAMA_SWAP_VERSION; push them into $CT (/opt/llama.cpp/$LLAMA_DIR)"
        todo "set nvidia.runtime, add the gpu, models (read-only) and api (127.0.0.1:$API_PORT) devices; leave $CT stopped"
        return 0
    fi

    WORK=${WORK:-$(mktemp -d)}
    fetch "$LLAMA_URL/$LLAMA_TGZ" "$LLAMA_SHA256" "$WORK/llama.tgz"
    fetch "$LLAMA_URL/$CUDART_TGZ" "$CUDART_SHA256" "$WORK/cudart.tgz"
    mkdir "$WORK/x" "$WORK/c" "$WORK/s"
    tar -xzf "$WORK/llama.tgz" -C "$WORK/x"
    tar -xzf "$WORK/cudart.tgz" -C "$WORK/c"
    local bin
    bin=$(find "$WORK/x" -type f -name llama-server | head -1)
    [[ -n $bin ]] || die "no llama-server in $LLAMA_TGZ"
    mv "$(dirname "$bin")" "$WORK/$LLAMA_DIR"
    find "$WORK/c" -type f -name '*.so*' -exec cp -a {} "$WORK/$LLAMA_DIR/" \;
    local tree
    tree=$(python3 -I "$HERE/treehash.py" "$WORK/$LLAMA_DIR") || die "treehash.py failed"
    [[ $tree == "$LLAMA_TREE_SHA256" ]] || die "the llama.cpp directory's tree hash is $tree, not the pinned $LLAMA_TREE_SHA256"
    curl -fsSL "$LLAMA_SWAP_URL" | tar -xz -C "$WORK/s" llama-swap || die "llama-swap download failed"
    echo "$LLAMA_SWAP_SHA256  $WORK/s/llama-swap" | sha256sum -c --quiet || die "llama-swap sha256 mismatch"
    ok "downloads match their pins; the llama.cpp directory matches its tree hash"

    if [[ -z $st ]]; then
        ensure_image
        run incus init "$IMAGE_FPR" "$CT" --no-profiles -s "$POOL" \
            -c security.idmap.isolated=true -c security.nesting=false -c boot.autostart=false -c "limits.memory=${MEM_GIB}GiB"
    else
        # provisioning runs without the GPU: the card is on vfio-pci now, and the NVIDIA hook would refuse to start
        incus config set "$CT" nvidia.runtime=false
        incus config device remove "$CT" gpu >/dev/null 2>&1 || true
    fi
    keep_image
    PROVISIONING=$CT
    run incus start "$CT"
    local i
    for ((i = 0; i < 60; i++)); do incus exec "$CT" -- true 2>/dev/null && break; sleep 2; done
    incus exec "$CT" -- true || die "$CT does not answer incus exec"

    incus exec "$CT" -- sh -c "getent group llamaswap >/dev/null || groupadd --system --gid $RUN_UID llamaswap
        getent passwd llamaswap >/dev/null || useradd --system --uid $RUN_UID --gid $RUN_UID --home-dir /var/lib/llama-swap --shell /usr/sbin/nologin llamaswap
        install -d -m 750 -o root -g llamaswap /etc/llama-swap
        install -d -m 755 /opt/llama.cpp"
    if ! incus exec "$CT" -- sh -c 'ldconfig -p | grep -q "libgomp\.so\.1 "'; then
        # no network in the container: the package comes from the host's apt (same Ubuntu release)
        (cd "$WORK" && apt-get download libgomp1 >/dev/null) || die "apt-get download libgomp1 failed"
        incus file push "$WORK"/libgomp1_*.deb "$CT/tmp/libgomp1.deb"
        incus exec "$CT" -- dpkg -i /tmp/libgomp1.deb >/dev/null || die "libgomp1 did not install in $CT"
    fi
    # one build at a time: earlier ones go (also the pilot's first directory, named by the build alone)
    # On a second run the unit is enabled, so llama-swap is running: a running binary cannot be overwritten
    # ("text file busy").
    incus exec "$CT" -- sh -c 'systemctl stop llama-swap.service 2>/dev/null || true'
    incus exec "$CT" -- find /opt/llama.cpp -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    run incus file push -r --uid 0 --gid 0 "$WORK/$LLAMA_DIR" "$CT/opt/llama.cpp/"
    run incus file push --uid 0 --gid 0 --mode 0755 "$WORK/s/llama-swap" "$CT/usr/local/bin/llama-swap"
    run incus file push --uid 0 --gid "$RUN_UID" --mode 0640 "$HERE/llama-swap.yaml" "$CT/etc/llama-swap/config.yaml"
    cat >"$WORK/llama-swap.service" <<EOF
# Installed by inference-setup.sh (hypervisor/inference): llama-swap starting native llama-server processes.
[Unit]
Description=llama-swap model swapping proxy (native llama.cpp)
Documentation=https://github.com/mostlygeek/llama-swap

[Service]
Type=simple
User=llamaswap
Group=llamaswap
Environment=HOME=/var/lib/llama-swap
Environment=LD_LIBRARY_PATH=/opt/llama.cpp/$LLAMA_DIR
StateDirectory=llama-swap
WorkingDirectory=/var/lib/llama-swap
ExecStart=/bin/sh -c 'LLAMA_SWAP_API_KEY="\$\$(cat /etc/llama-swap/api-key)" exec /usr/local/bin/llama-swap --config /etc/llama-swap/config.yaml --listen 127.0.0.1:8080'
Restart=on-failure
RestartSec=5
TimeoutStopSec=90
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
    incus file push --uid 0 --gid 0 --mode 0644 "$WORK/llama-swap.service" "$CT/etc/systemd/system/llama-swap.service"
    incus exec "$CT" -- sh -c 'umask 027
        [ -s /etc/llama-swap/api-key ] || head -c 32 /dev/urandom | base64 | tr -d "=+/\n" >/etc/llama-swap/api-key
        chown root:llamaswap /etc/llama-swap/api-key; chmod 640 /etc/llama-swap/api-key
        systemctl daemon-reload; systemctl enable llama-swap.service >/dev/null 2>&1'
    # Every library must resolve except the driver's own (libcuda, libnvidia-*): those arrive with nvidia.runtime.
    local missing
    missing=$(incus exec "$CT" -- sh -c "cd /opt/llama.cpp/$LLAMA_DIR && for f in llama-server *.so*; do LD_LIBRARY_PATH=. ldd \"\$f\" 2>/dev/null; done" \
        | awk '/not found/ && $1 !~ /^lib(cuda|nvidia)/ {print $1}' | sort -u | tr '\n' ' ')
    [[ -z ${missing// /} ]] || die "libraries missing in $CT: $missing"
    ok "llama-server's libraries resolve (the driver's own arrive with the GPU)"
    incus exec "$CT" -- "/opt/llama.cpp/$LLAMA_DIR/llama-server" --version 2>&1 | sed 's/^/  llama-server: /' | head -3 || true

    run incus stop "$CT" --timeout 60
    PROVISIONING=
    run incus config set "$CT" nvidia.runtime=true nvidia.driver.capabilities=compute,utility
    incus config device show "$CT" | grep -q '^gpu:' || run incus config device add "$CT" gpu gpu gputype=physical "pci=$GPU"
    incus config device show "$CT" | grep -q '^models:' || run incus config device add "$CT" models disk "source=$MODELS/gguf" path=/models/gguf readonly=true
    incus config device show "$CT" | grep -q '^api:' || run incus config device add "$CT" api proxy "listen=tcp:127.0.0.1:$API_PORT" connect=tcp:127.0.0.1:8080
    ok "$CT is configured and stopped; gpu-mode host starts it"
    # The serving identity, read the way the eval gate reads it: the installed files, checked again.
    local ident
    if ident=$(python3 -I "$HERE/inference-serving" 2>&1); then ok "the serving identity reads and checks out:"
    else note "!! inference-serving reports a problem (needs step helper for $HELPER_CONF):"; fi
    printf '%s\n' "$ident" | sed 's/^/        /'
    note "API key (root only): sudo incus exec $CT -- cat /etc/llama-swap/api-key"
    note "undo: incus delete $CT"
}

guard_loaded() { nft list table inet inference_api_guard 2>/dev/null | grep -- "dport $API_PORT" >/dev/null; }
has_walter_proxy() { incus config device get "$CT" api-walter listen 2>/dev/null | grep -Fx "$1" >/dev/null; }

step_gateway() {
    hdr "gateway: Walter reaches $CT's API on the bridge (port $API_PORT, Walter only)"
    local lan br ip tmp need=0 tmpl=$HERE/inference-api-guard.nft.tmpl listen
    lan=$(site BACKEND_LAN_IP) br=$(site HYPERVISOR_BRIDGE_IP)
    for ip in "$lan" "$br"; do
        [[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] \
            || die "BACKEND_LAN_IP and HYPERVISOR_BRIDGE_IP must be IPv4 addresses in $SITE (got '$ip')"
    done
    [[ -r $tmpl ]] || die "$tmpl not found"
    command -v incus >/dev/null || die "incus is not installed (step incus)"
    [[ -n $(ct_state) ]] || die "no container $CT (step container)"
    ip -4 -o addr show | grep -F " $br/" >/dev/null || die "$br is not an address of this host (HYPERVISOR_BRIDGE_IP)"
    listen="tcp:$br:$API_PORT"
    tmp=$(mktemp)
    sed -e "s/\${BACKEND_LAN_IP}/$lan/g" -e "s/\${HYPERVISOR_BRIDGE_IP}/$br/g" "$tmpl" >"$tmp"
    grep -q -- "dport $API_PORT " "$tmp" || die "$tmpl does not guard port $API_PORT"
    nft -c -f "$tmp" || { rm -f "$tmp"; die "nft rejects the guard (syntax check); nothing changed"; }
    ok "guard passes 'nft -c' (syntax check)"
    if [[ -e $GUARD_NFT ]] && cmp -s "$tmp" "$GUARD_NFT"; then ok "$GUARD_NFT is current"; else todo "write $GUARD_NFT"; need=1; fi
    if systemctl is-enabled -q "$GUARD_UNIT" 2>/dev/null && systemctl is-active -q "$GUARD_UNIT"; then ok "$GUARD_UNIT enabled and active"
    else todo "install and enable $GUARD_UNIT (oneshot, loads the table at boot)"; need=1; fi
    if guard_loaded; then ok "table inet inference_api_guard is loaded"; else todo "load table inet inference_api_guard"; need=1; fi
    if [[ ! -e $GUARD_CHECK ]]; then note "$GUARD_CHECK not found; skipping the health-check hook"
    elif grep -q 'check inference_api_guard' "$GUARD_CHECK"; then ok "nft-guard-check already covers inference_api_guard"
    else todo "add inference_api_guard to $GUARD_CHECK (5-minute timer reloads it if it goes missing)"; need=1; fi
    if has_walter_proxy "$listen"; then ok "$CT has the api-walter proxy ($listen)"
    else todo "add proxy device api-walter to $CT: $listen -> the container's llama-swap"; need=1; fi
    ((need)) || { rm -f "$tmp"; return 0; }
    confirm || { rm -f "$tmp"; return 0; }
    if ((APPLY)); then
        backup "$GUARD_NFT"; backup "/etc/systemd/system/$GUARD_UNIT"
        install -o root -g root -m 644 "$tmp" "$GUARD_NFT"
        put "/etc/systemd/system/$GUARD_UNIT" 644 <<UNIT
[Unit]
Description=Inference API guard: only Walter reaches port $API_PORT on the bridge (nft table inet inference_api_guard)
After=network-pre.target
Before=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f $GUARD_NFT
# The file replaces the table atomically, so a reload has no unguarded gap.
ExecReload=/usr/sbin/nft -f $GUARD_NFT
ExecStop=/usr/sbin/nft delete table inet inference_api_guard

[Install]
WantedBy=multi-user.target
UNIT
        ok "wrote $GUARD_NFT"
    else
        todo "write $GUARD_NFT and /etc/systemd/system/$GUARD_UNIT"
    fi
    rm -f "$tmp"
    run systemctl daemon-reload
    run systemctl enable "$GUARD_UNIT"
    run systemctl reload-or-restart "$GUARD_UNIT"
    if [[ -e $GUARD_CHECK ]] && ! grep -q 'check inference_api_guard' "$GUARD_CHECK"; then
        if ((APPLY)); then
            backup "$GUARD_CHECK"
            grep -qx 'exit $rc' "$GUARD_CHECK" || die "$GUARD_CHECK has no 'exit \$rc' line to insert before; add the check by hand"
            sed -i 's/^exit \$rc$/# Inference API guard, once inference-setup.sh has installed it.\nif [ -e \/etc\/systemd\/system\/inference-api-guard.service ]; then\n    check inference_api_guard "dport '"$API_PORT"'" inference-api-guard.service\nfi\nexit $rc/' "$GUARD_CHECK"
            grep -q 'check inference_api_guard' "$GUARD_CHECK" || die "could not add the inference_api_guard check to $GUARD_CHECK"
            sh -n "$GUARD_CHECK" || die "$GUARD_CHECK no longer parses; restore it from $BK/files$GUARD_CHECK"
            ok "added the inference_api_guard check to $GUARD_CHECK"
        else
            todo "add to $GUARD_CHECK: check inference_api_guard \"dport $API_PORT\" $GUARD_UNIT (if the unit exists)"
        fi
    fi
    if ((APPLY)); then
        guard_loaded || die "table inet inference_api_guard is not loaded after the restart (journalctl -u $GUARD_UNIT); the proxy device was not added"
        ok "table inet inference_api_guard is loaded"
        if [[ -e $GUARD_CHECK ]]; then
            systemctl start nft-guard-check.service || die "nft-guard-check FAILED (journalctl -u nft-guard-check); the proxy device was not added"
            ok "nft-guard-check passes"
        fi
    fi
    # Only now, behind the loaded guard, does the container get a listener outside loopback.
    if ! has_walter_proxy "$listen"; then
        if incus config device show "$CT" 2>/dev/null | grep -q '^api-walter:'; then run incus config device remove "$CT" api-walter; fi
        run incus config device add "$CT" api-walter proxy "listen=$listen" connect=tcp:127.0.0.1:8080
    fi
    note "Walter's side: HOST_INFERENCE in site.env and the container's API key in /srv/gateway/.env (README, Through the gateway)"
    note "undo: incus config device remove $CT api-walter; systemctl disable --now $GUARD_UNIT;"
    note "      rm $GUARD_NFT /etc/systemd/system/$GUARD_UNIT; systemctl daemon-reload (the check in $GUARD_CHECK is skipped once the unit file is gone)"
}

# ---------------------------------------------------------------------------------------------
for s in "${STEPS[@]}"; do CUR=$s; "step_$s"; done
CUR=
hdr "done"
if ((APPLY)); then echo "  log and backups: $BK"; else echo "  plan only; nothing was changed. Add --apply to make the changes."; fi
