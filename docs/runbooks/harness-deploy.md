# Deploy the web harness

The web harness is optional: our own chat page over the gateway, with tools (the trace store, the
telemetry, web search, MCP servers), at `https://${SPARK_HARNESS_HOST}` behind its own passkey gate.
What it is and how it works: [walter/harness/README.md](../../walter/harness/README.md); the design:
[ARCHITECTURE.md](../../walter/harness/ARCHITECTURE.md).

Until step 1 is done, nothing changes: with `SPARK_HARNESS_HOST` empty, both `walter/deploy.sh` and
`covenant/deploy.sh` print one `harness: off` line and behave as before. The mechanics are those of
the digest and traces sites; where a step is the same, this runbook points at
[digest-deploy.md](digest-deploy.md) instead of repeating it. Every value below is a placeholder
from `site.env`; never paste a secret into a command line or a chat.

**Read these four before you start.**

1. **The app authorises on what the edge tells it.** It has no login of its own: the user is the
   `X-Forwarded-User` the edge sets after the passkey gate, the admin role is membership of
   `${HARNESS_ADMIN_GROUP}` in `X-Forwarded-Groups`, and the app accepts a request only when it carries a
   shared secret that Walter generates and the edge holds. That secret is the one new thing compared
   with the other sites ([step 5](#5-the-edge-secret-walter-to-covenant)).
2. **It shares the orchestrator's gateway key.** The app calls the gateway with a copy of
   `/srv/gateway/keys/orchestrator.key`: frontier routes, the existing soft budget
   (`FRONTIER_MONTHLY_USD`) and its circuit breaker, `rpm_limit 60`, 4 parallel requests, all shared
   with the workstation orchestrator. One can use up the other's budget, and the two are one `key_alias`
   in the trace store. Because of that the harness's trace tools leave out **every** call under the
   alias `orchestrator`, the workstation orchestrator's included. The key exists only with
   `FRONTIER_GATEWAY="1"`; without it the stack starts, the deploy warns, and every model call fails.
3. **Web search sends every query from Walter's public address** to public search engines
   (`HARNESS_SEARXNG`; off unless you set it). They see the queries, not the users.
4. **Everyone in `${HARNESS_GROUP}` can spend the shared budget**, and admins can read trace content
   through the tools. Choose both groups accordingly.

| Step | Where | Result |
|---|---|---|
| 1 | `site.env`, then both slices | the harness switched on |
| 2 | DNS provider | `${SPARK_HARNESS_HOST}` resolves to the edge |
| 3 | Pocket-ID admin UI | groups `${HARNESS_GROUP}` and `${HARNESS_ADMIN_GROUP}`, the OIDC client |
| 4 | Walter | the stack running on the tunnel address, secrets generated, firewall open to the edge only |
| 5 | Walter → Covenant | the shared edge secret stored on the edge |
| 6 | Covenant | site + cert in one deploy run, then the fourth oauth2-proxy's client secret |
| 7 | both | verification probes pass |
| 8 | Walter (optional) | an external MCP connection's token installed |

A deployment that already runs version 1 of the harness needs none of the steps above again: go to
[Version 2 on an existing deployment](#version-2-on-an-existing-deployment).

Order matters: **Walter before Covenant** (the edge never serves a site whose backend does not exist),
and **step 5 before the site can serve**: until the edge holds the secret, `covenant/deploy.sh` keeps
`80-harness` on its ACME-only stub. Read
[Before you start](digest-deploy.md#before-you-start-both-deploys-converge-the-whole-host) in the
digest runbook: both deploys converge the whole host, and it explains the per-host `site.env` slices
used below.

## 1. site.env

In the real `site.env` on the workstation, then slice it again for each host and copy the slices:

```bash
SPARK_HARNESS_HOST=harness.example.com        # your real name; this switches the harness on
HARNESS_SEARXNG="1"                           # optional: the self-hosted web search (empty = no web search)
# defaults, only add them to change them:
# HARNESS_GROUP=harness-users                 # who may open the site
# HARNESS_ADMIN_GROUP=harness-admins          # who is an admin in the app
# HARNESS_ADMINS=""                           # user ids that are admins as well (see step 7, "admin")
# OAUTH2_PROXY_HARNESS_CLIENT_ID=harness      # step 3 tells you whether to set it
# HARNESS_PORT=3500                           # must stay 3500
# HARNESS_EXTERNAL_MCP=""                     # step 8
```

The name must be one **no other site serves**: both deploys stop with
`SPARK_HARNESS_HOST is the name <KEY> already serves` otherwise. To put the harness on the chat name,
deploy it on a name of its own first and follow [Cut-over](#cut-over-the-harness-takes-the-chat-name)
afterwards. `FRONTIER_GATEWAY` must be `"1"` for model calls to work (point 2 above).

## 2. DNS

Add an A record `${SPARK_HARNESS_HOST}` → `${EDGE_PUBLIC_IP}` and wait until `dig +short
${SPARK_HARNESS_HOST}` answers with it. Until step 6 the name gets no answer (444).

## 3. Pocket-ID groups and client

In the Pocket-ID admin UI (`https://${SPARK_ID_HOST}`):

1. **User groups → add** `${HARNESS_GROUP}` (default `harness-users`) and `${HARNESS_ADMIN_GROUP}`
   (default `harness-admins`). Put every user of the harness in the first, and the admins in **both**:
   the first opens the site, the second only decides the role inside the app.
2. **OIDC clients → add**: name `Harness`, custom client id `harness` if you can; callback URL
   `https://${SPARK_HARNESS_HOST}/oauth2/callback`; allowed user group `${HARNESS_GROUP}`. If the UI
   gives the client a generated id, put it in `OAUTH2_PROXY_HARNESS_CLIENT_ID` and slice again.
3. Keep the **client secret** at hand for step 6; do not save it in a file or a chat.

Check the id as in the [traces runbook, step 3](traces-deploy.md#3-pocket-id-group-and-client).

## 4. Walter: deploy

```bash
ss -ltn 'sport = :3500' ; ss -ltn 'sport = :3510' ; ss -ltn 'sport = :3511' ; ss -ltn 'sport = :3520'
#   expected: only header lines (ports free). A staging project of the prototype uses the same ports:
#   stop it first (docker compose -p harness-staging down).
sudo walter/deploy.sh --site-env ~/walter.env --dry-run --skip-packages
```

The dry run should show, for the harness:
- `secrets[walter]: would create /srv/harness/secrets/app/edge-auth`, the MCP tokens and, with web
  search, `secrets/searxng/env`; and `would create /srv/monitoring/secrets/harness-metrics.token` with
  its copy `/srv/harness/secrets/app/metrics.token` (the scrape token of the app's `/metrics`);
- `/srv/harness/*`: `compose.yaml`, the two build contexts `build/web` and `build/mcp`,
  `config/model-index.toml` and, with web search, `config/searxng/settings.yml`;
- the `ufw` line for 3500 (edge on `wg0`) and `PORTS="$PORTS 3500"`; **no** line for 3510, 3511 or 3520;
- a changed `prometheus.yml` (one more probe target and the scrape job `harness`), a changed
  `/srv/monitoring/compose.yaml` (Prometheus mounts the scrape token), `spark-alerts.yml` (the alert
  `HarnessTargetDown`), `spark-backup.sh` and `RESTORE.md`, so **monitoring** is recreated;
- near the end `harness key` and `harness` (`rebuild: yes`, `up -d --force-recreate --build`).

Read it for non-harness changes as in the [digest runbook, step 5](digest-deploy.md#5-walter-deploy-and-seed).
Then the live run:

```bash
sudo walter/deploy.sh --site-env ~/walter.env --skip-packages
#   harness key     create   /srv/harness/secrets/app/litellm-key (copy of /srv/gateway/keys/orchestrator.key)
#   harness         rebuild: yes ... up -d --force-recreate --build
```

The two images are built on Walter (a pinned Python base image and hash-pinned wheels from PyPI): the
first build needs outbound HTTPS and takes a minute or two. With web search the pinned SearXNG image is
pulled from Docker Hub.

If the deploy prints `!! /srv/gateway/keys/orchestrator.key is missing`, the gateway has no
orchestrator key (`FRONTIER_GATEWAY` is not `"1"`, or its key step failed): fix that and deploy again;
the copy is made then and the app is recreated.

## 5. The edge secret: Walter to Covenant

Walter generated `/srv/harness/secrets/app/edge-auth` (64 hex digits, root:10004 0440) in step 4. The
edge needs the same value in `/etc/nginx-secrets/harness-edge-auth.conf` (root 0600).
`covenant/deploy.sh --set-edge-auth` reads the value on standard input, checks its shape, writes the
file and never prints it. Send it through a pipe, from the workstation:

```bash
ssh ${BACKEND_SSH_USER}@${BACKEND_LAN_IP} 'sudo cat /srv/harness/secrets/app/edge-auth' \
  | ssh <covenant> 'sudo covenant/deploy.sh --env ~/covenant.env --set-edge-auth'
#   expected:  stored /etc/nginx-secrets/harness-edge-auth.conf (root 0600)
#              80-harness is not live yet: run covenant/deploy.sh to link it
```

Both `sudo` calls must run without asking for a password (no terminal is attached). If yours ask,
run `sudo covenant/deploy.sh --env ~/covenant.env --set-edge-auth` in a terminal on the edge and paste
the value at its prompt (no echo); the value then passes through your terminal and clipboard, so clear
the clipboard afterwards. Never put it in a file in a checkout, a chat or a command line.

To replace the value later (after a restore of Walter, or to rotate it): delete
`/srv/harness/secrets/app/edge-auth` on Walter, deploy Walter (a new value is generated and the app
recreated), then the pipe above with `--set-edge-auth --force`. Between the two the site answers 401.

## 6. Covenant: deploy (issues the cert), client secret

The same three sub-steps as the digest ([step 6 there](digest-deploy.md#6-covenant-deploy-issues-the-cert-client-secret)),
with site `80-harness`, unit `oauth2-proxy-harness`, port `127.0.0.1:4183` and directory
`/etc/oauth2-proxy-harness`. Do not run `certs.sh` for the name beforehand. Between 6b and 6c the
site answers 500 (fail-closed); keep that window short.

```bash
set -a; . ~/covenant.env; set +a
sudo tar -czpf /root/pre-harness-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  /etc/nginx /etc/oauth2-proxy* /etc/letsencrypt/renewal /etc/systemd/system/oauth2-proxy*   # rollback point

sudo covenant/deploy.sh --env ~/covenant.env --dry-run                               # 6a: read it
#   4/7: no cert yet for optional site(s): 80-harness (<harness host>); ACME-only stub, no downtime
#   6/7: !! oauth2-proxy-harness NOT started: /etc/oauth2-proxy-harness/client-secret missing
#   no "MISSING /etc/nginx-secrets/harness-edge-auth.conf" line (step 5 is done)
sudo covenant/deploy.sh --env ~/covenant.env                                         # 6b: stub -> cert -> full site
sudo covenant/deploy.sh --env ~/covenant.env --set-client-secret --instance harness  # 6c: reads the secret, no echo
```

If 6b warns `80-harness: no edge secret ..., so only its ACME stub is linked`, step 5 did not happen:
do it and run the deploy again. If certbot fails the site stays on its stub and nothing else is
affected; fix DNS, run
`sudo LETSENCRYPT_EMAIL="$LETSENCRYPT_EMAIL" covenant/scripts/certs.sh "$SPARK_HARNESS_HOST"`, then the
deploy again.

## 7. Verification probes

| Where | Command | Expected |
|---|---|---|
| Walter | `sudo docker compose -f /srv/harness/compose.yaml ps` | `app` and `mcp-telemetry` Up `(healthy)`; `mcp-traces` with the trace store on; `searxng` with `HARNESS_SEARXNG` |
| Walter | `sudo ss -ltnp \| grep -E ':35(00\|10\|11\|20) '` | 3500 on `${BACKEND_WG_IP}`; 3510, 3511, 3520 on `127.0.0.1`; none on `0.0.0.0` or the LAN address |
| Walter | `curl -fsS http://${BACKEND_WG_IP}:3500/healthz` | `ok` |
| Walter (must fail) | `curl -s -w ' %{http_code}\n' -H 'X-Forwarded-User: someone' http://${BACKEND_WG_IP}:3500/api/v1/me` | `{"error":{"code":"no_edge_auth",...}} 401`: without the secret an identity header is worth nothing |
| Walter | `for c in app mcp-telemetry; do sudo docker inspect -f '{{.Config.User}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}}' harness-$c-1; done` | `10004:10004 true [ALL]`, `10005:10005 true [ALL]` (`harness-searxng-1`: `977:977 true [ALL]`) |
| Walter | `sudo docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' harness-app-1 \| grep -c -E '^(DEV_IDENTITY\|HARNESS_ENGINE)='` | `0`: production mode |
| Walter | `sudo stat -c '%a %U:%g %n' /srv/harness/secrets /srv/harness/secrets/app /srv/harness/secrets/app/*` | `700 root:0`, `750 root:10004`, every file `440 root:10004` |
| Walter | `sudo cmp /srv/gateway/keys/orchestrator.key /srv/harness/secrets/app/litellm-key && echo same` | `same` |
| Walter | `sudo docker logs harness-app-1 2>&1 \| tail -20` | no `warning` about a missing gateway key or edge secret |
| Walter | `sudo stat -c '%a %u:%g' /srv/monitoring/secrets/harness-metrics.token` and `sudo cmp /srv/monitoring/secrets/harness-metrics.token /srv/harness/secrets/app/metrics.token && echo same` | `400 65534:65534`; `same` |
| Walter (must fail) | `curl -s -o /dev/null -w '%{http_code}\n' http://${BACKEND_WG_IP}:3500/metrics` and the same with `-H "Authorization: Bearer $(printf %064d 0)"` | `401` twice: the scrape routes want their own token (`404` instead means the app found no token file: look at its log) |
| Walter | `sudo sh -c 'printf "header = \"Authorization: Bearer %s\"\n" "$(cat /srv/monitoring/secrets/harness-metrics.token)" \| curl -sS -K - http://${BACKEND_WG_IP}:3500/readyz'` | one JSON object with `"store": "ok"` and `"key": "present"` (the token goes through a pipe, never a command line) |
| Walter | `curl -s 'http://127.0.0.1:9090/api/v1/query' --data-urlencode 'query=up{job="harness"}' \| grep -o '"value":\[[^]]*\]'` | the value `"1"`: Prometheus scrapes `/metrics` with the token |
| Walter | `sudo ufw status \| grep 3500` | one rule: from `${EDGE_WG_IP}` on `wg0`. Nothing for 3510, 3511, 3520 |
| Walter | `grep -n '^PORTS' /usr/local/sbin/docker-user-rules.sh` | the existing line(s) and `PORTS="$PORTS 3500"` |
| workstation (must fail) | `curl -m5 http://${BACKEND_LAN_IP}:3500/healthz` | refused or timeout |
| Covenant | `curl -fsS http://${BACKEND_WG_IP}:3500/healthz` | `ok` |
| Covenant (must fail) | `for p in 3510 3511 3520; do curl -m3 -s -o /dev/null -w "%{http_code} $p\n" http://${BACKEND_WG_IP}:$p/; done` | `000` three times |
| Covenant | `systemctl is-active oauth2-proxy-harness` and `ss -ltn 'sport = :4183'` | `active`; one LISTEN line on `127.0.0.1:4183` |
| Covenant | `sudo stat -c '%a %U:%G' /etc/nginx-secrets /etc/nginx-secrets/harness-edge-auth.conf` | `700 root:root`, `600 root:root` |
| Covenant | `sudo nginx -t` and `readlink /etc/nginx/sites-enabled/80-harness` | ok; `/etc/nginx/sites-available/80-harness` (not `-acme`) |
| anywhere | `curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://${SPARK_HARNESS_HOST}/` | `302` to `https://${SPARK_ID_HOST}/authorize?...` with `client_id=<the step 3 id>` |
| anywhere | `curl -s -w ' %{http_code}\n' https://${SPARK_HARNESS_HOST}/api/v1/me` | `{"error":"unauthorized"} 401` |
| anywhere | `curl -s -w ' %{http_code}\n' -H 'X-Forwarded-User: admin' -H 'X-Forwarded-Groups: harness-admins' -H 'X-Harness-Edge-Auth: x' https://${SPARK_HARNESS_HOST}/api/v1/admin/settings` | `{"error":"unauthorized"} 401` |
| anywhere | `for p in /healthz /dev/login /metrics /readyz /api/v1/nope; do curl -s -o /dev/null -w "%{http_code} $p\n" https://${SPARK_HARNESS_HOST}$p; done` | `404` five times: the edge has no location for the scrape routes |
| anywhere | `for p in /api/v1/teams /api/v1/admin/routing /api/v1/files/f_0123456789abcdef /api/v1/turns/t_0123456789abcdef/trace /api/v1/conversations/c_0123456789abcdef/files; do curl -s -o /dev/null -w "%{http_code} $p\n" https://${SPARK_HARNESS_HOST}$p; done` | `401` five times: the version 2 locations exist (`404` means the edge still has the version 1 site: deploy Covenant) |
| anywhere | `head -c 100000 /dev/zero \| curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' --data-binary @- https://${SPARK_HARNESS_HOST}/api/v1/conversations/c_0123456789abcdef/files` and the same with `/turns` in place of `/files` | `401` (the upload route takes a body of up to 2 MiB; `500` means the sign-in check `= /oauth2/auth` still has the 64k limit), then `413` (every other route keeps 64k) |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' -X DELETE https://${SPARK_HARNESS_HOST}/api/v1/me` and `... https://${SPARK_HARNESS_HOST}/api/v1/me%0a` | `405`, `400` |
| anywhere | the other sites' probes in [covenant/README.md](../../covenant/README.md#verify) | the same codes as before |
| browser | open `https://${SPARK_HARNESS_HOST}`, sign in with a passkey | the chat page; your name top right; the model list shows local and (with the frontier key) frontier models |
| browser | send a message in chat mode | the answer streams word by word (if it arrives in one piece at the end, the event stream is being buffered: stop and report) |
| browser | leave a long orchestrator turn open for more than two minutes | it keeps streaming; no reconnect banner |
| browser, admin | open the admin page | it opens. **If it does not**, oauth2-proxy sent no group list: open `https://${SPARK_HARNESS_HOST}/api/v1/me`, put the value of `user.id` (what oauth2-proxy sends as the user) in `HARNESS_ADMINS`, slice, deploy Walter |
| browser, admin | Admin → MCP servers | `traces` and `telemetry` connected, their tools listed |
| browser | attach a text file of about 1 MB to a message, send, then open the Files panel and download it | the file uploads (`413` from the edge means the upload location is missing its body limit), is listed, and downloads as an attachment |
| browser | start a turn with a team, then reload the page and open that turn's agent map and timeline | the map and the timeline of the stored turn appear (they come from `/api/v1/turns/<id>/trace`) |
| browser | compose a team, `Save as team`, reload | the team is in the team list (`/api/v1/teams`) |
| browser, admin | Admin → Routing | every model with its state; hold `coder-fast` down and release it again |
| browser, admin | Admin → Web search → provider `searxng` → Test (only with `HARNESS_SEARXNG`) | results; then `web_search` works in a conversation |
| browser | a user in neither group | refused at the gate; a user in `${HARNESS_GROUP}` only: no admin page, `403` on `/api/v1/admin/settings` |
| browser dev tools | response headers of `/` | one `content-security-policy`, one `referrer-policy: no-referrer`, one `x-content-type-options`, one `strict-transport-security` |
| Grafana | Explore: `probe_success{instance=~".*:3500/healthz"}` | `1` |
| Grafana | Explore: `up{job="harness"}` and `harness_build_info` | `1`, and one series with the app's version |
| Walter, after the next nightly backup | `d=$(sudo ls -d ${MODELS_DIR}/backups/2* \| tail -1); sudo ls $d \| grep harness; sudo zstd -dc $d/config.tar.zst \| tar -t \| grep -c srv/harness/secrets` | `harness.db`; `0` |

## 8. An external MCP connection (optional)

A first-party MCP server outside the deck (the example slug is `sectel`) is a site key and one secret
file. The URL must be public `https`; the app's egress guard refuses private addresses.

```bash
# site.env, then slice and deploy Walter:
HARNESS_EXTERNAL_MCP="sectel=https://sectel.example.net/mcp"
# on Walter, the token (bearer) of that server; reads stdin, nothing is echoed:
sudo install -m 0440 -o root -g 10004 /dev/stdin /srv/harness/secrets/app/mcp-ext-sectel.token
#   paste the token, Enter, Ctrl-D
cd /srv/harness && sudo docker compose up -d --force-recreate app      # the app reads tokens at start
```

No token file means the connection is listed as not configured and never called. With the token it
appears in the admin page as `External: sectel` and its tools are offered in every conversation. Its
results are treated as hostile text (the other side's content may be attacker-written); whether a
conversation that holds such text may still go to frontier models is the setting
`privacy.hostile_to_frontier`.

## 9. The log reader (optional)

What it is: [README](../../walter/harness/README.md#the-log-reader); how it works:
[LOG-READER.md](../../walter/harness/LOG-READER.md). Start from `walter/harness/log-source.example/`
and keep your own copy outside the public repo: it names your log connection. With the finished directory at
`~/log-source` on Walter, holding `source.toml`, the profiles and the pinned `glovebox_ai-*.whl`:

```bash
sudo install -m 0644 -o root -g root ~/log-source/* /srv/harness/config/log-source/
cd /srv/harness && sudo docker compose up -d --force-recreate app      # read at start
docker logs harness-app-1 2>&1 | grep "log reader"                     # expected: nothing. A line names the problem
```

Then switch on `logs.reader_only` in the admin page and ask about the logs in a new chat on `coder`. Admin, Routing
must show no warning about the logs. Switching it off restores direct access for the next turn.
`walter/deploy.sh` creates the directory and never changes its files.

**Settings to look at for your log server:**

- `limits.calls_per_minute`: below its rate limit. Too high, and searches and counts fail with a refusal.
- `limits.page`: so that `page` × `searches` fits in `events`. Otherwise the last searches get nothing.
- `limits.parts`: from how many parts of the time range a busy search is taken (default 6). Leave it out if unsure.
- `[counts]` and `[logs.<name>.counts]`: what to count over the whole time range. Leave both out for no counts. Check
  each query in the log server's own search first: a count is only as right as its query.

In each log's `help`, name the events the log does **not** record. Otherwise the reader spends searches on them.
List the most telling kinds of events first: it tends to search in the order of the list.

A report with names in `failed_counts` means those queries, or the fields they count by, did not work.

**Order.** Deploy the app before you install a `source.toml` with a new key (counts, `limits.parts`), and before a
rollback to a version without that key put the old `source.toml` back. An app that does not know a key refuses the file and closes the logs.

## Version 2 on an existing deployment

Version 2 (teams of agents, uploads and files, the agent map and timeline, metrics) adds routes to the
app. The edge is an allow-list, so **each new route answers 404 through the edge until Covenant is
deployed from the same commit**, and the app's metrics are collected only once Walter's Prometheus has
its scrape job and token. Nothing in `site.env` changes and there is no new site key. Walter first,
then Covenant, as always.

What the two deploys add:

| Where | What | Notes |
|---|---|---|
| Covenant, `80-harness` | `~ ^/api/v1/conversations/c_…/files$` (GET, HEAD, POST) | `client_max_body_size 2m` on this location, and on `= /oauth2/auth`, whose limit nginx applies to the upload too: an upload is a JSON body with the file's text |
| | `~ ^/api/v1/conversations/c_…/artifacts$` (POST) | |
| | `~ ^/api/v1/files/f_…$` (GET, HEAD, PATCH, DELETE); `~ ^/api/v1/files/f_…/content$` (GET, HEAD) | |
| | `~ ^/api/v1/turns/t_…/trace$` (GET, HEAD) | |
| | `= /api/v1/teams` (GET, HEAD); `~ ^/api/v1/teams/[a-z][a-z0-9-]{0,23}$` (PUT, DELETE) | |
| | `= /api/v1/admin/routing` (GET, HEAD); `= /api/v1/admin/routing/hold` (POST) | |
| | **no** location for `/metrics` or `/readyz` | they are for Walter's Prometheus, behind a token that is not the edge secret |
| Walter, secrets | `/srv/monitoring/secrets/harness-metrics.token` (0400 65534:65534) and its copy `/srv/harness/secrets/app/metrics.token` (0440 root:10004) | generated once by the deploy, never printed |
| Walter, harness | `METRICS_TOKEN_FILE=/run/secrets/metrics.token` in the app's environment; the image holds the version 2 code | the stack is rebuilt and recreated |
| Walter, monitoring | the scrape job `harness` (`${BACKEND_WG_IP}:3500/metrics`, the token as `authorization.credentials_file`), the token mounted into Prometheus, the alert `HarnessTargetDown` | the monitoring stack is recreated |

1. **Before.** If you created `/srv/harness/secrets/app/metrics.token` by hand (the app's README
   describes that for a deployment without this wiring), delete it: the deploy makes it as a copy of
   the token Prometheus holds, and it keeps a file that already exists.
   The app migrates its database when it starts (`harness.db`, schema 1 to 2). A copy first costs
   nothing (Walter has no `sqlite3` command, so through Python):

   ```bash
   sudo python3 -c 'import os, sqlite3, sys
   os.umask(0o077); src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
   src.backup(dst); dst.close()' /srv/harness/state/harness.db /root/harness-v1.db
   ```
2. **Walter.**

   ```bash
   sudo walter/deploy.sh --site-env ~/walter.env --dry-run --skip-packages
   #   secrets[walter]: would create /srv/monitoring/secrets/harness-metrics.token (0400 65534:65534)
   #   secrets[walter]: would copy /srv/monitoring/secrets/harness-metrics.token -> /srv/harness/secrets/app/metrics.token ...
   #   new      /srv/monitoring/compose.yaml, /srv/monitoring/prometheus/prometheus.yml, .../rules/spark-alerts.yml
   #   new      /srv/harness/compose.yaml and files under /srv/harness/build/web
   sudo walter/deploy.sh --site-env ~/walter.env --skip-packages
   #   monitoring      force-recreate
   #   harness         rebuild: yes ... up -d --force-recreate --build
   ```

   A turn that is running when the app is recreated is cut and marked interrupted. From here the page
   is version 2, and until step 3 its file, team, stored-map and routing features show the edge's 404
   (chat, the live map and timeline, and teams from the model index work already).
3. **Covenant.** The site file changes and nginx is reloaded; no certificate, secret or oauth2-proxy
   step.

   ```bash
   sudo covenant/deploy.sh --env ~/covenant.env --dry-run      # read it: 80-harness changes, nothing else
   sudo covenant/deploy.sh --env ~/covenant.env
   ```
4. **Verify** with the rows of [step 7](#7-verification-probes) that name `/metrics`, `/readyz`, the
   scrape token, `up{job="harness"}`, the five `401` paths, the two body sizes, and the browser rows for
   a file, a team, a stored turn's map and Admin → Routing.

Decisions that are yours and that no deploy makes (the design's section 21, items 10 to 13):

- **Slots of the local models.** `slots` of `coder` and `coder-fast` in `walter/harness/model-index.toml`
  must be the parallel slots their servers really have. The shipped value is 1: the members of a team
  on one model then run one after the other.
- **The class of an upload.** Shipped as `external` (an ordinary file may go to the frontier model the
  user picked). The admin setting `uploads.default_class = confidential` makes every upload local-only
  unless the user says otherwise.
- **Game mode.** Measure what a request for `coder-fast` gets while its GPU is switched off (the status
  and the time to failure) and set `first_byte_s` in the model index from it; Admin → Routing → hold
  `probe` before switching avoids even the first slow request.
- **Local-only files and the trace store.** A `confidential` upload never goes to a frontier model, but
  the gateway's trace store records the prompts of local calls too, and the traces group can read
  them there.

### The scrape token

It opens `/metrics` and `/readyz` and nothing else: no user's data, no identity. To replace it:

```bash
sudo mv /srv/monitoring/secrets/harness-metrics.token /srv/monitoring/secrets/harness-metrics.token.old
sudo rm /srv/harness/secrets/app/metrics.token
sudo walter/deploy.sh --site-env ~/walter.env --skip-packages         # makes both again
sudo docker compose -f /srv/monitoring/compose.yaml up -d --force-recreate prometheus
#   the file is mounted by itself: until this, the running container still holds the old one
sudo shred -u /srv/monitoring/secrets/harness-metrics.token.old
```

Run the first three without a pause: a Prometheus that restarts while the file is missing makes
docker create a directory in its place (remove it, then deploy). The app reads its copy on every
request and needs no restart. Check with `up{job="harness"}`; the alert `HarnessTargetDown` fires after
five minutes of failed scrapes.

## Cut-over: the harness takes the chat name

Do this only after the harness has run on its own name. It is a change of site values; nothing in
the repository changes. Open WebUI keeps running under a new name (retiring it is a different change:
the chat site is in the required set of contract C2).

What moves with `SPARK_CHAT_HOST`, besides the nginx site `20-chat`: Open WebUI's `WEBUI_URL` and
`CORS_ALLOW_ORIGIN` in `/srv/webui/.env`, the `open-webui` OIDC client's callback, and the public probes of monitoring and telemetry.

1. **Choose** the new Open WebUI name (below `webui.example.com`) and add its DNS record → the edge.
2. **Pocket-ID**: on the `open-webui` client **add** the callback
   `https://webui.example.com/oauth/oidc/callback`; on the `harness` client **add**
   `https://<chat name>/oauth2/callback`. Keep the old callbacks until the cut-over has held.
3. **site.env**: `SPARK_CHAT_HOST=webui.example.com`, `SPARK_HARNESS_HOST=<chat name>`. Slice for both
   hosts. (Setting only the second is the collision both deploys refuse.)
4. **Walter**: `sudo walter/deploy.sh --site-env ~/walter.env --dry-run --skip-packages`. Expect a
   `DRIFT` line for `/srv/webui/.env`: the deploy never rewrites that file. Edit `WEBUI_URL` and
   `CORS_ALLOW_ORIGIN` in it by hand to the new name, then run the deploy live (webui, monitoring,
   telemetry and the harness are recreated).
5. **Covenant**: the new Open WebUI name is one of the core sites and has no certificate yet, so the
   deploy needs `--allow-bootstrap-downtime`: **every `:443` site is down for the minute or so** it
   takes to issue it. The chat name's certificate already exists and is reused by `80-harness`.

   ```bash
   sudo covenant/deploy.sh --env ~/covenant.env --dry-run          # read it: 20-chat and 80-harness both change
   sudo covenant/deploy.sh --env ~/covenant.env --allow-bootstrap-downtime
   ```

   The deploy restarts `oauth2-proxy-harness` itself: its redirect URL and cookie domain changed.
6. **Verify**: the probes of step 7 on the chat name; Open WebUI signs in on its new name; the old
   harness name answers 444 (remove its DNS record and, when you like,
   `sudo certbot delete --cert-name <old harness name>`).
7. Browsers that used Open WebUI on the chat name may hold its cached pages and service worker: a hard
   reload, or clearing the site data for the name, fixes a page that still shows the old UI. Sessions
   do not carry over: the two apps use different cookies.

**Rollback of the cut-over**: set both keys back, slice, edit `/srv/webui/.env` back, deploy Walter,
deploy Covenant (no downtime flag needed: both certificates exist).
The callbacks added in 2 make this work without touching Pocket-ID.

## Rollback

Quick disable (minutes, keeps conversations and secrets):

```bash
# Covenant
sudo systemctl disable --now oauth2-proxy-harness
sudo rm /etc/nginx/sites-enabled/80-harness && sudo nginx -t && sudo systemctl reload nginx
# Walter
cd /srv/harness && sudo docker compose down
```

Then empty `SPARK_HARNESS_HOST` in every `site.env` and deploy both hosts: the firewall rule for 3500,
the probe target, the scrape job with its alert and token mount, and the backup step disappear; the
deploys leave what exists alone and say so
(`harness: off, but /srv/harness/compose.yaml exists`, `harness is off but sites-enabled/80-harness is
still linked`). Nothing else on either host was changed by this component, so there is nothing else to
undo: the gateway's keys, budget and configuration are as they were.

Full removal:

```bash
# Walter (conversations are deleted; copy /srv/harness/state first if you want them)
cd /srv/harness && sudo docker compose down -v --rmi local && cd / && sudo rm -rf /srv/harness
sudo rm -f /srv/monitoring/secrets/harness-metrics.token
# Covenant
sudo rm -f /etc/nginx/sites-available/80-harness /etc/nginx/sites-available/80-harness-acme
sudo rm -rf /etc/oauth2-proxy-harness /etc/nginx-secrets /etc/systemd/system/oauth2-proxy-harness.service
sudo systemctl daemon-reload
sudo certbot delete --cert-name "$SPARK_HARNESS_HOST"
```

and in Pocket-ID the client `harness` and the two groups.

## Upgrades

- **The app or the MCP servers**: a commit that changes `walter/harness/web` or `walter/harness/mcp`;
  `walter/deploy.sh` rebuilds and recreates the stack. A turn that is running then is cut and marked
  interrupted at the next start.
- **A new route in the app** needs its location in `covenant/nginx/sites-available/80-harness.tmpl` in
  the same commit (`covenant/tests/test_harness_site.py` fails otherwise) and a deploy of Covenant after
  Walter's. `/metrics` and `/readyz` never get one.
- **SearXNG**: the image is pinned by tag and digest in `walter/harness/compose.yaml.tmpl`. Its engines
  break when a search site changes, and it has dated builds only: when the admin page's search test
  starts to fail, pull the newest dated tag on a workstation, take the digest from
  `docker image inspect`, read the project's notes for changed settings, commit the new pin, deploy,
  run the search test.
- **The gateway key**: after a rotation of the orchestrator key (`provision-keys.py`), the next
  `walter/deploy.sh` copies the new key and recreates the app.
