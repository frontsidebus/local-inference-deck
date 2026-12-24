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
  search, `secrets/searxng/env`;
- `/srv/harness/*`: `compose.yaml`, the two build contexts `build/web` and `build/mcp`,
  `config/model-index.toml` and, with web search, `config/searxng/settings.yml`;
- the `ufw` line for 3500 (edge on `wg0`) and `PORTS="$PORTS 3500"`; **no** line for 3510, 3511 or 3520;
- a changed `prometheus.yml` (one more probe target), `spark-backup.sh` and `RESTORE.md`, so
  **monitoring** is recreated;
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
| anywhere | `for p in /healthz /dev/login /metrics /api/v1/nope; do curl -s -o /dev/null -w "%{http_code} $p\n" https://${SPARK_HARNESS_HOST}$p; done` | `404` four times |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' -X DELETE https://${SPARK_HARNESS_HOST}/api/v1/me` and `... https://${SPARK_HARNESS_HOST}/api/v1/me%0a` | `405`, `400` |
| anywhere | the other sites' probes in [covenant/README.md](../../covenant/README.md#verify) | the same codes as before |
| browser | open `https://${SPARK_HARNESS_HOST}`, sign in with a passkey | the chat page; your name top right; the model list shows local and (with the frontier key) frontier models |
| browser | send a message in chat mode | the answer streams word by word (if it arrives in one piece at the end, the event stream is being buffered: stop and report) |
| browser | leave a long orchestrator turn open for more than two minutes | it keeps streaming; no reconnect banner |
| browser, admin | open the admin page | it opens. **If it does not**, oauth2-proxy sent no group list: open `https://${SPARK_HARNESS_HOST}/api/v1/me`, put the value of `user.id` (what oauth2-proxy sends as the user) in `HARNESS_ADMINS`, slice, deploy Walter |
| browser, admin | Admin → MCP servers | `traces` and `telemetry` connected, their tools listed |
| browser, admin | Admin → Web search → provider `searxng` → Test (only with `HARNESS_SEARXNG`) | results; then `web_search` works in a conversation |
| browser | a user in neither group | refused at the gate; a user in `${HARNESS_GROUP}` only: no admin page, `403` on `/api/v1/admin/settings` |
| browser dev tools | response headers of `/` | one `content-security-policy`, one `referrer-policy: no-referrer`, one `x-content-type-options`, one `strict-transport-security` |
| Grafana | Explore: `probe_success{instance=~".*:3500/healthz"}` | `1` |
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

## Cut-over: the harness takes the chat name

Do this only after the harness has run on its own name. It is a change of site values; nothing in
the repository changes. Open WebUI keeps running under a new name (retiring it is a different change:
the chat site is in the required set of contract C2).

What moves with `SPARK_CHAT_HOST`, besides the nginx site `20-chat`: Open WebUI's `WEBUI_URL` and
`CORS_ALLOW_ORIGIN` in `/srv/webui/.env`, the `open-webui` OIDC client's callback, the apex redirect
(`10-apex`), and the public probes of monitoring and telemetry.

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
the probe target and the backup step disappear; the deploys leave what exists alone and say so
(`harness: off, but /srv/harness/compose.yaml exists`, `harness is off but sites-enabled/80-harness is
still linked`). Nothing else on either host was changed by this component, so there is nothing else to
undo: the gateway's keys, budget and configuration are as they were.

Full removal:

```bash
# Walter (conversations are deleted; copy /srv/harness/state first if you want them)
cd /srv/harness && sudo docker compose down -v --rmi local && cd / && sudo rm -rf /srv/harness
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
- **SearXNG**: the image is pinned by tag and digest in `walter/harness/compose.yaml.tmpl`. Its engines
  break when a search site changes, and it has dated builds only: when the admin page's search test
  starts to fail, pull the newest dated tag on a workstation, take the digest from
  `docker image inspect`, read the project's notes for changed settings, commit the new pin, deploy,
  run the search test.
- **The gateway key**: after a rotation of the orchestrator key (`provision-keys.py`), the next
  `walter/deploy.sh` copies the new key and recreates the app.
