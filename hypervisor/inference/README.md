# Host inference container (Phase 3 pilot)

**Status: pilot, written 2026-12-04. By 2026-12-05 it had passed gates 1, 3, 4, 6 and 7 on the hardware: handoff in, first load, speed, three handoffs out, and game mode after a host session without a reboot.** The numbers are under [Gates](#gates). Still open is the list after the gates: MTP, and the eval gate reading the host's serving identity. The optional gateway route ([Through the gateway](#through-the-gateway)) first ran on the hardware on 2026-12-06.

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

In host mode `coder` stays up in Walter. `coder-fast`, the two-GPU models (lab) and the judge are off until `ai-mode`, as in game mode.

| File | What it is |
|---|---|
| `inference-setup.sh` | root, one-time setup; a plan by default, `--apply [steps]` to change things |
| `inference-api-guard.nft.tmpl` | the nft guard of the optional `gateway` step: only Walter reaches the API on the bridge |
| `inference-gpu`, `inference-gpu.service` | root's helper and unit for the card handoff; the unit is never enabled at boot |
| `llama-swap.yaml` | the container's llama-swap config (native binaries) |
| `inference-serving` | root, read-only: the serving identity of the container's models, for the eval gate |
| `treehash.py` | the content hash of a llama.cpp install directory |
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

## Research mode: both cards on the host

`research-mode` gives the host both cards, for a model that does not fit one (Gemma 3 12B at bf16 in [../interp/](../interp/README.md)). Walter keeps running, with no GPU and `WALTER_RESEARCH_MEM_GIB` (default 16) of RAM: the gateway, chat, the harness and telemetry stay up, and **every local model is off** until `ai-mode`. What answers for the local models meanwhile is the gateway's business, not this mode's.

One-time, in AI mode, after the steps above:

```bash
sudo ./inference-setup.sh --apply helper research    # the newer helper, then GPU0's config, unit and polkit rule
ln -s "$PWD/../gaming/gpu-mode" ~/bin/research-mode
```

The `research` step finds GPU0 itself (the host's other NVIDIA card), writes `/etc/research-gpu.conf` with no container, and installs `research-gpu.service`, which runs the same `inference-gpu` helper for that card. `research-mode` then does what `host-mode` does, with two differences: Walter restarts with both cards detached, and both units are started. The inference container starts on GPU1 as in host mode; `interp-session start` gives the interp container both cards.

`ai-mode` leaves research mode as it leaves host mode. It stops both units, refuses to start Walter while either card is not on `vfio-pci`, and restores Walter's four hostdevs and RAM from the baseline.

Run on the hardware on 2027-01-01, first try, each step as written:

1. `research-mode` ended with both cards on `nvidia`. Walter came up with 16 GiB and no GPU; every container was healthy except `monitoring-dcgm-exporter-1`, which exits with no card to read (it comes back with `ai-mode`).
2. `interp-session start`, then `interp-session smoke12b` ended with `SMOKE OK`: Gemma 3 12B loaded in 21 s, 25 blocks on one card and 23 on the other, hooks read and write on both sides of the split, Gemma Scope 2 SAE explained variance 0.95, peak 15.1 and 9.6 GiB. The same numbers as the earlier run by hand (the `two-gpu-check` script, since removed).
3. `ai-mode` stopped both units, found both cards on `vfio-pci`, and restored Walter with four hostdevs and 80 GiB; `coder` and `coder-fast` answered.

The fake-host tests are in `hypervisor/gaming/tests` and `hypervisor/inference/tests`.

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

## Serving identity and the pins

The eval gate records what served a run as the sha256 of the model's live llama-swap cmd. On Walter a cmd names a Docker image by digest, so that hash covers the llama.cpp build. Here the cmd names a directory, and three things make its hash cover the build as well:

- **The directory's name holds its content hash.** llama.cpp is installed at `/opt/llama.cpp/<build>-<16 hex>`, where the 16 hex digits start the directory's tree hash (`treehash.py`: every file's path and content, the CUDA runtime's libraries included). A different build, or a different CUDA runtime, gives a different directory, a different cmd and a different cmd hash.
- **`inference-setup.sh` pins the tree hash** (`LLAMA_TREE_SHA256`) next to the archives' sha256 and checks the assembled directory against it before it installs it.
- **`inference-serving` checks it again on every read.** It reports a problem, and `"ok": false`, when a model's cmd runs from anywhere else, when the directory's files no longer hash to its name, or when llama-swap's unit loads libraries from another directory.

```bash
sudo -n inference-serving             # one line per model: the cmd hash and its aliases; then the base image
sudo -n inference-serving --json      # the record the eval gate reads
```

`inference-serving` gives the same record as `spark-model-agent serving --json` on Walter (`contracts/serving-identity/serving.schema.json`). It is read-only, works whether the container runs or not, and runs nothing in the container: it reads the container's files from the host. The `helper` step installs it with a sudoers rule that lets the operator run that one program. `llama-swap.yaml` has no site values, so the cmd hash of the repo's copy equals the installed one.

The eval gate (sec-evals) still asks only Walter for this record. Pointing it at the host for `host/qwen4` is a change in that repo and is not done yet.

**The base image** is pinned by fingerprint (`IMAGE_FPR`): a new container is created from that image and no other. The image server keeps a build for about three days, and Incus drops an unused cached image after ten, so the `container` step keeps a copy in `/var/lib/inference/image` and checks that its files hash to the fingerprint. A new container comes from the local store, else from that copy, else from the server. Back the copy up with the host: without it and without the local store, the step stops and asks for a newer build to be reviewed and pinned.

To move a pin:

| Pin | How |
|---|---|
| llama.cpp build | Set `LLAMA_BUILD` and the two archive sha256. Run the `container` step once: it stops and prints the new tree hash. Put it in `LLAMA_TREE_SHA256` and its first 16 hex digits in the `server` macro of `llama-swap.yaml`. This changes the cmd hash, so the eval gate sees a new serving identity |
| Base image | Create a scratch container from `images:ubuntu/24.04`, read its `volatile.base_image`, set `IMAGE_FPR`, then delete and re-create `inference` |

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

Open after the gates: MTP drafting for Qwen4, and teaching the eval gate (sec-evals) to read the host's serving identity ([Serving identity and the pins](#serving-identity-and-the-pins)). The serving identity and the image pin were written on 2026-12-06. Both were rolled out on 2026-12-08. The first attempt ran the `container` step on a container that already had llama-swap enabled, failed with "text file busy" and left the container running without its GPU device; the step now stops the service first and stops the container when it fails. After the second run, `sudo -n inference-serving` printed cmd hash `8f55cf50ceab` for `qwen4-35b-a3b`, the hash of the repo's `llama-swap.yaml`, with no problem, and it printed the same in host mode on 2026-12-09 with the container running.

Gateway route, first run 2026-12-06, in host mode with a harness key through the public API host: chat completions answered in 1.5 s with the model already loaded; `/v1/messages` returned a thinking block and text; `/v1/responses` returned a reasoning item and a message; a tool call came back well-formed. After the deploy that put the exact name on the keys, `/v1/models` listed `host/qwen4`.

A long streamed request the same day, same path: one chat completion with `max_tokens` 32768 streamed for 325 s and ended with HTTP 200, `finish_reason` `length` and the `[DONE]` marker. It returned exactly 32768 completion tokens (2666 of them reasoning), about 101 tokens/s end to end, falling from about 110 at the start to about 92 at the end. The first chunk came after 0.36 s and the longest gap between chunks was 1.3 s.

Outside host mode (AI mode, 2026-12-06): a request to `host/qwen4` failed in 0.29 s with HTTP 500 and "Connection error". The model stayed in `/v1/models` and `coder` was not affected.

A switch into host mode with the bridge listener in place (2026-12-09): `inference-gpu` started the container, so its guard check passed, and `nft-guard-check` ran clean two seconds later. A request to `host/qwen4` through the gateway 13 s after the container started returned HTTP 200 in 0.7 s, the next in 0.4 s, and `/v1/models` listed it.

Not tried: a switch back to AI mode with a request in flight.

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
| `inference-serving` prints `PROBLEM` and exits 1 | The files in the container are not the ones its cmd names. In AI mode, `sudo ./inference-setup.sh --apply container` installs the pinned build again. If it says the storage pool is not `dir`, the reader cannot see the container's files from the host. |
| Remove the pilot | `sudo incus delete inference`; then each step's undo line (`inference-setup.sh` prints them): remove the helper, unit, polkit rule and modprobe file, `apt-get purge incus`. Walter's configuration and the boot-time binding were never changed. |
