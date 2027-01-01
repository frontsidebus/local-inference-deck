# walter/ — the backend VM

Walter is the inference and application backend: an Ubuntu 24.04 VM with two NVIDIA GPUs
passed through and a separate XFS disk for models. It is reachable from the internet only
through the edge (Covenant) over WireGuard. Everything here is generic. Site values come from
`../site.env` (template: `../site.env.example`) and secrets are generated on the host.

```
edge (Covenant) ──wg0──► BACKEND_WG_IP
                           :3000  Open WebUI      (/srv/webui, docker)   ─┐
                           :1411  Pocket-ID       (/srv/webui, docker)    │ DOCKER-USER chain
                           :4000  LiteLLM         (/srv/gateway, docker) ─┘ WALTER-PUBLISHED: only EDGE_WG_IP
                           :3200  telemetry app   (/srv/telemetry, host network; ufw: only EDGE_WG_IP on wg0)
                           :3300  digest app      (/srv/digest, host network; ufw: only EDGE_WG_IP on wg0; optional)
                           :3400  traces console  (/srv/traces, host network; ufw: only EDGE_WG_IP on wg0; optional)
                           :3500  web harness     (/srv/harness, host network; ufw: only EDGE_WG_IP on wg0; optional;
                                                   its MCP servers and SearXNG on 127.0.0.1:3510/3511/3520)
                           :3600  WISP            (/srv/wisp, host network; ufw: only EDGE_WG_IP on wg0; optional;
                                                   its speech synthesis on 127.0.0.1:3610)
                           :7280  trace store     (/srv/traces, Quickwit, host network; ufw: only the gateway subnet; optional)
                           :8080  llama-swap      (systemd, user llamaswap; ufw: only GATEWAY_DOCKER_SUBNET)
                           :22    sshd            (all addresses; ufw: hypervisor bridge subnet on BACKEND_LAN_IF, EDGE_WG_IP on wg0)
                                    └─► llama-server containers on 127.0.0.1:<dynamic> (GPU0 / GPU1 / both;
                                        uid 10010, network llama-net with no egress, only ${MODELS_DIR}/gguf mounted)
                    127.0.0.1:3001/9090/...  monitoring (/srv/monitoring, host network, SSH tunnel only)
```

Request path: Open WebUI → LiteLLM `:4000` (virtual keys, aliases `coder`, `coder-fast`,
`vision`, `local/*`, `claude-*`; every request gets a bounded output limit, see
[Output cap](#output-cap-no-unbounded-generations)) → llama-swap `:8080` → llama.cpp `llama-server`
(image pinned by digest; each model runs in a hardened container, see
[Model container hardening](#model-container-hardening)). Models and the GPU matrix are in `llama-swap/config.yaml.tmpl` and
[`models.md`](models.md).

## Layout (repo → host)

| repo | host | notes |
|---|---|---|
| `base/nvidia-persistenced.service.d/override.conf` | `/etc/systemd/system/nvidia-persistenced.service.d/` | persistence mode on, `StopWhenUnneeded=false` |
| `base/fstab-models.tmpl` | line in `/etc/fstab` | `UUID=${MODELS_FS_UUID}` XFS at `${MODELS_DIR}`, `nofail` |
| `wireguard/wg0.conf.tmpl` | `/etc/wireguard/wg0.conf` (0600) | client side; `@WG_PRIVATE_KEY@` filled by gen-secrets |
| `llama-swap/config.yaml.tmpl` | `/etc/llama-swap/config.base.yaml` -> `/etc/llama-swap/config.yaml` (root:llamaswap 0640) | config.yaml = the template + enabled lab models, rendered by `spark-model-agent` ([models/README.md](models/README.md)); with none enabled it is the template byte for byte. `--watch-config`: changes reload by themselves |
| `llama-swap/llama-swap.service.tmpl` | `/etc/systemd/system/llama-swap.service` | binds `${BACKEND_WG_IP}:8080`, API key from `/etc/llama-swap/api-key` |
| `llama-swap/spark-docker-run.sh` | `/usr/local/sbin/` | waits for a same-named container to be gone (safe reloads) |
| `llama-swap/fetch-models.sh.tmpl` | `${MODELS_DIR}/fetch-models.sh` | GGUF downloader, see `models.md` |
| `models/spark-model-agent`, `models/lib/*`, `models/agent.env.tmpl`, `models/sudoers-spark-model.tmpl` | `/usr/local/sbin/spark-model-agent`, `/usr/local/lib/spark-model/`, `/etc/spark-model/agent.env`, `/etc/sudoers.d/spark-model` (0440) | lab models: the agent is the only writer of `${MODELS_DIR}/registry.yaml`, `${MODELS_DIR}/gguf/lab/`, `${MODELS_DIR}/quarantine/` (root 0700) and the rendered config; the operator reaches it through one sudoers line. Runbook: [models/README.md](models/README.md) |
| `gateway/*` | `/srv/gateway/` | LiteLLM + Postgres 17 compose, `litellm.yaml`, `hooks/spark_hooks.py`, `.env.example`, `provision-keys.py` |
| `webui/*` | `/srv/webui/` (0750) | Open WebUI + Pocket-ID compose, `.env.example`, `pocket-id.env.example`, `theme/`, `pocketid-bootstrap.py` |
| `monitoring/*` | `/srv/monitoring/` | Prometheus, Grafana, node-exporter, cAdvisor, dcgm-exporter, blackbox, llama-swap SD sidecar ([README](monitoring/README.md.tmpl)) |
| `telemetry/*` | `/srv/telemetry/` | Starlette dashboard app + backup-status sidecar ([README](telemetry/README.md.tmpl)) |
| `digest/*` | `/srv/digest/` | **optional** (only when `SPARK_DIGEST_HOST` is set): on-demand intelligence digest app (host network, uid 10001), `secrets/` + `state/` ([README](digest/README.md)) |
| `traces/*` | `/srv/traces/`, data in `${MODELS_DIR}/traces` (0700, uid 10002) | **optional** (only when `SPARK_TRACES_HOST` is set): Quickwit trace store with full prompts and responses, index configs + `apply.sh`; also installs `gateway/hooks/spark_traces.py` and the Grafana Quickwit plugin, data source and dashboard ([README](traces/README.md)) |
| `harness/*` | `/srv/harness/` (`state/` 0750 uid 10004, `secrets/` 0700 root) | **optional** (only when `SPARK_HARNESS_HOST` is set): the web harness, our own chat app with tools: `compose.yaml`, the build contexts `build/web` and `build/mcp`, `config/` ([README](harness/README.md)) |
| `wisp/*` | `/srv/wisp/` (`state/` 0700 uid 10006, `secrets/` 0750 root:10006) | **optional** (only when `SPARK_WISP_HOST` is set): the WISP voice assistant and its speech synthesis: `compose.yaml` only; you copy the application's source to `/srv/wisp/src` ([README](wisp/README.md)) |
| `llama-swap/BENCHMARKS.md`, `models.md` | (repo only) | benchmark log and model sources ([BENCHMARKS](llama-swap/BENCHMARKS.md), [models](models.md)) |
| `backup/*` | `/usr/local/sbin/spark-backup*.sh`, units, `${MODELS_DIR}/backups/RESTORE.md` | nightly local backup + non-destructive restore test ([RESTORE](backup/RESTORE.md.tmpl)) |
| `backup/spark-offsite*`, `backup/offsite-setup.sh` | `/usr/local/sbin/spark-offsite.sh`, `spark-offsite.{service,timer}`, `/usr/local/bin/restic`, `/etc/spark-restic/` | optional encrypted offsite copy of the backups (restic to S3, bucket-scoped IAM user), when `RESTIC_BUCKET` is set ([OFFSITE](backup/OFFSITE.md)) |
| `update-check/*` | `/usr/local/sbin/spark-update-check.py`, units, `/etc/update-motd.d/90-spark-updates`, `/var/lib/spark-update-check/README.md` | weekly report-only update/advisory check ([README](update-check/README.md.tmpl)) |
| `maintenance/*` | `/usr/local/sbin/spark-maintenance`, `/usr/local/lib/spark-maintenance/`, `/etc/spark-maintenance/config.json`, units, `/etc/apt/apt.conf.d/52spark-unattended-upgrades` | weekly update window, started by the hypervisor ([README](maintenance/README.md.tmpl)) |
| `firewall/docker-user-rules.sh.tmpl` + `.service` | `/usr/local/sbin/`, `/etc/systemd/system/` | `WALTER-PUBLISHED` chain in DOCKER-USER; `WALTER-LLAMA-EGRESS` (no egress from the model containers' bridge `br-llama`, see [Model container hardening](#model-container-hardening)) |
| `firewall/ufw-rules.sh.tmpl` | `/usr/local/sbin/ufw-rules.sh` | ufw defaults (deny in/routed) + INPUT allows: SSH 22 only from the hypervisor bridge subnet (kernel route of `BACKEND_LAN_IF`, must contain `HYPERVISOR_BRIDGE_IP`) and from `EDGE_WG_IP` on wg0, `GATEWAY_DOCKER_SUBNET` → 8080, `EDGE_WG_IP` on wg0 → 3200 (and 3300 with the digest); deletes the legacy any-source `allow 22/tcp` after the scoped allows exist ([firewall/README.md](firewall/README.md)) |
| `hermes/*` | `~${BACKEND_SSH_USER}/.local/bin/hermes-spark`, merged into `~/.hermes/config.yaml` | optional, `--with-hermes` |

`*.tmpl` files are rendered by `../scripts/render.sh` (envsubst with an explicit variable list).
Templates of installed docs (`*.md.tmpl`) render to the host copy of the doc.

### Pinned versions (as live)

| component | pin |
|---|---|
| llama-swap | v260 (`fcefa7b`), binary sha256 `1392a6cdb3fec96845d091254b43ed42768082ed9c511e5708ed4a1d1ba95101` (`deploy.sh` verifies it) |
| llama.cpp server | `ghcr.io/ggml-org/llama.cpp:server-cuda@sha256:7149a45c…` (build 11277), in `config.yaml.tmpl` |
| LiteLLM | v1.108.35 (LTS) by digest; Postgres 17 by digest (`gateway/compose.yaml.tmpl`) |
| Open WebUI / Pocket-ID | v0.11.4 / v2.16.0, tag + digest (`webui/compose.yaml.tmpl`) |
| monitoring / telemetry images | all tag + digest in their compose files; Python deps fully pinned in `telemetry/build/requirements.txt` |
| NVIDIA driver | `nvidia-driver-580` from the Ubuntu archive (live: 580.178.04-0ubuntu0.24.04.1, DKMS) |
| NVIDIA container toolkit | 1.20.1-1 from NVIDIA's apt repo (`deploy.sh` pins it) |
| Docker | Ubuntu `docker.io` (live 29.1.3) + `docker-compose-v2` (live 2.40.3) |
| Hermes Agent (optional) | tag `v2026.9.24` (v0.21.5) |
| restic (offsite backups) | 0.19.1 release binary, sha256 `f4154156…` of the `.bz2` (`backup/offsite-setup.sh` verifies it) |

## Prerequisites

- Fresh Ubuntu 24.04 VM, two NVIDIA GPUs passed through (live: 2x RTX 3090, 16 vCPU, 80 GiB RAM).
  Single-GPU models are pinned by index in `config.yaml.tmpl`. Live, both GPUs are PCIe Gen4 x8 on CPU root
  ports. If one link is slower, make it GPU1. Tensor split (lab models with `split: tensor`) needs a reasonably fast link on both GPUs.
- A second disk for models and backups (live: a raw NVMe given to the VM as `virtio-models-990pro`).
  Format it once, by stable path, and put its UUID in `site.env`:
  ```bash
  sudo mkfs.xfs -L models /dev/disk/by-id/virtio-<serial>     # NOT /dev/vdX or /dev/nvmeXn1
  sudo blkid -s UUID -o value /dev/disk/by-id/virtio-<serial> # -> MODELS_FS_UUID
  ```
  The disk is mounted `nofail`, so the VM still boots without it (llama-swap and backups won't work).
- The edge's WireGuard public key in `WG_EDGE_PUBLIC_KEY` (from `covenant/`).
- `site.env` filled in (walter uses the identity/network/access sections plus `# --- walter`).

## Deploy

```bash
git clone <this repo> && cd <repo> && cp site.env.example site.env && $EDITOR site.env
sudo walter/deploy.sh --dry-run          # what would change
sudo walter/deploy.sh                    # do it (idempotent, but it converges the whole host: read the next sections)
```

`deploy.sh` steps: render → apt packages (Docker, WireGuard tools, ufw, NVIDIA driver 580, container
toolkit 1.20.1-1, `nvidia-ctk runtime configure`) → `llamaswap` system user (uid 995/gid 987 when
free) and `docker` group membership → fstab line + mount for `${MODELS_DIR}` → llama-swap binary
(download, sha256 check) → install files (the llama-swap config last, after the model containers'
no-egress rule and the `llama-net` network exist; model files made world-readable) → create `.env` files from their `.example` (never
overwrites; reports drift) → `scripts/gen-secrets.sh walter` → enable units
(`nvidia-persistenced`, `wg-quick@wg0`, `docker-user-rules`, `docker`, `llama-swap`,
`spark-backup.timer`, `spark-update-check.timer`) and run `ufw-rules.sh` → offsite backups
(`backup/offsite-setup.sh`, only when `RESTIC_BUCKET` is set and `/etc/spark-restic/aws.env` exists) → compose stacks in order:
traces (Quickwit, then its indexes with `traces/apply.sh`; only when `SPARK_TRACES_HOST` is set; a failure here warns and does not stop the deploy) → gateway (`--wait`) → `provision-keys.py` → webui (`--wait`) → monitoring → telemetry (`--build` only when
its build inputs changed) → digest (key copy, `--build` likewise; only when `SPARK_DIGEST_HOST` is set) →
traces console → harness (key copy, `--build` likewise; only when `SPARK_HARNESS_HOST` is set) →
WISP (key copy, `--build` likewise; only when `SPARK_WISP_HOST` is set; a missing source or key, or a failure, warns
and does not stop the deploy).
A stack is force-recreated only when one of its runtime files changed; docs (`*.md`, `*.example`) are
installed but never recreate or rebuild anything.

Optional parts are off unless `site.env` turns them on, and each prints one "off" line in the render step:
the digest app (`SPARK_DIGEST_HOST`), the trace store (`SPARK_TRACES_HOST`), the web harness (`SPARK_HARNESS_HOST`), WISP (`SPARK_WISP_HOST`) and offsite backups (`RESTIC_BUCKET`; empty or `CHANGEME` = off). With
offsite off, the offsite script, units, timer and IAM policy are not rendered, `offsite-setup.sh` does not run,
and the installed `RESTORE.md` says in section 7 that there is no offsite copy.

Options: `--dry-run`, `--destdir DIR` (install under a prefix and skip every system action — useful
for review), `--skip-packages`, `--no-start`, `--with-hermes`, `--site-env FILE`, `--rebuild` (rebuild
the telemetry and digest images even when their build inputs are unchanged).

Tests (`--destdir` only, never touch the host): `python3 -m pytest walter/tests -q -p no:cacheprovider`.

A new NVIDIA driver needs a reboot. On a fresh VM: deploy, reboot, deploy again.

### What a run does to a live host

`deploy.sh` **converges the whole host** to the repo, not just the part you changed. Run `--dry-run` first and read
every line, not only the ones you expect:

- `new` in the dry run means missing **or** changed. A changed runtime file in a stack force-recreates that stack,
  even a comment-only change (for example `gateway/hooks/*` → LiteLLM and Postgres with `--wait`, a short chat/API
  outage). Each stack prints `force-recreate: yes (changed in this run: <files>)` or `force-recreate: no (<why>)`.
- **Docs never recreate or rebuild.** Files named `*.md` (`README.md`, `RESTORE.md`, ...) or `*.example`
  (`.env.example`; the stacks read the real `.env`) are still installed, but a change to one only prints
  `force-recreate: no (only docs changed: <files>)` and is left out of the build hash below (a doc under `build/`
  reaches the image at the next real rebuild). The same holds for
  `monitoring/grafana/build_spark_overview.py`, which no container mounts (its output under
  `grafana/provisioning/` does count). This is safe because no `compose.yaml` bind-mounts a single doc file (a
  test checks it); a change inside a bind-mounted directory reaches the container without a recreate.
- **Every run**, whatever changed:
  - `apt-get update` and the pinned package installs (skip with `--skip-packages`);
  - `ufw-rules.sh` (idempotent; ufw skips existing rules) and a start of `docker-user-rules` (a restart if its script changed);
  - a `systemctl start` of `nvidia-persistenced` (a no-op when it runs). It is **restarted** only when its drop-in
    (`nvidia-persistenced.service.d/override.conf`) changed in this run;
  - `docker compose up -d` for every stack (a no-op when nothing changed).
- **Telemetry and digest images** are rebuilt (`up -d --build`, which recreates the app container: a few seconds
  each) only when the stack's `compose.yaml` or `build/` tree changed in this run, differs from the last
  successful build, or `--rebuild` is given. Each run prints `rebuild: yes (<why>)` or `rebuild: no` per stack,
  in the dry run too. The last build's content hash (compose.yaml plus every non-doc file under `build/`, as installed)
  is kept in `/srv/<stack>/.build-hash`, written after a successful `up`. A change installed with `--no-start`
  is therefore still rebuilt on the next run. **The first run after this was added rebuilds both images once**
  (no `.build-hash` yet); later runs with no change do not. Leaving docs out of the hash did not cause another
  one-time rebuild: no `build/` tree held a doc, so the hash of an existing marker is unchanged.
- A changed `/etc/llama-swap/config.yaml` is reloaded by llama-swap itself (`--watch-config`): the loaded models restart,
  and the coding pair comes back through the startup preload.
- It never deletes anything: a file removed from the repo stays on the host until you remove it.

Check the GPUs are idle before a run (`nvidia-smi`), and expect brief reconnects on the telemetry dashboard.

### Narrow redeploys (one component)

When only one component changed and the convergence above is unwanted, install just that component the way
`deploy.sh` would. Render from a checkout at the wanted revision with the real `site.env`:

```bash
R=$(mktemp -d); scripts/render.sh -e site.env walter/<component> "$R/<component>"
find "$R" -name __pycache__ -prune -exec rm -rf {} +
```

- **llama-swap config:** `sudo install -m 0640 -o root -g llamaswap "$R/llama-swap/config.yaml" /etc/llama-swap/config.yaml`
  (keep a `.bak-<ts>` copy first). `--watch-config` reloads it.
- **Digest app:** see [digest/README.md](digest/README.md#redeploy-only-the-digest). A narrow redeploy does
  not update `/srv/digest/.build-hash`, so the next full `deploy.sh` run rebuilds the digest image once more
  (its dry run says `rebuild: yes (build inputs differ from the last build ...)`).

Remove `$R` afterwards. The next full `deploy.sh` run converges everything else.

### After the first deploy

1. **WireGuard.** `cat /etc/wireguard/publickey` → `WG_BACKEND_PUBLIC_KEY` in site.env, then deploy
   the edge. Check: `sudo wg show wg0` shows a recent handshake.
2. **Models.** `sudo -u ${BACKEND_SSH_USER} ${MODELS_DIR}/fetch-models.sh` (about 38.7 GB). llama-swap
   preloads `coder` and `coder-fast` at start. After the download, run `sudo systemctl restart llama-swap`.
   The startup preload logs a harmless `status 404` even though both models load.
3. **LiteLLM keys.** `provision-keys.py` already created `/srv/gateway/keys/<name>.key` (root 0600) for
   every name in `HARNESS_KEYS` and `SPARK_USERS` (rpm 60, 4 parallel requests, alias = name).
   Hand each key to its harness or user (clients/ expects them in `~/.config/spark/<harness>.key`).
   Add a name to site.env and re-run deploy to add a key.
   - **Model allow-lists.** Every key gets an explicit `models` list by class (`KEY_CLASSES` in
     `gateway/provision-keys.py.tmpl`); a LiteLLM key with an empty list could call every model:

     | Class | Keys | `models` |
     |---|---|---|
     | agent | every harness except the two below (`claude-code`, `codex`, `opencode`, `hermes`; the judge and the evals use the hermes key) | the aliases (`coder`, `coder-fast`, `vision`), `local/*`, `claude-*` |
     | open-webui | `open-webui` | the aliases, `local/*` |
     | digest | `digest` | the aliases |
     | user | `SPARK_USERS` | the aliases, `local/*`, `claude-*`; plus `lab` for names in `LAB_KEY_ALIASES` |
     | open-webui-lab | `open-webui-lab` (created only with `LAB_WEBUI`) | `local/lab-*`, `lab`: lab models only |
     | orchestrator | `orchestrator` (created only with `FRONTIER_GATEWAY`) | the paid `frontier/<model>` routes, plus everything the agent class has; a monthly budget, after which its frontier requests are answered by local `coder`. The only class with a frontier route ([Frontier routes](#frontier-routes-optional)) |
     | lab-sandbox | `lab-sandbox` (created only with `LAB_SANDBOX`) | `local/lab-*`, `lab`: lab models only. The one key whose lab requests keep function tools; for a sandboxed eval harness only |

     Each run also brings **existing** managed keys to their list (`POST /key/update`, only where
     they differ) and lists keys it does not manage without touching them. Preview first; the dry
     run reads the live keys (read-only) and prints `alias: old models -> new models`, never a key:
     `sudo /srv/gateway/provision-keys.py --dry-run`, then `sudo /srv/gateway/provision-keys.py`
     (or re-run deploy). `[] (ALL models)` in the old column is a key without an allow-list.
   - **Lab access.** Lab models are `lab/<name>` in LiteLLM and `lab-<name>` in llama-swap. The
     gateway hook (`hooks/spark_hooks.py`) refuses them with 403, also as `local/lab-<name>`, unless
     the key's metadata has `lab: true`. To enable a key, put its `SPARK_USERS` name in
     `LAB_KEY_ALIASES` (site.env) and re-run provision-keys; harness keys are refused there. The
     key then has `metadata.lab=true` and the `lab` access group. Removing the name sets
     `lab: false` on the next run. The master key has no lab metadata, so it is refused too.
   - **No tools on lab models.** The same hook removes every tool field (`tools`, `tool_choice`,
     `functions`, `function_call`, `parallel_tool_calls`, `mcp_servers`) from a lab request, and
     refuses with 400 a lab request that carries Open WebUI's legacy Code Interpreter prompt. Lab
     models answer; they never act.
   - **The one exception: the sandbox key** (`LAB_SANDBOX="1"` in site.env, then deploy).
     provision-keys creates the `lab-sandbox` key (lab models only, `metadata.lab=true` and
     `metadata.lab_tools=true`). For that key the hook keeps the tool fields a client executes
     (function tools, `tool_choice`, `functions`, `function_call`, `parallel_tool_calls`) and still
     removes `mcp_servers` and every tool that is not a plain function. It exists for an eval
     harness that runs every tool call in a sandbox without a network. The gateway cannot see where
     a client runs its tools, so holding the key is the whole control: copy
     `/srv/gateway/keys/lab-sandbox.key` to that harness only, never to an interactive agent.
     Turning `LAB_SANDBOX` off sets both flags to false on the next run. Any non-empty value is on,
     `"0"` included; provision-keys prints the state on every run. Turning it on:
     [docs/runbooks/lab-sandbox.md](../docs/runbooks/lab-sandbox.md).
   - **The sandbox key in AWS Secrets Manager, with a kill switch** (`SANDBOX_KEY_SECRET` in site.env;
     optional): [sandbox-key/README.md](sandbox-key/README.md). Walter pushes the key to one secret and
     watches one parameter; while the parameter is not `true`, `keys/lab-sandbox.disabled` exists and
     provision-keys treats the sandbox key as off.
   - **Two fields that would get around the lab rules.** The hook removes client-named fallback
     models (`fallbacks` and its variants) from every request, and `extra_body` from every lab
     request. LiteLLM would act on both after the hook has run.
   - **Lab models in Open WebUI** (`LAB_WEBUI="1"` in site.env, then deploy). provision-keys creates
     the `open-webui-lab` key (lab models only, `metadata.lab=true`; the shared `open-webui` key never
     gets lab access) and adds a third connection to `/srv/webui/.env`: the gateway again, with that
     key and `OPENAI_API_CONFIGS` listing every `lab-` model of the installed llama-swap config as
     `local/lab-<id>` (lab models are unlisted, so Open WebUI cannot discover them). deploy.sh
     recreates Open WebUI when the file changed. Open WebUI shows a model without a model entry to
     **admins only**: do not create entries or grants for `local/lab-*` in Admin → Models, and keep
     in mind that every admin account sees them. Enabling or disabling a lab model updates the list
     on the next deploy (not on `spark-model render --apply`). Removing `LAB_WEBUI` removes the
     connection and clears the key's lab flag on the next deploy. Admin UI: `http://${BACKEND_WG_IP}:4000/ui`,
   user `admin`, password = `LITELLM_MASTER_KEY` from `/srv/gateway/.env`.
4. **Pocket-ID / OIDC bootstrap** (below).
5. **Open WebUI break-glass admin** (below).
6. **Open WebUI model access.** v0.11 hides models that have no access grant from non-admins. In
   Admin → Models, give `coder`, `coder-fast` and `vision` public read access. Leave
   `hermes-agent` (the workstation Hermes connection) without grants, so only admins see it.
   Optionally hide the `local/*` entries.
7. **Hermes connection (optional).** Copy the workstation hermes-gateway's `API_SERVER_KEY`
   (clients/hermes) into `/srv/webui/hermes-gateway.key` (root 0600) and re-run deploy. `provision-keys.py`
   then replaces the `PENDING` slot in `OPENAI_API_KEYS`. If you don't use it, the second connection
   simply stays unreachable.

### Pocket-ID / OIDC bootstrap

1. **Claim the admin first.** As soon as `https://${SPARK_ID_HOST}` is live, open
   `https://${SPARK_ID_HOST}/setup` and register the admin passkey. Until then anyone could claim
   it. The edge restricts the setup paths to `ADMIN_SOURCE_IPS` until you remove the lock (see covenant/).
2. **Groups, clients, users:** `sudo /srv/webui/pocketid-bootstrap.py [--users FILE] [--dry-run]`.
   - It creates the groups `${CHAT_GROUP}` and `${TELEMETRY_GROUP}`.
   - It creates the OIDC client `open-webui` (confidential, PKCE, callback
     `https://${SPARK_CHAT_HOST}/oauth/oidc/callback`, allowed group `${CHAT_GROUP}`) and writes its
     secret into `/srv/webui/.env` `OAUTH_CLIENT_SECRET`. Open WebUI is recreated.
   - It creates the OIDC client `${OAUTH2_PROXY_CLIENT_ID}` (PKCE, callback
     `https://${SPARK_TELEMETRY_HOST}/oauth2/callback`, allowed group `${TELEMETRY_GROUP}`) and writes
     its secret to `/srv/webui/oidc/${OAUTH2_PROXY_CLIENT_ID}.client-secret`. Give it to the edge with
     `covenant/deploy.sh --set-client-secret`.
   - `--users FILE`, with lines `username email [group,group]`, creates users, adds them to groups,
     and writes 24-hour one-time login links to `/srv/webui/oidc/login-links.txt` (0600). Send each
     link to its user, who registers a passkey. Delete the file afterwards.
   - The script talks to `http://${BACKEND_WG_IP}:1411` using the temporary-key method below, and
     always removes the key at the end.
3. **Manual equivalent (temporary `STATIC_API_KEY`).** Use this if the script fails, for example
   after a Pocket-ID API change:
   ```bash
   K=$(openssl rand -hex 32)
   echo "STATIC_API_KEY=$K" | sudo tee -a /srv/webui/pocket-id.env >/dev/null
   sudo docker compose -f /srv/webui/compose.yaml up -d pocket-id
   curl -s -H "X-API-KEY: $K" http://${BACKEND_WG_IP}:1411/api/user-groups        # ...and other API calls
   sudo sed -i '/^STATIC_API_KEY=/d' /srv/webui/pocket-id.env                    # ALWAYS remove it
   sudo docker compose -f /srv/webui/compose.yaml up -d pocket-id; unset K
   ```
   The UI route works as well: Pocket-ID admin → Groups, then OIDC Clients (enable PKCE, set the
   callback, restrict to the group, generate the secret).
4. **Promote yourself.** The first OIDC login creates an Open WebUI account with role `user`. Promote
   it to admin from the break-glass admin account.

### Open WebUI break-glass admin

`ENABLE_SIGNUP=false` and login is through Pocket-ID. The local admin `${ADMIN_EMAIL}` (password
in `/srv/webui/admin-password`, generated) is the fallback. To create it once, before or right
after go-live:

1. Open a tunnel: `ssh -L 3000:${BACKEND_WG_IP}:3000 ${BACKEND_SSH_USER}@${BACKEND_LAN_IP}`. Host-originated
   traffic isn't filtered by `WALTER-PUBLISHED`. Then open `http://localhost:3000`.
2. If the sign-up form is refused because signup is disabled, set `ENABLE_SIGNUP=true` in
   `/srv/webui/.env` for the moment and run `docker compose up -d open-webui`.
3. Sign up with `${ADMIN_EMAIL}` and the generated password. The first account becomes admin.
4. Set `ENABLE_SIGNUP=false` again and run `docker compose up -d open-webui`.

`ENABLE_PERSISTENT_CONFIG=false`, so `.env` is the source of truth for every setting it names.

### Hermes Agent on Walter (optional)

Live Walter also runs the Hermes CLI for `BACKEND_SSH_USER`, pointed at LiteLLM over wg0.
1. Install Hermes at the pinned tag. Do not use `hermes update`, because it follows `main`. Use the
   upstream installer, then `git -C ~/.hermes/hermes-agent checkout v2026.9.24`.
2. Run `sudo walter/deploy.sh --with-hermes`. This installs `~/.local/bin/hermes-spark` and copies
   `/srv/gateway/keys/hermes.key` to `~/.config/spark/hermes.key` (0600). It then merges
   `hermes/config.spark.yaml` (`model`, `custom_providers.spark`, `security.redact_secrets`) into
   `~/.hermes/config.yaml`, keeping a timestamped backup.
3. Use `hermes-spark` (plain `hermes` gets a 401).

## Digest app (optional)

On-demand intelligence digests (threat intel / AI security / AI research), published as
`https://${SPARK_DIGEST_HOST}` through Covenant (nginx + a second oauth2-proxy instance). Full
documentation: [digest/README.md](digest/README.md); deploy checklist:
[docs/runbooks/digest-deploy.md](../docs/runbooks/digest-deploy.md).

1. **Off by default.** With `SPARK_DIGEST_HOST` empty, `deploy.sh` prints one
   `digest: off` line and skips everything else: nothing is rendered or installed under
   `/srv/digest`, the firewall scripts are rendered without their `# >>> digest` blocks (byte-identical
   to a deploy without the app), and no stack is started.
2. **Deploy.** Set `SPARK_DIGEST_HOST` and add `digest` to `HARNESS_KEYS` so `provision-keys.py`
   creates `/srv/gateway/keys/digest.key`. `deploy.sh` then copies it to
   `/srv/digest/secrets/digest-litellm-key` (0440 root:10001, never printed; kept if present), adds
   port 3300 to ufw (`wg0`, from `${EDGE_WG_IP}` only) and to `WALTER-PUBLISHED`, and starts the
   stack (`--build`). Without the key the stack is not started and deploy warns.
   The Pocket-ID client and group are created by hand (`pocketid-bootstrap.py` does not create them). Pocket-ID
   generates a UUID client id unless you set a custom one, so set `OAUTH2_PROXY_DIGEST_CLIENT_ID` to the real id
   ([runbook step 3](../docs/runbooks/digest-deploy.md#3-pocket-id-client-and-group)). The edge issues the first
   certificate through an ACME-only stub ([runbook step 6](../docs/runbooks/digest-deploy.md#6-covenant-deploy-issues-the-cert-client-secret)).
3. **Verify (from Walter).** `curl -fsS http://${BACKEND_WG_IP}:3300/healthz` → `{"ok":true}`;
   `cd /srv/digest && sudo docker compose ps` (healthy).
4. **Rollback.** See [digest/README.md#rollback](digest/README.md#rollback). The firewall part
   deletes only the `# >>> digest` … `# <<< digest` block of `docker-user-rules.sh`, so the other
   published ports stay filtered.

## Trace store (optional)

A searchable record of every gateway call, **with the full prompt and response text**, and of Hermes
agent events: Quickwit on `${BACKEND_WG_IP}:7280`, searched with the traces console
(`${BACKEND_WG_IP}:3400`) at `https://${SPARK_TRACES_HOST}` through Covenant (nginx allow-list + a third
oauth2-proxy instance), and in Grafana. Full documentation,
including what is stored and who can read it: [traces/README.md](traces/README.md); deploy checklist:
[docs/runbooks/traces-deploy.md](../docs/runbooks/traces-deploy.md).

1. **Off by default.** With `SPARK_TRACES_HOST` empty, `deploy.sh` prints one `traces: off` line:
   nothing is installed under `/srv/traces`, the firewall scripts lose their `# >>> traces` blocks,
   and `gateway/litellm.yaml`, `gateway/compose.yaml` and `monitoring/compose.yaml` render
   byte-identical to a deploy without the feature (no logger, no mount, no plugin).
2. **Deploy.** Set `SPARK_TRACES_HOST` (and `TRACES_RETENTION_DAYS`, default 90). `deploy.sh` creates
   `${MODELS_DIR}/traces`, starts Quickwit, applies the two indexes, recreates the gateway with the
   `spark_traces` logger and monitoring with the Quickwit data source plugin (downloaded once,
   sha256-pinned in `deploy.sh`), builds and starts the console, and adds two ufw rules (the gateway's
   subnet to 7280, the edge to 3400). With `traces-console` in `HARNESS_KEYS` the console gets its own
   local-models-only LiteLLM key for its question box.
3. **Verify (from Walter).** `curl -fsS http://${BACKEND_WG_IP}:7280/health/readyz` → `true`;
   `cd /srv/traces && sudo docker compose ps` (healthy); one gateway request, then a search
   ([runbook step 6](../docs/runbooks/traces-deploy.md#6-verification-probes)).
4. **Not backed up**, on purpose ([traces/README.md#backups](traces/README.md#backups)).
5. **Rollback.** [traces/README.md#disable-and-roll-back](traces/README.md#disable-and-roll-back).

## Web harness (optional)

Our own chat application with tools (the trace store, the telemetry, web search, MCP servers), on
`${BACKEND_WG_IP}:3500` at `https://${SPARK_HARNESS_HOST}` through Covenant (nginx allow-list + a fourth
oauth2-proxy). What it is: [harness/README.md](harness/README.md); deploy checklist, cut-over onto the
chat name and rollback: [docs/runbooks/harness-deploy.md](../docs/runbooks/harness-deploy.md).

1. **Off by default.** With `SPARK_HARNESS_HOST` empty, `deploy.sh` prints one `harness: off` line:
   nothing is installed under `/srv/harness`, the firewall scripts lose their `# >>> harness` blocks, and
   the scrape configuration, the alert rules, the monitoring compose file and the backup script render as
   before.
2. **Deploy.** Set `SPARK_HARNESS_HOST` (a name no other site serves: the deploy stops otherwise), and
   `HARNESS_SEARXNG` for web search. `deploy.sh` generates the stack's secrets, builds the two images,
   starts `app`, `mcp-telemetry`, `mcp-traces` (with the trace store on) and `searxng` (with the switch),
   and opens 3500 to the edge only. The MCP servers and SearXNG listen on loopback and have no rule.
3. **It uses the gateway's `orchestrator` key**, not one of its own: `deploy.sh` copies
   `/srv/gateway/keys/orchestrator.key` to `/srv/harness/secrets/app/litellm-key` (and again whenever it
   changes). So it needs `FRONTIER_GATEWAY="1"`, shares the frontier budget, breaker and rate limits of
   the [frontier routes](#frontier-routes-optional) with the workstation orchestrator, and its trace
   tools leave out every call under that alias.
4. **It trusts the edge.** The app authorises on the identity headers of a request that carries the shared
   secret `/srv/harness/secrets/app/edge-auth`; the edge needs the same value
   ([runbook step 5](../docs/runbooks/harness-deploy.md#5-the-edge-secret-walter-to-covenant)). Nothing
   else on Walter holds it, so a local process cannot speak for a user.
5. **Backed up**: a consistent copy of `harness.db` and the rest of `/srv/harness/state`; the secrets are
   not ([RESTORE.md](backup/RESTORE.md.tmpl), section 4b).
6. **Scraped.** Prometheus has the job `harness` for the app's `/metrics`, with a bearer token of its own
   (`/srv/monitoring/secrets/harness-metrics.token`; the app's copy is
   `/srv/harness/secrets/app/metrics.token`). It is not the edge secret, and the edge has no location for
   `/metrics` or `/readyz`. The alert `HarnessTargetDown` fires when the scrape fails for five minutes.
7. **Rollback.** [Runbook](../docs/runbooks/harness-deploy.md#rollback).

## WISP voice assistant (optional)

On `${BACKEND_WG_IP}:3600` at `https://${SPARK_WISP_HOST}` through Covenant (a fifth oauth2-proxy; hardware kits use a
device token instead). What it is: [wisp/README.md](wisp/README.md); deploy checklist, devices and rollback:
[docs/runbooks/wisp-deploy.md](../docs/runbooks/wisp-deploy.md).

1. **Off by default.** With `SPARK_WISP_HOST` empty, `deploy.sh` prints one `wisp: off` line and every file renders as
   before.
2. **Its source is yours to copy** to `/srv/wisp/src`, from a private repository. Without it, or without its gateway
   key (`wisp` in `HARNESS_KEYS`), the deploy warns and starts nothing. `/srv/wisp/DEPLOYED_COMMIT` names what runs.
3. **It gives way to inference:** 4 CPUs at most per container, at a quarter of the default CPU weight.
4. **The trace store records what is said to it**, like every gateway call, when that store is on.

## Frontier routes (optional)

Paid provider models (Anthropic, OpenAI, Google Gemini) through the gateway, for one key only. It is the
first part of an orchestrator/worker setup: a frontier model plans, the local models do the work. Off by
default: with `FRONTIER_GATEWAY` empty, `litellm.yaml` and `compose.yaml` render byte for byte as before.

1. **The provider keys.** Create `/srv/gateway/frontier.env` on Walter as root, mode 600, with exactly these
   three variables (plain `NAME=value` lines, no quotes, no `export`):

   ```
   ANTHROPIC_API_KEY=...
   OPENAI_API_KEY=...
   GEMINI_API_KEY=...
   ```

   `sudo install -m 600 /dev/null /srv/gateway/frontier.env && sudoedit /srv/gateway/frontier.env`. The file is
   yours: `deploy.sh` and `gen-secrets.sh` never create, change, print or remove it. Compose hands it to the
   LiteLLM container only (`env_file`); Postgres and every other stack get nothing, and the keys are not in
   `/srv/gateway/.env`. It is part of the config backup, like `.env`.
2. **Turn it on.** In site.env, then deploy (dry run first):

   ```
   FRONTIER_GATEWAY="1"
   FRONTIER_MONTHLY_USD=50
   ```

   Only `"1"` is accepted. The templating treats any non-empty value as on, so `deploy.sh` refuses `"0"`,
   `"false"` and the like instead of turning paid routes on by accident; empty is off. With the switch on and
   `frontier.env` missing, or one of the three variables missing or empty, a live deploy stops before it changes
   anything and names what is missing (never a value); a dry run or `--destdir` run warns. After a change to
   `frontier.env` alone, `cd /srv/gateway && sudo docker compose up -d` recreates LiteLLM with it.
3. **The routes.** All under `frontier/`, in one block of `gateway/litellm.yaml.tmpl`:

   | Route | Provider model | Key variable |
   |---|---|---|
   | `frontier/claude-fable-5-2`, `frontier/claude-opus-5-6`, `frontier/claude-haiku-5-5` | `anthropic/<name>` | `ANTHROPIC_API_KEY` |
   | `frontier/gpt-6.3-astra`, `frontier/gpt-6-luna` | `openai/<name>` | `OPENAI_API_KEY` |
   | `frontier/gemini-4-carbon`, `frontier/gemini-helium` | `gemini/<name>` | `GEMINI_API_KEY` |

   They answer on `/v1/chat/completions` and `/v1/messages` (LiteLLM translates; tools and `reasoning_effort`
   work). The three Claude entries drop `temperature`, `top_p` and `top_k`, which the newer Claude models refuse.
   **A plain Claude model name is still local**: `claude-*` (Claude Code's background tasks) is answered by
   `coder` exactly as before, switch on or off. Only the `frontier/` prefix reaches a provider. The names follow
   the providers' models and are not stable aliases: the gateway contract (`contracts/gateway.yaml`) promises the
   prefix only. They are in no client catalog, and telemetry's model tiles show local models only.
   The gateway hook leaves a `frontier/` request as it came (no system-message rewrite, no local output cap, no
   tool handling) while the breaker of step 5 is closed; it still removes client-named fallbacks and still runs
   the lab guard.
4. **The `orchestrator` key and its budget.** `provision-keys.py` creates one more key while the switch is on,
   alias `orchestrator`, written to `/srv/gateway/keys/orchestrator.key` (root 0600) like every other key: pick
   it up there (`sudo cat /srv/gateway/keys/orchestrator.key`) and give it to the orchestrating harness only.
   Its allow-list is the seven route names plus everything an agent key has, so one key plans on a frontier
   model and hands work to `coder`. **No other key class holds a frontier route** (the tests check every class);
   LiteLLM's master key can call every model, as always, and so can an unmanaged key without an allow-list,
   which every provision-keys run reports as `[] (ALL models)`. `orchestrator` is a reserved name: `SPARK_USERS` may not
   use it, and it needs no `HARNESS_KEYS` entry. A key that someone else made under that alias (no matching
   `keys/orchestrator.key` on Walter) is never given the routes; provision-keys warns instead.
   **The master key is for provisioning only**: it is not under the monthly budget, so it must never be handed
   to an agent or a harness.
5. **The budget: a breaker, not a block.** `FRONTIER_MONTHLY_USD` is the key's **soft budget**. provision-keys
   writes it into the key's metadata (`frontier_budget_usd`), and the gateway hook (`spark_hooks.py`) reads it on
   every `frontier/` request:
   - **Under the budget**: the request goes to the provider.
   - **At or over it** (the key's spend in the running 30-day window): the request is answered by local `coder`,
     the most capable local model, with everything the hook does for a local request (output cap included).
     Nothing is refused, and the key's local requests are never affected.
   - **Spend not readable** (missing or not a number): treated as over the budget, logged once at ERROR.

   How to see that an answer was a fallback: the response carries the header
   `x-spark-frontier-fallback: <the frontier/ model you asked for>` (chat completions, streaming included,
   `/v1/messages` and `/v1/responses`). The response's `model` is no sign: LiteLLM echoes the requested name there
   even when `coder` answered. A frontier answer also has LiteLLM's `x-litellm-response-cost` header and a
   fallback does not. The LiteLLM log has one WARNING line per fallback
   (`sudo docker logs gateway-litellm-1 2>&1 | grep 'frontier breaker'`):
   `frontier breaker: 'frontier/claude-opus-5-6' -> coder, key 'orchestrator', spend 50.0312 >= budget 50.0000`.
   The requested name is also kept in LiteLLM's request metadata as `spark_frontier_fallback`. A fallback is a different model: a request with provider-only fields (server tools,
   provider `extra_body`) is passed to `coder` as it is and may fail there. The hook's view of the spend is
   LiteLLM's key cache, so it can lag by a few requests: expect a small overshoot, not an exact stop.

   **Hard backstop.** The key also has LiteLLM's own key budget at twice the soft budget: `max_budget` =
   2 x `FRONTIER_MONTHLY_USD`, `budget_duration` `30d` (LiteLLM zeroes the spend every window). Spend only
   grows through frontier calls and those stop at the soft budget, so this limit is reached only if the hook
   fails. LiteLLM then refuses every request of the key, local ones included, until the window resets.

   **Cost-blind rule.** A budget only works while LiteLLM computes a cost. The hook checks every completed
   `frontier/` response: one that used tokens but has no cost is logged at ERROR
   (`frontier cost untracked: <model>, tokens <n>`). After three of them in one LiteLLM process (not necessarily
   in a row) the breaker opens for **every** key, the master key included: all `frontier/` requests go to local
   `coder` until LiteLLM restarts. Remedy: fix the prices of the `frontier/` entries in
   `gateway/litellm.yaml.tmpl`, deploy, and restart the gateway (`cd /srv/gateway && sudo docker compose restart
   litellm`). These are log lines only; there is no metric for them. The master key and any unmanaged key are
   under this rule only, not under the soft budget.

   To change the budget, change `FRONTIER_MONTHLY_USD` and deploy, or run `sudo /srv/gateway/provision-keys.py`
   after a deploy rendered it: every run brings both values back to the site.env value
   (`soft budget $50 -> $80; hard limit $100 / 30d -> $160 / 30d` in its output).
6. **Prices.** The gateway does not download LiteLLM's price table (`LITELLM_LOCAL_MODEL_COST_MAP`), and the
   bundled one predates these models, so each entry carries its prices in `model_info` (USD per token: input,
   output, cached-input read; cache writes for Claude). Without them a request would count as $0 and the budget
   would never bite (the cost-blind rule above is the check on that). They are the providers' list prices as of
   the date in the template's comment. **To change a price**, edit the entry in `gateway/litellm.yaml.tmpl` from
   the provider's pricing page and deploy. Three models have a dearer tier for long prompts:

   | Model | List price per 1M tokens (input / output / cached read) | Long-prompt tier | How it is written |
   |---|---|---|---|
   | `gpt-6.3-astra` | 8 / 40 / 0.40 | above 272,000 input tokens: 16 / 60 / 0.80 for the whole request | exact: list price plus LiteLLM's `*_above_272k_tokens` keys |
   | `gpt-6-luna` | 0.10 / 0.50 / 0.01 | above 272,000 input tokens: 0.20 / 0.75 / 0.02 for the whole request | exact, the same way |
   | `claude-haiku-5-5` | 0.10 / 0.50 / 0.01 | above 100,000 prompt tokens: 0.50 / 2.50 / 0.05 | the dearer tier as one flat price (LiteLLM has no 100k tier key), so the budget over-counts short requests and never under-counts |

   What the provider actually bills is on the provider's console; the budget is a brake, not an invoice.
7. **Gemini.** `gemini-4-carbon`, Gemini's top tier, needs billing enabled on the Google project the API key
   belongs to; a key from a project without billing is refused by Google for that model.
8. **Verify (from Walter).**

   ```sh
   K=$(sudo cat /srv/gateway/keys/orchestrator.key)
   curl -fsS http://${BACKEND_WG_IP}:4000/v1/models -H "Authorization: Bearer $K" | grep -o 'frontier/[a-z0-9.-]*'
   H=$(sudo cat /srv/gateway/keys/hermes.key)      # any other key: refused
   curl -s -o /dev/null -w '%{http_code}\n' http://${BACKEND_WG_IP}:4000/v1/chat/completions \
     -H "Authorization: Bearer $H" -H 'Content-Type: application/json' \
     -d '{"model":"frontier/claude-haiku-5-5","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}'
   ```

   The second request must not answer 200. A request with the orchestrator key costs money.
9. **Turn it off.** Empty `FRONTIER_GATEWAY` and deploy: the routes leave `litellm.yaml`, LiteLLM is recreated
   without the provider keys, and the next provision-keys run takes the `frontier/` names and the soft
   budget (`frontier_budget_usd`) off the `orchestrator` key (the key stays, as an agent key with its LiteLLM budget; delete it in LiteLLM and remove `keys/orchestrator.key`
   if you no longer want it). `frontier.env` stays where it is; remove it yourself.


### Research fallback

In research mode (`research-mode` on the hypervisor, [../hypervisor/inference/](../hypervisor/inference/README.md)) Walter has no GPU and every local model is off. By default every request for a local model then fails, and nothing leaves the machine. `RESEARCH_FALLBACK_KEYS` names the keys for which that is not good enough:

```
RESEARCH_FALLBACK_KEYS="digest deckhead"   # names from HARNESS_KEYS or SPARK_USERS
RESEARCH_FALLBACK_USD=10                   # per key, per 30 days
```

While research mode is on, a named key's requests for `coder`, `coder-fast` or `vision` are answered by `frontier/gpt-6.3-astra`. **Everything such a key sends then goes to the provider**: name only keys whose content may. It needs `FRONTIER_GATEWAY="1"`; deploy and `provision-keys.py` refuse the list otherwise.

- **The key never holds the paid route.** Its allow-list stays the local aliases. `spark_hooks.py` rewrites the model after LiteLLM has checked the key, and only while the flag below is valid, so the key cannot ask for the stand-in itself.
- **The flag.** `research-mode` writes Walter's boot id to `/srv/gateway/research/on`, mounted read-only into the gateway. The hook compares it with the running boot id. Leaving research mode restarts Walter, so a flag can never outlive the mode. No file, an unreadable file, or another boot's id all mean "off".
- **The budget.** `provision-keys.py` puts `research_budget_usd` in the key's metadata, and LiteLLM's own key budget at twice that as the backstop. At the budget, or when the budget or spend is unreadable, or when cost tracking is blind, the request is refused with 503. It is never sent to the provider, and the local model is off.
- **What is rerouted.** Only the three aliases by exact name. `local/<id>`, lab models, `claude-*` and `host/qwen4` are untouched. Fields only llama-server understands (`chat_template_kwargs`, `top_k` and the like) are removed from a rerouted request.
- **How to see it.** The response carries `x-spark-research-fallback: frontier/gpt-6.3-astra`, and the gateway logs one line per rerouted or refused request with the key alias and model names, never content.

The harness is not on the list: it holds work while `coder` is away. Run against the provider on 2027-01-01, in research mode: a `coder` request with the `digest` key and one with the `deckhead` key each came back 200 with the header above, and each key's spend in LiteLLM was above zero afterwards. The same request with a key not on the list failed with a 500 and was not sent out. After `ai-mode` the flag was stale, and the `digest` key got the local model with no header. Not tried live: the refusal at the budget (unit tests only, `walter/gateway/tests`).

## Secrets

Generated on the host by `scripts/gen-secrets.sh walter` (spec: `scripts/secrets.d/walter.sh`).
Existing values are never overwritten and never printed.

| secret | path | mode / owner | how |
|---|---|---|---|
| WireGuard private key | `/etc/wireguard/privatekey` (+ filled into `wg0.conf`) | 0600 root | `wg genkey` |
| WireGuard public key (not secret) | `/etc/wireguard/publickey` | 0644 root | `wg pubkey`, goes to the edge |
| llama-swap API key | `/etc/llama-swap/api-key` | 0640 root:llamaswap | `openssl rand -hex 32` |
| `LITELLM_MASTER_KEY`, `LITELLM_SALT_KEY` | `/srv/gateway/.env` | 0600 root | `sk-` + 48 hex. **Never change the salt key after first start** (it encrypts stored credentials) |
| `POSTGRES_PASSWORD` | `/srv/gateway/.env` | 0600 root | 32 alnum |
| `LLAMA_SWAP_KEY` | `/srv/gateway/.env` | 0600 root | copy of the llama-swap API key |
| LiteLLM virtual keys | `/srv/gateway/keys/<name>.key` | 0600 root | `provision-keys.py` (LiteLLM `/key/generate`) |
| `WEBUI_SECRET_KEY` | `/srv/webui/.env` | 0600 root | 48 alnum |
| `OAUTH_CLIENT_SECRET` | `/srv/webui/.env` | 0600 root | Pocket-ID, via `pocketid-bootstrap.py` |
| `OPENAI_API_KEYS` | `/srv/webui/.env` | 0600 root | `provision-keys.py`: `<open-webui key>;<hermes-gateway key or PENDING>` |
| hermes-gateway key (optional) | `/srv/webui/hermes-gateway.key` | 0600 root | copied from the workstation |
| `HOST_INFERENCE_KEY` (optional, with `HOST_INFERENCE`) | `/srv/gateway/.env` | 0600 root | copied from the hypervisor's inference container ([hypervisor/inference](../hypervisor/inference/README.md#through-the-gateway)); the pilot route `host/qwen4` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` (optional, with `FRONTIER_GATEWAY`) | `/srv/gateway/frontier.env` | 0600 root | written by hand by the operator: the provider keys of the paid `frontier/` routes ([Frontier routes](#frontier-routes-optional)). Never generated, changed or removed by a deploy |
| Pocket-ID `ENCRYPTION_KEY` | `/srv/webui/pocket-id.env` | 0600 root | 32 random bytes, base64url |
| telemetry OIDC client secret | `/srv/webui/oidc/<client>.client-secret` | 0600 root | Pocket-ID, via `pocketid-bootstrap.py`. Goes to the edge |
| Open WebUI break-glass admin password | `/srv/webui/admin-password` | 0600 root | 24 alnum |
| Grafana admin password | `/srv/monitoring/grafana-admin-password` | 0600 root | 32 alnum |
| container copies | `/srv/monitoring/secrets/grafana-admin-password` (0400 472:472), `/srv/monitoring/secrets/llama-swap-api-key` (0400 65534:65534), `/srv/telemetry/secrets/llama-swap-api-key` (0440 root:10001) | | copies. After a rotation, re-copy by hand (gen-secrets warns on mismatch) |
| Hermes key (optional) | `~${BACKEND_SSH_USER}/.config/spark/hermes.key` | 0600 user | copy of `keys/hermes.key` |
| digest LiteLLM key | `/srv/digest/secrets/digest-litellm-key` | 0440 root:10001 | copy of `keys/digest.key`, made by `deploy.sh` after provision-keys (never printed; kept if present) |
| web harness (only when `SPARK_HARNESS_HOST` is set) | `/srv/harness/secrets/app/{edge-auth,mcp-*.token}` (0440 root:10004), `/srv/harness/secrets/mcp/mcp-*.token` (0440 root:10005), `/srv/harness/secrets/searxng/env` (0400 root; with `HARNESS_SEARXNG`) | directories 0750 / 0700 | `openssl rand -hex 32` each, once. `edge-auth` must also be on the edge: `covenant/deploy.sh --set-edge-auth` |
| web harness scrape token | `/srv/monitoring/secrets/harness-metrics.token` (0400 65534:65534, mounted into Prometheus), `/srv/harness/secrets/app/metrics.token` (0440 root:10004, a copy) | as above | `openssl rand -hex 32`, once: the bearer token of the app's `/metrics` and `/readyz`. Never the edge secret |
| web harness gateway key | `/srv/harness/secrets/app/litellm-key` | 0440 root:10004 | copy of `keys/orchestrator.key`, made by `deploy.sh` after provision-keys and renewed when that key changes (never printed) |
| WISP gateway key (only when `SPARK_WISP_HOST` is set) | `/srv/wisp/secrets/litellm-key` | 0440 root:10006 | copy of `keys/wisp.key`, made by `deploy.sh` and renewed when that key changes (never printed) |
| web harness external MCP tokens | `/srv/harness/secrets/app/mcp-ext-<slug>.token` | 0440 root:10004 | **yours**: one per pair in `HARNESS_EXTERNAL_MCP`; never created or changed by a deploy |
| restic repo password (offsite) | `/etc/spark-restic/password` | 0600 root, dir 0700 | `openssl rand -hex 24` by `offsite-setup.sh`, once. **Owner keeps an offline copy; without it the offsite backups are unrecoverable** |
| AWS key of IAM user `spark-restic` | `/etc/spark-restic/aws.env` | 0600 root | `aws iam create-access-key`, piped straight to Walter (backup/OFFSITE.md) |

Backups (`${MODELS_DIR}/backups`) contain all of these and are root-only but **not encrypted**. The offsite copy
is encrypted by restic. `/etc/spark-restic` is deliberately in neither, so the restic password is never inside the
repo it protects.

## Output cap (no unbounded generations)

llama-server's default `n_predict` is -1: a request without `max_tokens` generates until the context
is full. One such request to `coder` ran for 21 minutes to 131072 tokens. Two layers prevent that:

| layer | where | what it does |
|---|---|---|
| gateway (per request) | `gateway/hooks/spark_hooks.py`, `cap_output()` | A request with no output limit (or a non-positive or non-integer one) gets `max_tokens` (chat, text completion, `/v1/messages`) or `max_output_tokens` (`/v1/responses`) = 16384. A limit above the model's maximum is clamped to it; a smaller limit passes unchanged. Maxima: `coder`, `vision`, `coder-fast` 32768; `claude-*` as `coder`; `local/<id>` as that ID's alias, unknown IDs 16384. The LiteLLM log shows `spark_hooks: output cap ...` for every change. `SPARK_DEFAULT_MAX_OUTPUT` (env of the litellm service) overrides the default. |
| llama-server (backstop) | `llama-swap/config.yaml.tmpl`, `-n <N>` in every model's `cmd` | Same maxima as the gateway. Covers anything that reaches llama-swap without a limit (direct calls from Walter, a hook failure). **`-n` is only a default**: on build 11277 a request that asks for more than `-n` still gets more (tested with `-n 8` and `max_tokens 20` → 20 tokens). The clamp therefore has to stay in the gateway. |

The three places that hold the maxima (`model_info.max_tokens` in `litellm.yaml`, `-n` in the llama-swap
config, `MODEL_MAX_OUTPUT` in the hook) are checked against each other by
`gateway/tests/test_spark_hooks.py` (`python3 -m pytest walter/gateway/tests -q -p no:cacheprovider`).

Check on the host (`/slots` shows the `n_predict` of the slot's **last** task; a fresh slot has none):
```bash
docker ps --filter label=llama-swap=1 --format '{{.Names}} {{.Ports}}'         # per-model ports
docker inspect muse-glimmer-1.5-30b --format '{{join .Args " "}}' | grep -o -- '-n [0-9]*'  # backstop flag
curl -s 127.0.0.1:<port>/slots | jq '.[].params.n_predict'   # 16384 after a gateway request without a limit
sudo docker logs --since 10m gateway-litellm-1 2>&1 | grep 'output cap'
```

## Model container hardening

The llama-server containers parse untrusted input: GGUF files from Hugging Face and every prompt, image and chat
template that reaches a model. GGUF parser heap overflows are a live class of bug in llama.cpp. Before this change a
container ran as **root** (both pinned images set no `USER`: their config has no `User` field), with all default
capabilities, open egress, and `${MODELS_DIR}` mounted whole, which includes `${MODELS_DIR}/backups/`: the nightly
snapshots with the gateway `.env`, LiteLLM keys and database dumps. One parser RCE could have read every secret and
sent it out. llama-swap also kept the last 5 MB of request and response bodies in memory (v260's default
`captureBuffer`) and served them at `/api/captures/{id}` to every holder of its API key.

Every model now starts through the `run` macro in `llama-swap/config.yaml.tmpl`, which adds:

| control | flag | why |
|---|---|---|
| model files only | `-v ${MODELS_DIR}/gguf:/models/gguf:ro` | `backups/`, `logs/` and `fetch-models.sh` are not visible. In-container paths (`/models/gguf/...`) are unchanged, so no `-m`/`--mmproj`/`-md` path moved and no file moved on disk: the GGUFs were already under `gguf/`. |
| non-root | `--user 10010:10010`, `-e HOME=/tmp` | uid 10010 owns nothing on the host. Model files must be world-readable: `fetch-models.sh` sets `umask 022`, and `deploy.sh` runs `chmod o+rX` on anything under `gguf/` that is not. The NVIDIA runtime creates the GPU device nodes world-accessible. |
| no privileges | `--cap-drop ALL --security-opt no-new-privileges` | llama-server needs no capability. |
| immutable root | `--read-only --tmpfs /tmp:rw,nosuid,nodev,size=1g` | llama-server writes nothing outside `/tmp` (the CUDA JIT cache, via `HOME`). `/dev/shm` stays a separate tmpfs (`--shm-size 2g` for tensor split). |
| limits | `--pids-limit 512`; `${mem}` = `--memory 32g` or `${mem-moe}` = `--memory 64g` (swap equal: no swapping) | Bounds a runaway or fork bomb. See the sizing note below. |
| no egress | `--network llama-net` + chain `WALTER-LLAMA-EGRESS` | See below. |
| no captures | `captureBuffer: 0` | Request and response bodies are not kept by llama-swap. |

`tests/test_llama_swap_config.py` renders the template with `site.env.example` and checks every model's
command for these flags, that no mount covers `${MODELS_DIR}` itself or `backups/`, that every `/models/...`
path given to llama-server is under the mount and is a file `fetch-models.sh` downloads, and that
`captureBuffer` is 0. `firewall/tests/test_docker_user_rules.py` checks the egress chain.

**No egress: why a firewalled bridge, not `--internal`.** llama-swap reaches each model on its published port
`127.0.0.1:${PORT}`. Docker does not publish ports for containers on an `--internal` network
([moby#36174](https://github.com/moby/moby/issues/36174)), and `--network none` has no ports at all. So
`deploy.sh` creates a normal user-defined bridge, `llama-net`, with a fixed bridge interface name `br-llama`
(`com.docker.network.bridge.name`) and inter-container traffic off (`enable_icc=false`).
`docker-user-rules.sh` adds chain `WALTER-LLAMA-EGRESS` at the top of `DOCKER-USER`: a packet forwarded from
`br-llama` passes only if it belongs to an existing connection (`ESTABLISHED,RELATED`); everything else is
dropped. That covers the internet, the LAN, wg0, the other Docker networks and the other model containers. DNS
through Docker's embedded resolver is forwarded from the container's namespace for non-loopback upstreams, so it
is dropped as well (not tested on Walter). The published-port path is host-originated (docker-proxy or the
OUTPUT DNAT, then INPUT for the replies) and never traverses FORWARD, so it keeps working. A container's
connection to an address of Walter itself goes to INPUT, where ufw's default `deny incoming` applies: every ufw
allow is scoped to another source (the hypervisor bridge subnet, `EDGE_WG_IP`, `GATEWAY_DOCKER_SUBNET`). The rule
matches the interface name, so it is in place before the bridge exists; `deploy.sh` refuses an existing
`llama-net` whose bridge is not `br-llama`. IPv6 is not enabled on `llama-net`.

**Memory sizing (to confirm on the host).** The cap counts RAM and the page cache the container faults in.
Clean model pages are reclaimed at the cap rather than OOM-killed, so the cap mostly bounds anonymous memory.
GPU-resident models need a few GB of RAM (CPU token embeddings, the prompt cache of up to 8 GiB, buffers); 32g
also keeps a core model's whole file in the page cache for a warm reload. Models that keep MoE experts in RAM
(`lab-glm-5.3-flash`, lab registry entries with `cpu_experts`) get `mem-moe`, 64g, which leaves about 16 GB of the
80 GiB VM for the other stacks. Watch `docker stats` during the first load of such a model and a long request; if
it sits at the cap, raise `mem-moe`.

**Not covered:** the GPU driver and the NVIDIA container runtime are still shared attack surface; a container
can still read the other model files (all public weights) and use its GPUs.

### Deploying the hardening

The change restarts **every model**: llama-swap reloads the new config at once (`--watch-config`) and the
containers come back with new arguments. It also changes the **serving identity** the eval gate records
(`llama_swap_cmd_sha256`), and the C1 D8 pins in sec-evals' `evals/plans/c1-interventions.json` were re-pinned to the
hardened flash command.

1. **When:** after the gate calibration scheduled for 2026-10-13 (`gate.py calibrate` for `coder` and
   `coder-fast` captures the A/A and the baseline on the old serving identity). Deploy afterwards, never during an
   eval or gate run, with the GPUs idle (`nvidia-smi`).
2. **Dry run:** `sudo walter/deploy.sh --dry-run`. Expect `new /usr/local/sbin/docker-user-rules.sh`,
   `new /etc/llama-swap/config.yaml`, `new ${MODELS_DIR}/fetch-models.sh`, `would ensure docker network llama-net`
   and, if any model file is not world-readable, `would chmod o+rX <n> paths under ${MODELS_DIR}/gguf`. No file
   layout change is needed.
3. **Deploy:** `sudo walter/deploy.sh`. Order inside the run: the new `docker-user-rules.sh` is installed and run,
   `llama-net` is created, model files are made world-readable, and only then `config.yaml` is installed (which
   triggers the reload). Narrow alternative, in the same order:
   ```bash
   sudo install -m 0755 "$R/firewall/docker-user-rules.sh" /usr/local/sbin/ && sudo /usr/local/sbin/docker-user-rules.sh
   sudo docker network create --driver bridge --label spark.role=llama-models \
     -o com.docker.network.bridge.name=br-llama -o com.docker.network.bridge.enable_icc=false llama-net
   sudo find ${MODELS_DIR}/gguf \( \( -type d ! -perm -o=rx \) -o \( -type f ! -perm -o=r \) \) -exec chmod o+rX {} +
   sudo cp -a /etc/llama-swap/config.yaml /etc/llama-swap/config.yaml.bak-harden-$(date +%Y%m%d-%H%M%S)
   sudo install -m 0640 -o root -g llamaswap "$R/llama-swap/config.yaml" /etc/llama-swap/config.yaml
   ```
4. **Verify** (next section), then run the gate: `bin/deck evals gate check --model coder --yes` and
   `bin/deck evals gate check --model coder-fast --yes` (about 2.0 h and 1.3 h). The weights and server flags
   are unchanged, so the expected verdict is PASS or a hold with no per-suite regression.
5. **Rollback:** restore the `config.yaml.bak-harden-*` copy (`install -m 0640 -o root -g llamaswap`); llama-swap
   reloads it. The network and the egress chain are harmless without it and can stay.

### Verify after deploy

```bash
C=muse-glimmer-1.5-30b                           # coder and vision; repeat for qwen3.6-35b-a3b
sudo docker exec $C id -u                                                   # 10010, not 0
sudo docker exec $C sh -c 'ls /models; test -e /models/backups && echo EXPOSED || echo "no backups"'   # gguf / no backups
sudo docker exec $C sh -c 'touch /x 2>/dev/null && echo WRITABLE || echo read-only'                   # read-only
sudo docker exec $C curl -sS -m 5 -o /dev/null https://example.com && echo EGRESS-OPEN || echo "egress blocked"
sudo docker inspect $C --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}'
sudo iptables -S WALTER-LLAMA-EGRESS; sudo iptables -S DOCKER-USER       # the DROP rule; jumps to both chains
K=$(sudo cat /srv/gateway/keys/claude-code.key)                            # an inference request still works
curl -s http://${BACKEND_WG_IP}:4000/v1/chat/completions -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d '{"model":"coder","max_tokens":64,"messages":[{"role":"user","content":"Say OK."}]}' | jq -r '.choices[0].message'; unset K
```

Also send `vision` an image request (it runs on the coder container: this checks the projector). If a lab model
uses tensor split, load it once: NCCL's shared-memory path is the part most likely to notice the non-root user. For
a model on `mem-moe`, watch `sudo docker stats --no-stream` for its memory against the 64g cap. If a model fails to
start, `journalctl -u llama-swap -n 100` shows the docker error.

## Verify

```bash
systemctl is-active llama-swap docker-user-rules wg-quick@wg0 nvidia-persistenced
nvidia-smi --query-gpu=name,persistence_mode,pcie.link.gen.max,pcie.link.width.current --format=csv   # Enabled, 4, 8 on both
sudo iptables -S WALTER-PUBLISHED; sudo iptables -S WALTER-LLAMA-EGRESS; sudo ufw status verbose
for s in gateway webui monitoring telemetry digest; do sudo docker compose -f /srv/$s/compose.yaml ps; done   # all (healthy)
K=$(sudo cat /srv/gateway/keys/claude-code.key)
curl -s http://${BACKEND_WG_IP}:4000/v1/models -H "Authorization: Bearer $K" | jq -r '.data[].id'; unset K
curl -s http://${BACKEND_WG_IP}:4000/metrics/ | head -3                      # LiteLLM metrics (unauthenticated)
ssh -N -L 3001:127.0.0.1:3001 -L 9090:127.0.0.1:9090 ${BACKEND_SSH_USER}@${BACKEND_LAN_IP}   # Grafana / Prometheus: all targets up
sudo systemctl start spark-backup && sudo /usr/local/sbin/spark-backup-restore-test.sh
systemctl list-timers 'spark-*'
cat /var/lib/spark-offsite/LAST_OK; journalctl -u spark-offsite -n 20   # offsite (if enabled)
```

## Known issues

| Issue | Effect | Workaround |
|---|---|---|
| llama-swap logs `failed to preload ... status 404` at start | Harmless; both preloaded models load and stay healthy | None |

## Troubleshooting

| Symptom | Check / fix |
|---|---|
| `render: refusing to render .../<file>.tmpl with missing values` | a site variable that file needs is empty: `scripts/render.sh -e site.env --check walter/<component>` lists them |
| `<VAR> is empty in site.env` / `set <VAR> in site.env` | fill it in `site.env` (`site.env.example` documents each one) |
| models load CPU-only, or llama-swap fails right after boot | `sudo systemctl restart nvidia-persistenced llama-swap`; check `nvidia-smi` |
| a tensor-split model (a lab model with `split: tensor`) crashes at load with `ncclGroupEnd()` / "unhandled system error" | the container lacks `--shm-size 2g`: the `${tp}` macro must be in its `cmd` ([BENCHMARKS](llama-swap/BENCHMARKS.md)) |
| `nvidia-smi` shows a link narrower than x8 or a GPU is missing | hypervisor side: [hypervisor/README.md](../hypervisor/README.md#troubleshooting) |
| one stack unhealthy | `sudo docker compose -f /srv/<stack>/compose.yaml ps` and `logs`; the component READMEs have their own tables |
| no fresh backup / offsite | `journalctl -u spark-backup -u spark-offsite -n 50`, `cat ${MODELS_DIR}/backups/LAST_OK /var/lib/spark-offsite/LAST_OK` |

## Rollback

- **A config change:** every stack is a plain directory. Revert the file (or `git checkout` the
  previous repo revision and re-run deploy), then `docker compose up -d --force-recreate` that stack.
  `llama-swap` reloads `config.yaml` by itself.
- **Output cap:** restore the `*.bak-outputcap-<ts>` copies of `/etc/llama-swap/config.yaml`
  (`install -m 0640 -o root -g llamaswap`; `--watch-config` reloads and restarts the loaded models) and
  `/srv/gateway/hooks/spark_hooks.py`, then `docker compose -f /srv/gateway/compose.yaml up -d
  --force-recreate --no-deps litellm`. The hook is a single-file bind mount, so a new file needs a
  recreate, not just a restart.
- **A stack:** `sudo docker compose -f /srv/<stack>/compose.yaml down`. Volumes are kept unless
  you add `-v`.
- **Host units:** `sudo systemctl disable --now llama-swap spark-backup.timer spark-update-check.timer spark-offsite.timer`.
  `docker-user-rules` should stay enabled while any port is published.
- **Data:** restore from `${MODELS_DIR}/backups` (`backup/RESTORE.md.tmpl`, installed as
  `${MODELS_DIR}/backups/RESTORE.md`), or from the offsite restic repo (its section 7).
- **Offsite backups:** remove units, restic, the IAM user and the bucket: `backup/OFFSITE.md` section 6.

## Deliberately not captured

- **The VM-provisioning readiness service/timer and its GPU motd hook.** They belong to the
  hypervisor/VM provisioning layer (private iac repo; see `hypervisor/`).
- **Leftover experiments in the operator's home.** The old Ollama install (disabled units, the
  `ollama.service.d` drop-ins, binaries) and `/opt/vllm` were removed from live Walter 2026-12-20;
  Ollama-era docs are in `docs/history/`.
- **Docker daemon.json.** `nvidia-ctk runtime configure --runtime=docker` writes it. Live contains
  only the `nvidia` runtime entry.

## Site assumptions

- **Fixed ports.** Walter publishes 3000/1411/4000/3200/8080 (plus 3300 with the digest) as live. The edge's `WEBUI_PORT`,
  `POCKETID_PORT`, `LITELLM_PORT` and `TELEMETRY_PORT` must keep their defaults, or you must edit
  the walter compose files, firewall scripts and probe lists to match.
- **GPU indices** `device=0` / `device=1` and the matrix in `config.yaml.tmpl` assume two ~24 GB GPUs. Tensor split
  (lab models with `split: tensor`) assumes both are on fast links (live: Gen4 x8 each) and needs `--shm-size 2g` on the container.
- **Docker group IDs.** Grafana runs as uid 472, the llama-swap SD sidecar as 65534, and telemetry
  as 10001. The secret copies are owned accordingly.
- The interface names `wg0` and `BACKEND_LAN_IF` are used in `docker-user-rules.sh` and in the
  telemetry network panel.
