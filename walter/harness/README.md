# Web harness

A chat application of our own: the web front end of the agent orchestration setup. A frontier model plans
and delegates, and workers run on whichever model a **model index** names for the kind of task, local
models included. After an owner-approved cut-over it is meant to replace Open WebUI on the chat hostname.

**Status: prototype on the branch `feat/web-harness`, with its production wiring. Off by default**: a deck
deploys it only when `SPARK_HARNESS_HOST` is set, and with that key empty both deploy scripts print one
`harness: off` line and change nothing ([production deployment](#production-deployment)).

[ARCHITECTURE.md](ARCHITECTURE.md) is the build spec and the reference for everything below. Section
numbers in this file are sections of that document.

- [What it is](#what-it-is)
- [Modes](#modes)
- [Tools and the safety model](#tools-and-the-safety-model)
- [Run the tests and the local demo](#run-the-tests-and-the-local-demo)
- [Environment](#environment)
- [Staging on the backend](#staging-on-the-backend)
- [Production deployment](#production-deployment)
- [What is missing compared with Open WebUI](#what-is-missing-compared-with-open-webui)
- [Blocked on the owner](#blocked-on-the-owner)

## What it is

Three processes from two images (section 4):

| Service | Image (build context) | Listens | uid | What it does |
|---|---|---|---|---|
| `app` | `walter-harness:local` (`web/`) | port 3500 | 10004 | Starlette backend and static UI: HTTP API, SSE event stream, SQLite store, the agent loop, the MCP client and the web tools |
| `mcp-traces` | `walter-harness-mcp:local` (`mcp/`) | `127.0.0.1:3510` | 10005 | read-only MCP server in front of the traces console's JSON API |
| `mcp-telemetry` | the same image | `127.0.0.1:3511` | 10005 | read-only MCP server in front of the telemetry snapshot and an allow-listed part of the Prometheus API |

- Python (Starlette, uvicorn, httpx and the standard library), vanilla JS modules, no build step, no
  external resources, a strict CSP. The dark neon theme of the traces console and the digest.
- Every model call goes through the LiteLLM gateway with the harness's own virtual key, so the key budget,
  the frontier breaker and the trace store apply. The UI shows the breaker's fallback and an estimated cost
  per turn.
- Conversations persist per user in SQLite. A turn runs as a background task of the server, not of the
  request that started it: the browser subscribes to its event stream and may reconnect.
- The app does no authentication of its own. It accepts a request only when it carries the shared secret
  that the edge holds, and it takes the user and the admin role from the identity headers the edge sets
  (section 5).
- There is no MCP SDK: a small tools-only client and server kit of our own (decision D6).

| Path | What |
|---|---|
| `ARCHITECTURE.md` | architecture and build spec |
| `model-index.toml` | which model runs which task type (section 10) |
| `web/` | `Dockerfile`, `requirements.txt`, and `app/`: the package `web_harness` |
| `mcp/` | `Dockerfile`, `requirements.txt`, and `spark_mcp/`: the package of the two MCP servers |
| `staging/` | the staging compose project for the backend ([staging/README.md](staging/README.md)) |
| `demo/` | the local demo: fakes, `run.sh`, `check.py` |
| `tests/` | offline tests, one directory per module |

Both `requirements.txt` files are the traces console's file, byte for byte: three direct packages, fully
pinned with wheel hashes. Both Dockerfiles pin the base image by digest and install with
`--require-hashes --only-binary=:all:`. To update a pin, change it in `walter/traces/console/requirements.txt`
as described there and copy the file to both places; `tests/packaging/` fails while they differ.

## Modes

Chosen per conversation.

- **single**: one model runs the whole agent loop with tools. Any local alias, or any frontier route the
  key holds.
- **orchestrator**: a frontier model plans and calls `delegate`. Each delegated task runs as a nested
  worker on the model that `model-index.toml` maps to its task type; the orchestrator collects the reports
  and answers. Worker activity is shown as nested runs. Workers do not delegate further, and a worker has
  nobody to ask: a call that would need an approval is denied for it.

The orchestrator loop is native to this app. Hermes is not driven; the engine sits behind one interface so
that such a backend could be added later (decision D3).

Across turns the history is text only: each earlier turn contributes the user's text and the final answer.
Tool calls, tool results and reasoning are replayed only within the turn that produced them (decision D13).
There is no context compaction: a conversation that no longer fits is refused with a clear message.

## Tools and the safety model

Sections 11, 12 and 14 are the full text. In short:

| Source | Tools | Who gets them |
|---|---|---|
| built in | `web_search` (a self-hosted SearXNG; off without one until an admin configures a provider), `web_fetch` (off until an admin switches it on) | conversations that switch web access on |
| `mcp-telemetry` | snapshot, metric catalogue, PromQL queries, alerts, targets, `log_sources` | every conversation |
| `mcp-traces` | metadata tools (structured filters, no text, no identifiers) and content tools (free query, full text) | metadata: everyone; content: admins on local models |
| external first-party connections | whatever the configured server lists | every conversation, results treated as hostile text |
| MCP servers an admin onboards | only the tools the admin enabled, at most 30 per server | only conversations that opt in to that server; approval per call by default |

The rules that matter:

- **Identity.** Every request must carry the edge's shared secret (`X-Harness-Edge-Auth`), and the user id
  comes from `X-Forwarded-User`. A malformed user id is rejected, never cleaned up. Every row carries the
  user id; another user's conversation, turn or tool call is answered 404 before any other check.
- **Data classes and taint.** Each tool has a class for its results: `internal`, `private`, `hostile` or
  `external`. A conversation remembers which classes have entered it, and that set only grows. A turn
  takes its mode, model, options and taint from the conversation as it is when the turn starts, not as it
  was when the request's headers arrived.
- **Trace content stays on the backend.** `private` tools are for admins only and are never offered to a
  run whose output reaches a frontier model; a conversation that holds `private` data cannot continue on a
  frontier model. The harness's own calls are left out of every traces answer, with no switch: all users
  share one gateway key, so those calls are other users' conversations.
- **Nothing leaves unseen after sensitive data.** Once `private` or `hostile` data is in a conversation,
  onboarded tools are refused and every call whose arguments leave our systems needs an approval that
  shows the full arguments. After third-party content, `web_fetch` opens without a question only a URL the
  user wrote or a search returned.
- **An approval is for one call.** There is no "allow for the rest of the turn" (decision D15).
- **Egress guard.** URLs entered in the UI, search and fetch go to https on public IPv4 addresses only,
  pinned to the vetted address, with size and time caps and no unchecked redirect. No connection outlives
  such a request, so a secret never travels on a connection that was opened for another host on the same
  address. The deployment's own SearXNG instance is on a private address that the search provider alone
  may use: `web_fetch` and URLs entered in the UI cannot reach it.
- **Identifier labels.** The telemetry tools remove the metric labels that name keys and users from every
  result and refuse a PromQL text that names one, spelled or through a string escape.
- **Onboarded servers are untrusted.** Tools arrive disabled; a tool whose definition changes is disabled
  until an admin has seen the old and the new text. Their secrets are files with mode 0600 in a named
  volume, never in the database, never returned by the API, and outside the backups.
- **Spend.** The gateway's budget and breaker per key; in the app a cap per user per day, a ceiling per
  turn reserved before each frontier call, and limits on steps, tool calls, delegations, tokens and
  wall-clock time.
- **Output.** The front end builds DOM nodes only and never sets HTML from model or tool output. Links
  show their destination host; in a conversation with any taint they render as plain text. No images.

**What "query the logs" means today** (section 12.5): gateway calls and shipped agent events through the
traces tools, Prometheus metrics, alert rules and scrape targets through the telemetry tools. There is no
log store: no container logs, no journald, no `/var/log`. `log_sources` says so as data.

Accepted residue, stated in section 14: a model that has read `internal` data and third-party content can
still put up to 400 characters into a search query, which goes to the configured search provider (with
the self-hosted SearXNG: from the backend's address to the public engines of its settings file).

## Run the tests and the local demo

Needs `python3` (3.12 or 3.13) with `starlette`, `uvicorn`, `httpx` and `pytest`; `node` for the front-end
unit tests. No gateway, no models, no network, no Docker.

```sh
python3 -m pytest walter/harness/tests -q -rs     # offline tests of every module
walter/harness/demo/run.sh                        # the demo; prints a /dev/login URL for a browser
walter/harness/demo/run.sh --check                # the acceptance steps of section 18, PASS or FAIL per step
```

The demo runs the real app, engine, toolbox and both MCP servers on loopback ports (app 47500; the
variable `DEMO_PORT_BASE` moves them) against a scripted fake gateway and fake upstreams, in a temporary
directory that it removes on exit (section 15.3). The fake model obeys directives in the user's text:
`!tool <name> <json>`, `!delegate <task_type> <goal>`, `!slow`, `!fallback`, `!fail`, and `!then` on a line
of its own between stages of one turn; anything else is echoed. `run.sh --check` takes a few minutes: it
waits in real time for the app's turn-rate limit and for the recheck of a server that was down.

"Working prototype" means exactly this tier: the offline tests pass and `run.sh --check` exits 0
(decision D16, section 18).

## Environment

The production values of section 15.2, set by `compose.yaml.tmpl` from site values
([production deployment](#production-deployment)). Staging differs in `BIND`, `DEV_IDENTITY` and where its
files live.

`app`:

| Variable | Meaning |
|---|---|
| `BIND` | `address:port` to listen on. One process, one worker. |
| `STATE_DIR` | writable state: the SQLite database, the user salt, the tool registry (`/state`) |
| `SECRETS_DIR` | secrets entered in the admin UI, one file each, mode 0600 (`/secrets`, a named volume) |
| `LITELLM_URL` | the gateway's `/v1` base URL |
| `LITELLM_KEY_FILE` | file holding the harness's gateway key |
| `FALLBACK_MODEL` | the local alias the frontier breaker falls back to (`coder`) |
| `EDGE_AUTH_FILE` | file holding the shared secret of the edge, at least 32 characters; the app does not start without it |
| `MODEL_INDEX_FILE` | path of `model-index.toml` |
| `ADMIN_GROUP` | group whose members are admins |
| `ADMIN_USERS` | space-separated user ids that are admins as well |
| `MCP_TRACES_URL`, `MCP_TRACES_TOKEN_FILE` | the traces MCP server and its bearer token file; no URL = the trace tools are off |
| `MCP_TELEMETRY_URL`, `MCP_TELEMETRY_TOKEN_FILE` | the telemetry MCP server and its bearer token file |
| `EXTERNAL_MCP` | space-separated `slug=https-url` pairs of external first-party MCP servers; the token of each is `/run/secrets/mcp-ext-<slug>.token` |
| `EGRESS_PRIVATE_ALLOW` | `host:port` pairs that URLs entered in the UI may use although the address is private |
| `SEARXNG_URL` | base URL of the deployment's own SearXNG instance (`http://127.0.0.1:3520`). Set: web search is on by default and uses it, and only the search provider may reach that address. Empty: no instance, search is off until an admin configures a provider. |

Development only, never in a production file:

| Variable | Meaning |
|---|---|
| `DEV_IDENTITY` | `<name>[:admin]`: the edge secret may also arrive as a cookie set by `/dev/login?token=<secret>`, and a request without `X-Forwarded-User` is that user. Refused unless `BIND` is a loopback address. |
| `HARNESS_ENGINE` | `native` (default) or `dev`: `dev` replays the golden transcripts and needs no gateway |
| `DEV_DELAY_S` | seconds between events of the `dev` engine |

`mcp-traces` and `mcp-telemetry`:

| Variable | Server | Meaning |
|---|---|---|
| `BIND` | both | `127.0.0.1:3510` and `127.0.0.1:3511` |
| `TOKEN_FILE` | both | file holding the bearer token the app must present |
| `CONSOLE_URL` | traces | base URL of the traces console |
| `HARNESS_KEY_ALIAS` | traces | alias of the harness's gateway key; calls under it are left out of every answer. The server does not start without it. |
| `TELEMETRY_URL` | telemetry | base URL of the telemetry app |
| `PROM_URL` | telemetry | base URL of Prometheus |

`searxng` (optional; the third-party image `searxng/searxng`, on `127.0.0.1:3520`):

| Variable | Meaning |
|---|---|
| `GRANIAN_HOST`, `GRANIAN_PORT` | address and port of the listener in current images |
| `BIND_ADDRESS` | the same as `address:port`, for images that still run uWSGI |
| `FORCE_OWNERSHIP` | `false`: the entry point does not try to chown what is mounted |
| `SEARXNG_SECRET` | the instance's key. Not in the compose file: read from the file `secrets/searxng/env`, which is not committed. SearXNG does not start without it. |
| `SEARXNG_IMAGE` | staging `.env` only: the image as `searxng/searxng:<tag>@sha256:<digest>` |

Its settings are `staging/searxng/settings.yml`, mounted read-only. This service has never been started:
the image tag, the uid (977), the read-only root and these variable names are unverified (section 22).

Every container: read-only root, all capabilities dropped, `no-new-privileges`, capped json-file logs,
memory, cpu and pid limits, a healthcheck on `/healthz`, a non-root uid, and no mount of anything of
Docker's.

## Staging on the backend

The owner's second tier (section 15.4, tier B of section 18). `staging/compose.staging.yaml` runs both
images under the project name `harness-staging`, on loopback only, in development mode, reached through an
SSH tunnel. It changes nothing in `/srv`, the firewall or the gateway, and is removed with one command.

It needs from the owner: a gateway key file, an `edge-auth` secret, and `HARNESS_KEY_ALIAS` set to the
alias of that key. Steps, layout and removal: [staging/README.md](staging/README.md).

Web search is one more optional service there, a SearXNG instance on `127.0.0.1:3520` behind the compose
profile `search`: [staging/README.md](staging/README.md#web-search) has the steps (a key file,
`COMPOSE_PROFILES=traces,search`, `SEARXNG_URL`, an image the owner pins by digest).

Nobody but the owner builds the images or starts this project.

## Production deployment

Built as section 15.5 describes; the owner's steps, in order, with the verification probes, the cut-over
onto the chat name and the rollback, are in
[docs/runbooks/harness-deploy.md](../../docs/runbooks/harness-deploy.md).

| Site key | Default | Meaning |
|---|---|---|
| `SPARK_HARNESS_HOST` | empty | the switch, and the site's name; it must be a name no other site serves |
| `HARNESS_GROUP` | `harness-users` | Pocket-ID group that may open the site |
| `HARNESS_ADMIN_GROUP` | `harness-admins` | group whose members are admins in the app |
| `HARNESS_ADMINS` | empty | user ids that are admins as well |
| `HARNESS_PORT` | `3500` | fixed |
| `OAUTH2_PROXY_HARNESS_CLIENT_ID` | `harness` | the OIDC client of the edge's fourth oauth2-proxy |
| `HARNESS_SEARXNG` | empty | anything else: run the self-hosted web search |
| `HARNESS_EXTERNAL_MCP` | empty | `slug=https-url` pairs of external first-party MCP servers |

What a deploy with the switch on does:

- **Walter** (`walter/deploy.sh`): renders `compose.yaml.tmpl` to `/srv/harness/compose.yaml`, installs the
  two build contexts and the model index, generates the secrets below, opens port 3500 to the edge's
  tunnel address only, adds a `/healthz` probe to Prometheus and a consistent copy of `harness.db` to the
  nightly backup (secrets are left out of it), builds and starts the stack. Production mode: no
  `DEV_IDENTITY`, no `/dev/login`.
- **Covenant** (`covenant/deploy.sh`): the site `80-harness` (an allow-list of this app's routes, the
  event stream unbuffered), its certificate, and the oauth2-proxy instance `oauth2-proxy-harness` on
  `127.0.0.1:4183`.

| Secret | Where | How |
|---|---|---|
| gateway key | `/srv/harness/secrets/app/litellm-key` (0440 root:10004) | a copy of the gateway's `orchestrator` key, renewed by the deploy when that key changes |
| edge secret | `/srv/harness/secrets/app/edge-auth` (0440 root:10004) and, on the edge, `/etc/nginx-secrets/harness-edge-auth.conf` (0600 root) | generated once on Walter; delivered once with `covenant/deploy.sh --set-edge-auth`, through a pipe |
| MCP tokens | `secrets/mcp/*.token` (root:10005) and a copy in `secrets/app/` | generated |
| SearXNG key | `secrets/searxng/env` (0400 root) | generated; only with `HARNESS_SEARXNG` |
| external MCP tokens | `secrets/app/mcp-ext-<slug>.token` (0440 root:10004) | installed by the operator; absent = not configured |
| OIDC client secret, cookie secret | `/etc/oauth2-proxy-harness/` on the edge | as for the other gated sites |

Four consequences to know:

- **The gateway key is shared.** The harness has no key class of its own: it uses the `orchestrator` key,
  with that key's frontier routes, monthly soft budget, circuit breaker and rate limits (60 requests a
  minute, 4 in parallel), together with the workstation orchestrator. Either can use up the budget of
  both. The key exists only with `FRONTIER_GATEWAY="1"`.
- **The trace tools leave out every call under the alias `orchestrator`**: the harness's own calls, which
  are other users' conversations, and with them the workstation orchestrator's. Those remain visible in
  the traces console.
- **The edge is part of the app's access control.** The app trusts `X-Forwarded-User` and
  `X-Forwarded-Groups` on any request that carries `X-Harness-Edge-Auth`; the site sets all three itself
  and never passes a client's copy (contract C2, `auth_headers.authorising_sites`). Keep it that way when
  editing `80-harness.tmpl` (`covenant/tests/test_harness_site.py`).
- **Web search is a third-party container** with dated builds only, pinned by tag and digest in the
  template. Upgrading it is a commit; the runbook says when and how.

Not confirmed until the first production deploy: the assumptions of section 22 that concern the edge (what
oauth2-proxy sends as the user id, and whether it sends the groups; `HARNESS_ADMINS` is the fallback), and
the event stream through the real edge. Each has a probe in the runbook's step 7.

## What is missing compared with Open WebUI

Deliberately absent (section 19):

- file uploads, documents and RAG; image input;
- the workstation Hermes connection and the lab connection;
- a login of its own and a break-glass local admin: the harness has no login at all, the edge gates it;
- editing a message, regenerating an answer, branching;
- per-chat sampling parameters, reasoning effort and system prompts, a prompt library, folders, tags, chat
  search;
- sharing, export and import of chats;
- rich rendering: LaTeX, syntax highlighting, diagrams, images (a Markdown subset only);
- tool results of earlier turns in the model's context;
- voice, a code interpreter, memory, image generation;
- a user-management UI (users and groups are the identity provider's).

Open WebUI stays where it is. The harness gets its own hostname; replacing Open WebUI on the chat hostname
is a later change of site values that the owner makes.

## Blocked on the owner

Nothing here blocks the tests or the local demo. The full text is section 21.

1. **Frontier access for the harness**: decided, the shared `orchestrator` key and its budget.
2. **The staging run**: done by the owner.
3. **Who may read trace content**: the defaults are admins only and local models only.
4. **Authorising on identity headers and the edge secret**: decided and built; left is a check on the edge
   of what oauth2-proxy actually sends as user and groups.
5. **Conversations in the backups**: built as "in the backups", secrets excluded.
6. **The external connection**: built as a site key and a token file; left are the other side's endpoint
   and token, and whether its content may go to frontier models.
7. **Web search**: decided and built, a self-hosted SearXNG; queries leave from the backend's address to
   public search engines.
8. **Hostname, Pocket-ID client and groups**: the runbook's steps, and later the cut-over.
