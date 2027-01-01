# Decisions

Short records of the choices behind gen3. Each says what was decided, why, and what would change it. Dates are when the decision was made.

---

## 1. llama-swap + llama.cpp instead of vLLM

**Date:** 2026-09-30 · **Status:** accepted

**Context.** Two RTX 3090s, no NVLink, no P2P, and the second card on a PCIe x1 link. Agent harnesses need 64K–128K context and want several models available (a strong coder, a fast one, a vision model).

**Decision.** Serve GGUF models with llama.cpp's `llama-server`, one container per model, managed by llama-swap. llama-swap loads models on demand, and its `matrix` router decides which models may be resident together.

**Why.**
- vLLM's strengths are tensor parallel and high-concurrency batching. Tensor parallel needs an all-reduce per layer, which an x1 link cannot carry, and the load here is a handful of concurrent agents, not hundreds of users. Ampere has no FP8, so vLLM would also need a separate set of AWQ/GPTQ checkpoints.
- llama.cpp's layer split passes one small activation per token between GPUs, so the x1 link costs only load time.
- llama.cpp ships Anthropic `/v1/messages`, OpenAI chat, Jinja templates with tool calling, multimodal projectors and MTP speculative decoding (+74–83% decode on `coder`).
- llama-swap gives one endpoint, aliases and model swapping without a restart.

**Revisit when** a bifurcation riser gives both GPUs x8: a vLLM entry inside llama-swap becomes possible, preferring pipeline parallel or single-GPU over tensor parallel.

**Update 2026-10-05.** The riser is in: both GPUs are Gen4 x8 on CPU root ports. llama.cpp's own experimental tensor split (`-sm tensor`, NCCL over host shared memory, since there is still no P2P) now works and is used for the dense split models `hermes` and `vision` (see [walter/llama-swap/BENCHMARKS.md](../walter/llama-swap/BENCHMARKS.md)). That removed the main reason to look at vLLM; llama.cpp stays.

---

## 2. nginx instead of Caddy on the edge

**Date:** 2026-09-30 · **Status:** accepted

**Decision.** Keep nginx on Covenant.

**Why.** nginx has `limit_req` and `limit_conn` built in, which fail2ban's `nginx-limit-req` jail reads directly. It was already running with working certbot integration. Caddy's automatic TLS is nice but its rate limiting needs a third-party plugin and a custom build. The edge config is small (one file per host plus shared snippets) so nginx's verbosity costs little.

---

## 3. LiteLLM as the single gateway

**Date:** 2026-09-30 · **Status:** accepted

**Decision.** Every client, including Open WebUI, talks to LiteLLM. Nothing but LiteLLM talks to llama-swap.

**Why.**
- Each harness speaks a different API: Claude Code uses Anthropic Messages, Codex uses Responses, the rest use Chat Completions. LiteLLM serves all three from one endpoint.
- Stable aliases (`coder`, `coder-fast`, `big`, `vision`, `hermes`) decouple harness configs from model files. A `claude-*` catch-all keeps a misconfigured Claude Code working.
- Virtual keys per person and per harness give revocation, rate limits (60 rpm, 4 parallel) and usage attribution without touching the edge.
- One place for request fixes: the pre-call hook that rewrites mid-conversation system messages (see [ARCHITECTURE](../ARCHITECTURE.md#the-gateway-hook-mid-conversation-system-messages)).

**Costs.** A Postgres to run and back up; translation quirks (reasoning dropped on translated paths, so `/v1/messages` is passed through; estimated `count_tokens`). LiteLLM has a busy advisory history, so it is pinned and checked weekly.

---

## 4. Pocket-ID with passkeys for identity

**Date:** 2026-09-30 · **Status:** accepted

**Context.** Gen2 used HTTP basic auth and was being brute-forced (about 900 failed attempts).

**Decision.** Pocket-ID is the only identity provider. It is passkey-only. Open WebUI and the telemetry dashboard (through oauth2-proxy) use it over OIDC with PKCE, and access is group-gated (`${CHAT_GROUP}`, `${TELEMETRY_GROUP}`).

**Why.** Passkeys are phishing-resistant and leave nothing to brute-force or reuse. Pocket-ID is a single small container with SQLite, cheap to back up. Signup is off: an admin creates users and sends one-time registration links. Open WebUI keeps one local break-glass admin in case the IdP is down.

---

## 5. Raw-disk passthrough for the models disk

**Date:** 2026-09-30 · **Status:** accepted

**Decision.** Pass the 4 TB NVMe to Walter as a whole raw virtio disk (identified by a fixed serial), formatted XFS inside the VM and mounted at `/models` by UUID with `nofail`.

**Why.** Model loads are sequential reads of 20–40 GB; a raw disk avoids a qcow2 or host-filesystem layer. Keeping models off the VM's root disk keeps that disk small and lets backups land on a different device. Hypervisor-side references always use `/dev/disk/by-id`, because NVMe kernel names have swapped between boots.

**Trade-off.** The disk is tied to this VM; the hypervisor cannot use it while Walter runs.

---

## 6. Retire Ollama

**Date:** 2026-09-30 · **Status:** done

**Decision.** Stop and disable Ollama, delete its models, and gate the unit so nothing can start it by accident.

**Why.** Ollama split every model across both GPUs (one model at a time), ran at 16K context, had no Anthropic or Responses API and no per-key auth. llama-swap + llama.cpp covers everything it did with explicit GPU placement. Its binary stays installed but disabled; a drop-in requires `/etc/ollama-enabled`, because another unit's `Wants=` restarted it at one boot. A stale per-user Ollama unit was also disabled. Gen2 is archived in [history/gen2](history/gen2/INDEX.md).

---

## 7. Gateway and UI on the backend, not the edge

**Date:** 2026-09-30 · **Status:** accepted

**Decision.** LiteLLM, Postgres, Open WebUI and Pocket-ID run on Walter. Covenant stays a thin edge: TLS, rate limits, fail2ban and an API path allowlist.

**Why.**
- The edge is a small cloud VM (about 2 GB RAM); Open WebUI and LiteLLM would not fit comfortably.
- User data (chats, keys, identities) stays at home with the GPUs and is covered by the same backups.
- If the edge is compromised, the attacker gets TLS keys and a tunnel to services that still require their own auth, not the databases.
- Losing the edge costs one redeploy from this repo.

**Cost.** Chat, login and API are all down when the home connection or power is. That is acceptable because inference is down then anyway.

---

## 8. Report-only update checks

**Date:** 2026-10-01 · **Status:** superseded by [20](#20-a-weekly-update-window-with-tests-and-automatic-rollback)

**Decision.** Pin everything by digest; run a weekly checker that reports digest drift, new releases and security advisories, but never changes anything. Only Ubuntu security packages update automatically.

**Why.** Several components (LiteLLM, Open WebUI) run DB migrations on upgrade and change behaviour between releases; an unattended upgrade can break every harness at once. A report with advisory matching keeps the risk visible without that failure mode.

---

## 9. Fix client quirks in the gateway

**Date:** 2026-10-01 · **Status:** accepted

**Decision.** When a harness sends something a model's chat template rejects, fix it in a LiteLLM hook, not with client-side flags.

**Why.** The first fix for Claude Code's mid-conversation system messages was an undocumented environment variable found in its binary, which can break on any upgrade and only helped one client. The hook covers every harness and every alias, and fixed a second bug (`coder-fast` dropping environment info) for free.

---

## 10. Frontier review of claims-only bundles for sensitive sessions

**Date:** 2026-10-03 · **Status:** accepted (owner decision after judge runs 1 and 2)

**Moved to agent-judge** with the judge (plan step 2): the full record, with its amendments, is in the agent-judge repo's `docs/decisions.md#10-frontier-review-of-claims-only-bundles-for-sensitive-sessions` (same number and heading). In short: a sensitive completion keeps its local review of the full bundle and adds a frontier review of a claims-only bundle (no file contents, diffs, paths or user messages; a refusing self-check).

---

## 11. Mixed infra bundles with withheld sensitive paths

**Date:** 2026-10-05 · **Status:** accepted (owner kept the default after PR #28)

**Moved to agent-judge** with the judge (plan step 2): the full record, with its amendments, is in the agent-judge repo's `docs/decisions.md#11-mixed-infra-bundles-with-withheld-sensitive-paths` (same number and heading). In short: requests are classified per path; up to `JUDGE_MIXED_MAX_SENSITIVE` (default 3) sensitive paths next to infra ones are withheld instead of making the whole request sensitive, and site values are masked before every frontier call.

---

## 12. Model routing for security work

**Date:** 2026-10-10 · **Status:** accepted

**Context.** Four eval runs (2026-10-06 to 2026-10-09) compared six local models on public security benchmarks and recent NVD CVEs. All six ran on the same items and were compared with paired tests. Until then, the choice of model for security tasks was a guess.

**Decision.** `coder` stays the default for security work in Open WebUI and Hermes. `flash` is the model for CVSS and CWE triage batches. `coder-fast` is for quick lookups, not defensive tooling. `big` is not used for security work. [model-guide.md](model-guide.md) has the full routing and the evidence.

**Why.**
- `coder` leads written analysis and CWE mapping, and rarely refuses.
- `flash` has the lowest CVSS error.
- `coder-fast` opens 84% of benign defensive requests with a refusal, and a defensive system prompt does not change that.

**Revisit when** a model, quant or llama.cpp image changes. Re-run the shared subsets (`evals/plans/`). Also revisit if Phase 3 (GPU sharing) makes the two-GPU models cheap to keep loaded.

---

## 13. Muse Glimmer 1.5 behind `coder` and `vision`

**Date:** 2026-12-20 · **Status:** accepted; the upgrade gate and the security subsets are still to run

**Context.** `coder` was Qwen3.8 27B with its MTP head (about 74 tok/s). `vision` was Gemma 4 31B on both GPUs, so every image chat evicted the coding pair and failed in game mode. Meta's Muse Glimmer 1.5 30B (Apache-2.0) has tool calling, a vision projector and a DFlash-2 drafter, and fits on one 24 GB card.

**Decision.** `muse-glimmer-1.5-30b` serves both `coder` and `vision` on GPU0, on its own llama.cpp image (`${image-glimmer}`, build 13537). Gemma 4 31B and Qwen3.8 27B are retired. No alias changes name; `coder-fast`, `big`, `hermes` and `flash` are untouched.

**Why.**
- Measured on 2026-12-20: 92–158 tok/s decode, 21.2–21.3 GiB at 131072 context with drafter and projector resident, 8/8 valid tool calls, correct image description ([benchmarks](../walter/llama-swap/BENCHMARKS.md)).
- One model for both aliases keeps the coding pair resident during image work, also in game mode.

**Cost.** The contracts change: serving-identity 2.0 (the `coder` model id, image and `--temp`), gateway 1.1 (`coder` gains vision; `vision` gets a 32768 output cap and no longer evicts). The security evidence in [model-guide.md](model-guide.md) describes the previous models.

**Not yet measured.** Prompts beyond a few thousand tokens, VRAM near full context, the sec-evals upgrade gate. Open upstream: llama.cpp issue #35250 (broken `tool_calls` at times), PR #35283, PR #35154.

**Revisit when** the gate fails or tool calls break in the harnesses: the fallback is the previous `qwen3.8-27b` entry (git history), as long as its GGUF is still on disk.

---

## 14. Retire `big`, `flash` and `hermes` (the model)

**Date:** 2026-12-21 · **Status:** accepted

**Context.** Three two-GPU models were still served next to the coding pair: `big` (Qwen3-Coder-Next), `flash` (Qwen3.8-Flash-Next, experimental) and `hermes` (Hermes 4.3 36B). In the 30 days before the decision they answered 4, 4 and 1 requests. Each of them evicted the coding pair when it loaded, and failed in game and host mode.

**Decision.** The three llama-swap entries and their gateway aliases are removed. The local lineup is `coder` and `vision` (Muse Glimmer 1.5 30B, GPU0) and `coder-fast` (Qwen3.6 35B-A3B, GPU1), plus the lab registry, Project Maya, the host-inference pilot and the opt-in frontier routes, all unchanged. The Hermes agent (the harness) is not affected: only the model alias `hermes` goes.

**Cost.** Removing aliases is a major change of the gateway contract: 1.2 → 2.0. `evicts_coding_pair` stays in the contract (false for every alias), so consumers that read it need no change. agent-judge and sec-evals accept the new major in companion changes ([deck.lock](../deck.lock)). The routing in decision 12 that named `flash` for CVSS triage has no served replacement that was measured ([model-guide.md](model-guide.md)). Unknown model ids keep their 16384 output cap.

**Revisit when** a task needs a model that does not fit one 24 GB card: add it through the lab registry first.

## 15. Trace store: Quickwit with full content, gateway logger, Langfuse later

**Date:** 2026-12-22 · **Status:** accepted

**Context.** There was no way to answer "what did this agent send, to which model, and what came back": Prometheus has counters, LiteLLM's spend log has tokens and cost but no content, and the judge keeps only what it reviews. The owner decided: record full prompts and responses on the backend, keep them 90 days, start with Quickwit and gateway traces, and put the search UI on its own hostname behind Pocket-ID.

**Decision.** An optional stack, off unless `SPARK_TRACES_HOST` is set ([walter/traces/README.md](../walter/traces/README.md)):

- **Store:** single-node Quickwit 0.9.3 on Walter, local files in `${MODELS_DIR}/traces` (0700, own uid), bound to the WireGuard address, retention `TRACES_RETENTION_DAYS` (90).
- **Gateway traces:** a custom LiteLLM log callback (`spark_traces.py`) that writes one flat document per call to Quickwit's ingest API. LiteLLM's built-in OpenTelemetry export to Quickwit's OTLP endpoint was probed and rejected: about 8 spans per call (database, auth and router spans next to the model call), a fixed span schema with the useful fields in untyped attributes, no frontier-fallback marker, and inline images stored as base64. The callback has only log events, a bounded queue and one thread, and drops instead of blocking.
- **Agent events:** a Hermes shell hook on the workstation with a local spool, shipped over SSH to Walter. No ingest endpoint on the edge.
- **Access:** Quickwit's own UI behind a third oauth2-proxy instance and group `${TRACES_GROUP}`; the edge forwards only the UI, read-only metadata and search. (Replaced by the console of [decision 16](#16-traces-console-our-own-read-only-ui-over-quickwit-with-questions-translated-by-a-local-model).) Grafana gets a Quickwit data source and one dashboard.
- **Backups:** the trace data is excluded from local and offsite backups.

**Cost.** The store holds whatever was sent to a model, including secrets pasted into prompts; anyone in `${TRACES_GROUP}` or with a shell on Walter can read all of it. Quickwit has no authentication, so two firewall rules and the nginx allow-list are the whole gate. Traces are best effort (dropped when Quickwit is down or over its ingest rate), not an audit log. One more gateway recreate when it is turned on. Measured size: about 20 MB of index per 1,000 agent calls of 113 KB each. C2 (edge contract) 1.0 → 1.1, additive.

**Not done.** Langfuse (trace trees, scoring, prompt management) is phase 2: it needs four more services and would hold a second copy of the content. Shippers for Claude Code, Codex and OpenCode events. Redaction of secrets in recorded content.

**Revisit when** the store is used for more than search (evaluation, scoring: build Langfuse), or a second person needs access to only their own traces (Quickwit cannot do that; it needs a proxy that adds a key filter).

## 16. Traces console: our own read-only UI over Quickwit, with questions translated by a local model

**Date:** 2026-12-22 · **Status:** accepted · **Changes:** the "Access" part of [15](#15-trace-store-quickwit-with-full-content-gateway-logger-langfuse-later)

**Context.** Decision 15 put Quickwit's own UI behind the passkey gate. In use it fell short: it is light-only (a CSS inversion at the edge was tried and dropped), it shows a document as one JSON tree in which a prompt is an escaped string, it has no overview and no notion of an agent session, and serving it meant the edge could reach Quickwit's unauthenticated REST API, held back only by an nginx path allow-list. The owner asked for a console of our own, modelled on the one built for another Quickwit store, with questions in plain language.

**Decision.** A small app, [walter/traces/console](../walter/traces/README.md#the-console) (Starlette, plain JavaScript, no build step, the deck's dark theme), runs beside Quickwit and is the only thing the edge proxies for `${SPARK_TRACES_HOST}`:

- **Three views:** Overview (usage, cost, latency, errors, fallbacks, agent activity), Search (query box, facets, histogram, whole documents with prompts and responses as readable text), Sessions (a Hermes session's timeline, with the LLM calls of one key in the same time window, labelled as a correlation and not a join).
- **Read-only by construction:** its Quickwit client has readiness, describe and search, on an allowlist of the two indexes, every search bounded. The edge no longer has a route or a firewall rule to Quickwit (contract C2 2.0: `TRACES_CONSOLE_PORT` 3400 replaces `TRACES_PORT` for `70-traces`; 7280 is listed as not proxied).
- **Questions:** a local model (`coder-fast` by default) turns a question into a query, through the gateway with the console's own key (`traces-console`, local aliases only, the digest's pattern). The model is sent the question, a field catalogue and examples that are constants of the repository, and the time; never anything read from the store. Its reply is schema-constrained, then validated (known keys, allowlisted index, catalogued fields, bounded length), dry-run against Quickwit, repaired at most once, and only ever used as a search the user reads in the query box.

**Cost.** About 3 800 lines of our own code to keep, where there was a vendor UI and one nginx file; an image built on Walter; one more gateway key; one more port (3400). The translation is a model's guess: a wrong query returns wrong hits with a confident explanation, which is why the query is always shown and editable. The console's own calls land in the store (key alias `traces-console`; Overview leaves them out by default). Changing the edge port for a site is a major version of the edge contract; nothing outside this repository consumes it. Upgrading a live deck recreates Quickwit once and leaves the site answering 502 between the two deploys.

**Not done.** Per-user views (everyone in the group still reads everything; the console sees who is signed in but does not filter by it). A real join between agent sessions and LLM calls (the hook and the gateway share no id). Answers computed by the model from results (it never sees results, on purpose). Saved searches. Field projection: Quickwit 0.9 returns whole documents, so a result page is clipped in the console, not in the store.

**Revisit when** Hermes can pass its session id to the gateway (then the Sessions page becomes a join), or a second person needs their own traces only (the console is the place for that filter), or Langfuse is built (phase 2 of decision 15) and makes this console redundant.

## 17. Web harness in production: the shared orchestrator key, identity from the edge, a host name of its own

**Date:** 2026-12-24 · **Status:** accepted · **Builds on:** the [frontier routes](../walter/README.md#frontier-routes-optional) and [16](#16-traces-console-our-own-read-only-ui-over-quickwit-with-questions-translated-by-a-local-model)

**Context.** The web harness ([walter/harness](../walter/harness/README.md)) existed as a prototype that ran on loopback in development mode. Putting it behind the edge needed five choices that its design had left to the owner: which gateway key it uses, where web search comes from, how an external MCP server is connected, how the app learns who the user is, and under which name it is served.

**Decision.** An optional component, off unless `SPARK_HARNESS_HOST` is set ([as built](../walter/harness/ARCHITECTURE.md#155-the-wiring-as-built), [runbook](runbooks/harness-deploy.md)):

- **Gateway key:** the harness holds a copy of the `orchestrator` key. No new key class, budget or breaker; `provision-keys.py` and contract C3 are unchanged.
- **Identity:** the app has no login. It authorises on `X-Forwarded-User` and `X-Forwarded-Groups`, which the edge sets from the oauth2-proxy answer, and only on a request that carries a shared secret. The secret is generated on Walter and delivered once to the edge through a pipe (`covenant/deploy.sh --set-edge-auth`); it is in no repository, template or slice. Contract C2 2.1 names this one site as authorising.
- **Web search:** a self-hosted SearXNG next to the app, loopback only, behind its own switch, the image pinned by tag and digest.
- **External MCP servers:** a site value (`slug=https-url`) and a token file the operator installs.
- **Name:** its own site, `80-harness`. Both deploys refuse a name another site serves, so replacing Open WebUI on the chat name is a deliberate cut-over (rename Open WebUI first), with a rollback.

**Cost.** Web chat and the workstation orchestrator share one frontier budget, one breaker and one set of rate limits, and are one `key_alias` in the trace store: the harness's trace tools therefore leave out the workstation orchestrator's calls with its own. The edge is now part of an app's access control: a mistake in `80-harness` (a location without the secret, an identity header taken from the client) is an authorisation bug, which is why the site is an allow-list with tests that compare it with the app's routes. The secret exists on two hosts and must be delivered again after a restore of Walter. SearXNG is a third-party container with dated builds whose engines break; its queries leave from Walter's address. One more port (3500), a fourth oauth2-proxy, one more image pinned by hand.

**Not done.** A key class of the harness's own (the original design: separate budget, separate alias in the traces). Retiring Open WebUI (the chat site stays in C2's required set). A public probe of the harness name. Automatic delivery of the edge secret (no deploy script connects from one host to the other).

**Revisit when** the shared budget is exhausted by one side at the other's expense, or the trace tools need to see the workstation orchestrator's calls (both: give the harness its own key class), or a second edge or a second backend appears (then the secret needs real distribution).

## 18. Security logs: one restricted reader, checked values for everyone else, counts by code

**Date:** 2026-12-29 · **Status:** accepted, off by default · **Builds on:** [17](#17-web-harness-in-production-the-shared-orchestrator-key-identity-from-the-edge-a-host-name-of-its-own)

**Context.** The harness can search security logs over an external MCP connection. Attackers write part of those logs, and any local chat with the connection read them directly. One local model obeyed most planted instructions in our test; the other ignored them all, which does not prove it safe.

**Decision.** With `logs.reader_only` on, one restricted run reads the logs and every other run gets values that code has checked ([architecture](../walter/harness/LOG-READER.md)):

- **The reader** can search and fill in a form, nothing else. The form is checked by a separate library, loaded only as a build whose hash is pinned.
- **A sample of the whole range.** Added 2026-12-30: in the first real chats the 100 events the reader opened for a day were its last 4 to 23 minutes. The harness now takes them from equal parts of the range and states what they cover. The reader does not choose the times, for the same reason it does not write the counts.
- **Counts by code.** The reader opens a sample, so the harness also counts over the whole time range. The queries are the operator's. We did not let a model write them: the reader has read attacker text, and a steered query would give a true number under a false name.
- **Fail closed.** A wrong or missing configuration closes the logs and says why.
- **A person sees everything** the reader saw, on the page only.

**Cost.** Slower answers: a question takes a minute or more, where a direct search takes seconds. The chat cannot quote a command, so a person has to open the reader's run. One more configuration to keep, per log. The counts answer only what somebody thought of beforehand.

**Not done.** Text a user pastes. A scanner for planted instructions. Counts for a question of the moment, for example for one address.

**Revisit when** the reader's library is published (then the pinned wheel can become an ordinary dependency), or questions keep needing a count that is not configured.

## 19. WISP voice assistant: one edge path without a session, source from outside the repo

**Date:** 2026-12-29 · **Status:** accepted · **Builds on:** the optional-site pattern of [16](#16-traces-console-our-own-read-only-ui-over-quickwit-with-questions-translated-by-a-local-model) and [17](#17-web-harness-in-production-the-shared-orchestrator-key-identity-from-the-edge-a-host-name-of-its-own)

**Context.** A voice assistant with a hardware kit has to work away from home. The kit cannot do a passkey sign-in, and the application lives in a private repository.

**Decision.** An optional component, off unless `SPARK_WISP_HOST` is set ([README](../walter/wisp/README.md), [runbook](runbooks/wisp-deploy.md)):

- **One path without `auth_request`:** `/ws/device`, exact, on this site only. The application checks a per-device token. The edge admits only what can be a kit and limits rate and connections. Contract C2 2.2 names the exception and its reason, and a test holds it to that one path. Browsers need the session and a token.
- **Limits that cannot ban a household:** a kit retries every 3 s, and the fail2ban jail reads rate-limit lines from `error.log`, so this path logs its refusals below that level.
- **Source:** the operator copies one commit to Walter. No deploy key or repository credential is on the host.
- **Gateway key:** its own (`wisp`), local aliases only.
- **Speech synthesis:** a third-party container on loopback, with no route out and no DNS.

**Cost.** The internet can reach one more parser without signing in: nginx's, then the application's WebSocket handshake. A leaked kit token works until it is revoked. Leaving the group does not end an open connection; revoking the devices does. The deck cannot say what the application's source is beyond a commit id the operator wrote down.

**Not done.** A per-key opt-out from the trace store: with that store on, conversations are recorded in it. Client certificates for kits. Banning addresses that guess tokens (a token has 256 random bits).

**Revisit when** kits can hold a client certificate, a second path needs the exception, or WISP is used by people who must not be in the trace store.

## 20. A weekly update window with tests and automatic rollback

**Date:** 2027-01-01 · **Status:** accepted · **Replaces:** [8](#8-report-only-update-checks)

**Context.** Report-only checks did not get updates installed: published advisories for two web-facing services stayed open for weeks. What did update by itself did harm: the nightly Ubuntu job replaced the NVIDIA driver without a reboot, and the local models were down until someone noticed. And a weekly full backup had been skipped while systemd showed success.

**Decision.** One window a week, started by the hypervisor ([README](../hypervisor/maintenance/README.md), [Walter's side](../walter/maintenance/README.md.tmpl)):

- **Backups are a gate, with proof.** A full disk copy and a new application backup that restores, both made in this run and read from their own records, not from an exit code.
- **Small image updates install by themselves** when they fix a published advisory or rebuild the same version. LiteLLM, Open WebUI and Pocket-ID change their databases, so they wait for a merge. llama.cpp and llama-swap stay behind the evals.
- **Test, put back, then alert.** An image goes back with a copy of its data. Packages go back from saved files, with at most one extra reboot.
- **Walter reboots itself when idle. The hypervisor never does:** it is somebody's workstation, so it reminds.
- **Digest pins stay.** Installed updates are written back as a pull request; until it is merged, `walter/deploy.sh` keeps them.
- **The nightly Ubuntu job** no longer touches the NVIDIA driver, the kernel or Docker.
- **One local backup** where an offsite copy exists; the history is offsite.

**Cost.** A bad release that passes the tests is installed without a person reading its notes; the 3-day minimum age and the small steps limit that. A driver, kernel or Docker fix can wait up to a week. The window holds root on both machines and uses the owner's GitHub sign-in to open the pull request.

**Not done.** Alerts to a phone. Automatic rollback of a kernel that does not boot. The edge host (unattended upgrades cover it).

**Revisit when** an update passes the tests and still breaks something (add that test), or windows are often put off.
