# Models served by llama-swap

Which model to use for which security task, with the eval evidence, is in [`docs/model-guide.md`](../docs/model-guide.md).

All files live under `${MODELS_DIR}/gguf/<subdir>/` on the host. Only that directory is mounted into
the llama-server containers (read-only, at `/models/gguf`), so `llama-swap/config.yaml.tmpl` keeps the
in-container paths `/models/gguf/...` unchanged whatever `MODELS_DIR` is, and nothing else under `MODELS_DIR`
(`backups/`, `logs/`) is visible to a model. Keep every model file under `gguf/` and world-readable: the
containers run as uid 10010 ([README](README.md#model-container-hardening)).

Download with `llama-swap/fetch-models.sh` (installed as `${MODELS_DIR}/fetch-models.sh`, run as
`BACKEND_SSH_USER`). It resumes, retries, and checks every file against the size of the live copy.
Total is about 38.7 GB (about 36.1 GiB). `big` (qwen3-coder-next), `hermes` (hermes-4.3-36b) and the experimental
`flash` (qwen3.8-flash-next) were retired 2026-12-21; their measurements stay in `llama-swap/BENCHMARKS.md`.

| alias | llama-swap model ID | GPU | HF repo | file | bytes | source status |
|---|---|---|---|---|---|---|
| `coder`, `vision` | `muse-glimmer-1.5-30b` | 0 | `meta-models/Muse-Glimmer-1.5-30B-GGUF` @ `916bf4e` | `Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` | 15686273440 | sha256 checked against HF LFS `ded20b3b…` |
| `coder`, `vision` (projector) | `muse-glimmer-1.5-30b` | 0 | same | `mmproj-Muse-Glimmer-1.5-30B-INT4.gguf` | 1664293760 | sha256 checked against HF LFS `7b7ccaf0…` |
| `coder`, `vision` (DFlash drafter) | `muse-glimmer-1.5-30b` | 0 | same | `dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` | 1883980192 | sha256 checked against HF LFS `f60ab6de…` |
| `coder-fast` | `qwen3.6-35b-a3b` | 1 | `unsloth/Qwen3.6-35B-A3B-GGUF` | `Qwen3.6-35B-A3B-UD-IQ4_NL_XL.gguf` | 19500506080 | verified (download log) |

"verified" means the repo and file names come from the recorded `fetch.sh <repo> <file>` invocations
used to populate the live disk. Sizes are from the live files.

Notes
- `coder` is Muse Glimmer 1.5 30B (Meta, Apache-2.0) since 2026-12-20; it replaced Qwen3.8 27B. Full sha256 of the
  three files, at revision `916bf4e6737f6e99751310a7d4c569f21da516aa`:
  `ded20b3bb3e98b9872a53e6e4c59b4b2e4c77d793c9559ac5c534d415addeb91` (model),
  `7b7ccaf0d05732d42c6c41add16616086cffdf426c7c55b9460db82429da2827` (projector),
  `f60ab6dee1087d830cea161e8b9aa0190fe4e1dd857a78caa892aa2664f461d2` (drafter).
- `coder` decodes with a separate DFlash drafter (`-md dflash-….gguf --spec-type draft-dflash --spec-draft-n-max 15
  -ngld 999`; llama-server resolves `draft-dflash` to its `draft-dflash2` implementation for this drafter). The
  drafter (~2.8B) is its own GGUF and sits on GPU0 with the model. Measured 92–158 tok/s, against about 74 for
  Qwen3.8 27B with its MTP head. See `llama-swap/BENCHMARKS.md` (2026-12-20).
- `vision` is the same model as `coder` (the `--mmproj` projector is always loaded), so an image chat no longer takes
  both GPUs or evicts the coding pair, and `coder` accepts images too. The two-GPU Gemma 4 31B model is retired.
  Video input is in the model card but needs ffmpeg in the image; it is untested here.
- It runs on its own llama.cpp image, `${image-glimmer}` (build 13537); `coder-fast` stays on `${image}`.
- Known upstream problems, open on 2026-12-20: llama.cpp issue #35250 (Glimmer 1.5 sometimes emits broken
  `tool_calls`), PR #35283 (token-aware parser), PR #35154 (hybrid SWA KV cache types, `--cache-type-k-swa`; not in
  build 13537 and not used).
- Qwen and Muse Glimmer think by default (Glimmer: `reasoning_effort` `low|medium|high|xhigh`, default `xhigh`). A
  small `max_tokens` can return empty content.
- `presence_penalty`: `coder-fast` runs with a server default of 1.5 (`--presence-penalty 1.5`); `coder` sets none.
  A request's own `presence_penalty` overrides the default. llama-server applies it only to the last 64
  tokens (`--repeat-last-n`), so it cannot break long-period loops; the output cap is still the runaway guard. Numbers
  and the trade-off are in `llama-swap/BENCHMARKS.md`.
- Split modes: no core model spans both GPUs now. A lab model can (`split: layer` or `split: tensor` in the lab
  registry); llama.cpp's experimental tensor split (`-sm tensor`, plus `--shm-size 2g` for the container through the
  `${tp}` macro) gave the retired dense split model `hermes` +47–67 % decode over layer split (`-sm layer -ts 1,1`)
  and nothing for the retired 3B-active MoE `big`. Numbers are in `llama-swap/BENCHMARKS.md`.
- Row split (`-sm row`) does not load on the pinned build ("does not support split buffers").
- The llama.cpp images are pinned by digest in `config.yaml.tmpl` (`${image}` is build 11277; `coder` runs on
  `${image-glimmer}`, build 13537). Change model
  files and the image together and re-run the checks in [`llama-swap/BENCHMARKS.md`](llama-swap/BENCHMARKS.md).
- Load times since the x8/x8 riser: cold loads are disk-bound (10–12 s for the coding pair at boot, measured with
  Qwen3.8 27B as `coder`; Muse Glimmer loads in about 12 s warm). The core models' 38.7 GB of files fit in the
  roughly 73 GB of guest page cache; lab models may not, so loading one can make the next core load cold.
