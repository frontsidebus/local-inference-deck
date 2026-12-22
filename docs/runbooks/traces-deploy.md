# Deploy the trace store

The trace store is optional: a searchable record of every gateway call and of Hermes agent events,
kept in Quickwit on Walter and searched at `https://${SPARK_TRACES_HOST}` behind its own passkey
gate. What it is, what it stores and how to search it:
[walter/traces/README.md](../../walter/traces/README.md).

**Before anything else: it records the full text of prompts and responses.** Read
[What is stored](../../walter/traces/README.md#what-is-stored-read-this-first) and decide who may be in
the group. Everyone in it can read every user's and every harness's prompts.

Until step 1 is done, nothing changes: with `SPARK_TRACES_HOST` empty, both `walter/deploy.sh` and
`covenant/deploy.sh` print one `traces: off` line and behave as before. The mechanics are those of
the digest site; where a step is the same, this runbook points at
[digest-deploy.md](digest-deploy.md) instead of repeating it. Every value below is a placeholder
from `site.env`; never paste a secret into a command line or a chat.

| Step | Where | Result |
|---|---|---|
| 1 | `site.env`, then both slices | traces switched on |
| 2 | DNS provider | `${SPARK_TRACES_HOST}` resolves to the edge |
| 3 | Pocket-ID admin UI | group `${TRACES_GROUP}`, then the OIDC client; its id checked |
| 4 | Walter | Quickwit running on the tunnel address, indexes created, gateway recording |
| 5 | Covenant | site + cert in one deploy run, then the third oauth2-proxy's client secret |
| 6 | both | verification probes pass |
| 7 | workstation (optional) | Hermes agent events shipped |

Order matters in one place: **Walter before Covenant** (step 4 before 5), so the edge never serves a
site whose backend does not exist. Read
[Before you start](digest-deploy.md#before-you-start-both-deploys-converge-the-whole-host) in the
digest runbook: both deploys converge the whole host, and it explains the per-host `site.env` slices
used below.

## 1. site.env

In the real `site.env` on the workstation, then slice it again for each host and copy the slices:

```bash
SPARK_TRACES_HOST=traces.example.com          # your real name; this switches the trace store on
# defaults, only add them to change them:
# TRACES_RETENTION_DAYS=90
# TRACES_GROUP=traces-viewers
# OAUTH2_PROXY_TRACES_CLIENT_ID=traces         # step 3 tells you whether to set it
# TRACES_PORT=7280                             # must stay 7280
```

The name must differ from every other site name. The data directory is `${MODELS_DIR}/traces`: check
the disk has room ([sizing](../../walter/traces/README.md#retention-and-size); `df -h ${MODELS_DIR}`).

## 2. DNS

Add an A record `${SPARK_TRACES_HOST}` → `${EDGE_PUBLIC_IP}` and wait until `dig +short
${SPARK_TRACES_HOST}` answers with it. Until step 5 the name gets no answer (444).

## 3. Pocket-ID group and client

As for the digest ([step 3 there](digest-deploy.md#3-pocket-id-group-and-client)), with these values:

1. **User groups → add** `${TRACES_GROUP}`. Add only the people who may read every prompt on the
   deck; normally that is the operator alone. Create the group first.
2. **OIDC clients → add**: name `Traces`, custom client id `traces` if you can; callback URL
   `https://${SPARK_TRACES_HOST}/oauth2/callback`; launch URL `https://${SPARK_TRACES_HOST}`;
   confidential, PKCE on; allowed user groups: `${TRACES_GROUP}`.
3. Keep the **client secret** at hand for step 5; do not save it in a file or a chat.

Check the client id (set `OAUTH2_PROXY_TRACES_CLIENT_ID` in `site.env` if it is not `traces`, then
slice again for Covenant):

```bash
curl -s -w ' %{http_code}\n' "https://${SPARK_ID_HOST}/api/oidc/clients/${OAUTH2_PROXY_TRACES_CLIENT_ID:-traces}/meta"
#   expected: {"id":"<that id>","name":"Traces",...} 200
```

`/srv/webui/pocketid-bootstrap.py` does not create this group or client.

## 4. Walter: deploy

```bash
ss -ltn 'sport = :7280' ; ss -ltn 'sport = :7281'      # expected: only header lines (ports free)
sudo walter/deploy.sh --site-env ~/walter.env --dry-run --skip-packages
```

The dry run should show, for traces:
- `/srv/traces/*`, `/srv/gateway/hooks/spark_traces.py`, the Grafana data source
  `provisioning/datasources/quickwit.yaml` and dashboard `spark-traces.json`;
- `would download .../quickwit-quickwit-datasource-0.6.3.zip, verify sha256 ...` (the Grafana plugin);
- the `ufw` and `WALTER-PUBLISHED` lines for 7280;
- three stacks recreated: **traces** (new), **gateway** (LiteLLM and Postgres restart with
  `--force-recreate --wait`: requests in flight are cut, pick a quiet moment) and **monitoring**.

Read it for non-traces changes as in the [digest runbook, step 5](digest-deploy.md#5-walter-deploy-and-seed).
Then the live run:

```bash
sudo walter/deploy.sh --site-env ~/walter.env --skip-packages
#   traces (Quickwit) ... then:  created index spark-agent-events / created index spark-llm-calls
```

The deploy starts Quickwit before the gateway. If Quickwit or the index step fails, the deploy warns
and goes on: the gateway works without the trace store and only drops traces. Fix the cause and run
`sudo /srv/traces/apply.sh --configs /srv/traces --state /var/lib/spark-traces --url http://${BACKEND_WG_IP}:7280`.

## 5. Covenant: deploy (issues the cert), client secret

The same three sub-steps as the digest ([step 6 there](digest-deploy.md#6-covenant-deploy-issues-the-cert-client-secret)),
with site `70-traces`, unit `oauth2-proxy-traces`, port `127.0.0.1:4182` and directory
`/etc/oauth2-proxy-traces`. Do not run `certs.sh` for the name beforehand. Between 5b and 5c the
site answers 500 (fail-closed); keep that window short.

```bash
set -a; . ~/covenant.env; set +a
sudo tar -czpf /root/pre-traces-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  /etc/nginx /etc/oauth2-proxy* /etc/letsencrypt/renewal /etc/systemd/system/oauth2-proxy*   # rollback point

sudo covenant/deploy.sh --env ~/covenant.env --dry-run                              # 5a: read it
#   4/7: no cert yet for optional site(s): 70-traces (<traces host>); ACME-only stub, no downtime
#   6/7: !! oauth2-proxy-traces NOT started: /etc/oauth2-proxy-traces/client-secret missing
sudo covenant/deploy.sh --env ~/covenant.env                                        # 5b: stub -> cert -> full site
sudo covenant/deploy.sh --env ~/covenant.env --set-client-secret --instance traces   # 5c: reads the secret, no echo
```

If certbot fails in 5b the site stays on its ACME stub and nothing else is affected; fix DNS, run
`sudo LETSENCRYPT_EMAIL="$LETSENCRYPT_EMAIL" covenant/scripts/certs.sh "$SPARK_TRACES_HOST"`, then the
deploy again.

## 6. Verification probes

| Where | Command | Expected |
|---|---|---|
| Walter | `sudo docker compose -f /srv/traces/compose.yaml ps` | `quickwit` Up, `(healthy)` |
| Walter | `curl -fsS http://${BACKEND_WG_IP}:7280/health/readyz` | `true` |
| Walter | `sudo ss -ltnp \| grep -E ':728[01] '` | two lines, both on `${BACKEND_WG_IP}`; none on `0.0.0.0` or the LAN address |
| Walter | `sudo stat -c '%a %u:%g' ${MODELS_DIR}/traces` | `700 10002:10002` |
| Walter | `sudo ufw status \| grep 7280` | two rules: from `${EDGE_WG_IP}` on `wg0`, and from `${GATEWAY_DOCKER_SUBNET}` |
| Walter | `grep -n '^PORTS' /usr/local/sbin/docker-user-rules.sh` | the existing line(s) and `PORTS="$PORTS 7280"` |
| Walter | `curl -s http://127.0.0.1:7280/health/readyz; curl -s -m5 http://${BACKEND_LAN_IP}:7280/health/readyz` | both refused |
| workstation (must fail) | `curl -m5 http://${BACKEND_LAN_IP}:7280/api/v1/indexes` | refused or timeout |
| any harness | one request through the gateway, then on Walter after 30 s: `curl -s "http://${BACKEND_WG_IP}:7280/api/v1/spark-llm-calls/search?query=*&max_hits=1&sort_by=-timestamp" \| jq '.hits[0] \| {timestamp, key_alias, model_requested, status}'` | that call |
| Walter | `docker logs gateway-litellm-1 2>&1 \| grep spark_traces \| tail -3` | `shipping LLM call traces to ...`; no growing `dropped` counters |
| Covenant | `curl -fsS http://${BACKEND_WG_IP}:7280/health/readyz` | `true` |
| Covenant | `systemctl is-active oauth2-proxy-traces oauth2-proxy` and `ss -ltn 'sport = :4182'` | `active` twice; one LISTEN line on `127.0.0.1:4182` |
| Covenant | `sudo nginx -t` | ok |
| anywhere | `curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://${SPARK_TRACES_HOST}/ui/search` | `302` to `https://${SPARK_ID_HOST}/authorize?...` with `client_id=<the step 3 id>` |
| anywhere | `curl -s -w ' %{http_code}\n' "https://${SPARK_TRACES_HOST}/api/v1/spark-llm-calls/search?query=*"` | `{"error":"unauthorized"} 401` |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' -X POST https://${SPARK_TRACES_HOST}/api/v1/spark-llm-calls/ingest -d '{}'` | `404` (not forwarded, with or without a session) |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' -X DELETE https://${SPARK_TRACES_HOST}/api/v1/indexes/spark-llm-calls` | `405` |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' https://${SPARK_TRACES_HOST}/metrics` | `404` |
| anywhere | the other sites' probes in [covenant/README.md](../../covenant/README.md#verify) | the same codes as before |
| browser | open `https://${SPARK_TRACES_HOST}`, sign in with a passkey | Quickwit's search page; index `spark-llm-calls` lists the call above |
| browser | a user not in `${TRACES_GROUP}` | refused |
| Grafana | dashboard "Spark traces" (folder Spark); Connections → data sources → "Traces LLM calls" → Test | panels fill; "plugin is running" |

## 7. Hermes agent events (optional, workstation)

[clients/hermes/traces/README.md](../../clients/hermes/traces/README.md): one config file and hook
entries in `~/.hermes/config.yaml`. Nothing on Walter or Covenant changes for it.

## Clean up

As in the [digest runbook, step 9](digest-deploy.md#9-clean-up): staged checkouts, any file the client
secret passed through (`shred -u`), and later the `/root/pre-traces-*.tar.gz` backup.

## Rollback

Quick disable (minutes, keeps the data):

```bash
# Covenant
sudo systemctl disable --now oauth2-proxy-traces
sudo rm /etc/nginx/sites-enabled/70-traces && sudo nginx -t && sudo systemctl reload nginx
# Walter: stop recording and stop the store
sudo sed -i 's/"spark_traces.proxy_handler_instance", //' /srv/gateway/litellm.yaml
cd /srv/gateway && sudo docker compose up -d --force-recreate --wait litellm
cd /srv/traces && sudo docker compose down
```

Then empty `SPARK_TRACES_HOST` in every `site.env` so later deploys skip it. Leaving the gateway
logger on while Quickwit is stopped is also safe: each batch costs the logger's own thread one
refused connection and is dropped. Full removal, including the data:
[walter/traces/README.md](../../walter/traces/README.md#disable-and-roll-back).
