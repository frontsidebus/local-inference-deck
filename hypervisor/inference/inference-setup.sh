#!/usr/bin/env bash
# Host inference pilot (Phase 3): the root side of hypervisor/inference (see README.md next to this file).
#
#   sudo ./inference-setup.sh                      # plan: show current state, change nothing
#   sudo ./inference-setup.sh --apply              # apply the steps in order, asking before each
#   sudo ./inference-setup.sh --apply helper       # apply only the named steps
#   --yes skips the per-step questions. --site-env FILE: site values (default: the invoking user's
#   ~/.config/deck/site.env; keys GAMING_GPU_PCI, INFERENCE_MODELS_DIR; read, never sourced).
#
# Steps (in this order):
#   headless   /etc/modprobe.d: nvidia_drm and nvidia_modeset never load on the host. The host uses the
#              NVIDIA driver for compute only; a DRM device would let the desktop open the card, and an open
#              card cannot be given back to vfio-pci
#   helper     /usr/local/sbin/inference-gpu, /etc/inference-gpu.conf, inference-gpu.service (never enabled)
#              and a polkit rule that lets the libvirt group start and stop that one unit (gpu-mode host)
#   incus      Incus, current release, from the upstream package repository (pkgs.zabbly.com, key pinned by
#              fingerprint), and a "dir" storage pool. No Incus network is created
#   models     ${INFERENCE_MODELS_DIR}/gguf, owned by the operator (fill it with ./fetch-models.sh)
#   container  the unprivileged container "inference": no network device, isolated id map, GPU1 through the
#              host driver, the models directory read-only, llama-swap and llama-server as native binaries
#              (pinned by sha256), reachable from the host only at 127.0.0.1:18080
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
IMAGE=images:ubuntu/24.04
HEADLESS=/etc/modprobe.d/inference-nvidia-headless.conf
HELPER=/usr/local/sbin/inference-gpu
HELPER_CONF=/etc/inference-gpu.conf
UNIT=inference-gpu.service
UNIT_FILE=/etc/systemd/system/$UNIT
POLKIT=/etc/polkit-1/rules.d/50-inference-gpu.rules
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
# Same llama-swap as Walter (walter/deploy.sh): keep the two in step.
LLAMA_SWAP_VERSION=260
LLAMA_SWAP_URL="https://github.com/mostlygeek/llama-swap/releases/download/v${LLAMA_SWAP_VERSION}/llama-swap_${LLAMA_SWAP_VERSION}_linux_amd64.tar.gz"
LLAMA_SWAP_SHA256=1392a6cdb3fec96845d091254b43ed42768082ed9c511e5708ed4a1d1ba95101   # the extracted binary
HERE=$(dirname "$(readlink -f "$0")")

ALL_STEPS=(headless helper incus models container)

APPLY=0 YES=0 STEPS=() SITE=
while (($#)); do
    case $1 in
        --apply) APPLY=1 ;;
        --yes) YES=1 ;;
        --site-env) SITE=${2:?--site-env needs a file}; shift ;;
        -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
        *) [[ " ${ALL_STEPS[*]} " == *" $1 "* ]] || { echo "unknown step: $1" >&2; exit 2; }
           STEPS+=("$1") ;;
    esac
    shift
done
((${#STEPS[@]})) || STEPS=("${ALL_STEPS[@]}")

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
on_exit() {
    local rc=$?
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
    hdr "helper: inference-gpu, its unit and the polkit rule"
    [[ -r $HERE/inference-gpu && -r $HERE/$UNIT ]] || die "inference-gpu or $UNIT missing next to this script"
    getent group libvirt >/dev/null || die "no group libvirt"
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
    note "undo: rm $HELPER $HELPER_CONF $UNIT_FILE $POLKIT; systemctl daemon-reload"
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

step_container() {
    hdr "container: $CT (unprivileged, no network, GPU $GPU, native llama-swap + llama-server $LLAMA_BUILD)"
    command -v incus >/dev/null || { todo "needs incus (step incus)"; ((APPLY)) && die "incus is not installed"; return 0; }
    local st; st=$(ct_state)
    [[ $st != RUNNING ]] || die "$CT is running (host mode). Run ai-mode first: this step restarts it without the GPU."
    [[ $(gpu_driver) == vfio-pci ]] || die "$GPU is on '$(gpu_driver)', not vfio-pci: run this step in AI mode"
    [[ -d $MODELS/gguf ]] || die "$MODELS/gguf does not exist (step models)"
    if [[ -n $st ]]; then ok "$CT exists ($st); its binaries and config are refreshed"; else todo "create $CT from $IMAGE"; fi
    confirm || return 0
    if ! ((APPLY)); then
        todo "download and check llama.cpp $LLAMA_BUILD (cuda 12.8), its CUDA runtime and llama-swap v$LLAMA_SWAP_VERSION; push them into $CT"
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
    mv "$(dirname "$bin")" "$WORK/$LLAMA_BUILD"
    find "$WORK/c" -type f -name '*.so*' -exec cp -a {} "$WORK/$LLAMA_BUILD/" \;
    curl -fsSL "$LLAMA_SWAP_URL" | tar -xz -C "$WORK/s" llama-swap || die "llama-swap download failed"
    echo "$LLAMA_SWAP_SHA256  $WORK/s/llama-swap" | sha256sum -c --quiet || die "llama-swap sha256 mismatch"
    ok "downloads match their pins"

    if [[ -z $st ]]; then
        run incus init "$IMAGE" "$CT" --no-profiles -s "$POOL" \
            -c security.idmap.isolated=true -c security.nesting=false -c boot.autostart=false -c "limits.memory=${MEM_GIB}GiB"
        note "image: $(incus config get "$CT" volatile.base_image) (record it in the PR; pin it when the pilot becomes the deployment)"
    else
        # provisioning runs without the GPU: the card is on vfio-pci now, and the NVIDIA hook would refuse to start
        incus config set "$CT" nvidia.runtime=false
        incus config device remove "$CT" gpu >/dev/null 2>&1 || true
    fi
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
    incus exec "$CT" -- rm -rf "/opt/llama.cpp/$LLAMA_BUILD"
    run incus file push -r --uid 0 --gid 0 "$WORK/$LLAMA_BUILD" "$CT/opt/llama.cpp/"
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
Environment=LD_LIBRARY_PATH=/opt/llama.cpp/$LLAMA_BUILD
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
    missing=$(incus exec "$CT" -- sh -c "cd /opt/llama.cpp/$LLAMA_BUILD && for f in llama-server *.so*; do LD_LIBRARY_PATH=. ldd \"\$f\" 2>/dev/null; done" \
        | awk '/not found/ && $1 !~ /^lib(cuda|nvidia)/ {print $1}' | sort -u | tr '\n' ' ')
    [[ -z ${missing// /} ]] || die "libraries missing in $CT: $missing"
    ok "llama-server's libraries resolve (the driver's own arrive with the GPU)"
    incus exec "$CT" -- "/opt/llama.cpp/$LLAMA_BUILD/llama-server" --version 2>&1 | sed 's/^/  llama-server: /' | head -3 || true

    run incus stop "$CT" --timeout 60
    run incus config set "$CT" nvidia.runtime=true nvidia.driver.capabilities=compute,utility
    incus config device show "$CT" | grep -q '^gpu:' || run incus config device add "$CT" gpu gpu gputype=physical "pci=$GPU"
    incus config device show "$CT" | grep -q '^models:' || run incus config device add "$CT" models disk "source=$MODELS/gguf" path=/models/gguf readonly=true
    incus config device show "$CT" | grep -q '^api:' || run incus config device add "$CT" api proxy "listen=tcp:127.0.0.1:$API_PORT" connect=tcp:127.0.0.1:8080
    ok "$CT is configured and stopped; gpu-mode host starts it"
    note "API key (root only): sudo incus exec $CT -- cat /etc/llama-swap/api-key"
    note "undo: incus delete $CT"
}

# ---------------------------------------------------------------------------------------------
for s in "${STEPS[@]}"; do CUR=$s; "step_$s"; done
CUR=
hdr "done"
if ((APPLY)); then echo "  log and backups: $BK"; else echo "  plan only; nothing was changed. Add --apply to make the changes."; fi
