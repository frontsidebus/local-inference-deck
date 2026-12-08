# Host inference container (Phase 3 pilot)

**Status: pilot, written 2026-12-04. By 2026-12-05 it had passed gates 1, 3, 4, 6 and 7 on the hardware: handoff in, first load, speed, three handoffs out, and game mode after a host session without a reboot.** The numbers are under [Gates](#gates). Still open is the list after the gates: MTP, the eval gate's serving identity and the container image pin. The optional gateway route ([Through the gateway](#through-the-gateway)) first ran on the hardware on 2026-12-06.

Phase 3 moves inference out of the Walter VM into an unprivileged Incus container on the host's NVIDIA driver, with llama-swap starting native `llama-server` binaries instead of Docker containers. This directory is the first step: one card, one model.

- **Card:** GPU1, the same card game mode lends to the gaming VM (`GAMING_GPU_PCI`).
- **Model:** Qwen4-35B-A3B (unsloth UD-IQ4_XS), served as `qwen4` by llama-swap in the container.
- **Reach:** the host's loopback only by default, `http://127.0.0.1:18080`. Nothing in Walter, the gateway or the edge changes unless you turn on the optional route [through the gateway](#through-the-gateway).

## How it works

Both cards still boot on `vfio-pci`, and Walter still owns both in AI mode. `host-mode` is a third GPU mode next to `game-mode` and `ai-mode`:

| Mode | Walter | GPU1 |
|---|---|---|
| `ai-mode` | both GPUs, full RAM | Walter (`vfio-pci`) |
| `game-mode` | GPU0, less RAM | gaming VM (`vfio-pci`) |
| `host-mode` | GPU0, less RAM | host `nvidia` driver, inference container |

`host-mode` runs game mode's first four steps (pause the judge, restart Walter on GPU0 with `WALTER_SPLIT_MEM_GIB`), then starts root's `inference-gpu.service`. That unit moves GPU1's VGA function from `vfio-pci` to `nvidia` and starts the container. `ai-mode` stops the unit (container off, card back on `vfio-pci`) before it gives Walter both cards again.

In host mode `coder` stays up in Walter. `coder-fast`, the two-GPU models (`big`, `vision`, `hermes`, `flash`, lab) and the judge are off until `ai-mode`, as in game mode.

| File | What it is |
|---|---|
| `inference-setup.sh` | root, one-time setup; a plan by default, `--apply [steps]` to change things |
| `inference-api-guard.nft.tmpl` | the nft guard of the optional `gateway` step: only Walter reaches the API on the bridge |
| `inference-gpu`, `inference-gpu.service` | root's helper and unit for the card handoff; the unit is never enabled at boot |
| `llama-swap.yaml` | the container's llama-swap config (native binaries) |
| `fetch-models.sh` | downloads the model files, pinned by repo commit, size and sha256 |
| `gateway-key.sh` | copies the container's API key to Walter's gateway, for the optional route |
| `../gaming/gpu-mode` | `host-mode` / `gpu-mode host` |

The container is unprivileged with an isolated id map, has no network device, sees the models directory read-only, and runs llama-swap and `llama-server` as uid 10010. Only trusted inference code runs in it: the agent sandbox stays in a VM.

### Idle card

While the card is on the host's driver, `inference-gpu start` turns on the driver's persistence mode, and `stop` turns it off before the unbind. Without it, a card that no process has open is initialised and shut down again by every `nvidia-smi` call, and the gaming exporter makes one every 5 s.

Measured on 2026-12-08 in a session with no model loaded: the driver's kernel thread (`nv_open_q`) used about a third of a core, the kernel logged `knvlinkCoreShutdownDeviceLinks_IMPL` 12 times a minute, and audio on the host dropped out. With the card held open by one process, both stopped. Checked by the operator on the hardware the same day, with the new helper installed: after `host-mode`, `nvidia-smi --query-gpu=persistence_mode --format=csv,noheader` printed `Enabled`, the kernel log stayed quiet and the audio was clean, and `ai-mode` returned the card.

## One-time setup

Run in AI mode. Each step shows what it will do and asks first.

```bash
cd hypervisor/inference
sudo ./inference-setup.sh                  # plan only
sudo ./inference-setup.sh --apply headless helper incus models
./fetch-models.sh --list                   # 32 GB; needs that plus 5 GB free under INFERENCE_MODELS_DIR
./fetch-models.sh
sudo ./inference-setup.sh --apply container
ln -s "$PWD/../gaming/gpu-mode" ~/bin/host-mode
```

`INFERENCE_MODELS_DIR` (default `/data/inference`) is the only new site key.

`~/bin/ai-mode`, `game-mode` and `gpu-mode` must run the same `gpu-mode` file as `host-mode` (`readlink -f ~/bin/ai-mode ~/bin/host-mode` prints one path twice). A `gpu-mode` from before this pilot does not know the unit: its `ai-mode` cannot leave host mode. If they differ, for example while this branch is checked out next to the main checkout, link all four names to this checkout's file, or leave host mode with `host-mode ai`, which is `ai-mode` from this file.

Before the first `host-mode`, check NVIDIA's latest driver bulletin against the host's driver (`dpkg -l nvidia-driver-580-open`). On 2026-12-04 the host had 580.196.07; the fixed R580 version for the September 30, 2026 bulletin was not confirmed.

## A session

```bash
host-mode                                  # asks once; Walter restarts on GPU0
KEY=$(sudo incus exec inference -- cat /etc/llama-swap/api-key)
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:18080/v1/models
ai-mode                                    # container off, GPU1 back to Walter
```

`host-mode check` runs host mode's pre-checks and changes nothing. `gpu-mode status` shows the state file, GPU1's driver and the unit.

**Do not run `nvidia-smi` on the host in AI mode or game mode.** With no card on the `nvidia` driver, it makes the kernel load the module and unload it again at once (`NVRM: No NVIDIA devices probed` in the kernel log). That is harmless, but it is not a pure read. Use `gpu-mode status` there.

## Through the gateway

Optional, and off until you do the steps below. With it, a gateway key reaches the model as `host/qwen4`, from the same API host as every other model:

```
client -> edge -> LiteLLM on Walter -> ${HYPERVISOR_BRIDGE_IP}:18080 on the host -> the container's llama-swap
```

`host/qwen4` answers only in host mode. In AI mode and game mode the container is off, nothing listens on the port, and a request fails at once with a connection error. It is a pilot route, not a stable alias: it is in no contract (`contracts/gateway.yaml`), client catalog or gate manifest, and it may be renamed.

What guards the new listener:

- **nft table `inet inference_api_guard`:** only Walter's address reaches port 18080 on the bridge address; everything else is dropped. It is loaded at boot and, where `nft-guard-check` is installed, reloaded within 5 minutes if it goes missing.
- **`inference-gpu` refuses to start the container** when it has a listener outside loopback and the table is not loaded.
- **The container's API key** is still required. Only LiteLLM holds it on Walter.

The guard works by address, so any process on Walter that can open a connection to the bridge address reaches the port. The key is what separates the gateway from the rest of Walter, as with Walter's own llama-swap key.

Set it up in this order. The first step is on the hypervisor, in any mode. `helper` reinstalls `inference-gpu`, so the installed copy has the guard check:

```bash
cd hypervisor/inference
sudo ./inference-setup.sh helper gateway             # plan only
sudo ./inference-setup.sh --apply helper gateway     # the newer inference-gpu; then the guard; then the proxy device api-walter
```

Then give Walter's gateway the container's key. Run this as the operator in host mode (the container must be running). The key travels on stdin and is never printed:

```bash
./gateway-key.sh
```

Then set `HOST_INFERENCE="1"` in site.env and deploy Walter (`walter/deploy.sh`, dry run first). The deploy renders the route into `litellm.yaml`, recreates LiteLLM with the key, and adds `host/qwen4` to the allow-lists of the harness and user keys. Open WebUI's key and the digest's key do not get it. A live deploy with `HOST_INFERENCE` set and no key in `/srv/gateway/.env` stops before it changes anything.

Check it from a client, in host mode:

```bash
curl -s https://${SPARK_API_HOST}/v1/chat/completions -H "Authorization: Bearer $(cat ~/.config/spark/opencode.key)" \
  -H 'Content-Type: application/json' \
  -d '{"model":"host/qwen4","max_tokens":2048,"messages":[{"role":"user","content":"Say pong"}]}'
```

To turn it off: remove `HOST_INFERENCE` from site.env and deploy; then run the undo lines the `gateway` step prints.

## Gates

Record the results in the PR or in `walter/llama-swap/BENCHMARKS.md` before the next migration step.

1. **Handoff in:** `host-mode` finishes; `nvidia-smi` on the host lists one 3090; `lsmod` shows `nvidia` and `nvidia_uvm` and neither `nvidia_drm` nor `nvidia_modeset`; the desktop session is unaffected.
2. **Container:** `sudo incus exec inference -- nvidia-smi` works unprivileged; `systemctl status llama-swap` in the container is active.
3. **First load:** `qwen4` loads at 131072 context. Note VRAM after load, load time, and that the 11.5 GB n-gram table is read on demand and not resident (container RSS).
4. **Speed:** decode and prompt tokens/s at 512, 8k and 32k prompt tokens.
5. **Walter:** `coder` keeps answering throughout.
6. **Handoff out, three times:** `ai-mode` returns the card and Walter comes back with both GPUs and `coder-fast`. A hang here is the main risk of the runtime handoff.
7. **Game mode still works** after a host-mode session without a reboot.

First run, 2026-12-04:

| Gate | Result |
|---|---|
| 1 Handoff in | passed; the bind took about 2 s |
| 3 First load | passed; `qwen4` loaded at 131072 context using 21.3 GiB of 24 GiB VRAM. `llama-server` RSS stayed under 1 GiB, with the n-gram table in page cache |
| 4 Speed | passed; numbers below |
| 6 Handoff out, three times | passed, 3 of 3. Each time the card was back on `vfio-pci` 4 to 5 s after the stop began, the modules unloaded and Walter came back with both GPUs: (1) 2026-12-04, after a session of about five hours with the model idle; (2) 2026-12-05, shortly after a load run (97% utilisation, 330 W peak); (3) 2026-12-05, about a minute after the model loaded. On the two timed runs a whole `ai-mode` took 66 and 73 s. Not tried: handing the card back while a request is in flight |
| 7 Game mode afterwards | passed: about 30 minutes after that handoff out, with no reboot in between, `game-mode` started the gaming VM on GPU1, and `ai-mode` then returned the card to Walter |

| Prompt tokens | Decode (tokens/s) | Prompt (tokens/s) |
|---|---|---|
| 504 | 122 | 2617 |
| 7870 | 115 | 3954 |
| 32886 | 97 | 3544 |

Open after the gates: MTP drafting for Qwen4, the eval gate's serving identity for native binaries, and pinning the container image.

Gateway route, first run 2026-12-06, in host mode with a harness key through the public API host: chat completions answered in 1.5 s with the model already loaded; `/v1/messages` returned a thinking block and text; `/v1/responses` returned a reasoning item and a message; a tool call came back well-formed. After the deploy that put the exact name on the keys, `/v1/models` listed `host/qwen4`.

A long streamed request the same day, same path: one chat completion with `max_tokens` 32768 streamed for 325 s and ended with HTTP 200, `finish_reason` `length` and the `[DONE]` marker. It returned exactly 32768 completion tokens (2666 of them reasoning), about 101 tokens/s end to end, falling from about 110 at the start to about 92 at the end. The first chunk came after 0.36 s and the longest gap between chunks was 1.3 s.

Not tried: a request outside host mode, and a mode switch with the bridge listener in place.

## Recovery and rollback

| Situation | What to do |
|---|---|
| Anything fails during `host-mode` | Run `ai-mode`. When the unit's start fails, its `ExecStopPost` returns the card to `vfio-pci` first. |
| In host mode, `ai-mode` stops at once with "GPU1 is not on vfio-pci. Don't start Walter; reboot the host" and never mentions `inference-gpu.service` | That `ai-mode` is a `gpu-mode` from before this pilot (see One-time setup). It changed nothing. Do not reboot: run `host-mode ai`. |
| `ai-mode` stops with "GPU1 is on '...', not vfio-pci" | Do not start Walter. `ai-mode` prints the unit's state and its last journal lines. Fix the reason, then run `sudo /usr/local/sbin/inference-gpu stop` and `ai-mode` again. Running `ai-mode` alone does not help: `systemctl stop` does nothing on a unit that has already failed. |
| The journal says processes still use the card | Stop them (`nvidia-smi` on the host lists them), then `sudo /usr/local/sbin/inference-gpu stop` and `ai-mode`. |
| The unbind timed out, or `inference-gpu stop` hangs or fails | Do not start Walter with GPU1. Reboot the host: `vfio-pci` claims both cards at boot. Then run `ai-mode`. |
| `host-mode` fails and the journal says "nft table inet inference_api_guard is not loaded" | The container has the `gateway` step's bridge listener but its guard is missing. `sudo systemctl start inference-api-guard.service`, then `ai-mode` and `host-mode` again. |
| `host/qwen4` fails with a connection error | Expected outside host mode. In host mode, from Walter: `curl -s -o /dev/null -w '%{http_code}' http://${HYPERVISOR_BRIDGE_IP}:18080/v1/models` prints 401 when the path is open (no key sent). A timeout means the guard dropped it: check `BACKEND_LAN_IP` in the host's site.env. |
| Remove the pilot | `sudo incus delete inference`; then each step's undo line (`inference-setup.sh` prints them): remove the helper, unit, polkit rule and modprobe file, `apt-get purge incus`. Walter's configuration and the boot-time binding were never changed. |
