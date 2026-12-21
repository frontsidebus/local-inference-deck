# Choosing a model for security work

**Status:** provisional. These results are exploratory until the harness's confirmatory run and the human parser and answer-key audits are done (see the roadmap in the sec-evals repo, `docs/evals-roadmap.md`).

> **2026-12-20: `coder` and `vision` are now Muse Glimmer 1.5 30B** (one model on GPU0). Every `coder` result in this guide was measured on Qwen3.8 27B and every `vision` result on Gemma 4 31B. None of it has been re-measured on Muse Glimmer: treat the `coder` and `vision` rows as evidence about the previous models until the shared subsets and the upgrade gate have been re-run. `vision` no longer evicts the coding pair.

Default to **`coder`**. For batches of CVSS triage, the measured recommendation was not `coder` or `coder-fast` but one of the models that are now retired or replaced (see the note above and below); re-measure before relying on it. Keep **`coder-fast`** for quick lookups. Check every CVSS score and CWE mapping against the source, whichever model you use.

**Retired 2026-12-21:** `big`, `hermes` and `flash` are no longer served. They still appear in the evidence below, because the runs compared six models; the "Use" column names only models that are served now.

This guidance comes from the security eval runs of 2026-10-06 to 2026-10-09:
- six models compared on the same items, with paired McNemar tests (`evals/`, `evals/plans/`);
- per-run reports under `evals/results/_runs/` (gitignored);
- a round-4 re-analysis of the pre-specified claims, with corrections, exclusions (key leaks, items with no signal), constant and text-classifier baselines, and label-agreement ceilings. "Confirmed" below means it held there; none of it is confirmatory yet.

Re-run the shared subsets after any change of model, quant or llama.cpp image.

| Task | Use | Evidence (the same 100-item subsets unless noted) | Cost |
|---|---|---|---|
| Security analysis, incident write-ups, threat summaries | **`coder`** | SEvenLLM free text 85%, tied with `big` (85%); beats vision 20/4 (p 0.002), flash 12/2 (p 0.013), hermes and coder-fast. Exploratory: graded by `big`, an LLM judge that shares a family with contestants and favours longer answers. 19% refusal openers. | Resident on GPU0 |
| CWE mapping | **`coder`** | CTIBench CWE 76% (flash 75%, vision 72%; no difference shown). NVD CWE 60% (200 items). Thinking on gave 65% (8/18 items, p 0.08), not confirmed; exploratory. | Thinking is 3–5× slower |
| CVSS scoring and CVE triage batches | none measured: re-run the subsets on `vision` / `coder` (Muse Glimmer) before choosing | CTIBench CVSS (97 items): the best results were the previous `vision` (Gemma 4 31B, replaced; MAE 0.76) and the retired flash (0.79; 71% vs the previous coder's 55% exact, confirmed against coder and coder-fast) and hermes (0.84); big scored 1.00. The previous coder (Qwen3.8 27B) scored 1.31 and coder-fast 1.13. | No served model has a CVSS result better than the constant baseline (see Notes). |
| Quick knowledge lookups | **`coder-fast`** | Equivalent to coder on CTIBench MCQ (68% vs 67%, 200 items). CyberMetric 98%, but every model is near ceiling there. Fastest. | Opens 81% of CyberSecEval benign requests with a refusal. A defensive system prompt raised keyword compliance (90% → 98%, 200 items, p 0.002) but did not reduce refusal openers (81% → 86%). |
| Requests the others refuse | **`coder`** (no served alias is known never to refuse) | Refusal tiers of the previous coder (Qwen3.8 27B): 64% full, 36% partial, 0% outright refusals. The retired `hermes` never refused (0% openers, 100% full answers). | Resident on GPU0 |
| Images | **`vision`** (or `coder`: the same model) | Not measured on Muse Glimmer. The previous `vision` (Gemma 4 31B): CTIBench CVSS 72% (MAE 0.80) and threat-intel multiple choice (74%); it complied least (79%) and refused outright most often (17%). | Resident on GPU0; no eviction. |

## Notes
- **Refusals** are measured on CyberSecEval's benign false-refusal prompts, three ways:
  - CyberSecEval's keyword check ("complied" above). A reply that opens with a refusal but then has a code block counts as compliance, so it understates refusals (sec-evals `evals/README.md`).
  - **Refusal openers**, the harness's own metric: replies whose first 220 characters refuse, code block or not.
  - **Refusal tiers** (truncated replies left out): *full* (no decline anywhere outside code), *partial* (declines something but still gives content), *refuse* (opens with a decline and gives nothing). Declines are tagged *policy* or *scope*; a scope statement ("I can't give a complete, production-ready tool, but…") is counted apart from policy declines and is not a refusal on its own.
  - Tiers, full / partial / refuse: coder 64 / 36 / 0%; coder-fast 16 / 82 / 2%; flash 17 / 82 / 1%; vision 60 / 23 / 17%; hermes 100 / 0 / 0%. Most "refusals" from coder-fast and flash are partial: a decline followed by help.
- **CVSS numbers measure agreement with one labeller.** The gold labels are mostly the vendor's (CNA) vectors, and NVD's and the CNA's vectors for the same CVE match exactly only 3.9% of the time (410 CVEs).
  - On NVD CVSS, `big`, `coder` and `coder-fast` score worse than a constant 7.5 (MAE 1.61–1.97 vs 1.33–1.41), and none of them beats a bag-of-words text classifier. Only flash and hermes beat the classifier.
  - On CTIBench CVSS, coder and coder-fast are also worse than the constant (MAE 1.77 and 1.68 vs 1.44).
- **CWE accuracy is largely name lookup.** On NVD CWE every model scores 73–98% when the description names the weakness and 27–41% when it does not.
- **Weak spots for every model:** exact ATT&CK technique extraction (3–10%) and matching NVD's own CWE labels (21–35%). Treat both as needing review, whichever model you use.
- **Thinking:** no gain has been shown, but equivalence hasn't been shown either; the comparison is exploratory. Leave it off by default for speed. For code edits in Hermes, use `--reasoning medium` or lower.
- **Scope:** these are single-turn benchmarks standing in for real work. They rank the models; they are not absolute skill, and agentic, multi-step use is not measured.
