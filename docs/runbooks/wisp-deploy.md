# Deploy WISP, the voice assistant

WISP is optional: a voice assistant on Walter, reached at `https://${SPARK_WISP_HOST}` behind its own passkey gate,
and by hardware kits with a token of their own. What it is, who can connect and what is stored:
[walter/wisp/README.md](../../walter/wisp/README.md).

**Before anything else, two facts to decide on:**

- With the trace store on, the text of every conversation with WISP is recorded in it and readable by
  `${TRACES_GROUP}` ([details](../../walter/wisp/README.md#what-is-stored-and-what-is-recorded-elsewhere)).
- `/ws/device` is open to the internet without a passkey, protected by the kit's token
  ([why](../../walter/wisp/README.md#who-can-connect)).

Until step 1 is done, nothing changes: with `SPARK_WISP_HOST` empty, both `walter/deploy.sh` and
`covenant/deploy.sh` print one `wisp: off` line and behave as before. Where a step is the same as for another site,
this runbook points there. Every value below is a placeholder from `site.env`; never paste a secret into a command
line or a chat.

| Step | Where | Result |
|---|---|---|
| 1 | `site.env`, then both slices | WISP switched on |
| 2 | DNS provider | `${SPARK_WISP_HOST}` resolves to the edge |
| 3 | Pocket-ID admin UI | group `${WISP_GROUP}`, then the OIDC client; its id checked |
| 4 | workstation, then Walter | the source copied; both containers running |
| 5 | Covenant | site + cert in one deploy run, then the fifth oauth2-proxy's client secret |
| 6 | Walter | device tokens |
| 7 | both | verification probes pass |

**Walter before Covenant** (step 4 before 5), so the edge never serves a site whose backend does not exist. Read
[Before you start](digest-deploy.md#before-you-start-both-deploys-converge-the-whole-host) in the digest runbook:
both deploys converge the whole host, and it explains the per-host `site.env` slices used below.

## 1. site.env

In the real `site.env` on the workstation, then slice it again for each host and copy the slices:

```bash
SPARK_WISP_HOST=wisp.example.com              # your real name, lower case; this switches WISP on
HARNESS_KEYS="... wisp"                       # add wisp to the names already there: its gateway key
# defaults, only add them to change them:
# WISP_GROUP=wisp-users
# OAUTH2_PROXY_WISP_CLIENT_ID=wisp            # step 3 tells you whether to set it
# WISP_PORT=3600                              # must stay 3600
```

The name must be one no other site serves: both deploys stop otherwise.

## 2. DNS

Add an A record `${SPARK_WISP_HOST}` → `${EDGE_PUBLIC_IP}` and wait until `dig +short ${SPARK_WISP_HOST}` answers
with it. Until step 5 the name gets no answer (444).

## 3. Pocket-ID group and client

As for the digest ([step 3 there](digest-deploy.md#3-pocket-id-group-and-client)), with these values:

1. **User groups → add** `${WISP_GROUP}`, with the people who may use WISP. Create the group first.
2. **OIDC clients → add**: name `WISP`, custom client id `wisp` if you can; callback URL
   `https://${SPARK_WISP_HOST}/oauth2/callback`; launch URL `https://${SPARK_WISP_HOST}`; confidential, PKCE on;
   allowed user groups: `${WISP_GROUP}`.
3. Keep the **client secret** at hand for step 5; do not save it in a file or a chat.

Check the client id (set `OAUTH2_PROXY_WISP_CLIENT_ID` in `site.env` if it is not `wisp`, then slice again for
Covenant):

```bash
curl -s -w ' %{http_code}\n' "https://${SPARK_ID_HOST}/api/oidc/clients/${OAUTH2_PROXY_WISP_CLIENT_ID:-wisp}/meta"
#   expected: {"id":"<that id>","name":"WISP",...} 200
```

## 4. Walter: copy the source, deploy

The application is in a private repository that Walter has no access to. Copy one **commit** of it (never a working
tree) from a checkout on the workstation. This replaces `/srv/wisp/src` as a whole and keeps the previous one as
`src.old`:

```bash
cd <checkout of the application>
C=$(git rev-parse --verify '<commit or tag>^{commit}') && echo "$C"
git archive "$C" core | ssh ${BACKEND_SSH_USER}@${BACKEND_LAN_IP} "sudo sh -c 'set -e
  cd /srv; mkdir -p wisp; cd wisp
  rm -rf src.new; mkdir src.new; tar -x --no-same-owner -C src.new; test -f src.new/core/Dockerfile
  echo $C >src.new/COMMIT
  rm -rf src.old; if [ -e src ]; then mv src src.old; fi; mv src.new src'"
```

`sudo` must not ask for a password here (no terminal is attached). Then:

```bash
ss -ltn 'sport = :3600' ; ss -ltn 'sport = :3610'                 # expected: only header lines (ports free)
sudo walter/deploy.sh --site-env ~/walter.env --dry-run --skip-packages
```

The dry run should show, for WISP: `/srv/wisp/compose.yaml` and `README.md`; the `ufw` line for 3600 (edge on `wg0`),
`PORTS="$PORTS 3600"` and the chain `WALTER-WISP-EGRESS`; **no** line for 3610; a changed `provision-keys.py`, so the
gateway may be recreated; and near the end `wisp not started: missing its gateway key`, because a dry run creates no
key. Read it for other changes as in the [digest runbook, step 5](digest-deploy.md#5-walter-deploy-and-seed). Then the
live run:

```bash
sudo walter/deploy.sh --site-env ~/walter.env --skip-packages
#   LiteLLM keys ...   created wisp
#   wisp key           create   /srv/wisp/secrets/litellm-key (copy of /srv/gateway/keys/wisp.key)
#   wisp               source commit: <C>
#                      rebuild: yes ... up -d --force-recreate --build
#                      recorded /srv/wisp/DEPLOYED_COMMIT
```

The first run needs outbound HTTPS on the host: it installs the application's Python packages, downloads the speech
recognition model into the image and pulls the speech synthesis image. Several minutes are normal. The running
containers download nothing.

If the source or the key is missing, or the build fails, the deploy warns, does not start WISP, and finishes the rest.
Fix the cause and deploy again.

**A later version** is the same step again: copy the new commit, deploy. The image is rebuilt because the source
differs, and connected devices reconnect by themselves.

## 5. Covenant: deploy (issues the cert), client secret

The same three sub-steps as the digest ([step 6 there](digest-deploy.md#6-covenant-deploy-issues-the-cert-client-secret)),
with site `90-wisp`, unit `oauth2-proxy-wisp`, port `127.0.0.1:4184` and directory `/etc/oauth2-proxy-wisp`. Do not run
`certs.sh` for the name beforehand. Between 5b and 5c the page answers 500 (fail-closed); keep that window short.

```bash
set -a; . ~/covenant.env; set +a
sudo tar -czpf /root/pre-wisp-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  /etc/nginx /etc/oauth2-proxy* /etc/letsencrypt/renewal /etc/systemd/system/oauth2-proxy*   # rollback point

sudo covenant/deploy.sh --env ~/covenant.env --dry-run                             # 5a: read it
#   4/7: no cert yet for optional site(s): 90-wisp (<wisp host>); ACME-only stub, no downtime
#   6/7: !! oauth2-proxy-wisp NOT started: /etc/oauth2-proxy-wisp/client-secret missing
sudo covenant/deploy.sh --env ~/covenant.env                                       # 5b: stub -> cert -> full site
sudo covenant/deploy.sh --env ~/covenant.env --set-client-secret --instance wisp   # 5c: reads the secret, no echo
```

If certbot fails in 5b the site stays on its ACME stub and nothing else is affected; fix DNS, run
`sudo LETSENCRYPT_EMAIL="$LETSENCRYPT_EMAIL" covenant/scripts/certs.sh "$SPARK_WISP_HOST"`, then the deploy again.

## 6. Devices

Every kit and every browser has a token of its own; a browser needs it as well as the passkey session. On Walter:

```bash
cd /srv/wisp
sudo docker compose exec wisp python -m wisp.devices add <device> --owner <person> --kind kit       # or --kind browser
sudo docker compose exec wisp python -m wisp.devices list                                           # names, no tokens
sudo docker compose exec wisp python -m wisp.devices revoke <device>
```

> **Never add `-u root` (or `--user 0`) to these commands.** They replace `devices.json`; written by root, it cannot
> be read by the application, and then no device can connect (503). If it happened:
> `sudo chown 10006:10006 /srv/wisp/state/devices.json`.

- `add` prints the token **once**. Enter it in the device straight away; it is not stored and cannot be shown again.
- Names and owners: 1 to 32 characters, lower-case letters, digits, `-` and `_`. The devices of one owner share a
  conversation, so give each person their own owner name.
- `--kind kit` works on `/ws/device`, without a passkey; use it only for a kit. A browser token does not work there.
- A changed list counts at once, with no restart. `revoke` also drops that device's open connection within 5 seconds.
- A lost kit, or a token seen by somebody else: `revoke`, then `add` again.

**Removing a person.** Taking somebody out of `${WISP_GROUP}` stops the next sign-in, not the present one. The edge
checks the session when a page or a WebSocket opens, against a cookie that lasts 12 hours and carries the groups of the
sign-in. So until the cookie expires they can open WISP again, and a connection that is already open stays open even
after that. To cut somebody off now, **revoke all their devices**: that closes open connections within seconds, and
without a token neither the page nor a kit gets any further. Then remove them from the group. Their kits have no
session at all, so for those revoking is the only way.

## 7. Verification probes

| Where | Command | Expected |
|---|---|---|
| Walter | `sudo docker compose -f /srv/wisp/compose.yaml ps` | `wisp` and `tts` Up, `(healthy)` |
| Walter | `cat /srv/wisp/DEPLOYED_COMMIT` | the commit from step 4 |
| Walter | `sudo ss -ltnp \| grep -E ':36[01]0 '` | 3600 on `${BACKEND_WG_IP}`, 3610 on `127.0.0.1`; nothing on `0.0.0.0` or the LAN address |
| Walter | `sudo docker inspect -f '{{.Config.User}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}}' wisp-wisp-1 wisp-tts-1` | `10006:10006 true [ALL]` and `1000:1000 true [ALL]` |
| Walter | `sudo stat -c '%a %u:%g' /srv/wisp/state /srv/wisp/secrets /srv/wisp/secrets/litellm-key` | `700 10006:10006`, `750 0:10006`, `440 0:10006` |
| Walter | `sudo ufw status \| grep -E '36[01]0'` | one rule: 3600 from `${EDGE_WG_IP}` on `wg0` |
| Walter | `sudo iptables -S WALTER-WISP-EGRESS` | ends in a `DROP` for `-i br-wisp`, then `RETURN` |
| Walter (must fail) | `sudo docker compose -f /srv/wisp/compose.yaml exec tts curl -sS -m5 -o /dev/null https://1.1.1.1/` | a timeout: no way out |
| Walter (must fail) | `sudo docker compose -f /srv/wisp/compose.yaml exec tts getent hosts example.com` | no output |
| workstation (must fail) | `curl -m5 http://${BACKEND_LAN_IP}:3600/health` | refused or timeout |
| Covenant | `curl -fsS http://${BACKEND_WG_IP}:3600/health` | `ok` |
| Covenant (must fail) | `curl -m5 http://${BACKEND_WG_IP}:3610/health` | refused or timeout |
| Covenant | `systemctl is-active oauth2-proxy-wisp oauth2-proxy` and `ss -ltn 'sport = :4184'` | `active` twice; one LISTEN line on `127.0.0.1:4184` |
| anywhere | `curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://${SPARK_WISP_HOST}/` | `302` to `https://${SPARK_ID_HOST}/authorize?...` with `client_id=<the step 3 id>` |
| anywhere | `for p in /app.js /health /ws/other /ws/device/x /dev/check.mjs; do curl -s -o /dev/null -w "%{http_code} $p\n" https://${SPARK_WISP_HOST}$p; done` | `401 /app.js`, then `404` four times |
| anywhere | `curl -s -o /dev/null -w '%{http_code}\n' https://${SPARK_WISP_HOST}/ws/device` | `426`: not a WebSocket |
| anywhere | the first command below | `401`: no token |
| anywhere | the second command below | `401`, from the application: a well-formed token it does not know |
| anywhere | the third command below | `403`: a browser's `Origin` on the kit's path |
| anywhere | the fourth command below | `401`: no session on the browser's path, and no redirect |
| anywhere | the other sites' probes in [covenant/README.md](../../covenant/README.md#verify) | the same codes as before |
| browser | open `https://${SPARK_WISP_HOST}`, sign in, enter a `browser` token, ask something | it answers aloud |
| browser | a user not in `${WISP_GROUP}` | refused |
| kit | power it on with its token | it connects; `docker compose logs wisp` shows its name |

```bash
ws() { curl -s -o /dev/null -m5 --http1.1 -w '%{http_code}\n' -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
         -H 'Sec-WebSocket-Version: 13' -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" "$@"; }
ws https://${SPARK_WISP_HOST}/ws/device
ws -H "Authorization: Bearer $(openssl rand -hex 32)" https://${SPARK_WISP_HOST}/ws/device
ws -H "Authorization: Bearer $(openssl rand -hex 32)" -H "Origin: https://${SPARK_WISP_HOST}" https://${SPARK_WISP_HOST}/ws/device
ws -H "Origin: https://${SPARK_WISP_HOST}" https://${SPARK_WISP_HOST}/ws
```

## If a device does not connect

The status is in Covenant's `/var/log/nginx/access.log`; `sudo docker compose -f /srv/wisp/compose.yaml logs wisp` says
why the application refused.

| Status | Meaning |
|---|---|
| 401 | wrong, missing or revoked token; on `/ws` also no session |
| 403 | an `Origin` header on `/ws/device`, or another site's on `/ws` |
| 426 | not a WebSocket request |
| 429 | from the edge: more than 1 request a second after a burst of 10, more than 8 open kit connections from one address, or 40 in all. From the application: 4 per device, 32 in all |
| 502, 504 | WISP is down or Walter is unreachable; kits keep trying |
| 503 | the application cannot read `devices.json` (step 6) |

A kit that lost power leaves its old connection behind for up to 40 seconds; the limits leave room for that. The kit
path's refusals are deliberately not in nginx's `error.log`, where fail2ban would turn them into a ban of the whole
household from every site.

## Clean up

As in the [digest runbook, step 9](digest-deploy.md#9-clean-up): staged checkouts, any file the client secret passed
through (`shred -u`), and later `/root/pre-wisp-*.tar.gz` and `/srv/wisp/src.old`.

## Rollback

**To the previous version of the application** (on Walter):

```bash
cd /srv/wisp && sudo mv src src.bad && sudo mv src.old src
sudo walter/deploy.sh --site-env ~/walter.env --skip-packages     # rebuilds; DEPLOYED_COMMIT names the old commit again
```

**Off** (minutes, keeps the devices):

```bash
# Covenant
sudo systemctl disable --now oauth2-proxy-wisp
sudo rm /etc/nginx/sites-enabled/90-wisp && sudo nginx -t && sudo systemctl reload nginx
# Walter
sudo docker compose -f /srv/wisp/compose.yaml down
```

nginx lets open WebSockets finish after a reload; `down` on Walter closes them. Then empty `SPARK_WISP_HOST` in every
`site.env` so later deploys skip it. The next Walter deploy installs firewall scripts without the WISP rules but does
not delete the rule that is loaded: `sudo ufw status numbered | grep 3600`, then `sudo ufw delete <n>`. The chain
`WALTER-WISP-EGRESS` stays until the next reboot and does nothing without its bridge.

**For good**, in addition: `sudo rm -rf /srv/wisp` (all device tokens), `sudo docker image rm walter-wisp:local`, the
`wisp` key in the LiteLLM admin UI and `/srv/gateway/keys/wisp.key`, `wisp` in `HARNESS_KEYS`; on Covenant
`/etc/oauth2-proxy-wisp`, the unit file, `sites-available/90-wisp*` and
`sudo certbot delete --cert-name ${SPARK_WISP_HOST}`; the Pocket-ID client and group; the DNS record.
