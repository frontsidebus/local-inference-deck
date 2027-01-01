# Interpretability container

**Status: built and first run on GPU1 on 2026-12-08: the smoke test passes.** The JupyterLab and handoff-back checks under [First run](#first-run) are still open. The scripts' checks and the Python environment were tested on the host without a GPU (see [What was tested](#what-was-tested)). The first run on GPU1 is the list under [First run](#first-run).

The serving stack runs GGUF files through llama.cpp, which gives tokens and logits but no hookable activations. This directory adds a second unprivileged Incus container, `interp`, with PyTorch, TransformerLens, SAELens and JupyterLab, for mechanistic interpretability work on small safetensors models.

- **Card:** GPU1, borrowed from the [inference container](../inference/README.md) inside a host-mode session. The two containers share the card one at a time.
- **Models:** Gemma 2 2B, the chat model (`google/gemma-2-2b-it`) and the base model (`google/gemma-2-2b`), and one Gemma Scope SAE for the base model's residual stream (layer 12, 16k features). Also fetched, for work on both cards together: Gemma 3 12B (`google/gemma-3-12b-it`, 24.4 GB at bfloat16, which does not fit one card) and one Gemma Scope 2 SAE trained on it (layer 24 of 48, 65k features). Nothing in this directory runs the 12B model yet.
- **Reach:** JupyterLab on the host's loopback only, `http://127.0.0.1:18888`, with a token. Nothing in Walter, the gateway or the edge changes.

## How it works

`host-mode` already moves GPU1 to the host's NVIDIA driver and starts the inference container. `interp-session start` stops that container and starts `interp` on the same card; `interp-session stop` swaps them back. `ai-mode` ends the session whichever one is running: `inference-gpu stop` now stops every running container that has the card before it returns it to `vfio-pci`.

While `interp` runs, llama-swap in the inference container is off, and so is the gateway route `host/qwen4`. `coder` stays up in Walter on GPU0, as in the rest of host mode.

| File | What it is |
|---|---|
| `interp-setup.sh` | root, one-time setup; a plan by default, `--apply [steps]` to change things |
| `fetch-weights.sh` | downloads the weights and the SAE, pinned by repo commit, size and sha256 |
| `requirements.in`, `requirements.lock` | the Python packages: what was asked for, and the resolved list with hashes |
| `interp-session` | the operator's helper: `start`, `stop`, `status`, `url`, `shell`, `smoke` |
| `smoke.py` | the first run: loads Gemma 2 2B on the GPU, caches activations, applies the SAE |
| `two-gpu-check` | one run of `smoke.py` on a model split over both cards, by hand: `start`, `stop`, `status` |
| `notebooks/` | starter notebooks, in order; see [Notebooks](#notebooks) |

The container is unprivileged with an isolated id map and has no network device. It sees the weights read-only, in a Hugging Face hub cache layout, and runs with `HF_HUB_OFFLINE=1`, so the libraries find models by their repo name and never try to download. Its root filesystem and its work volume (`/work`) live in an Incus storage pool under `${INTERP_DIR}/pool`, not on `/`. No host directory is writable from inside.

JupyterLab runs code as the `interp` user (uid 10020) inside the container. Unlike the inference container, this one runs notebooks you write and third-party research libraries, so treat what it produces as untrusted on the host: copy results out, do not execute them.

## One-time setup

It needs [hypervisor/inference](../inference/README.md) set up first (its `headless`, `helper` and `incus` steps), and about 65 GB under `INTERP_DIR` (default `/data/interp`, the only new site key).

```bash
cd hypervisor/interp
sudo ../inference/inference-setup.sh --apply helper    # the inference-gpu that stops every container with the card
sudo ./interp-setup.sh                                 # plan only
sudo ./interp-setup.sh --apply dirs
./fetch-weights.sh --list                              # 42 GB
./fetch-weights.sh                                     # see Weights first
sudo ./interp-setup.sh --apply container               # downloads about 5 GB of packages, then builds the environment
ln -s "$PWD/interp-session" ~/bin/interp-session
```

The `container` step runs in any GPU mode, with `interp` stopped. It downloads CPython and the packages on the host, checks every file against its pin, and installs them inside the container from those files only. The host runs no package code: the one package without a wheel is built inside the container.

### Weights

The two Gemma repos are gated. Accept the licence on each model page with your Hugging Face account ([gemma-2-2b-it](https://huggingface.co/google/gemma-2-2b-it), [gemma-2-2b](https://huggingface.co/google/gemma-2-2b)), then give the script a token: `HF_TOKEN` in the environment, or `~/.cache/huggingface/token` as `hf auth login` writes it. The token goes to curl in a header file, never on a command line.

Every file is pinned by repo commit, size and sha256. The Gemma hashes were recorded on 2026-12-08 from the files of the first fetch (`./fetch-weights.sh --pins`), each downloaded from its pinned commit; they were not compared with the "LFS" details on the model pages, which is worth doing once for the `.safetensors` files.

The Hub hides the hashes of a gated repo from accounts without access. To add a gated model before you have them, give its files a sha256 of `-`: the script fetches them from the pinned commit, checks the size only, and ends with exit 3. Then `./fetch-weights.sh --pins` prints the list with the sha256 of each file on disk; paste it over `WEIGHTS` and commit. The tests accept no `-`.

`./fetch-weights.sh --check-hub` is a second source for the pins. It asks the Hub what each pinned commit holds and compares every file on disk with the answer: the sha256 of each large (LFS) file, and the git blob id of each small one. Run it with the token after a fetch, and before you commit pins recorded from a download. Without access the Hub masks a gated repo's hashes, and the check fails for that repo.

## A session

```bash
host-mode                     # asks once; Walter restarts on GPU0, the inference container starts
interp-session start          # the inference container stops, interp starts with GPU1
interp-session smoke          # first time: the check below
interp-session url            # JupyterLab's address with its token; open it in a browser on this host
interp-session stop           # back to the inference container (or go straight to ai-mode)
ai-mode                       # everything off, GPU1 back to Walter
```

`interp-session shell` gives a shell as the `interp` user in `/work`, with the environment on `PATH`. Notebooks and cached activations belong in `/work`: it is a volume of its own and survives `incus delete interp`. To copy something out, download it in JupyterLab or use `sudo incus file pull -r interp/work/<path> .`.

In a notebook, load models by their repo name:

```python
import torch
from transformer_lens import TransformerBridge
model = TransformerBridge.boot_transformers("google/gemma-2-2b-it", device="cuda", dtype=torch.bfloat16)
_, cache = model.run_with_cache(model.to_tokens("Hello"), names_filter="blocks.12.hook_resid_post")
```

TransformerLens 4 replaced `HookedTransformer` with `TransformerBridge`. It keeps the hook names (`blocks.N.hook_resid_post` and so on) and returns the Hugging Face model's own numbers, which is what the Gemma Scope SAEs expect; call `enable_compatibility_mode()` only for code that needs the old folded-LayerNorm weights.

Activations are large: one residual-stream layer of Gemma 2 2B is 2304 floats per token, so a million tokens at float16 is 4.6 GB per layer. Check `df -h /work` in the container before a long caching run; the volume shares `INTERP_DIR`'s filesystem.

## Notebooks

`notebooks/` holds a short course on the base model, one technique per notebook. Each one explains the method, runs it on "The Eiffel Tower is in the city of", and ends with the method's limits and things to try.

| Notebook | Question | Technique |
|---|---|---|
| `01-logit-lens.ipynb` | At which layer does the model know the answer? | Decode the residual stream after every layer |
| `02-activation-patching.ipynb` | Which activations cause the answer? | Copy one activation from a clean run into a corrupted run |

They are committed without outputs. Copy them into the work volume and open them in JupyterLab; your copies in `/work` are yours to change:

```bash
for f in notebooks/*.ipynb; do
  sudo incus file push --uid 10020 --gid 10020 --mode 0644 "$f" "interp/work/$(basename "$f")"
done
```

Both were run from start to end against Gemma 2 2B in the pinned environment: the first on GPU1 (2026-12-08), the second on the CPU (2026-12-29). They pick the GPU when there is one.

## First run

Record the results in the PR.

1. **Handoff:** in host mode, `interp-session start` finishes and `interp-session status` shows one 3090 and `jupyter-lab.service` active.
2. **Smoke:** `interp-session smoke` ends with `SMOKE OK`. It checks that PyTorch sees the card, that the base model predicts a known next token, that hooks return the layer-12 residual stream, and that the SAE reconstructs it (explained variance above 0.6 and an average of 20 to 400 active features per token). `interp-session smoke --it` also loads the chat model and prints one short completion. Every option of `smoke.py` passes through: `--model`, `--layer`, `--sae-repo`, `--sae-file`, and `--n-devices 2` for a model split over two cards.
3. **JupyterLab:** the address from `interp-session url` opens in a browser on the host; the same address without the token is refused.
4. **Handoff back:** `interp-session stop` restarts the inference container and `qwen4` answers; then `ai-mode` returns the card, once from a session that ended with `interp` running.

## Both cards, by hand

`./two-gpu-check start` runs `smoke.py --n-devices 2` on Gemma 3 12B, which does not fit one card. It goes to host mode, shuts Walter down, binds GPU0 to the host's NVIDIA driver as well, gives the container both cards and saves the output under `~/.local/state/two-gpu-check/`. `./two-gpu-check stop` returns GPU0 to `vfio-pci` and runs `ai-mode`.

Walter, with chat and the API, is off from `start` until `stop` has finished. Both commands check each step and can be run again after a failure; after `start`, in any state, the way back is `stop`. If a card does not return to `vfio-pci`, `stop` does not start Walter: reboot the host.

This is a stand-in for `research-mode` ([../inference/](../inference/README.md#research-mode-both-cards-on-the-host)), which keeps Walter running without a GPU. In research mode `interp-session start` gives the container both cards, and `two-gpu-check` is not needed. It stays here until research mode has run on the hardware.

On 2027-01-01 `start` ran to the end on the first try and the check ended with `SMOKE OK`:

| Check | Result |
|---|---|
| Model load, bf16 | 20 s, 48 layers, d_model 3840 |
| Split | 25 blocks on `cuda:0`, 23 on `cuda:1` |
| Next token after "The Eiffel Tower is in the city of" | " Paris" |
| Layer-24 residual stream | 96 token positions, all finite, mean norm 55090 |
| Hook that scales the residual stream, layer 24 (`cuda:0`) and layer 25 (`cuda:1`) | logits move by 8.5 and 8.8; an identity hook leaves them alone |
| SAE active features per token | 74 (the file is the medium-L0 SAE) |
| SAE explained variance | 0.95 |
| Peak GPU memory | 15.1 GiB on `cuda:0`, 9.6 GiB on `cuda:1` |

`stop` then ran to the end on the first try: GPU0 went back to `vfio-pci`, `ai-mode` returned GPU1 and started Walter with both cards and 80 GiB, `coder` and `coder-fast` answered, and the judge resumed.

## Updating the environment

Edit `requirements.in`, then regenerate the lock on any machine with `uv` and commit both. Delete the old lock first: `uv` otherwise keeps its versions and its hashes, including hashes of files from an index you no longer use.

```bash
rm requirements.lock
uv pip compile requirements.in --python-version 3.12 --python-platform x86_64-manylinux_2_39 \
  --generate-hashes --no-header --no-emit-package transformers-stream-generator -o requirements.lock
```

Put the three comment lines back at the top of the lock, then run `sudo ./interp-setup.sh --apply container`: it rebuilds the environment in place and keeps `/work`. If the lock's version of `transformers-stream-generator` changes, update `TSG`, `TSG_URL` and `TSG_SHA256` in `interp-setup.sh`. To add a model, add its files to `WEIGHTS` in `fetch-weights.sh` with the repo commit, sizes and hashes.

PyTorch stays on a CUDA 12 build (`+cu129`) while the host is on the 580 driver; the default PyPI wheels are CUDA 13 builds. `requirements.in` names that one wheel by URL on PyTorch's index, and every other package comes from PyPI. Do not add PyTorch's index with `--extra-index-url`: it sends the NVIDIA libraries to a mirror that served them at about 250 kB/s here, and it carries its own `triton` build, whose hashes differ from PyPI's.

## What was tested

On the host, 2026-12-07, without root and without a GPU:

- The `container` step's own pip calls, run by hand with the pinned CPython: the download of `requirements.lock` (199 files, 4.2 GB, every hash checked, about a minute), the offline install from those files, the build of the one sdist, and `pip check`. `torch`, `transformer_lens`, `sae_lens` and `jupyterlab` import, and PyTorch reports a CUDA 12.9 build. The environment is 8.1 GB.
- `fetch-weights.sh` fetched the SAE into the hub cache layout and its sha256 matched. Without a token the Gemma files fail with the "gated" message and exit 1. On 2026-12-08, with access and a token, the operator's run fetched all 19 Gemma files; a second run then checked every file against its recorded sha256 and ended with exit 0.
- `smoke.py` steps 1 to 3 ran on the CPU with `gpt2`, offline, from a read-only hub cache. Its SAE arithmetic ran on the real SAE file with random activations.
- `interp-setup.sh` in plan mode, with stand-ins for root and `incus`.
- `tests/` and shellcheck pass.

On 2026-12-08, as root: `interp-setup.sh --apply dirs` and `--apply container` ran to the end on the first try. The downloads matched their pins, the packages installed inside the container from the local files, `pip check` passed, and PyTorch reported 2.13.0+cu129. Ubuntu 24.04 image: `09ee6c263eafe6093c53e40b81c40f2c79cd771fdd9bdce7af0b53e69117a324`.

On 2026-12-08, in host mode on GPU1 (RTX 3090, 23.3 of 23.6 GiB free): `interp-session start`, then `interp-session smoke` ended with `SMOKE OK`.

| Check | Result |
|---|---|
| Base model load | 6 s, 26 layers, d_model 2304 |
| Next token after "The Eiffel Tower is in the city of" | " Paris" |
| Layer-12 residual stream | 94 token positions, all finite, mean norm 177 |
| SAE active features per token | 80 (the file is the average-L0-82 SAE) |
| SAE explained variance | 0.90 |
| Peak GPU memory | 5.2 GiB |

On 2027-01-01, on the host's CPU in the pinned environment: `smoke.py --device cpu` ended with `SMOKE OK` on Gemma 2 2B, including the new check that a hook can change the residual stream. `load_sae` read the Gemma Scope 2 file (65,536 features over 3,840 dimensions). TransformerLens built its bridge over a shrunk, randomly initialised copy of Gemma 3 12B's architecture: 48 layers, `blocks.24.hook_resid_post` reads and writes, and the logits equal the Hugging Face model's.

TransformerLens refuses a split between a card and the CPU, so the run on Gemma 3 12B's real weights needs both cards on the host: see [Both cards, by hand](#both-cards-by-hand).

Not tested: `interp-session smoke --it` (step 5, the chat model), the work volume's ownership inside the container, and JupyterLab behind the proxy device.

## Recovery and rollback

| Situation | What to do |
|---|---|
| `interp-session start` says "not in host mode" | Run `host-mode` first. |
| `ai-mode` stops with "processes still use the card" | A process in `interp` outlived the container stop. `sudo incus stop interp --force`, then `sudo /usr/local/sbin/inference-gpu stop` and `ai-mode` again. |
| `interp` does not start: the NVIDIA hook fails | The card is not on the `nvidia` driver (`gpu-mode status`). Start it only through `interp-session start`, in host mode. |
| PyTorch says CUDA is not available | In the container, `nvidia-smi` must list the card. If the driver on the host was upgraded past the 580 branch, check that the CUDA 12.9 runtime still loads; otherwise regenerate the lock with a newer PyTorch build. |
| A library tries to download and fails | The file is not in the hub cache. Add it to `fetch-weights.sh` and fetch it on the host; the container stays offline. |
| Remove it | `sudo incus delete interp`; `sudo incus storage volume delete interp interp-work` (this deletes your work); `sudo incus storage delete interp`; `sudo rm -r ${INTERP_DIR}`. The inference container, Walter and the GPU modes are unchanged. |
