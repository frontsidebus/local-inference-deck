#!/usr/bin/env bash
# Interpretability container: the root side of hypervisor/interp (see README.md next to this file).
#
#   sudo ./interp-setup.sh                      # plan: show current state, change nothing
#   sudo ./interp-setup.sh --apply              # apply the steps in order, asking before each
#   sudo ./interp-setup.sh --apply container    # apply only the named steps
#   --yes skips the per-step questions. --site-env FILE: site values (default: the invoking user's
#   ~/.config/deck/site.env; keys GAMING_GPU_PCI and INTERP_DIR; read, never sourced).
#
# It needs hypervisor/inference first (its steps headless, helper and incus): this container borrows GPU1 from
# the inference container inside a host-mode session and adds no GPU handoff of its own.
#
# Steps (in this order):
#   dirs       ${INTERP_DIR}: hf/ (owned by the operator; fill it with ./fetch-weights.sh), wheels/ (the Python
#              packages, downloaded by the container step) and pool/ (an Incus "dir" storage pool, so the
#              container and its work volume live on that filesystem and not on /)
#   container  the unprivileged container "interp": no network device, isolated id map, GPU1 through the host
#              driver, the hf directory read-only, a work volume at /work, and a Python environment (standalone
#              CPython pinned by sha256, packages from requirements.lock with --require-hashes) with PyTorch,
#              TransformerLens, SAELens and JupyterLab. JupyterLab is reachable from the host only, at
#              127.0.0.1:18888, with a token
#
# It never binds a GPU, never touches Walter or the inference container, and never starts this container for
# use: `interp-session start` does that, in host mode. It runs in any GPU mode, with "interp" stopped.
# It overwrites no file on the host. Each --apply run keeps a log in /root/interp-setup-<time>/; each step
# prints its undo.

set -euo pipefail

CT=interp
POOL=interp                    # Incus storage pool under ${INTERP_DIR}/pool
VOL=interp-work                # custom volume, the container's /work: it outlives the container
LAB_PORT=18888                 # host loopback -> JupyterLab in the container
MEM_GIB=32                     # container RAM cap (page cache of the weights is charged to it)
RUN_UID=10020                  # the interp user's uid and gid inside the container
IMAGE=images:ubuntu/24.04
HELPER=/usr/local/sbin/inference-gpu
# Pins. CPython: astral-sh/python-build-standalone, the install_only build.
PY_VERSION=3.12.16
PY_RELEASE=20261201
PY_TGZ=cpython-$PY_VERSION+$PY_RELEASE-x86_64-unknown-linux-gnu-install_only.tar.gz
PY_URL=https://github.com/astral-sh/python-build-standalone/releases/download/$PY_RELEASE/$PY_TGZ
PY_SHA256=ed82eead6b80ced86c75b6c7ecaa204e2dc4cb5b780eea0475f68414595afe55
# PyTorch is a CUDA 12.9 build: it runs on the host's 580 driver. requirements.lock names that one wheel by
# URL on PyTorch's index; every other package comes from PyPI.
# The one package without a wheel (TransformerLens needs it). It is left out of requirements.lock, fetched by
# sha256 and built inside the container: the host never runs a package's build script.
TSG=transformers-stream-generator-0.0.5.tar.gz
TSG_URL=https://files.pythonhosted.org/packages/42/c2/65f13aec253100e1916e9bd7965fe17bde796ebabeb1265f45191ab4ddc0/$TSG
TSG_SHA256=271deace0abf9c0f83b36db472c8ba61fdc7b04d1bf89d845644acac2795ed57
HERE=$(dirname "$(readlink -f "$0")")

ALL_STEPS=(dirs container)

APPLY=0 YES=0 STEPS=() SITE=
while (($#)); do
    case $1 in
        --apply) APPLY=1 ;;
        --yes) YES=1 ;;
        --site-env) SITE=${2:?--site-env needs a file}; shift ;;
        -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
        *) [[ " ${ALL_STEPS[*]} " == *" $1 "* ]] || { echo "unknown step: $1" >&2; exit 2; }
           STEPS+=("$1") ;;
    esac
    shift
done
((${#STEPS[@]})) || STEPS=("${ALL_STEPS[@]}")

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 2; }
U=${SUDO_USER:-}
[[ -n $U && $U != root ]] || { echo "run via sudo from your own account (SUDO_USER owns the hf directory)" >&2; exit 2; }
UHOME=$(getent passwd "$U" | cut -d: -f6)

SITE=${SITE:-$UHOME/.config/deck/site.env}
[[ -r $SITE ]] || { echo "cannot read $SITE (pass --site-env FILE)" >&2; exit 2; }
site() { local v; v=$(sed -n "s/^$1=//p" "$SITE" | tail -1 | sed -E 's/[[:space:]]+#.*$//' | tr -d '"'"'"); printf '%s' "${v:-${2:-}}"; }
read -ra GPU_PCI <<<"$(site GAMING_GPU_PCI '0000:03:00.0 0000:03:00.1')"   # the card gpu-mode hands around
GPU=${GPU_PCI[0]}
DIR=$(site INTERP_DIR /data/interp)
[[ $GPU =~ ^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.0$ ]] || { echo "GAMING_GPU_PCI: the first address must be the card's .0 function (got '$GPU')" >&2; exit 2; }
[[ $DIR =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "INTERP_DIR must be an absolute path (got '$DIR')" >&2; exit 2; }
WHEELS=$DIR/wheels

if ((APPLY)); then
    BK=/root/interp-setup-$(date +%Y%m%d-%H%M%S)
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
confirm() {
    ((APPLY)) || return 0
    ((YES)) && return 0
    local r=
    if ! read -r -p "  apply step '$CUR'? [y/N] " r </dev/tty; then
        echo "  !! no terminal to ask on; re-run from a terminal, or add --yes" >&2; exit 2
    fi
    [[ $r == [yY]* ]] || { note "skipped"; return 1; }
}
ct_state() { incus list -f csv -c s "^$CT\$" 2>/dev/null | head -1; }
has_device() { incus config device show "$CT" 2>/dev/null | grep -q "^$1:"; }
# fetch URL SHA256 OUT: download and check, or die.
fetch() {
    curl -fsSL --retry 3 -o "$3" "$1" || die "download failed: $1"
    echo "$2  $3" | sha256sum -c --quiet || die "sha256 mismatch: $1"
}
# in_ct SCRIPT: run a shell script as root inside the container, or die with what it was doing.
in_ct() { incus exec "$CT" -- sh -euc "$1" || die "a provisioning command failed inside $CT (see above)"; }

# ---------------------------------------------------------------------------------------------
step_dirs() {
    hdr "dirs: $DIR (hf/ for the weights, wheels/ for the Python packages, pool/ for Incus)"
    local d fs free
    for d in "$DIR/hf" "$WHEELS" "$DIR/pool"; do
        if [[ -d $d ]]; then ok "$d exists ($(stat -c '%a %U:%G' "$d"))"; else todo "create $d"; fi
    done
    fs=$(df --output=target "$(dirname "$DIR")" | tail -1); free=$(df --output=avail -BG "$(dirname "$DIR")" | tail -1 | tr -dc 0-9)
    note "$fs has ${free} GiB free; this needs about 35 GB: weights 16, packages 5, the container with its environment 12"
    note "plus whatever you cache in /work (activations grow fast: budget for them before a long run)"
    confirm || return 0
    run install -d -m 755 -o root -g root "$DIR"
    run install -d -m 755 -o "$U" -g "$U" "$DIR/hf"
    run install -d -m 755 -o root -g root "$WHEELS"
    [[ -d $DIR/pool ]] || run install -d -m 711 -o root -g root "$DIR/pool"
    note "then, as $U: $HERE/fetch-weights.sh"
    note "undo: rm -r $DIR (after: incus delete $CT; incus storage volume delete $POOL $VOL; incus storage delete $POOL)"
}

step_container() {
    hdr "container: $CT (unprivileged, no network, GPU $GPU, CPython $PY_VERSION, packages from requirements.lock)"
    if ! command -v incus >/dev/null; then
        todo "needs incus (sudo ../inference/inference-setup.sh --apply incus)"
        if ((APPLY)); then die "incus is not installed"; fi
        return 0
    fi
    [[ -r $HERE/requirements.lock && -r $HERE/smoke.py ]] || die "requirements.lock or smoke.py missing next to this script"
    # ai-mode must be able to take the card back from this container: the helper of hypervisor/inference stops it.
    if grep -q '^stop_card_sharers()' "$HELPER" 2>/dev/null; then ok "$HELPER stops every container that has the card"
    else
        todo "install the newer inference-gpu: sudo $HERE/../inference/inference-setup.sh --apply helper"
        if ((APPLY)); then die "$HELPER is missing or does not stop other containers that hold GPU1; ai-mode could not take the card back from $CT"; fi
    fi
    local st; st=$(ct_state)
    [[ $st != RUNNING ]] || die "$CT is running. Stop it first (interp-session stop): this step restarts it without the GPU."
    if [[ ! (-d $DIR/hf && -d $WHEELS && -d $DIR/pool) ]]; then
        todo "needs $DIR (step dirs)"
        if ((APPLY)); then die "$DIR is not set up"; fi
        return 0
    fi
    if [[ -n $st ]]; then ok "$CT exists ($st); its Python environment is rebuilt"; else todo "create $CT from $IMAGE on storage pool $POOL"; fi
    confirm || return 0
    if ! ((APPLY)); then
        todo "download and check CPython $PY_VERSION and the $(grep -cE '^[A-Za-z0-9_.-]+(==| @ )' "$HERE/requirements.lock") packages of requirements.lock (about 5 GB, into $WHEELS)"
        todo "build /opt/interp/venv inside $CT from those files only (the container has no network)"
        todo "set nvidia.runtime, add the gpu, hf (read-only), work and lab (127.0.0.1:$LAB_PORT) devices; leave $CT stopped"
        return 0
    fi

    WORK=${WORK:-$(mktemp -d)}
    if echo "$PY_SHA256  $WHEELS/$PY_TGZ" | sha256sum -c --quiet >/dev/null 2>&1; then ok "$PY_TGZ is already in $WHEELS"
    else fetch "$PY_URL" "$PY_SHA256" "$WHEELS/$PY_TGZ"; fi
    tar -xzf "$WHEELS/$PY_TGZ" -C "$WORK"       # the host's copy only downloads; the container unpacks its own
    [[ -x $WORK/python/bin/python3 ]] || die "no python/bin/python3 in $PY_TGZ"
    # Wheels only (--only-binary): pip checks each file against the lock's hashes and runs no package code here.
    # Files already in $WHEELS are checked and kept, so a second run downloads nothing.
    note "downloading the packages (about 5 GB on the first run)..."
    # pip keeps each download in TMPDIR until all of them are in: keep those 5 GB off the root filesystem.
    install -d -m 700 "$WHEELS/.tmp"
    TMPDIR=$WHEELS/.tmp "$WORK/python/bin/python3" -I -m pip download --disable-pip-version-check --no-cache-dir -q --no-deps --require-hashes \
        --only-binary :all: -r "$HERE/requirements.lock" -d "$WHEELS" \
        || die "pip download failed"
    rm -rf "$WHEELS/.tmp"
    fetch "$TSG_URL" "$TSG_SHA256" "$WHEELS/$TSG"
    chmod -R a+rX "$WHEELS"
    ok "downloads match their pins"

    if incus storage show "$POOL" >/dev/null 2>&1; then ok "storage pool $POOL exists"
    else run incus storage create "$POOL" dir "source=$DIR/pool"; fi
    if incus storage volume show "$POOL" "$VOL" >/dev/null 2>&1; then ok "volume $VOL exists (kept: your work is in it)"
    else run incus storage volume create "$POOL" "$VOL"; fi

    if [[ -z $st ]]; then
        run incus init "$IMAGE" "$CT" --no-profiles -s "$POOL" \
            -c security.idmap.isolated=true -c security.nesting=false -c boot.autostart=false -c "limits.memory=${MEM_GIB}GiB"
        note "image: $(incus config get "$CT" volatile.base_image) (record it in the PR)"
    else
        # provisioning runs without the GPU: the card may be on vfio-pci, and the NVIDIA hook would refuse to start
        incus config set "$CT" nvidia.runtime=false
        incus config device remove "$CT" gpu >/dev/null 2>&1 || true
    fi
    has_device work || run incus config device add "$CT" work disk "pool=$POOL" "source=$VOL" path=/work
    has_device wheels || run incus config device add "$CT" wheels disk "source=$WHEELS" path=/mnt/wheels readonly=true
    run incus start "$CT"
    local i
    for ((i = 0; i < 60; i++)); do incus exec "$CT" -- true 2>/dev/null && break; sleep 2; done
    incus exec "$CT" -- true || die "$CT does not answer incus exec"

    in_ct "getent group interp >/dev/null || groupadd --system --gid $RUN_UID interp
        getent passwd interp >/dev/null || useradd --system --uid $RUN_UID --gid $RUN_UID --home-dir /var/lib/interp --shell /bin/bash interp
        install -d -m 750 -o root -g interp /etc/interp
        install -d -m 755 /opt/interp
        install -d -m 750 -o interp -g interp /var/lib/interp
        chown interp:interp /work; chmod 750 /work
        rm -rf /opt/interp/python /opt/interp/venv
        tar -xzf '/mnt/wheels/$PY_TGZ' -C /opt/interp"
    run incus file push -q --uid 0 --gid 0 --mode 0644 "$HERE/requirements.lock" "$CT/opt/interp/requirements.lock"
    run incus file push -q --uid 0 --gid 0 --mode 0644 "$HERE/smoke.py" "$CT/opt/interp/smoke.py"
    note "installing the packages inside $CT (several minutes)..."
    in_ct "/opt/interp/python/bin/python3 -I -m venv /opt/interp/venv
        pip='/opt/interp/venv/bin/pip --disable-pip-version-check --no-cache-dir -q'
        # the lock names torch by URL; offline it is the same wheel by version, found in /mnt/wheels and checked
        # against the same hashes
        sed -E 's|^torch @ [^ ]*/torch-([0-9.]+)%2B(cu[0-9]+)-[^ ]*|torch==\\1+\\2|' /opt/interp/requirements.lock >/opt/interp/requirements.offline
        grep -q '^torch==' /opt/interp/requirements.offline
        \$pip install --no-index --find-links /mnt/wheels --no-deps --require-hashes -r /opt/interp/requirements.offline
        \$pip install --no-index --no-deps --no-build-isolation /mnt/wheels/$TSG
        \$pip check"
    ok "packages installed; pip check passes"
    # The driver's own libraries (libcuda, libnvidia-*) arrive with nvidia.runtime; everything else must import now.
    in_ct "HF_HUB_OFFLINE=1 /opt/interp/venv/bin/python -c 'import torch, transformer_lens, sae_lens, jupyterlab; print(\"  torch\", torch.__version__, \"built for CUDA\", torch.version.cuda)'"

    cat >"$WORK/interp.sh" <<'EOF'
# Installed by interp-setup.sh (hypervisor/interp). The container has no network: the libraries read the
# weights from the read-only hub cache and never try to download.
export PATH=/opt/interp/venv/bin:$PATH
export HF_HUB_CACHE=/srv/hf/hub HF_HOME=/work/.hf HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1
export HF_HUB_DISABLE_TELEMETRY=1 WANDB_MODE=offline
EOF
    incus file push -q --uid 0 --gid 0 --mode 0644 "$WORK/interp.sh" "$CT/etc/profile.d/interp.sh"
    cat >"$WORK/jupyter-lab.service" <<'EOF'
# Installed by interp-setup.sh (hypervisor/interp): JupyterLab for the interp user, on the container's loopback.
[Unit]
Description=JupyterLab (interpretability work in /work)

[Service]
Type=simple
User=interp
Group=interp
Environment=HOME=/var/lib/interp
Environment=PATH=/opt/interp/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=HF_HUB_CACHE=/srv/hf/hub HF_HOME=/work/.hf HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1
Environment=HF_HUB_DISABLE_TELEMETRY=1 WANDB_MODE=offline
WorkingDirectory=/work
ExecStart=/bin/sh -c 'JUPYTER_TOKEN="$$(cat /etc/interp/lab-token)" exec /opt/interp/venv/bin/jupyter lab --no-browser --ServerApp.ip=127.0.0.1 --ServerApp.port=8888 --ServerApp.port_retries=0 --ServerApp.root_dir=/work'
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/work /var/lib/interp
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
    incus file push -q --uid 0 --gid 0 --mode 0644 "$WORK/jupyter-lab.service" "$CT/etc/systemd/system/jupyter-lab.service"
    in_ct 'umask 027
        [ -s /etc/interp/lab-token ] || head -c 32 /dev/urandom | base64 | tr -d "=+/\n" >/etc/interp/lab-token
        chown root:interp /etc/interp/lab-token; chmod 640 /etc/interp/lab-token
        systemctl daemon-reload; systemctl enable jupyter-lab.service >/dev/null 2>&1'

    run incus stop "$CT" --timeout 60
    run incus config device remove "$CT" wheels
    run incus config set "$CT" nvidia.runtime=true nvidia.driver.capabilities=compute,utility
    has_device gpu || run incus config device add "$CT" gpu gpu gputype=physical "pci=$GPU"
    has_device hf || run incus config device add "$CT" hf disk "source=$DIR/hf" path=/srv/hf readonly=true
    has_device lab || run incus config device add "$CT" lab proxy "listen=tcp:127.0.0.1:$LAB_PORT" connect=tcp:127.0.0.1:8888
    ok "$CT is configured and stopped; in host mode, interp-session start gives it GPU1"
    note "JupyterLab token (root only): sudo incus exec $CT -- cat /etc/interp/lab-token   (interp-session url prints the full address)"
    note "undo: incus delete $CT   (your work stays in volume $VOL; to delete that too: incus storage volume delete $POOL $VOL)"
}

# ---------------------------------------------------------------------------------------------
for s in "${STEPS[@]}"; do CUR=$s; "step_$s"; done
CUR=
hdr "done"
if ((APPLY)); then echo "  log: $BK/run.log"; else echo "  plan only; nothing was changed. Add --apply to make the changes."; fi
