"""First run of the interp container (interp-session smoke): is the whole path working?

  1. PyTorch sees the card.
  2. The base model loads from the offline hub cache and predicts a known next token.
  3. Hooks return the residual stream at one layer.
  4. The Gemma Scope SAE for that layer reconstructs it: explained variance and active features per token
     are in the range the SAE was trained to.
  5. With --it: the chat model loads and writes a short completion.

Step 3 also checks that a hook can change the residual stream. With --n-devices 2 the model is split over
two cards (a model too large for one), and that check runs on both sides of the split.

It prints what it measured and ends with "SMOKE OK", or exits 1 at the first check that fails.
The SAE is read straight from its params file (a JumpReLU SAE is a few lines), so this script tests the
weights, the hooks and the arithmetic without depending on SAELens's registry of releases.
"""
import argparse
import sys
import time

import numpy as np
import torch
from huggingface_hub import hf_hub_download
from transformer_lens import TransformerBridge

PROMPTS = [
    "The Eiffel Tower is in the city of",
    "In 1969, Neil Armstrong became the first person to walk on the",
    "Water is made of two elements, hydrogen and",
    "The quick brown fox jumps over the lazy dog. The dog did not move because it was",
    "def fibonacci(n):\n    if n < 2:\n        return n\n    return fibonacci(n - 1) +",
    "My favourite season is autumn: the leaves turn red and the air gets",
]


def check(ok, what):
    print(("  ok:   " if ok else "  FAIL: ") + what, flush=True)
    if not ok:
        sys.exit(1)


def load(name, device, dtype, n_devices=1):
    t = time.time()
    if n_devices > 1:   # device and a split are mutually exclusive in TransformerLens
        model = TransformerBridge.boot_transformers(name, dtype=dtype, n_devices=n_devices)
    else:
        model = TransformerBridge.boot_transformers(name, device=device, dtype=dtype)
    print(f"  loaded {name} in {time.time() - t:.0f} s: {model.cfg.n_layers} layers, d_model {model.cfg.d_model}", flush=True)
    return model


def load_sae(repo, file, device):
    """The five tensors of a JumpReLU SAE. Gemma Scope ships .npz (W_enc, ...), Gemma Scope 2 .safetensors (w_enc, ...)."""
    path = hf_hub_download(repo, file)
    if file.endswith(".safetensors"):
        from safetensors.torch import load_file
        raw = load_file(path)
    else:
        raw = {k: torch.from_numpy(v) for k, v in np.load(path).items()}
    sae = {k.lower(): v.float().to(device) for k, v in raw.items()}
    missing = {"w_enc", "b_enc", "threshold", "w_dec", "b_dec"} - set(sae)
    check(not missing, f"the SAE file has all five tensors{' (missing: ' + ', '.join(sorted(missing)) + ')' if missing else ''}")
    return sae


def layer_devices(model):
    """Device of each block's first parameter, in layer order."""
    return [str(next(b.parameters()).device) for b in model.blocks]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", default="google/gemma-2-2b", help="base model (the SAE was trained on it)")
    ap.add_argument("--layer", type=int, default=12)
    ap.add_argument("--sae-repo", default="google/gemma-scope-2b-pt-res")
    ap.add_argument("--sae-file", default="layer_12/width_16k/average_l0_82/params.npz")
    ap.add_argument("--no-sae", action="store_true", help="skip step 4")
    ap.add_argument("--expect", default="Paris", help="what the first prompt's next token must contain ('' = any)")
    ap.add_argument("--it", action="store_true", help="also load the chat model and generate")
    ap.add_argument("--it-model", default="google/gemma-2-2b-it")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--n-devices", type=int, default=1, help="split the model over this many cards")
    args = ap.parse_args()
    if args.n_devices > 1 and args.device != "cuda":
        ap.error("--n-devices needs --device cuda")
    dtype = torch.bfloat16 if args.device == "cuda" else torch.float32

    print("1. PyTorch and the card")
    print(f"  torch {torch.__version__}, built for CUDA {torch.version.cuda}")
    if args.device == "cuda":
        check(torch.cuda.is_available(), "CUDA is available")
        check(torch.cuda.device_count() >= args.n_devices, f"{torch.cuda.device_count()} card(s) visible, {args.n_devices} needed")
        for i in range(args.n_devices):
            free, total = torch.cuda.mem_get_info(i)
            print(f"  cuda:{i} {torch.cuda.get_device_name(i)}: {free / 2**30:.1f} of {total / 2**30:.1f} GiB free")

    print(f"2. {args.model}")
    model = load(args.model, args.device, dtype, args.n_devices)
    hook = f"blocks.{args.layer}.hook_resid_post"
    check(hook in model.hook_dict, f"hook {hook} exists")
    devs = layer_devices(model)
    edges = [i for i in range(1, len(devs)) if devs[i] != devs[i - 1]]
    if args.n_devices > 1:
        print("  layers per device: " + ", ".join(f"{d} x{devs.count(d)}" for d in dict.fromkeys(devs)))
        check(len(set(devs)) == args.n_devices and all(d.startswith("cuda") for d in devs),
              f"the blocks are on {args.n_devices} cards")
    with torch.no_grad():
        logits = model(model.to_tokens(PROMPTS[0]))
    nxt = model.tokenizer.decode(logits[0, -1].argmax())
    check(args.expect in nxt, f"next token after {PROMPTS[0]!r} is {nxt!r}")

    print(f"3. activations at {hook}")
    acts = []
    with torch.no_grad():
        for p in PROMPTS:
            _, cache = model.run_with_cache(model.to_tokens(p), names_filter=hook)
            acts.append(cache[hook][0, 1:].float())           # drop the BOS position: its norm is an outlier
    x = torch.cat(acts)
    check(x.ndim == 2 and x.shape[1] == model.cfg.d_model and bool(torch.isfinite(x).all()),
          f"{x.shape[0]} token positions x {x.shape[1]} dimensions, all finite (mean norm {x.norm(dim=1).mean():.0f})")

    # A hook that writes: scale the residual stream at one layer. The next-token logits must change, and a hook
    # that returns its input unchanged must not change them. On a split model the layers are the last one of
    # the first card and the first one of the next, where an activation crosses between cards.
    if True:
        toks = model.to_tokens(PROMPTS[0])
        base = logits[0, -1].float().cpu()
        for layer in sorted({edges[0] - 1, edges[0]} if edges else {args.layer}):
            name = f"blocks.{layer}.hook_resid_post"
            with torch.no_grad():
                same = model.run_with_hooks(toks, fwd_hooks=[(name, lambda a, hook=None: a)])[0, -1].float().cpu()
                half = model.run_with_hooks(toks, fwd_hooks=[(name, lambda a, hook=None: a * 0.5)])[0, -1].float().cpu()
            check(bool(torch.allclose(same, base, atol=1e-3)) and (half - base).abs().max().item() > 0.1,
                  f"layer {layer} ({devs[layer]}): an identity hook leaves the logits alone, a scaling hook moves them "
                  f"(max change {(half - base).abs().max().item():.1f})")

    if not args.no_sae:
        print(f"4. SAE {args.sae_repo} {args.sae_file}")
        sae = load_sae(args.sae_repo, args.sae_file, x.device)
        check(sae["w_enc"].shape[0] == x.shape[1], f"{sae['w_enc'].shape[1]} features over {sae['w_enc'].shape[0]} dimensions")
        pre = x @ sae["w_enc"] + sae["b_enc"]
        feats = torch.relu(pre) * (pre > sae["threshold"])     # JumpReLU
        recon = feats @ sae["w_dec"] + sae["b_dec"]
        l0 = (feats > 0).sum(dim=1).float().mean().item()
        ev = 1 - ((x - recon) ** 2).sum().item() / ((x - x.mean(dim=0)) ** 2).sum().item()
        check(20 <= l0 <= 400, f"{l0:.0f} features active per token on average (expected 20 to 400)")
        check(ev > 0.6, f"explained variance {ev:.2f} (expected above 0.6)")
        top = feats.sum(dim=0).topk(5).indices.tolist()
        print(f"  most active features on these prompts: {top}")

    if args.it:
        print(f"5. {args.it_model}")
        del model
        if args.device == "cuda":
            torch.cuda.empty_cache()
        chat = load(args.it_model, args.device, dtype)
        prompt = chat.tokenizer.apply_chat_template(
            [{"role": "user", "content": "Name the capital of France in one word."}], tokenize=False, add_generation_prompt=True)
        out = chat.generate(prompt, max_new_tokens=12, do_sample=False, prepend_bos=False)
        text = out[len(prompt):] if out.startswith(prompt) else out
        check("Paris" in text, f"the chat model answers {text.strip()!r}")

    if args.device == "cuda":
        for i in range(args.n_devices):
            print(f"  peak GPU memory, cuda:{i}: {torch.cuda.max_memory_allocated(i) / 2**30:.1f} GiB")
    print("SMOKE OK")


if __name__ == "__main__":
    main()
