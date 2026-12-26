# Web harness: staging project

`compose.staging.yaml` runs the web harness on the backend as the compose project `harness-staging`,
before any of it is wired into the stack (ARCHITECTURE.md section 15.4, tier B of section 18). **This is
the owner's step**: it builds images and creates containers on the backend, and it needs a gateway key.

What it is and is not:

- The same two images and three services as production, with every listener on `127.0.0.1`
  (app 3500, `mcp-traces` 3510, `mcp-telemetry` 3511), and optionally a SearXNG instance for web search
  (a third-party image, 3520; [Web search](#web-search)).
- Development mode (`DEV_IDENTITY=staging:admin`): no edge, no oauth2-proxy. The browser signs in once
  through `/dev/login` with the edge secret, over an SSH tunnel. The port is still closed to every local
  process that does not hold that secret.
- It changes nothing in `/srv`, in the firewall or in the gateway's configuration. State, secrets and the
  named volume are its own and live in this directory and in `harness-staging_harness-secrets`.
- A plain compose file, interpolated by docker compose from `.env` in this directory. `.env`, `state/` and
  `secrets/` are not committed.

## What it needs

| What | Where | Notes |
|---|---|---|
| A gateway key | `secrets/app/litellm-key` | The key class `web-harness` does not exist yet. Either create it (a change to the live gateway's key table) or lend an existing key for the test. Frontier routes work only if the key holds them. |
| The alias of **that** key | `HARNESS_KEY_ALIAS` in `.env` | `mcp-traces` leaves every call under this alias out of its answers. With a lent key the production name would exclude nothing, so there is no default. |
| An edge secret | `secrets/app/edge-auth` | Any 32 random bytes as hex. The app does not start without it. |
| One token per MCP server | `secrets/mcp/<name>.token` and the same value in `secrets/app/<name>.token` | `mcp-telemetry`, and `mcp-traces` when the trace tools are on. |
| A running traces console | port 3400 on the backend address | Only for the trace tools (the profile `traces`). |
| The telemetry app and Prometheus | ports 3200 and 9090 | For the telemetry tools. Without them the tools answer with errors and the rest works. |
| A key for SearXNG, and its image | `secrets/searxng/env`; `SEARXNG_IMAGE` in `.env` | Only for web search (the profile `search`). |
| A scrape token | `secrets/app/metrics.token` | Optional, only for `/metrics` and `/readyz` ([Metrics and readiness](#metrics-and-readiness)). Without the file both routes answer 404. |

## Steps

On the backend, in a checkout of this branch:

```sh
cd walter/harness/staging
cp env.example .env                 # then edit: BACKEND_WG_IP, HARNESS_KEY_ALIAS, and the traces lines if wanted

# directories: the app runs as uid 10004, the MCP servers as uid 10005
sudo install -d -m 0750 -o 10004 -g 10004 state
sudo install -d -m 0750 -o root  -g 10004 secrets/app
sudo install -d -m 0750 -o root  -g 10005 secrets/mcp

# the gateway key: a copy of the key file, readable by the app only
sudo install -m 0440 -o root -g 10004 <path-to-the-key-file> secrets/app/litellm-key

# the edge secret
openssl rand -hex 32 | sudo tee secrets/app/edge-auth >/dev/null
sudo chown root:10004 secrets/app/edge-auth && sudo chmod 0440 secrets/app/edge-auth

# one token per MCP server, the same value on both sides
for name in mcp-telemetry mcp-traces; do
  openssl rand -hex 32 | sudo tee secrets/mcp/$name.token >/dev/null
  sudo cp secrets/mcp/$name.token secrets/app/$name.token
  sudo chown root:10005 secrets/mcp/$name.token && sudo chmod 0440 secrets/mcp/$name.token
  sudo chown root:10004 secrets/app/$name.token && sudo chmod 0440 secrets/app/$name.token
done

docker compose -f compose.staging.yaml build
docker compose -f compose.staging.yaml up -d
docker compose -f compose.staging.yaml ps        # every service healthy
```

The trace tools are off unless `.env` sets both `COMPOSE_PROFILES=traces` (which starts `mcp-traces`) and
`MCP_TRACES_URL=http://127.0.0.1:3510/mcp` (which tells the app about it).

## Web search

Web search is a SearXNG instance of this project: a third-party container on `127.0.0.1:3520` that sends
each query to several public search engines (`searxng/settings.yml`: `duckduckgo`, `brave`, `mojeek`,
`startpage`, `google`, `bing`, `qwant`, `yahoo`). Queries leave from the backend's address. It is off
until these steps are done.

The engines are scraped, and some refuse or rate-limit a server address: on the first staging run
`duckduckgo`, `brave`, `qwant` and at times `google` did not answer, and `bing` and `yahoo` carried the
results. With only four engines every search failed within a few queries, hence the wider set.
`wikipedia` is left out because it does not start without a contact URL.

**This service has never been started.** The compose block, the image tag and the settings file were
written from SearXNG's documentation without access to the registry or to a running instance. Step 1 and
the checks after step 4 are there because of that.

```sh
cd walter/harness/staging

# 1. the image: look up a current dated tag of searxng/searxng, pull it, and pin tag and digest in .env
docker pull searxng/searxng:<tag>
docker image inspect -f '{{index .RepoDigests 0}}' searxng/searxng:<tag>      # searxng/searxng@sha256:...
#    then in .env:   SEARXNG_IMAGE=searxng/searxng:<tag>@sha256:<digest>

# 2. the instance's key: one line in a file that only you can read. docker compose reads this file itself
#    (env_file), so it belongs to the user who runs docker compose, not to root.
install -d -m 0700 secrets/searxng
( umask 077; printf 'SEARXNG_SECRET=%s\n' "$(openssl rand -hex 32)" > secrets/searxng/env )

# 3. in .env: add the profile and tell the app where the instance is
#      COMPOSE_PROFILES=search                    (or traces,search)
#      SEARXNG_URL=http://127.0.0.1:3520
#    leave EGRESS_PRIVATE_ALLOW empty: the app's search provider may reach the instance without it, and
#    with it web_fetch and URLs entered in the UI could reach it as well.

# 4. start it, and restart the app so that it reads SEARXNG_URL
docker compose -f compose.staging.yaml up -d
docker compose -f compose.staging.yaml ps        # searxng healthy
```

Check before relying on it (each is an unverified assumption of ARCHITECTURE.md section 22):

```sh
ss -ltn | grep 3520                              # 127.0.0.1:3520 and no other address. If it shows * or
                                                 # 0.0.0.0 or [::], stop the service: the variables that
                                                 # set the listener are wrong for this image.
docker compose -f compose.staging.yaml exec searxng id          # uid=977
docker compose -f compose.staging.yaml logs searxng | tail -n 40   # no error about settings.yml, the secret
                                                                 # key, ownership or a read-only file system
curl -s 'http://127.0.0.1:3520/search?q=test&format=json' | head -c 300   # JSON with "results", not 403
```

If the container does not start on the read-only root, the fix belongs in the compose block (another
tmpfs path, or the entry point's own switch), not in dropping `read_only` for the whole project. If the
healthcheck alone fails, the image has no `wget`: replace the command.

In the app, as an admin: the admin page, tab **search**. With `SEARXNG_URL` set the provider already reads
`searxng` and the URL field is empty, which means "the deployment's own instance": leave it empty. The
test box on that page runs one search and shows the first results or the error. `web_fetch` is a separate
switch (`search.fetch_enabled`) and stays off until an admin turns it on. To switch search off without
touching the containers, set the provider to `off` there; a stored choice wins over the default. The same
from a shell, as the edge would send it:

```sh
curl -s -X PUT http://127.0.0.1:3500/api/v1/admin/settings \
  -H 'Content-Type: application/json' -H "X-Harness-Edge-Auth: $(sudo cat secrets/app/edge-auth)" \
  -d '{"search.provider": "searxng", "search.searxng_url": ""}'
```

To remove it again: take `search` out of `COMPOSE_PROFILES`, empty `SEARXNG_URL`, then
`docker compose -f compose.staging.yaml --profile search down searxng` and `up -d` for the app. Without
`SEARXNG_URL` the default provider is `off` again, unless an admin stored `searxng`; then the search tool
answers that no SearXNG URL is configured.

## Metrics and readiness

Version 2 has two routes for Prometheus, `/metrics` and `/readyz` (ARCHITECTURE.md sections 7.8 and 9.13).
They are outside the edge secret and the identity headers and have a bearer token of their own, which the
app reads from the file `METRICS_TOKEN_FILE` names (`/run/secrets/metrics.token`, so
`secrets/app/metrics.token` here). The compose file always sets the variable; the file is optional. Without
it, or with fewer than 32 characters in it, both routes answer 404, the app says so once in its log, and
everything else works.

```sh
cd walter/harness/staging

# the scrape token: a value of its own, never the edge secret (a request that presents the edge secret
# on these routes is 401 like any wrong token)
openssl rand -hex 32 | sudo tee secrets/app/metrics.token >/dev/null
sudo chown root:10004 secrets/app/metrics.token && sudo chmod 0440 secrets/app/metrics.token
# optional: the app reads the file at each request; a restart only renews its start-up line about the routes
docker compose -f compose.staging.yaml restart app

# 200 and the text exposition; 401 without the header or with another value
curl -s -H "Authorization: Bearer $(sudo cat secrets/app/metrics.token)" http://127.0.0.1:3500/metrics | head -n 20
# 200 or 503 and one JSON object: the store, the gateway, the key, each model, each built-in server
curl -s -H "Authorization: Bearer $(sudo cat secrets/app/metrics.token)" http://127.0.0.1:3500/readyz
```

`/healthz` stays a constant `ok` and needs no token; the container's healthcheck uses it. Staging adds no
scrape job: the backend's Prometheus is not this project's to change. To look at the series there, the
owner adds a job by hand, as for production (the component's README, "Version 2: the owner's steps at the
edge and in Prometheus"), with the target `127.0.0.1:3500` and a copy of the token that Prometheus can read.

## Reaching it

From the workstation:

```sh
ssh -L 3500:127.0.0.1:3500 <backend>
```

and open `http://127.0.0.1:3500/dev/login?token=<the content of secrets/app/edge-auth>` once. The app
answers with a cookie and redirects to `/`. Its access log does not record query strings.

The scripted acceptance steps run against it from the backend (or through the tunnel) with

```sh
sudo python3 walter/harness/demo/scenario.py --base http://127.0.0.1:3500 --live \
  --edge-auth-file secrets/app/edge-auth
```

`--live` skips the steps that need the fake model's directives; the steps that remain are the health and
static checks, the edge secret, a plain turn on a local model and the isolation of two users. Staging has
no edge in front of it, so the routes version 2 adds (files, artifacts, the trace of a turn, teams, admin
routing) work here without the edge locations that production still needs. The script
reads the edge secret from the file (hence `sudo`) and sends it as the edge would; it prints no part of it.
It needs `httpx` on the machine it runs on. Tier B in ARCHITECTURE.md section 18 lists
what to look at by hand, and section 22 the assumptions this run is meant to confirm.

## Layout

```
staging/
  compose.staging.yaml
  env.example            names for .env; no secret belongs in either file
  searxng/settings.yml   the SearXNG instance's settings, committed, without a key   -> /etc/searxng/settings.yml (read-only)
  .env                   yours, not committed
  state/                 0750 10004:10004   harness.db, user-salt, tools/        -> /state
  secrets/app/           0750 root:10004    litellm-key, edge-auth, mcp-*.token  -> /run/secrets of app (read-only)
                                            metrics.token (optional)
  secrets/mcp/           0750 root:10005    mcp-*.token                          -> /run/secrets of the servers (read-only)
  secrets/searxng/env    0600 yours         SEARXNG_SECRET=...                   read by docker compose, not mounted
```

`../model-index.toml` is mounted read-only at `/config/model-index.toml`, straight from the checkout: an
edit takes effect with `docker compose -f compose.staging.yaml restart app`.

Secrets entered in the admin UI (MCP auth headers, a search key) go to the named volume, mode 0600, and
are in no backup. Uploads and artifacts are rows of `state/harness.db`, not files of their own: nothing
else appears under `state/`.

## Remove it

```sh
docker compose -p harness-staging down -v        # containers and the named volume
```

then delete `state/`, `secrets/` and `.env` (root owns part of them). The two images
(`walter-harness:local`, `walter-harness-mcp:local`) and the SearXNG image stay until removed with
`docker image rm`.
