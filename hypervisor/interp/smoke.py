"""First run of the interp container (interp-session smoke): is the whole path working?

  1. PyTorch sees the card.
  2. The base model loads from the offline hub cache and predicts a known next token.
  3. Hooks return the residual stream at one layer.
  4. The Gemma Scope SAE for that layer reconstructs it: explained variance and active features per token
     are in the range the SAE was trained to.
  5. With --it: the chat model loads and writes a short completion.

It prints what it measured and ends with "SMOKE OK", or exits 1 at the first check that fails.
The SAE is read straight from its params.npz (a JumpReLU SAE is a few lines), so this script tests the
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


def load(name, device, dtype):
    t = time.time()
    model = TransformerBridge.boot_transformers(name, device=device, dtype=dtype)
    print(f"  loaded {name} in {time.time() - t:.0f} s: {model.cfg.n_layers} layers, d_model {model.cfg.d_model}", flush=True)
    return model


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
    args = ap.parse_args()
    dtype = torch.bfloat16 if args.device == "cuda" else torch.float32

    print("1. PyTorch and the card")
    print(f"  torch {torch.__version__}, built for CUDA {torch.version.cuda}")
    if args.device == "cuda":
        check(torch.cuda.is_available(), "CUDA is available")
        free, total = torch.cuda.mem_get_info()
        print(f"  {torch.cuda.get_device_name(0)}: {free / 2**30:.1f} of {total / 2**30:.1f} GiB free")

    print(f"2. {args.model}")
    model = load(args.model, args.device, dtype)
    hook = f"blocks.{args.layer}.hook_resid_post"
    check(hook in model.hook_dict, f"hook {hook} exists")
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

    if not args.no_sae:
        print(f"4. SAE {args.sae_repo} {args.sae_file}")
        sae = {k: torch.from_numpy(v).to(x.device) for k, v in np.load(hf_hub_download(args.sae_repo, args.sae_file)).items()}
        check(sae["W_enc"].shape[0] == x.shape[1], f"{sae['W_enc'].shape[1]} features over {sae['W_enc'].shape[0]} dimensions")
        pre = x @ sae["W_enc"] + sae["b_enc"]
        feats = torch.relu(pre) * (pre > sae["threshold"])     # JumpReLU
        recon = feats @ sae["W_dec"] + sae["b_dec"]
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
        print(f"  peak GPU memory: {torch.cuda.max_memory_allocated() / 2**30:.1f} GiB")
    print("SMOKE OK")


if __name__ == "__main__":
    main()
