# Trace store (optional)

A searchable record of every call that goes through the LiteLLM gateway and of what the Hermes agent
did: a single-node [Quickwit](https://quickwit.io) on Walter, fed by a gateway logger and an agent
hook, searched through Quickwit's own UI at `https://${SPARK_TRACES_HOST}` behind a passkey gate, and
through Grafana.

**Off by default.** Everything here exists only when `SPARK_TRACES_HOST` is set in `site.env`. With it
empty, `walter/deploy.sh` and `covenant/deploy.sh` each print one `traces: off` line, and the gateway,
firewall and monitoring files render exactly as they did before this feature existed.

Deploy checklist: [docs/runbooks/traces-deploy.md](../../docs/runbooks/traces-deploy.md).

## What is stored: read this first

**The trace store contains the full text of prompts and responses.** That is the point of it, and it
makes the store the most sensitive data on Walter after the secrets:

| Index | One document per | Content |
|---|---|---|
| `spark-llm-calls` | gateway call (success or failure), every route: local, lab, host, frontier | the whole request (system prompt, every message, tool calls and tool results) and the whole response (text, reasoning, tool calls), plus the metadata below |
| `spark-agent-events` | Hermes hook event from a workstation that installed the shipper | session start and end, each tool call with its **arguments** (file paths, shell commands, search queries), delegations with goal and summary, kanban events |

So the store holds whatever was sent to a model: source code, file contents an agent read, pasted
logs, and any secret that was pasted into a chat or read by a tool. It does **not** hold: API keys
of the gateway (only the key **alias**), request headers, images and other binary payloads (replaced
by a note with their size), and tool **definitions** (only the tool names).

Rules that follow from that, and how they are enforced:

- **It stays on Walter.** The data directory is `${MODELS_DIR}/traces`, mode `0700`, owned by the
  container's uid (10002). Nothing copies it elsewhere: it is not in `spark-backup` and not in the
  offsite backup (see [Backups](#backups)).
- **Never reachable without a login.** Quickwit's REST API has no authentication. It listens on
  `${BACKEND_WG_IP}:7280` only; ufw admits the edge (on `wg0`) and the gateway's docker subnet, nothing
  else. The edge serves it only behind oauth2-proxy and Pocket-ID group `${TRACES_GROUP}`.
- **The web side is read-only.** Edge nginx forwards the UI, index metadata and search (`GET`, plus
  `POST` on `/search`). Ingest, index create/update/delete, delete tasks, the Elasticsearch-compatible
  API, `/metrics` and the developer API are not forwarded for any method: `404`.
- **Membership of `${TRACES_GROUP}` is read access to everyone's prompts**, not only one's own. Keep
  the group to the operator. Grafana (admin login, SSH tunnel) reads the same data.
- **Anyone with a shell on Walter can read and write it** (`curl http://${BACKEND_WG_IP}:7280/...`).
  That is the same trust as `docker` access, which already reads the gateway database.
- Calls on `frontier/` routes are recorded like any other. Recording adds no new disclosure: the
  content was already sent to the provider.

Before turning it on for a multi-user deck, tell the users.

## How it works

```
any harness --> LiteLLM gateway --(spark_traces.py: bounded queue, 1 thread)--> Quickwit :7280
Hermes hook --> local spool --(ssh to Walter, curl)-----------------------------^   ${MODELS_DIR}/traces
browser --> Covenant nginx 70-traces --> oauth2-proxy-traces (Pocket-ID) --wg--> Quickwit UI + search
Grafana (monitoring, 127.0.0.1:3001) --> Quickwit data source --------------------^
```

- **Quickwit** (`compose.yaml.tmpl`, `quickwit.yaml.tmpl`): `quickwit/quickwit:0.9.3` pinned by digest,
  host network, bound to `${BACKEND_WG_IP}` (REST tcp 7280, gRPC tcp 7281, gossip udp 7280; only 7280
  has firewall rules), read-only root, all capabilities dropped, uid 10002, 4 GiB memory limit, 2 CPUs.
  Storage is local files; no S3, no queue, no OTLP endpoint.
- **Indexes** (`indexes/*.yaml`, applied by `apply.sh`): created on first deploy, updated when the file
  changed (sha256 kept in `/var/lib/spark-traces`). After an update Quickwit is restarted, because it
  validates incoming documents with the old mapping until then. Both indexes use `mode: dynamic`: a
  field that is not declared is still stored and searchable.
- **Gateway logger** (`walter/gateway/hooks/spark_traces.py`): a LiteLLM callback with only the
  success and failure log events; it is not on the request path. Each call becomes one document, put
  on a bounded in-memory queue (256) and sent by one background thread in batches (at most 20
  documents or 8 MiB, 5 s timeout). Queue full, Quickwit down, slow or answering an error: the
  documents are dropped and counted, the call is never delayed or failed. Totals are logged at most
  once a minute (`docker logs gateway-litellm-1 2>&1 | grep spark_traces`). Traces are best effort,
  not an audit log: the spend log in Postgres stays the record of cost.
- **Agent shipper** ([clients/hermes/traces/](../../clients/hermes/traces/README.md)): a Hermes shell
  hook on the workstation that appends to a local spool and ships it over SSH to Walter.

### Fields of `spark-llm-calls`

| Field | Meaning |
|---|---|
| `timestamp` | end of the call |
| `call_id`, `trace_id` | LiteLLM's ids (`call_id` is the `x-litellm-call-id` response header) |
| `status` | `success` or `failure`; with `error_code`, `error_class`, `error_message` on failure |
| `call_type`, `request_route`, `stream` | e.g. `acompletion`, `/v1/chat/completions`, `/v1/messages`, `/v1/responses` |
| `model_requested` | the model name the client sent |
| `model_group`, `model_served`, `response_model`, `provider`, `api_base` | what answered: the gateway alias, the upstream model, the model name in the response |
| `route_class` | `local`, `lab`, `host` or `frontier`, from what answered |
| `frontier_fallback`, `frontier_fallback_from` | `true` and the requested `frontier/` name when the frontier breaker served the call locally (the `x-spark-frontier-fallback` response header) |
| `key_alias`, `key_kind`, `end_user`, `user_agent` | whose key (alias, never the key) and its class (`user`, `harness`, `orchestrator`, ...) |
| `prompt_tokens`, `completion_tokens`, `total_tokens`, `cached_tokens`, `reasoning_tokens` | usage |
| `cost_usd` | LiteLLM's cost for the call (0 for local routes) |
| `duration_ms`, `ttft_ms`, `tokens_per_s` | latency; `ttft_ms` only for streams |
| `finish_reason`, `message_count`, `tools`, `tool_calls` | shape of the exchange (tool **names**) |
| `request_text`, `response_text`, `reasoning_text` | full text, tokenized for search |
| `request_json`, `response_json` | the structured request and response, stored but not indexed |
| `truncated` | `true` when a text passed `SPARK_TRACES_MAX_FIELD` (2,000,000 characters) and was cut |

`response_model` on `/v1/chat/completions` repeats the requested name (LiteLLM rewrites it); use
`model_group` and `model_served` for "who answered".

## Searching

UI: `https://${SPARK_TRACES_HOST}` (sign in with a passkey; group `${TRACES_GROUP}`). Pick the index,
type a query, open a hit for the whole document. The same queries work in Grafana (Explore, data
source "Traces LLM calls" or "Traces agent events"; dashboard "Spark traces") and with `curl` on
Walter. Terms without a field search `request_text`, `response_text` and `error_message`.

```
# everything a key did that mentions a file
key_alias:hermes AND request_text:"docker-compose.yaml"

# frontier calls that fell back to the local model
frontier_fallback:true

# failures of one model, and slow calls
status:failure AND model_group:coder
duration_ms:>=60000

# calls that cost money
route_class:frontier AND cost_usd:>0

# agent events (index spark-agent-events): failed tool calls, one session, a tool's arguments
event:post_tool_call AND NOT status:ok
session_id:20261222_101500_abc123
tool_name:terminal AND tool_input:"rm -rf"
```

On Walter, without the UI (a time range makes a search cheap; timestamps are in seconds):

```bash
Q=http://${BACKEND_WG_IP}:7280/api/v1
curl -s "$Q/spark-llm-calls/search?query=frontier_fallback:true&max_hits=5&sort_by=-timestamp" | jq '.hits[] | {timestamp, key_alias, model_requested, model_group}'
# tokens and p95 latency per model for one key
curl -s "$Q/spark-llm-calls/search" -H 'content-type: application/json' -d '{"query":"key_alias:hermes","max_hits":0,
  "aggs":{"by_model":{"terms":{"field":"model_requested"},"aggs":{"tokens":{"sum":{"field":"total_tokens"}},
  "latency":{"percentiles":{"field":"duration_ms","percents":[50,95]}}}}}}' | jq .aggregations
```

A document is searchable about 15 to 30 seconds after the call ends (commit timeout 15 s).

## Retention and size

- **Retention:** `TRACES_RETENTION_DAYS` in `site.env` (default 90). Quickwit deletes whole splits older
  than that once a day. Changing the value: edit `site.env`, run `walter/deploy.sh`; the index is
  updated in place and Quickwit restarted once.
- **Size:** measured with 1,000 synthetic agent calls with full content (average 113 KB of JSON per
  call, 113 MB in total): **20 MB of published index data per 1,000 such calls** (about 5.6 times
  smaller than the input). Small chat calls cost a few KB each. At 2,000 heavy agent calls a day that
  is about 40 MB a day, 3.6 GB for 90 days. Quickwit also keeps up to 2 GiB of ingest log and a local
  split cache (limit 20 G) in the same directory.
- **Check:** `sudo du -sh ${MODELS_DIR}/traces`, or
  `curl -s http://${BACKEND_WG_IP}:7280/api/v1/indexes/spark-llm-calls/describe | jq '{num_published_docs, size_published_splits}'`.
- **Memory:** the container is limited to 4 GiB; it used about 110 MiB while indexing in the probe.
- **Throughput:** Quickwit limits one index to about 5 MiB/s of ingest (burst 50 MiB). Above that it
  answers `429`/`503` and the logger drops that batch. Normal use is far below it.

## Backups

The trace data is **not backed up**, on purpose: `spark-backup` archives `/srv/*` (so this stack's
config is included, a few KB) and the offsite job copies only `${MODELS_DIR}/backups`;
`${MODELS_DIR}/traces` is in neither. Reasons: it is the largest and most sensitive data set on
Walter, it is regenerated by use, and an offsite copy would move full prompts off the host. Losing
the disk loses the traces and nothing else. To keep a copy anyway, stop Quickwit and archive
`${MODELS_DIR}/traces` yourself; treat the archive like a secret.

After a whole-VM rebuild, a deploy recreates the empty store, the indexes and the Grafana plugin
(`/var/lib/spark-grafana-plugins`, also not backed up: it is a pinned download).

## Operations

```bash
cd /srv/traces && sudo docker compose ps                       # quickwit: healthy
curl -s http://${BACKEND_WG_IP}:7280/health/readyz              # true
curl -s http://${BACKEND_WG_IP}:7280/api/v1/indexes | jq -r '.[].index_config.index_id'
sudo /srv/traces/apply.sh --configs /srv/traces --state /var/lib/spark-traces --url http://${BACKEND_WG_IP}:7280
docker logs gateway-litellm-1 2>&1 | grep spark_traces | tail   # shipped / dropped counters
```

- **Gateway tuning** (environment of the `litellm` service, defaults in brackets):
  `SPARK_TRACES_QUEUE` (256), `SPARK_TRACES_TIMEOUT` (5), `SPARK_TRACES_MAX_FIELD` (2000000),
  `SPARK_TRACES_TOOL_SCHEMAS` (off; `1` keeps full tool definitions), `SPARK_TRACES_INDEX`.
- **Delete data early** (Quickwit's own API; reachable only from Walter, never through the edge).
  Everything in one index: `curl -X PUT "$Q/indexes/spark-llm-calls/clear"`. By query, for example
  one key: `curl -X POST "$Q/spark-llm-calls/delete-tasks" -H 'content-type: application/json' -d '{"query":"key_alias:somekey"}'`.
  Neither was exercised in the build probes: check the result with a search afterwards.
- **Upgrade Quickwit:** change the tag and digest in `compose.yaml.tmpl`, read the release notes for
  index format changes, deploy.

## Disable and roll back

Disable (keeps the data): empty `SPARK_TRACES_HOST` in `site.env`, then run both deploys.

- `walter/deploy.sh` then renders the gateway without the logger (the gateway is recreated once),
  the firewall without the 7280 rules, and monitoring without the plugin and data source. Like the
  digest, it never deletes: stop the leftover stack yourself:
  ```bash
  cd /srv/traces && sudo docker compose down
  sudo ufw status numbered | grep 7280        # delete the two rules: sudo ufw delete <n>
  sudo rm /srv/gateway/hooks/spark_traces.py /srv/monitoring/grafana/provisioning/datasources/quickwit.yaml \
          /srv/monitoring/grafana/provisioning/dashboards/json/spark-traces.json
  ```
- `covenant/deploy.sh` warns about the stale site; remove it as it says
  ([covenant/README.md](../../covenant/README.md)).

Only stop recording, keep searching: remove `"spark_traces.proxy_handler_instance", ` from `callbacks`
in `/srv/gateway/litellm.yaml` and `cd /srv/gateway && sudo docker compose up -d --force-recreate --wait litellm`
(the next deploy puts it back).

Remove everything: the steps above, then `sudo rm -rf /srv/traces /var/lib/spark-traces
/var/lib/spark-grafana-plugins ${MODELS_DIR}/traces` and remove the Pocket-ID client and group.

## Phase 2: Langfuse (not built)

Quickwit answers "find the call" and "count by field". It does not show a multi-step agent run as
one tree, score outputs, or manage prompt versions and datasets. That is what Langfuse is for, and
it is deliberately left for a later phase: it needs Postgres, ClickHouse, Redis and object storage,
and it would hold a second copy of the same private content. When it is built: LiteLLM has a
`langfuse` callback and Hermes ships a Langfuse observability plugin, so both sources can feed it
without replacing this stack; keep Quickwit as the search and retention layer.
