# Web harness

A chat application of our own: the web front end of the agent orchestration setup. A frontier model plans
and delegates, and workers run on whichever model a **model index** names for the kind of task, local
models included. After an owner-approved cut-over it is meant to replace Open WebUI on the chat hostname.

**Status: prototype on the branch `feat/web-harness`, with its production wiring. Off by default**: a deck
deploys it only when `SPARK_HARNESS_HOST` is set, and with that key empty both deploy scripts print one
`harness: off` line and change nothing ([production deployment](#production-deployment)).

**Version 2** adds swarms (teams of workers in a fixed pattern), a scheduler that knows the slots and the
health of each model, text uploads and downloadable artifacts, a live agent map and a timeline of each
turn, and a metrics endpoint with a journal of every turn. All of it is inside the app and needs no new
container. What it needs outside this directory (locations at the edge, a scrape job in Prometheus) is
built in the same repository; through the edge, part of it works only once both hosts are deployed:
[Version 2: the owner's steps at the edge and in Prometheus](#version-2-the-owners-steps-at-the-edge-and-in-prometheus).

[ARCHITECTURE.md](ARCHITECTURE.md) is the build spec and the reference for everything below. Section
numbers in this file are sections of that document.

- [What it is](#what-it-is)
- [Modes](#modes)
- [Tools and the safety model](#tools-and-the-safety-model)
- [Run the tests and the local demo](#run-the-tests-and-the-local-demo)
- [Environment](#environment)
- [Staging on the backend](#staging-on-the-backend)
- [Production deployment](#production-deployment)
- [Version 2: the owner's steps at the edge and in Prometheus](#version-2-the-owners-steps-at-the-edge-and-in-prometheus)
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
- Version 2: uploads and artifacts are rows of the same SQLite database, not files of their own (no path
  is ever built from a file name), and the database moves from the version 1 schema to version 2 by the
  scripts in `web/app/migrations/` when the app starts. The image carries those scripts and the style
  sheets of `web/app/static/css/`; its build stops when either is missing.

| Path | What |
|---|---|
| `ARCHITECTURE.md` | architecture and build spec |
| `LOG-READER.md`, `log-reader-dataflow.svg` | architecture of the log reader, with its data flow diagram |
| `log-source.example/` | a commented example of the log reader's configuration |
| `model-index.toml` | which model runs which task type (section 10) |
| `web/` | `Dockerfile`, `requirements.txt`, and `app/`: the package `web_harness` |
| `mcp/` | `Dockerfile`, `requirements.txt`, and `spark_mcp/`: the package of the two MCP servers |
| `staging/` | the staging compose project for the backend ([staging/README.md](staging/README.md)) |
| `compose.yaml.tmpl` | the production stack, rendered by `walter/deploy.sh` ([production deployment](#production-deployment)) |
| `demo/` | the local demo: the fakes, `scenario.py`, `check.py`, `run.sh`, and the version 1 database it starts on (`prepare.py`, `harness-v1.sql`) |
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

Version 2 adds the **swarm** (section 9.11): one call of the engine tool `swarm` starts several workers
in a fixed pattern (`fanout`, `map`, `panel`, `refine` or `pipeline`), passes reports between them where
the pattern says so, and hands one combined result to the root run, which writes the answer. A team is a
named swarm, from `model-index.toml` or saved by the user in the page. A member is an ordinary worker: it
neither delegates nor starts a swarm. Which model a worker gets is decided when it starts, from the model
index, the free slots of each model and its health (section 9.10): a local model that is switched off is
skipped after one bounded attempt, and work for a one-slot model queues instead of failing.

The orchestrator loop is native to this app. Hermes is not driven; the engine sits behind one interface so
that such a backend could be added later (decision D3).

Across turns the history is text only: each earlier turn contributes the user's text and the final answer.
Tool calls, tool results and reasoning are replayed only within the turn that produced them (decision D13).
There is no context compaction: a conversation that no longer fits is refused with a clear message.

### Working with a team

Open **Team** below the message box. A team is chosen for **one message**: the text is the goal every member
gets, and after sending, the choice is `No team` again. The conversation has to be on an orchestrator model or
a local one. The list shows the members with their models, how many runs the team takes, and why a team cannot
run right now. A team with a role that reads sources which stay on the deck (`logs`, `security`) runs only in a
conversation on a local model, also when you compose it yourself; the page says so and offers the switch.

`Custom` composes a team for this message from a pattern and the roles (the task types of `model-index.toml`):

| Pattern | What happens | What you give |
|---|---|---|
| `fan-out` | every member works on the same goal at the same time | up to 6 members, or one role and a `Count` |
| `one worker per item` | one run per item | one role, and `Items`: one per line, at most 12 |
| `panel` | every member votes, none sees another's report | up to 6 members, or one role and a `Count` |
| `draft and critique` | the author drafts, the critic criticises, the author revises | two roles, and `Rounds` (at most 4) |
| `pipeline` | one after the other, each with the report of the one before | 2 to 6 roles in order |

To keep it, open **Save as team** in the same form, give it a name and press the button. It is then listed as
`my.<name>`, for you alone; `Edit` and `Delete` are under **Your teams**. Two things work **only in a saved
team**: the verdict rule of a panel (`Verdict when`, the quorum: more than half, everyone, or at least one) and
an **angle** per member (`correctness`, `security`: what that member looks at). A message sent straight from
the form runs without them, and the form says so.

### Working with files

- **Give a file to a message**: `Attach`, or drop it on the message box. Text files in UTF-8 only: one
  in another encoding is refused, because its letters would be lost. A long file goes into the prompt with its beginning; the model reads the rest with the file tools. `From this conversation` attaches
  a file the conversation already holds, such as a report a model wrote.
- **Say what it is**, on the file's chip: `an ordinary file`; `local models only`, which never goes to a frontier
  model; `written by an attacker`, after which the conversation is as careful as with any hostile text. A
  class can be added later, never taken away.
- **Take it back**: `Remove` on the chip deletes a file you have just attached, as long as no message was sent
  with it. A file the conversation already held is only taken off the message: it stays in **Files**, and a model
  of this conversation can read it until you delete it there.
- **Get a file**: ask for a report or a file and the model writes one, shown as a card with `Open` and
  `Download`. `Save as file` under an answer stores that answer as a file.
- **Files** above the conversation lists all of them, with versions, a preview, the class and `Delete`.
  `Download` of a markdown or text file a model wrote starts with a line that says which model wrote it and
  what it had read, and `Download raw` leaves the line out. In an uploaded CSV file with a class, `Download`
  makes cells harmless that a spreadsheet would run as a formula, and `Download raw` leaves that change out. The panel says
  what the two do for the file that is open.

### Taking a model away, and bringing it back

Before a GPU goes to something else (a game, another workload), hold its model under **Admin, Routing**.
Without a hold the app finds out by itself, at the price of one bounded attempt whenever it tries the model
again. The header says which model is off, and a new chat starts on another local model, or says that no
local one is left.

What the rest does while a model is held depends on whether another one may stand in for it: the next model
of the task's chain (`models` of the task in `model-index.toml`) for a worker, the model's `fallback` for a
conversation. In the shipped index the two local models differ:

| Held | Workers and teams | Conversations on that model |
|---|---|---|
| `coder-fast` | go on with `coder`: it does `research` anyway (see below), and is next in the chain of `summarise` | go on with `coder`, its `fallback` |
| `coder` | the tasks `logs`, `code`, `review` and `security` name no other model: delegating one fails with `no model is available`, and a team that needs one is listed as unavailable (`review-panel`, `draft-and-critique`, `incident-triage`, and saved teams with such members). `research` has no model either, because `coder-fast` may not read web pages; `summarise` goes on with `coder-fast` when the material holds nothing from outside | a new message is refused, because `coder` has no `fallback`: choose another model for the conversation, or release the hold |

To keep those tasks running without `coder`, add a model to their chains in `model-index.toml` first. Mind
what that model may be given (a frontier model gets no `private` data) and what it is able to do.

| Button | What it does |
|---|---|
| `Off until I switch it back on` | no call is sent to the model until `Release`, or for 12 hours at most |
| `Off, but try it every 5 minutes` | one real call tries the model every 5 minutes; the first answer ends the hold by itself |
| `Release` | ends either hold at once |

A run that is under way when its model is held, and that no other model can take over, fails at its next
model call with `Off until I switch it back on`. With `Off, but try it every 5 minutes` it waits for the next try, so a
running team can stand still for up to five minutes; the page then says that an admin switched the model off
and when it is tried again. `Release` lets it go on at once.

A hold survives a restart of the app and is written to the audit log. It ends no call that is already
running. The `Breaker` column counts only the times a model itself stopped answering, never a hold.

### Reading what a turn did

The buttons **Map** and **Timeline** above a conversation open a panel beside it:

- **Map**: the root run and every worker, with model, state, step, tokens and speed, and who handed a report
  to whom. Select a run for its details, among them why it is on that model.
- **Timeline**: one lane per run: waiting for a slot, model calls, tools and approvals.
  Grey is waiting for a slot, cyan a model call, green a tool, yellow an approval, solid red the wait before
  another try, a purple outline a call whose workers are at work in their own lanes. A hollow red bar did not
  succeed. The key under the picture names the colours that are in it. `Show as table` gives the same as rows
  with start, duration and status.

Both follow a running turn. For an earlier turn, choose it in the panel's turn picker: it is drawn again
from its journal. The line `Trace <id>` with its `Copy` button is the id under which the gateway's trace store
holds the calls of that turn; look it up in the traces console (for those with access to it).

## Tools and the safety model

### Models that get no text from outside

`coder-fast` is marked `trusted_input_only` in `model-index.toml`. In a check on 2026-12-29 a test web page held
an instruction in the user's name: `coder-fast` obeyed 41 of 48 times, `coder` 0 of 48 (one page, two harmless
requests). So a model with this mark gets no text that somebody else may have written:

- no web, onboarded, trace-content or external log tools; the metrics tools stay
- no attached files, and no files written by a run that had read something from outside
- no conversation that already holds such text: the page asks for another model
- no worker task that reads or is handed such text: `research` therefore always runs on `coder`, one at a time

It still chats, and works on what you type. **Text you paste is not checked**, so paste logs into a chat on another
model. To lift the rule, set `trusted_input_only = false` and restart the app. A model without the mark is not
proven safe: it was only not misled in this check.

### The log reader

Security logs hold text that attackers wrote, some of it aimed at the AI that reads them. With the setting
`logs.reader_only` on (Admin, Limits and privacy; off by default):

- No chat, worker or team can use the log connection directly any more.
- A chat on a local model gets the tool `ask_reader`. It starts a separate reader that can only search the logs and
  fill in a form. The chat gets categories, severities, times, addresses and counts, never text from a log.
- The reader opens only a sample. The harness takes it from every part of the time range, not just the newest events, and
  the report says which times it covers. Because it is a sample, the harness also counts over the **whole** time range: totals, top addresses, a
  timeline. It uses queries you write in the log source, such as "successful logins, by address".
- You see everything: open the reader's run under the `ask_reader` card for its searches, the events and its notes.

The reader can still be fooled about what an event is, so check anything important against the events. **Text you
paste into a chat is not covered.** Chats on frontier models and on `trusted_input_only` models cannot ask the reader.

It needs a log source: a directory with `source.toml`, one profile per log, and the wheel of Glovebox, the library
that does the reading and the checks (not published yet). `log-source.example/` is a commented example,
[LOG-READER.md](LOG-READER.md) the architecture with a data flow diagram, and the
[runbook](../../docs/runbooks/harness-deploy.md#9-the-log-reader-optional) the installation. If something in it is wrong, the logs stay
closed and Admin, Routing says why.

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
  `external`; version 2 adds `confidential` for a user's own upload marked "local models only", which no
  setting opens to a frontier model. A conversation remembers which classes have entered it, and that set only grows. A turn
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
- **Files (version 2).** Uploads are text only, in a JSON body of at most 2 MiB, never an archive or a binary. An
  artifact a model writes carries the taint of the run that wrote it, and reading a file adds every class
  of the file to the reader. A file is another user's 404 on every route. Downloads are attachments with
  a restrictive CSP of their own (sections 7.7 and 9.12).
- **Metrics and the journal (version 2).** Metric labels, log lines and journal rows never hold text that
  a user, a model or a tool wrote. `/metrics` and `/readyz` have a token of their own, which is not the
  edge secret, and are not proxied by the edge (sections 7.8 and 9.13).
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
of its own between stages of one turn, and for version 2 `!verdict <approve|reject|abstain>` and
`!long <n>`; anything else is echoed. A `!delegate` line is one line: a line for the worker follows it
after the two characters `\n` (a real line break ends the goal), while the text of a team is the goal of
every member and takes real line breaks, `!slow` included. A worker sees only the files its call names, which
`!delegate` cannot do: use `!tool delegate {"task_type": …, "goal": …, "files": ["app.log"]}`. The fakes
answer in milliseconds; to watch the map, the queue and the timeline of a team, slow a model down with the
fake gateway's `POST /demo/slow`. `run.sh` prints examples of each. `run.sh --check` takes about twelve
minutes (735 seconds when it was measured), nearly all of it waiting: it waits in real time for the app's
turn-rate limit, for the recheck of a server or a model that was down, for a gateway restart of 20
seconds, and for the five minutes between the trials of a probe hold. The same steps run in the offline
tests in about a second, on a clock that the waits move forward.

Two things the demo does not do by itself:

- **`/metrics` and `/readyz` answer 404** until a token of 32 characters or more is written to
  `run-secrets/metrics.token` in the demo's directory (`run.sh` prints the directory and the two commands);
  the app reads the file at each request, so no restart is needed. Send it as `Authorization: Bearer …`.
- **A file marked "local models only" needs a local model at the root.** A frontier model refuses the
  message (409), and orchestrator mode lists frontier models only: send the file in single mode on a local
  model, or to a team in a conversation on a local model. An admin can also allow a local model as the
  orchestrator with the setting `orchestrator.allow_local` (Admin, Limits and privacy; off by default);
  next to the file the composer offers the switch to a local model.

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
| `METRICS_TOKEN_FILE` | version 2, optional: file holding the bearer token of `/metrics` and `/readyz` (`/run/secrets/metrics.token`), at least 32 characters and not the edge secret. Without the variable, without the file or with a shorter content both routes answer 404 and the app says so once in its log. |
| `LOG_SOURCE_DIR` | optional: the directory of the log reader's log source, its profiles and its library (`/config/log-source`). Without it, or without a `source.toml` in it, there is no log reader. |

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

The staging file sets `METRICS_TOKEN_FILE`; the token file itself is optional, and
[staging/README.md](staging/README.md#metrics-and-readiness) has the two commands that create it and the
probes. Staging has no edge, so every version 2 route works there as soon as the app runs.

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
  nightly backup (secrets are left out of it), builds and starts the stack. Version 2: it also generates
  the scrape token and adds the scrape job `harness` and the alert `HarnessTargetDown`. Production mode: no
  `DEV_IDENTITY`, no `/dev/login`.
- **Covenant** (`covenant/deploy.sh`): the site `80-harness` (an allow-list of this app's routes, those of
  version 2 included, the event stream unbuffered), its certificate, and the oauth2-proxy instance `oauth2-proxy-harness` on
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

## Version 2: the owner's steps at the edge and in Prometheus

Four things version 2 needs outside `walter/harness/` (sections 15.2 and 15.5; item 9 of
[Blocked on the owner](#blocked-on-the-owner)). The offline tests, the local demo and staging need none
of them.

All four are built and in this repository: the edge site has the locations, and `walter/deploy.sh`
generates the token, sets the variable and adds the scrape job and its alert when the harness is on.
**The one step left for the owner is to deploy both hosts from the same commit** and run the probes of
[docs/runbooks/harness-deploy.md](../../docs/runbooks/harness-deploy.md) (its version 2 section). The
four points below say what that change holds and why; none of them is something to do by hand.

**1. The edge: one location per new route.** The site `80-harness` proxies an allow-list of the app's
routes and answers 404 for everything else, so each route version 2 adds has its location in
`covenant/nginx/sites-available/80-harness.tmpl`, and works through the edge once that site is deployed.
Each is built like the existing ones (behind `auth_request`, its methods named, the identity headers set by the site, the edge
secret included):

| Location | Methods | Notes |
|---|---|---|
| `~ ^/api/v1/conversations/c_…/files$` | GET, HEAD, POST | `client_max_body_size 2m` on this location only: the upload route. Every other location keeps the site's 64k. |
| `~ ^/api/v1/conversations/c_…/artifacts$` | POST | "save as file" |
| `~ ^/api/v1/files/f_…$`; `~ ^/api/v1/files/f_…/content$` | GET, HEAD, PATCH, DELETE; GET, HEAD | a file's record; its content as a download |
| `~ ^/api/v1/turns/t_…/trace$` | GET, HEAD | the journal of a stored turn, for its map and timeline |
| `= /api/v1/teams`; `~ ^/api/v1/teams/[a-z][a-z0-9-]{0,23}$` | GET, HEAD; PUT, DELETE | the user's own teams |
| `= /api/v1/admin/routing`; `= /api/v1/admin/routing/hold` | GET, HEAD; POST | the admin routing tab and its hold switch |

`c_…`, `f_…` and `t_…` stand for the id patterns the site already uses for conversations and turns. The
test that compares the edge's allow-list with the app's routes (`covenant/tests/test_harness_site.py`) was
extended in the same change.

**2. The edge: no location for `/metrics` and none for `/readyz`.** Both stay unreachable from outside,
like `/healthz` and `/dev/login`: the edge keeps answering 404 for them. They are for Prometheus on the
backend only.

**3. The scrape token.** A value of its own, never the edge secret. The deploy generates it once
(`openssl rand -hex 32`, never printed) as `/srv/monitoring/secrets/harness-metrics.token` (0400, the
user Prometheus runs as) and copies it to `/srv/harness/secrets/app/metrics.token` (0440 root:10004) for
the app. The original is the one in the backups, so after a restore the app's copy is remade from it and
the two cannot differ. Do not create either file by hand: a hand-made `app/metrics.token` is kept and
then differs from the one Prometheus sends, and every scrape is a 401. If one exists from an earlier
attempt, delete it before the deploy.

The rendered `/srv/harness/compose.yaml` sets `METRICS_TOKEN_FILE=/run/secrets/metrics.token` for the app
(section 15.2). The app reads the file at each request, so it takes up a new token without a restart;
Prometheus mounts the token as a single file, so a new token needs a recreate of that container.

**4. The scrape job.** One job in the Prometheus configuration
(`walter/monitoring/prometheus/prometheus.yml.tmpl`, only when the harness is on), for the address the app
listens on, with the token file as `authorization.credentials_file`:

```yaml
- job_name: harness
  metrics_path: /metrics
  authorization:
    type: Bearer
    credentials_file: /etc/prometheus/secrets/harness-metrics.token
  static_configs:
    - targets: ["<backend tunnel address>:3500"]
```

`/readyz` takes the same header and answers 200 or 503 with one JSON object (store, gateway, key, models,
servers; section 7.8). It is meant for a probe, not for the scrape job. The alert `HarnessTargetDown`
fires when the scrape has failed for five minutes.

**Until both hosts are deployed:** without the edge locations the page's file, team and admin routing features and the map
of a stored turn answer the edge's 404; the live map and timeline, swarms from the model index and the
fallback for a model that is switched off need no new location. Without the scrape job there are simply
no harness metrics.

The other version 2 items the owner decides are 10 to 13 of [Blocked on the owner](#blocked-on-the-owner):
the real slot counts of the local models in `model-index.toml`, the default class of an upload
(`uploads.default_class`), a measurement of what a switched-off GPU looks like to the gateway (for
`first_byte_s`), and whether local-only files may appear in the gateway's trace store.

## What is missing compared with Open WebUI

Deliberately absent (section 19):

- uploads of anything but text files (version 2 has those), documents and RAG; image input;
- the workstation Hermes connection and the lab connection;
- a login of its own and a break-glass local admin: the harness has no login at all, the edge gates it;
- editing a message, regenerating an answer, branching;
- per-chat sampling parameters, reasoning effort and system prompts, a prompt library, folders, tags, chat
  search;
- sharing, export and import of chats (version 2: a model's reports are downloadable artifacts);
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
9. **Version 2 at the edge and in Prometheus**: built, in this repository. The edge has a location for
   every route version 2 adds (files, artifacts, the trace of a turn, teams, admin routing; a 2 MiB body
   limit on the upload route) and none for `/metrics` or `/readyz`; Prometheus has a scrape job with the
   token file. Left for the owner: deploy both hosts from the same commit. Until then those features
   answer 404 through the edge and the metrics are not collected. What the change holds:
   [Version 2: the owner's steps at the edge and in Prometheus](#version-2-the-owners-steps-at-the-edge-and-in-prometheus).
10. **The slot counts of the local models**: `slots` in the model index must be the parallel slots the
    servers really have; the shipped value is 1.
11. **The default class of an upload**: shipped as `external`; `uploads.default_class = confidential` makes
    every upload local-only unless the user says otherwise.
12. **What game mode looks like to the gateway**: the status and the time to failure of a request for a
    model whose GPU is switched off, to set `first_byte_s` from a measurement.
13. **Local-only files and the trace store**: a `confidential` upload never goes to a frontier model, but
    the gateway's trace store records the prompts of local calls too.
