# WISP: the self-hosted voice assistant (optional)

A page and a small hardware kit you can talk to. Speech recognition, the language model and speech synthesis all
run on Walter; nothing goes to a third party. Off unless `SPARK_WISP_HOST` is set. Deploy, verify, devices and
rollback: [docs/runbooks/wisp-deploy.md](../../docs/runbooks/wisp-deploy.md).

**The application is not in this repository.** Its source is private; this directory holds only how the deck runs
it. The operator copies one commit of it to `/srv/wisp/src` (runbook, step 4), and `walter/deploy.sh` builds that.

```
browser ── passkey session + device token ── wss /ws ────────┐
                                                             ├─ Covenant 90-wisp ── wg0 ── wisp :3600 ─┬─ LiteLLM :4000 (coder-fast)
kit ────── device token only ─────────────── wss /ws/device ─┘                                         ├─ tts 127.0.0.1:3610
                                                                                                       └─ Quickwit :7280 (trace store on)
```

## Services

| Service | Address | Runs as | Limits |
|---|---|---|---|
| `wisp` (built from `/srv/wisp/src/core`) | `${BACKEND_WG_IP}:3600`, host network; ufw admits only `${EDGE_WG_IP}` on `wg0` | 10006:10006 | 3 GiB, 4 CPUs, 256 pids |
| `tts` (Kokoro-FastAPI, pinned by digest) | `127.0.0.1:3610`, bridge `br-wisp` | 1000:1000 | 3 GiB, 4 CPUs, 256 pids |

Both have a read-only root, no capabilities, `no-new-privileges`, and `cpu_shares: 256`, so they give way when the
inference stack wants the CPU. With one conversation, `wisp` used about 0.5 GiB and `tts` about 1.2 GiB.

- **Start order.** `wisp` cannot bind before `wg0` is up (its server has no `IP_FREEBIND`, unlike the other
  host-network apps). At boot it may exit a few times; `restart: unless-stopped` brings it up once the address exists.
- **`tts` cannot reach the internet.** It has no authentication and is a third-party image, so
  `docker-user-rules.sh` drops every new connection from `br-wisp` (chain `WALTER-WISP-EGRESS`, the construction
  `llama-net` uses), and its resolver points at an address where nothing answers, because Docker's own resolver
  would forward lookups from the host. Replies to `wisp` pass. The first half depends on
  `docker-user-rules.service` having run.
- **`tts` logs at WARNING.** At INFO it logs the text it speaks.

## Who can connect

| Path | Edge | Application |
|---|---|---|
| `/` and its static files | passkey session, group `${WISP_GROUP}` | none |
| `/ws` | session, and an `Origin` that is this site's own | device token of any kind |
| `/ws/device` | **no session**: only a WebSocket upgrade with a well-formed `Authorization: Bearer` header and no `Origin`; rate and connection limits | device token of kind `kit` |
| anything else, `/health` included | 404 | |

A hardware kit cannot do a passkey sign-in, so `/ws/device` is the one path of all the gated sites that reaches a
backend without one (`contracts/edge.yaml`, `unauthenticated_paths`). What protects it is the token: 64 random hex
digits per device, stored only as a SHA-256.

## What is stored, and what is recorded elsewhere

- WISP keeps conversations and audio in memory only. `/srv/wisp/state/devices.json` holds device names, owners and
  token hashes.
- **If the trace store is on, everything said to WISP is recorded there.** WISP calls the model through the gateway,
  and the gateway's trace callback ships every call with its full prompt and response, whatever key made it: there is
  no per-key switch. The text of each question and answer (not the audio) is then kept `TRACES_RETENTION_DAYS` days
  (default 90) and is readable by everyone in `${TRACES_GROUP}`, by the web harness's admins through its trace tools,
  in Grafana, and by anybody with a shell on Walter. WISP also sends one record per turn to the index
  `spark-agent-events`: what was heard (`goal`), what was spoken (`summary`), the outcome, timings, the device and its
  owner, and `llm_call_ids`, the `call_id` of each model call behind it. Find them with `event:wisp_turn`, or under
  Sessions with the profile `wisp`. While the store is down up to 2,000 records wait in WISP's memory. Tell the people who use WISP, or leave the trace store off. See
  [walter/traces/README.md](../traces/README.md#what-is-stored-read-this-first).

## Gateway key

`wisp` in `HARNESS_KEYS` makes `provision-keys.py` create a key of its own, limited to `coder`, `coder-fast` and
`vision`: no frontier route, no `claude-*`, no `local/*`. `deploy.sh` copies it to `/srv/wisp/secrets/litellm-key`
(0440 root:10006) and copies it again when it changes.

## Files

| Path | What | Written by |
|---|---|---|
| `/srv/wisp/compose.yaml`, `README.md` | this directory | `deploy.sh` |
| `/srv/wisp/src/core/`, `src/COMMIT` | the application's source and the commit it came from | **you** (runbook, step 4); `deploy.sh` never touches it |
| `/srv/wisp/DEPLOYED_COMMIT` | the commit that was last built and started | `deploy.sh` |
| `/srv/wisp/state/` (0700 10006) | `devices.json` | the application and its device command |
| `/srv/wisp/secrets/` (0750 root:10006) | `litellm-key` | `deploy.sh` |

The nightly backup's `config.tar.zst` takes `/srv/wisp` as it takes every `/srv` directory: token hashes, the source
and the key copy. After a restore the devices' tokens still work; a device revoked since that backup is back in the
list, so revoke it again.

## Monitoring

As for the digest and the trace store: container health checks only, no Prometheus job and no alert.
