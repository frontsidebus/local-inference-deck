# GPU modes and the gaming VM

The hypervisor can lend Walter's second GPU to a gaming VM (`linux-gaming`, Bazzite), streamed to the workstation with Sunshine (in the VM) and Moonlight (on the host). Three programs run on the hypervisor:

| File | Runs as | What it does |
|---|---|---|
| `gpu-mode` (with `game-mode`, `ai-mode`, `host-mode` and `research-mode` symlinks) | the operator (group `libvirt`), no sudo | switches the GPUs between the two modes below, and to the pilot's host mode and research mode ([../inference/](../inference/README.md)) |
| `gaming-setup.sh` | root (`sudo`), plan by default, `--apply` to change | one-time host prep: guard firewall, NAT network, the optional [VPN exit](#vpn-exit-hide-the-hosts-address-optional), disk, libvirt hook, VM definitions, the exporter's firewall |
| `gaming-exporter` (`gaming-exporter.service`) | the operator, a `systemd --user` unit | telemetry for Walter's Prometheus (see [Telemetry](#telemetry)) |

All three read their site values from `~/.config/deck/site.env` (keys below). None of them sources it; each line is parsed.

## The two modes

| | **AI mode** (default, after every boot) | **Game mode** (split) |
|---|---|---|
| Walter's GPUs | GPU0 and GPU1 | GPU0 only |
| Walter's RAM | `WALTER_MEM_GIB` (80) | `WALTER_SPLIT_MEM_GIB` (64) |
| Walter's CPUs | all, unpinned | pinned to `GAMING_HOST_CPUS` |
| Models | everything (`coder` on CUDA 0, `coder-fast` on CUDA 1, split models across both) | `coder` only. A `coder-fast` request fails; a two-GPU model (lab) unloads `coder` and then fails, and the next `coder` request reloads it (~20 s) |
| Agent judge | running | paused (`judge-review.path/.timer`, `judge-runaway-watch`) |
| Gaming VM | off | on GPU1, 24 GiB, `GAMING_GUEST_CPUS` (pinned, the host and Walter stay off them) |

Each switch restarts Walter once (chat, API and telemetry are down for a few minutes).

## Switching

```bash
~/bin/game-mode      # AI -> game: pause the judge, restart Walter on GPU0, start linux-gaming on GPU1
~/bin/ai-mode        # game -> AI: shut linux-gaming down cleanly, Walter back to both GPUs, resume the judge
~/bin/gpu-mode status   # read-only: mode, Walter's GPUs and RAM, gaming VM, GPU1 driver, judge, host CPUs
~/bin/gpu-mode check    # read-only: game mode's pre-checks (host-mode check: host mode's; research-mode check: research mode's)
```

`--yes` skips the confirmation. Every step is checked. On a failure the script stops and says what state it left, and **`ai-mode` recovers from any partial state**: when in doubt, run `ai-mode`.

**game-mode** refuses to start unless:
- it isn't already in game mode or host mode (no state file in `~/.local/state/gpu-mode`; the failed check names the mode it found);
- `linux-gaming` is defined as the setup or final variant and is shut off;
- Walter is running, and its live and saved config both match the baseline (both GPUs, full RAM);
- GPU1 is on `vfio-pci` and `gaming-guard.service` is active;
- with `GAMING_VPN_CONF` set, the VPN hook is installed;
- no eval run or GPU guard is running;
- it's outside Walter's backup window (03:25–04:45 UTC);
- the host has at least 16 GiB `MemAvailable`;
- Walter is reachable and `coder` is loaded.

Then it:
1. pauses the judge, waiting up to 15 min for a running review;
2. waits up to 10 min for Walter to go idle, then shuts it down;
3. removes GPU1 from Walter's config and lowers its RAM;
4. starts Walter, pins it to `GAMING_HOST_CPUS`, and checks that it sees exactly GPU0 and that `coder` answers;
5. starts `gaming-nat` and `linux-gaming`. With `GAMING_VPN_CONF` set, starting `gaming-nat` brings the tunnel up first, and the script says whether it got a handshake. Other running VMs are moved onto `GAMING_HOST_CPUS` first (live only; their saved config is untouched).

**ai-mode**, from any state:
1. shuts `linux-gaming` down cleanly, asking before a forced stop;
2. stops `inference-gpu.service` if host mode's unit is installed and not plainly inactive, then checks that GPU1 is on `vfio-pci`;
3. gives Walter GPU1 and its full RAM back, then checks against the baseline;
4. starts Walter and checks the CUDA order and that `coder` and `coder-fast` answer;
5. gives the other VMs their CPUs back, stops `gaming-nat`, resumes the judge, and lists any "No review" placeholders written while it was paused;
6. warns if the host CPUs were not given back.

Rules:
- **Start the gaming VM only through `game-mode`.** Starting it from virt-manager in AI mode is refused by the hook ("... may run on the gaming cores"): Walter still holds GPU1 and every core.
- **Shutting the guest down from inside it is fine**, but you stay in game mode. Start it again with `virsh -c qemu:///system start linux-gaming` (or virt-manager), or run `ai-mode`.
- Don't use **Force Off** (`virsh destroy`) unless the guest is hung.

## What protects Walter and the host

- **The libvirt qemu hook** (`/etc/libvirt/hooks/qemu.d/10-linux-gaming`) acts only on `linux-gaming`:
  - **Strict allow-list on its XML:** GPU1's functions only; raw disks under `GAMING_VMS_DIR`, plus the one whole drive named in `GAMING_DATA_DISK` (if set); `gaming-nat` with `clean-traffic`; VNC on a unix socket only; no qemu command-line passthrough; no other host files or devices.
  - **The data disk:** the hook refuses any block device except `GAMING_DATA_DISK`, matched by its exact `/dev/disk/by-id` path. It also refuses that one if the host has anything on it mounted, uses it as swap, or has LVM, RAID or device-mapper on it. `gaming-setup.sh` checks the same, and that no other VM uses the drive, before it writes the hook or the VM definition.
  - **Before start:** GPU1 must be on `vfio-pci` and the guard table loaded. With GPU1, every other VM's threads must already be on `GAMING_HOST_CPUS`.
  - **While it runs**, host processes (`system.slice`, `user.slice`, `init.scope`) are moved onto `GAMING_HOST_CPUS`. On release every online CPU is written back first (systemd 255 keeps the last cpuset when `AllowedCPUs` is only cleared), then the property is cleared.
  - It guards against mistakes. It is not a security boundary: group `libvirt` is root-equivalent.
- **The `gaming_guard` nft table:** the guest on `virbr-gaming` reaches the public internet (libvirt NAT) and its own network's DHCP/DNS, nothing else: no host address, LAN, Walter, other VM networks or docker, and no IPv6. Moonlight works because the host opens the connections. `gaming-guard.service` loads it at boot; a libvirt network hook refuses to start `gaming-nat` without it.
- **With a [VPN exit](#vpn-exit-hide-the-hosts-address-optional)**, the same table also holds the kill switch: the guest's traffic leaves through `wg-gaming` or not at all.
- **Network and autostart:** `gaming-nat` and `linux-gaming` never autostart.

## One-time setup

1. **Site values.** All optional (defaults in [site.env.example](../../site.env.example), section "hypervisor: GPU modes"). Set at least `WALTER_DOMAIN` if Walter's libvirt domain is not called `walter`. The two scripts read the same keys: change them together and re-run `gaming-setup.sh hook` and `vm-setup`/`vm-final` afterwards.
2. **Baseline and hostdev snippets** (once, in AI mode, as the operator). `gpu-mode` restores Walter from these:
   ```bash
   install -d -m 700 ~/vm-backups && cd ~/vm-backups
   virsh -c qemu:///system dumpxml --inactive <walter-domain> > <walter-domain>-baseline.xml
   # GPU1's two functions as attachable snippets (hostdev-gpu1.xml = VGA .0, hostdev-gpu1a.xml = audio .1)
   python3 -I - <walter-domain>-baseline.xml 0000:03:00.0 0000:03:00.1 <<'EOF'
   import sys, xml.etree.ElementTree as ET
   want = sys.argv[2:]
   for h in ET.parse(sys.argv[1]).getroot().iter("hostdev"):
       a = h.find("source/address")
       bdf = "%04x:%02x:%02x.%x" % tuple(int(a.get(k), 16) for k in ("domain", "bus", "slot", "function"))
       if bdf in want:
           ET.ElementTree(h).write("hostdev-gpu1%s.xml" % ("" if bdf == want[0] else "a"))
   EOF
   ```
   Use the addresses from `GAMING_GPU_PCI`. Redo this after any change to Walter's XML (see [../README.md](../README.md#hardware-changes-gpus-risers-slots)).
3. **Install the switch scripts:** `ln -s <checkout>/hypervisor/gaming/{gpu-mode,game-mode,ai-mode} ~/bin/`. If `~/bin` isn't on your `PATH`, call them as `~/bin/game-mode`.
4. **Host prep:**
   - Download the Bazzite ISO (`bazzite-nvidia-open-stable-live-amd64.iso`) with its `-CHECKSUM`, `.sig` and `bazzite-cosign.pub` into `~/Downloads/gaming/`.
   - Run `sudo ./gaming-setup.sh` (plan), then `sudo ./gaming-setup.sh --apply`, which asks before each step.
   - The steps, in order:
     - **guard:** the nft table above;
     - **network:** `gaming-nat`;
     - **vpn:** nothing unless `GAMING_VPN_CONF` is set (see [VPN exit](#vpn-exit-hide-the-hosts-address-optional));
     - **storage:** the preallocated 160 GiB raw disk, and the ISO, copied and verified (sha256 and the pinned cosign key);
     - **packages:** `vainfo`;
     - **guests:** a longer libvirt-guests shutdown timeout;
     - **hook:** the qemu hook;
     - **vm:** the install variant;
     - **exporter:** the nft guard for the telemetry exporter (see [Telemetry](#telemetry)).
   - Afterwards run `sudo systemctl reload libvirtd`, so libvirt picks up the hooks. Each step prints its undo, and backups go to `/root/gaming-setup-<time>/`.
5. **Install Bazzite:** start the install variant (no GPU, VNC console, 16 GiB, 8 vCPUs) while Walter runs normally, install, enable sshd and shut it down.
6. **First boot with the GPU:**
   - `sudo ./gaming-setup.sh --apply vm-setup` (GPU1 plus a VNC console), then `~/bin/game-mode`.
   - Set up the guest as below, then `~/bin/ai-mode`.
   - Then `sudo ./gaming-setup.sh --apply vm-final` (GPU1 only, no virtual GPU, no console). **Play on the final variant**: on the setup variant the virtual GPU is primary and the desktop renders in software, so the stream lags.

### Guest setup (Bazzite)

- **Image:** `bazzite-nvidia-open:stable`. Check the GPU with `nvidia-smi`.
- **Display:** a dummy plug (or EDID emulator) in GPU1 gives the guest a display to render to. The guest only offers the modes in the plug's EDID: KWin custom modes are rejected on this setup (see Troubleshooting).
- **Automatic login, so Sunshine runs without a console:**
  - `/etc/plasmalogin.conf.d/50-autologin.conf` with `[Autologin]`, `User=<guest user>`, `Session=plasma.desktop`;
  - no lock screen: `kwriteconfig6 --file kscreenlockerrc --group Daemon --key Autolock false`, and the same with `--key LockOnResume false`.
- **Sunshine** (Flatpak `dev.lizardbyte.app.Sunshine`):
  - **Config:** `~/.var/app/dev.lizardbyte.app.Sunshine/config/sunshine/sunshine.conf`
    ```
    capture = kwin
    output_name = HDMI-A-1            # the dummy plug's connector
    encoder = nvenc
    hevc_mode = 2
    origin_web_ui_allowed = lan
    address_family = ipv4
    upnp = disabled
    csrf_allowed_origins = https://<GAMING_SUBNET>.10:47990
    ```
  - **The KWin screencast permission is required:** copy the Flatpak's desktop file to `~/.local/share/applications/dev.lizardbyte.app.Sunshine.desktop` and add `X-KDE-Wayland-Interfaces=zkde_screencast_unstable_v1`. Don't use `KWIN_WAYLAND_NO_PERMISSION_CHECKS`.
  - **Service:** enable the user service `app-dev.lizardbyte.app.Sunshine.service`.
  - **Pairing:** pair from Moonlight on the host. Moonlight shows the PIN; enter it in Sunshine's web UI at `https://<GAMING_SUBNET>.10:47990`.
- **Updates:** Bazzite's `uupd.timer` updates the image in the background. Bazzite 45 (Plasma 6.8.2) breaks Flatpak Sunshine's KWin capture ([ublue-os/bazzite#6253](https://github.com/ublue-os/bazzite/issues/6253)).
  - **Until that is fixed:** stay on 44 (`sudo rpm-ostree rollback`, reboot), then `sudo systemctl disable --now uupd.timer`.
  - **Order matters:** each image keeps its own `/etc`, so disable the timer *after* booting the image you keep.
  - **Re-enable updates** once the bug is fixed.
- **Games:** Steam is preinstalled. If a game hangs the GPU (`Xid 109` in `journalctl -k`), try another Proton version before anything else (see Troubleshooting).

### Extra drive for the game library (optional)

A whole spare drive can go to the guest as a second disk (`vdb`), so games don't fill `linux-gaming.raw`. The guest owns the drive: it partitions and formats it.

1. **Empty the drive on the host** and make sure nothing on the host mounts it (no fstab entry).
2. **Name it in site.env** by its stable path, never `/dev/nvmeN` (those numbers change when drives are added):
   ```
   GAMING_DATA_DISK=/dev/disk/by-id/nvme-<model>_<serial>
   ```
   `ls -l /dev/disk/by-id/ | grep -v part` lists the names.
3. **In AI mode, with the VM shut off:** `sudo ./gaming-setup.sh --apply hook`, then `sudo systemctl reload libvirtd`, then `sudo ./gaming-setup.sh --apply vm-final`.
   - Both steps first check that the drive is a whole disk, that the host doesn't mount it or use it as swap, that no LVM, RAID or device-mapper is on it, and that no other VM uses it.
   - `vm-final` redefines the VM because its disks changed. The drive is attached raw with `discard='unmap'`, so the guest's TRIM reaches the drive (QLC drives need it to stay fast).
4. **In the guest**, the drive is `/dev/disk/by-id/virtio-games`:
   ```
   sudo mkfs.ext4 -L games /dev/disk/by-id/virtio-games
   sudo mkdir -p /var/mnt/games
   echo 'LABEL=games /var/mnt/games ext4 defaults,noatime,nofail 0 2' | sudo tee -a /etc/fstab
   sudo systemctl daemon-reload && sudo mount /var/mnt/games && sudo chown "$USER:" /var/mnt/games
   ```
   Then Steam, Settings, Storage, add `/var/mnt/games`. Enable `fstrim.timer` if it is off (`systemctl is-enabled fstrim.timer`).
5. **Undo:** remove the key from site.env, run steps 3 again (the hook then refuses the drive, and `vm-final` drops it), and remove the guest's fstab line.

## VPN exit: hide the host's address (optional)

For modded games, emulators and anything else you don't want tied to your home connection. With `GAMING_VPN_CONF` set, everything the guest sends to the internet leaves through a WireGuard tunnel (`wg-gaming`) that ends on the **host**, not in the guest. Game servers, peers, mod sites and trackers see the VPN's address; your ISP sees one encrypted UDP flow to the VPN.

```
linux-gaming --virbr-gaming--> host: ip rule "iif virbr-gaming" -> table 51888 -> wg-gaming ==> VPN exit --> internet
                               host, Walter, the edge tunnel: main table, unchanged
Moonlight <--virbr-gaming--> Sunshine: local, never in the tunnel
```

**What enforces it** (all on the host, so a mod, a game or a compromised guest can't switch it off):

- **Kill switch.** `gaming_guard` drops every packet from the guest that would leave through anything but `wg-gaming`. Tunnel down, peer dead, config removed: the guest is offline. It never falls back to the host's connection.
- **DNS.** Every DNS query from the guest (to the bridge's dnsmasq or to a hard-coded server) is redirected to the VPN's resolver, through the tunnel. The host's resolver and your ISP's never see the guest's names.
- **No IPv6**, as before, so there is no second path.
- **The host is not in the tunnel.** `wg-quick` runs with `Table = off`: no routes and no DNS change on the host. Only packets arriving on `virbr-gaming` look up the tunnel's table. Nothing from the tunnel's far side reaches a host service or anything but the guest's replies.
- **The provider's config is data.** `gaming-setup.sh` copies only the keys, the IPv4 address, the MTU and the endpoint into `/etc/wireguard/wg-gaming.conf`. A `PostUp`, `Table` or `DNS` line in the source never reaches `wg-quick`.
- **On demand.** A libvirt network hook starts the tunnel when `gaming-nat` starts and stops it when `gaming-nat` stops (`ai-mode`). Outside game mode the host has no connection to the VPN.
- **Allow list (your own exit only).** With `GAMING_VPN_ALLOW_CONF` set, the same hook first opens the exit's WireGuard port for this host's current public address, and closes it for everyone when the tunnel stops: see [vpn-exit, Allow list](vpn-exit/README.md#allow-list).

### What it hides, and what it doesn't

| Hidden from the services the guest talks to | Not hidden |
|---|---|
| your public IP address and ISP | **accounts.** A Steam, Nintendo, Discord or Google account you log in to is you, VPN or not. For anything that must not link back, use an account made and only ever used behind the tunnel |
| your location (they see the exit's) | **who rents the exit.** The VPN provider or cloud host knows the address you connect from, and who pays |
| the guest's DNS lookups, from your ISP | the fact that you use a VPN (the exit's address shows it; your ISP sees the tunnel) |
| | the guest's hardware as a game sees it (GPU model, CPU model, that it is a VM) |

**Picking the exit.** Any WireGuard endpoint works; the config file is the only interface.

- **A commercial WireGuard VPN** is the better fit for "not tied to me": the exit address is shared by many customers, and some take cash or a voucher instead of a card. Download a plain WireGuard config for one server.
- **Your own cloud VM** (DigitalOcean, AWS, ...) gives a stable address and full control, but the address is yours alone and the account is billed to you: it hides your home address from game servers, not your identity from anyone who can ask the provider. **Never use Covenant** (the edge) for this: its address is published in DNS under your domain. Use a separate VM, ideally in a separate account. [vpn-exit/](vpn-exit/README.md) is Terraform for exactly that on AWS; a by-hand server is in [Your own exit](#your-own-exit) below.
- Either way, cloud and VPN addresses are flagged by some services: some games, anti-cheat systems and stores refuse them or ask for extra verification. Online play with modified game files can get an account banned whatever address it comes from.
- A SOCKS proxy is not a substitute: it carries only the programs configured to use it, usually not UDP (most game traffic), and everything else leaks.

### Setup

Do this in AI mode, with the VM shut off.

1. **Put the WireGuard client config on the host**, root-only. It must be a full-tunnel config (`AllowedIPs = 0.0.0.0/0`) with one `[Peer]` and a `DNS = <IPv4>` line (the resolver the guest's DNS is sent to; a commercial config has one):
   ```bash
   sudo install -d -m 700 /etc/wireguard
   sudo install -o root -g root -m 600 ~/Downloads/<provider>.conf /etc/wireguard/gaming-exit.conf
   shred -u ~/Downloads/<provider>.conf
   ```
   Don't run `wg-quick up` on that file: as written by a provider it would route the whole host, Walter included, through the VPN.
2. **Name it in site.env:**
   ```
   GAMING_VPN_CONF=/etc/wireguard/gaming-exit.conf
   ```
3. **Apply:** `sudo ./gaming-setup.sh guard vpn` (plan), then `sudo ./gaming-setup.sh --apply guard vpn`, then `sudo systemctl reload libvirtd`.
   - **guard** reloads `gaming_guard` as the VPN variant (kill switch, DNS redirect).
   - **vpn** installs `wireguard-tools` if missing, writes `/etc/wireguard/wg-gaming.conf` and the hook `/etc/libvirt/hooks/network.d/20-gaming-vpn`, then brings the tunnel up once to prove the keys and the endpoint (a handshake within 10 s) and takes it down again. Where NetworkManager is installed it also writes `/etc/NetworkManager/conf.d/90-gaming-vpn.conf`, which marks `wg-gaming` unmanaged, so the desktop shows no "connection failed" notification each time the tunnel stops.
4. **`~/bin/game-mode`.** Step 5 prints `VPN exit: wg-gaming is up: ...`, or a warning when there was no handshake (the game starts, without internet).

### Verify

In the guest (ssh, or a terminal in the stream):

```bash
curl -4 https://ifconfig.co          # the exit's address, not your home address
curl -4 https://ifconfig.co/json     # its ISP ("asn_org") and country: the VPN's, not yours
resolvectl query example.com         # answers; then run a DNS leak test in the browser: only the VPN's resolvers may show
```

On the host:

```bash
~/bin/gpu-mode status                               # guest VPN exit: wg-gaming is up ...
sudo wg show wg-gaming                              # latest handshake under 3 minutes, transfer counters rising
sudo nft list table inet gaming_guard               # the dnat counter rises with the guest's DNS lookups
curl -4 https://ifconfig.co                         # the host itself: still your normal address
```

**Test the kill switch once:** while the guest runs, `sudo systemctl stop wg-quick@wg-gaming`. In the guest `curl -4 --max-time 5 https://ifconfig.co` must now time out, and the counter on `oifname != "wg-gaming"` rises. `sudo systemctl start wg-quick@wg-gaming` brings it back.

### Your own exit

On AWS, use the Terraform in [vpn-exit/](vpn-exit/README.md): it builds the server below without SSH, and a helper writes the client config. By hand, anywhere else: a small VM with a public IPv4 address, UDP port 51820 open in the provider's firewall, and nothing else on it:

```bash
sudo apt install -y wireguard-tools && umask 077
wg genkey | sudo tee /etc/wireguard/server.key | wg pubkey          # prints the server's public key
wg genkey | tee client.key | wg pubkey                              # prints the client's public key
sudo tee /etc/wireguard/wg0.conf >/dev/null <<EOF
[Interface]
Address = 10.99.0.1/24
ListenPort = 51820
PrivateKey = $(sudo cat /etc/wireguard/server.key)
PostUp = sysctl -qw net.ipv4.ip_forward=1; iptables -t nat -A POSTROUTING -s 10.99.0.0/24 -o $(ip -4 route show default | awk '{print $5; exit}') -j MASQUERADE
PostDown = iptables -t nat -D POSTROUTING -s 10.99.0.0/24 -o $(ip -4 route show default | awk '{print $5; exit}') -j MASQUERADE
[Peer]
PublicKey = <the client's public key>
AllowedIPs = 10.99.0.2/32
EOF
sudo systemctl enable --now wg-quick@wg0
```

The client config for step 1 (then delete `client.key` from the VM):

```
[Interface]
PrivateKey = <contents of client.key>
Address = 10.99.0.2/32
DNS = 9.9.9.9
[Peer]
PublicKey = <the server's public key>
Endpoint = <the VM's public address>:51820
AllowedIPs = 0.0.0.0/0
```

### Files and secrets

| Name | Path | Mode | Source |
|---|---|---|---|
| the exit's client config (private key) | the path in `GAMING_VPN_CONF` | root:root 0600 | from the VPN provider, or written by hand; never in site.env or the repo |
| the installed tunnel config (same key) | `/etc/wireguard/wg-gaming.conf` | root:root 0600 | written by the `vpn` step; don't edit it |
| the hook | `/etc/libvirt/hooks/network.d/20-gaming-vpn` | root 0755 | written by the `vpn` step |
| NetworkManager: leave `wg-gaming` alone | `/etc/NetworkManager/conf.d/90-gaming-vpn.conf` | root 0644 | written by the `vpn` step where NetworkManager is installed; no secret |
| the allow list's config (an access key for one firewall rule) | the path in `GAMING_VPN_ALLOW_CONF` | root:root 0600 | optional, from [vpn-exit](vpn-exit/README.md#deploy); never in site.env or the repo |
| root's copy of `gaming-vpn-allow` | `/usr/local/sbin/gaming-vpn-allow` | root 0755 | installed by the `vpn` step when that key is set |
| the allow list's unit | `/etc/systemd/system/gaming-vpn-allow.service` | root 0644 | written by the `vpn` step when that key is set: start opens the exit's port, stop closes it. The hook starts and stops it (libvirtd's AppArmor profile lets a hook use `systemctl`, not run a program under `/usr/local`); no secret |
| tunnel status for `gpu-mode` | `/run/gaming-vpn.status` | 0644 | written by the hook: `handshake` or `no-handshake` |

To rotate the key or change server: replace the file in `GAMING_VPN_CONF`, then `sudo ./gaming-setup.sh --apply guard vpn` (guard too: the resolver may have changed).

### Undo

Remove `GAMING_VPN_CONF` (and `GAMING_VPN_ALLOW_CONF`) from site.env, then `sudo ./gaming-setup.sh --apply vpn guard` and `sudo systemctl reload libvirtd`. The vpn step removes the tunnel config and the hook; the guard step reloads the plain table. Then delete the provider's file. Until the guard step has run, the guest stays offline.

## Telemetry

`gaming-exporter` lets Walter's telemetry page show the GPU mode, the gaming VM and the guest's GPU, and in host mode (see [../inference/README.md](../inference/README.md)) GPU1 as the host sees it. It's a small Python (stdlib only) HTTP exporter. It runs on the hypervisor as the operator's `systemd --user` unit `gaming-exporter.service`, and Walter's Prometheus scrapes it as job `hypervisor`, every 5 s.

```
gaming-exporter (host, operator) --> ${HYPERVISOR_BRIDGE_IP}:9188/metrics <-- Walter's Prometheus <-- telemetry app
        | ssh (host -> guest only)
        v
  linux-gaming: nvidia-smi, pgrep sunshine, ss
  (host mode only: the host's own nvidia-smi, for GPU1 alone; nothing is asked of the inference container)
```

**What it exports.** A background thread collects every 5 s. A request only gets the cached text and never runs a command.

| Metrics | Source |
|---|---|
| `hv_gpu_mode_state{mode}`, `hv_gpu_mode_phase{phase}`, `hv_gpu_mode_since_seconds` | `~/.local/state/gpu-mode` (absent = AI mode; `mode` is `split` in game mode and `host` in host mode; `phase` is `done` once the mode is up) |
| `hv_gpu_mode_switch_active{direction}` | the flock on `~/.local/state/gpu-mode.lock`, read passively from `/proc/locks`, and the `/proc/*/cmdline` of a running `game-mode` / `host-mode` / `ai-mode` / `gpu-mode game\|host\|ai`. `direction` is `to-game`, `to-host`, `to-ai`, or `unknown` (lock held, no such process found) |
| `hv_gaming_vm_running`, `hv_gaming_vm_state{state}`, `hv_gaming_vm_vcpus`, `..._cpu_seconds_total`, `..._memory_bytes`, `..._disk_{read,write}_bytes_total`, `..._net_{rx,tx}_bytes_total` | `virsh -c qemu:///system domstats linux-gaming --raw` |
| `hv_gaming_guest_up`, `hv_gaming_guest_poll_seconds` | the last guest poll |
| `hv_gaming_gpu_info{name}`, `hv_gaming_gpu_{utilization,encoder_utilization}_percent`, `..._memory_{used,total}_bytes`, `..._temperature_celsius`, `..._power{,_limit}_watts`, `..._sm_clock_mhz`, `..._fan_percent`, `..._pcie_link_{gen,width}` | the guest's `nvidia-smi --query-gpu` |
| `hv_gaming_sunshine_running`, `hv_gaming_stream_active` | `pgrep -x sunshine` in the guest. A stream is active while Sunshine's video UDP port (base port + 9, so 47998) is bound: Sunshine opens it when a session starts and closes it when the last one ends |
| `hv_host_gpu_up`, `hv_host_gpu_info{name}`, `hv_host_gpu_*` (the same twelve fields as `hv_gaming_gpu_*`) | the host's `nvidia-smi --id=<first address of GAMING_GPU_PCI> --query-gpu`, in host mode only (see below) |
| `hv_host_allowed_cpus{slice,cpus}` | `/sys/fs/cgroup/{system.slice,user.slice,init.scope}/cpuset.cpus.effective` |
| `hv_exporter_build_info`, `hv_exporter_collect_seconds` | the exporter |

**Guest metrics** are present only while the guest answers, so there are no stale values. The guest is polled only while `linux-gaming` runs. Each poll is one ssh command through a persistent master connection, whose control socket is in `$XDG_RUNTIME_DIR/gaming-exporter/`, mode 0700. The ssh options are `IdentitiesOnly`, `BatchMode`, no agent forwarding and no forwardings. **The guest's output is untrusted:**
- reads are capped at 16 KiB, and the output must have the exact section shape;
- only numbers, in range, are kept, and `[N/A]` drops that metric;
- the GPU name is reduced to `[A-Za-z0-9 ._-]`, at most 64 characters.

**Host GPU metrics** exist only in host mode, when GPU1 is on the host's `nvidia` driver for the inference container. The exporter runs `nvidia-smi` only when all of these hold, and it checks them again before every poll:
- the state file says `mode=host` and `phase=done`;
- no mode switch is running (lock and process scan, as above);
- the sysfs driver link of GPU1 (`/sys/bus/pci/devices/<address>/driver`) points to `nvidia`. The address is the first one in `GAMING_GPU_PCI`, and it must look like a PCI address.

Otherwise it runs nothing and exports only `hv_host_gpu_up 0`. This matters: with no card on the `nvidia` driver, `nvidia-smi` makes the kernel load and unload the module, on a host whose cards belong to `vfio-pci`. The state file alone isn't enough, because it can still say `host`/`done` while `ai-mode` has `inference-gpu` unbind the card. `nvidia-smi` runs as the operator (no root, no API key), is limited to 5 s and 4 KiB, and its output is parsed with the same strict rules as the guest's. A failed poll gives `hv_host_gpu_up 0` and one journal line (`collect host-gpu: ...`).

**Access.** The exporter listens on `${HYPERVISOR_BRIDGE_IP}:9188` only (`IP_FREEBIND`, so it can start before the bridge has its address). The nft table `inet gaming_exporter_guard` lets only `${BACKEND_LAN_IP}` reach that port; loopback is also allowed. `gaming-setup.sh`'s `exporter` step installs the table from `gaming-exporter-guard.nft.tmpl`, and `gaming-exporter-guard.service` loads it at boot. The step also adds the table to `nft-guard-check`. Paths other than `/metrics` and `/healthz` return 404.

**Install:**
1. Run `sudo ./gaming-setup.sh exporter` (plan), then `sudo ./gaming-setup.sh --apply exporter`.
2. As the operator, who needs lingering (`loginctl enable-linger`), install the unit:
   ```bash
   ln -s <checkout>/hypervisor/gaming/gaming-exporter ~/bin/
   install -m 644 <checkout>/hypervisor/gaming/gaming-exporter.service ~/.config/systemd/user/
   # the guest account, if it differs from yours (operator-local, never committed):
   printf 'GAMING_GUEST_USER=<guest user>\n' > ~/.config/deck/gaming-exporter.env
   systemctl --user daemon-reload && systemctl --user enable --now gaming-exporter
   ```
   The exporter reads `HYPERVISOR_BRIDGE_IP`, `GAMING_SUBNET` and `GAMING_GPU_PCI` from `~/.config/deck/site.env` (parsed, never sourced). Optional overrides go in `~/.config/deck/gaming-exporter.env`:
   - `GAMING_GUEST_USER`;
   - `GAMING_GUEST_KEY` (default `~/.ssh/id_linux_gaming`);
   - `GAMING_SUNSHINE_PORT` (Sunshine's `port`, default 47989);
   - `GAMING_EXPORTER_BIND` (`ADDR:PORT`, for tests).

   The guest's host key must already be in `~/.ssh/known_hosts`: ssh it once by hand.
3. Walter's side (the `hypervisor` scrape job) is deployed with `walter/deploy.sh`.

**Verify:**
```bash
systemctl --user status gaming-exporter        # active; journal shows "listening on <bridge ip>:9188"
curl -s http://${HYPERVISOR_BRIDGE_IP}:9188/metrics | grep -v '^#'
curl -s http://${HYPERVISOR_BRIDGE_IP}:9188/healthz       # ok
sudo nft list table inet gaming_exporter_guard            # counters: Walter's scrapes accepted
```
In AI mode, `hv_gaming_vm_running` is 0, `hv_host_gpu_up` is 0 and there are no `hv_gaming_gpu_*` lines. In game mode, `hv_gaming_guest_up` is 1 and `hv_host_gpu_up` stays 0. In host mode, `hv_gpu_mode_state{mode="host"}` is 1, `hv_host_gpu_up` is 1 and the other `hv_host_gpu_*` lines exist; after the next `ai-mode` they're gone again. On Walter, `up{job="hypervisor"}` is 1. From any other machine, the port times out.

**Rollback:**
- `systemctl --user disable --now gaming-exporter`, then `rm ~/.config/systemd/user/gaming-exporter.service ~/bin/gaming-exporter`, then `systemctl --user daemon-reload`;
- as root: `systemctl disable --now gaming-exporter-guard.service; rm /etc/gaming-exporter-guard.nft /etc/systemd/system/gaming-exporter-guard.service`, then `systemctl daemon-reload`. The `nft-guard-check` entry is skipped once the unit file is gone.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Starting `linux-gaming` fails: "hook ... may run on the gaming cores" | Started in AI mode: use `~/bin/game-mode`. In game mode: the VM it names was started after the switch; run `ai-mode`, then `game-mode`, which moves every running VM off those cores. |
| Moonlight: "Server certificate mismatch (error 401)" | Usually Sunshine failed to start capture, not a certificate problem. Check `~/.var/app/dev.lizardbyte.app.Sunshine/config/sunshine/sunshine.log`. `zkde_screencast_unstable_v1 not found in registry`: the KWin permission file is missing, or the guest updated to Bazzite 45 (see Updates). |
| Stream is very laggy | The setup variant is defined (virtual GPU primary). Switch to `vm-final`. Then check Moonlight's stats overlay (Ctrl+Alt+Shift+S). |
| A resolution is missing, or `kscreen-doctor` says "The driver rejected the output configuration" | The guest only gets the plug's EDID modes. Most cheap HDMI "2.1" plugs advertise TMDS 600 MHz and no FRL: 5120x1440 needs about 940 MHz at 120 Hz. For an ultrawide monitor, use a DisplayPort EDID emulator that copies the monitor's EDID. It must store all EDID blocks: high-refresh ultrawide modes are often in a third, DisplayID block (384 bytes in all). DP 1.4 (HBR3) carries 5120x1440 at 120 Hz; 144 Hz needs DSC. |
| A game closes, with `NVRM: Xid ... 109 ... CTX SWITCH TIMEOUT` in the guest's `journalctl -k` | The GPU hung on the game's work. Seen with ray tracing on Proton Experimental; a stable Proton release fixed it. Check power and temperature during play with `nvidia-smi --query-gpu=temperature.gpu,power.draw,clocks_event_reasons.active --format=csv -l 2`. |
| `gpu-mode status` shows the host CPUs limited in AI mode | The hook's release did not restore them (fixed in the current hook). Run `for u in system.slice user.slice init.scope; do sudo systemctl set-property --runtime $u AllowedCPUs=0-$(( $(nproc --all) - 1 )) && sudo systemctl set-property --runtime $u AllowedCPUs=; done`, then `sudo ./gaming-setup.sh --apply hook`. |
| `gaming-setup.sh` stops: "GAMING_DATA_DISK ... has a mounted filesystem", "holds /...", or "is already used by domain ..." | The drive in `GAMING_DATA_DISK` is in use on the host or by another VM. Check the by-id name (`readlink -f` on it), unmount it and remove its fstab line, or pick the right drive. |
| Starting `linux-gaming` fails: "hook ... block disk ... (only GAMING_DATA_DISK may be a block device)" | The VM definition has a block device that isn't `GAMING_DATA_DISK`, or the key changed and the hook is older. Re-run `gaming-setup.sh --apply hook`, reload libvirtd, then `--apply vm-final`. |
| `game-mode` warns "VPN exit: wg-gaming is up but had NO handshake", or the guest has no internet | The tunnel has no working peer, and the kill switch keeps the guest offline. `sudo wg show wg-gaming`: no "latest handshake" means wrong keys, a wrong or unreachable endpoint, or an expired VPN account. Fix the file in `GAMING_VPN_CONF`, then `sudo ./gaming-setup.sh --apply guard vpn` (the vpn step tests the handshake). With an allow list, a line "gaming-vpn hook: could not open the exit's port" above it means the exit still refuses this host: run `sudo systemctl restart gaming-vpn-allow; journalctl -u gaming-vpn-allow -n 5` to see why (no internet, a deleted access key, or a rule replaced by Terraform: write the config again, vpn-exit step 6). |
| Starting `gaming-nat` fails: "gaming-vpn hook: gaming_guard has no kill switch" | `GAMING_VPN_CONF` is set but the loaded guard is the plain variant. `sudo ./gaming-setup.sh --apply guard`. |
| Some sites or downloads stall in the guest, small requests work | A tunnel MTU problem. Add `MTU = 1380` (or lower) under `[Interface]` in the file in `GAMING_VPN_CONF`, then `--apply guard vpn`. |
| `ai-mode` stops: "GPU1 is on '...', not vfio-pci" | Host mode's unit did not give the card back. See Recovery in [../inference/README.md](../inference/README.md#recovery-and-rollback). |
| `ai-mode` stops: "Walter's config does not match the baseline" | Restore it: `virsh -c qemu:///system define ~/vm-backups/<walter-domain>-baseline.xml`, then re-run `ai-mode`. |

## Undo

`ai-mode` first. Then remove the exporter (see Telemetry, Rollback). Then, as root:
- `virsh undefine --nvram linux-gaming`;
- `virsh net-destroy gaming-nat; virsh net-undefine gaming-nat`;
- the VPN exit, if set up: `systemctl stop wg-quick@wg-gaming; rm /etc/wireguard/wg-gaming.conf /etc/libvirt/hooks/network.d/20-gaming-vpn /usr/local/sbin/gaming-vpn-allow /etc/systemd/system/gaming-vpn-allow.service /etc/NetworkManager/conf.d/90-gaming-vpn.conf` and the files in `GAMING_VPN_CONF` and `GAMING_VPN_ALLOW_CONF`;
- `rm /etc/libvirt/hooks/qemu.d/10-linux-gaming /etc/libvirt/hooks/network.d/10-gaming-guard`, then `systemctl reload libvirtd`;
- `systemctl disable --now gaming-guard.service; rm /etc/gaming-guard.nft /etc/systemd/system/gaming-guard.service`, then `systemctl daemon-reload`;
- `rm -r ${GAMING_VMS_DIR}`.

`gaming-setup.sh` prints each of these per step.
