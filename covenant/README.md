# covenant/ - the edge

Covenant is the public edge: a small cloud VM (live: AWS EC2 t3.small, Ubuntu 24.04)
with an Elastic IP. It terminates TLS, rate-limits, and reverse-proxies over a
WireGuard tunnel to the backend (Walter), which sits behind NAT and dials out to the
edge. Nothing runs here but nginx, oauth2-proxy, WireGuard, ufw and fail2ban; all
application state lives on the backend.

```
Internet ──443──> nginx ──wg0 (EDGE_WG_IP -> BACKEND_WG_IP)──> backend
  SPARK_DOMAIN          301 -> chat.
  SPARK_CHAT_HOST       Open WebUI   :WEBUI_PORT     (websockets; /api/v1/auths/ 5r/m)
  SPARK_ID_HOST         Pocket-ID    :POCKETID_PORT  (auth 10r/m, OIDC 10r/s)
  SPARK_API_HOST        LiteLLM      :LITELLM_PORT   (/v1 allowlist, 401 w/o creds, 10r/s b40, 20 conns)
  SPARK_TELEMETRY_HOST  telemetry    :TELEMETRY_PORT behind oauth2-proxy (127.0.0.1:4180, Pocket-ID, TELEMETRY_GROUP)
  SPARK_DIGEST_HOST     digest       :DIGEST_PORT    behind oauth2-proxy-digest (127.0.0.1:4181, Pocket-ID, DIGEST_GROUP); optional
  unknown Host          444
```

## Layout

| Repo path | Installed as | Notes |
|---|---|---|
| `nginx/nginx.conf` | `/etc/nginx/nginx.conf` | Ubuntu stock, except `ssl_protocols TLSv1.2 TLSv1.3` |
| `nginx/conf.d/phase3-http.conf` | `/etc/nginx/conf.d/` | `server_tokens off`, limit zones, websocket + no-credentials maps |
| `nginx/snippets/{proxy,tls}-common.conf` | `/etc/nginx/snippets/` | proxy headers; certbot TLS params + HSTS etc. |
| `nginx/sites-available/*.tmpl` | `/etc/nginx/sites-available/{00-default,10-apex,20-chat,30-id,40-api,50-telemetry}` (+ `60-digest` when `SPARK_DIGEST_HOST` is set, `70-traces` when `SPARK_TRACES_HOST` is set, `80-harness` when `SPARK_HARNESS_HOST` is set, `90-wisp` when `SPARK_WISP_HOST` is set) | all symlinked into `sites-enabled/`; the stock `sites-enabled/default` link is removed (the package's `sites-available/default` file stays, unused) |
| `nginx/bootstrap/00-acme-bootstrap.tmpl` | `sites-available/00-acme-bootstrap` | temporary port-80-only site for the first certs |
| `nginx/bootstrap/60-digest-acme.tmpl` | `sites-available/60-digest-acme` | digest only: ACME-only port-80 stub that `sites-enabled/60-digest` points at until the digest cert exists (removed once the full site is linked) |
| `nginx/bootstrap/70-traces-acme.tmpl` | `sites-available/70-traces-acme` | traces only: the same ACME-only stub for `sites-enabled/70-traces` |
| `nginx/bootstrap/80-harness-acme.tmpl` | `sites-available/80-harness-acme` | web harness only: the same stub for `sites-enabled/80-harness`, until its cert **and** its edge secret exist |
| `nginx/bootstrap/90-wisp-acme.tmpl` | `sites-available/90-wisp-acme` | WISP only: the same ACME-only stub for `sites-enabled/90-wisp` |
| `nginx/snippets/pocketid-setup-lock.conf.in` | `snippets/pocketid-setup-lock.conf` | optional; rendered by `scripts/setup-lock.sh` (one `allow` per admin IP) |
| `letsencrypt/renewal-hooks/deploy/reload-nginx.sh` | same path under `/etc/letsencrypt` | `nginx -t -q && systemctl reload nginx` |
| `oauth2-proxy/oauth2-proxy.cfg.tmpl` | `/etc/oauth2-proxy/oauth2-proxy.cfg` (root:oauth2-proxy 0640) | no secrets in it |
| `oauth2-proxy/oauth2-proxy.service.tmpl` | `/etc/systemd/system/oauth2-proxy.service` | hardened; secrets via `LoadCredential=` |
| `oauth2-proxy/oauth2-proxy-digest.cfg.tmpl` | `/etc/oauth2-proxy-digest/oauth2-proxy.cfg` (root:oauth2-proxy 0640) | optional second instance (digest gate, 127.0.0.1:4181; only when `SPARK_DIGEST_HOST` is set); no secrets in it |
| `oauth2-proxy/oauth2-proxy-digest.service.tmpl` | `/etc/systemd/system/oauth2-proxy-digest.service` | optional second instance; secrets via `LoadCredential=` |
| `oauth2-proxy/oauth2-proxy-traces.{cfg,service}.tmpl` | `/etc/oauth2-proxy-traces/oauth2-proxy.cfg`, `/etc/systemd/system/oauth2-proxy-traces.service` | optional third instance (traces gate, 127.0.0.1:4182; only when `SPARK_TRACES_HOST` is set) |
| `oauth2-proxy/oauth2-proxy-harness.{cfg,service}.tmpl` | `/etc/oauth2-proxy-harness/oauth2-proxy.cfg`, `/etc/systemd/system/oauth2-proxy-harness.service` | optional fourth instance (web harness gate, 127.0.0.1:4183; only when `SPARK_HARNESS_HOST` is set) |
| `oauth2-proxy/oauth2-proxy-wisp.{cfg,service}.tmpl` | `/etc/oauth2-proxy-wisp/oauth2-proxy.cfg`, `/etc/systemd/system/oauth2-proxy-wisp.service` | optional fifth instance (WISP gate, 127.0.0.1:4184; only when `SPARK_WISP_HOST` is set) |
| `fail2ban/jail.local.tmpl` | `/etc/fail2ban/jail.local` | sshd, nginx-limit-req, recidive; `banaction = ufw` |
| `fail2ban/jail.d/sshd-ubuntu.local` | `/etc/fail2ban/jail.d/` | Ubuntu 24.04 unit is `ssh.service`; without this the sshd jail matched nothing |
| `wireguard/wg0.conf.tmpl` | `/etc/wireguard/wg0.conf` (0600) | private key injected at install from `/etc/wireguard/privatekey` |
| `ssh/sshd_config.d/10-hardening.conf` | `/etc/ssh/sshd_config.d/` | `PermitRootLogin no`, no password / keyboard-interactive auth |
| `apt/apt.conf.d/20auto-upgrades` | `/etc/apt/apt.conf.d/` | unattended-upgrades on (`50unattended-upgrades` is the stock file, not customized) |
| `scripts/ufw.sh` | - | firewall rules |
| `scripts/certs.sh` | - | certbot issuance, one ECDSA cert per name |
| `scripts/setup-lock.sh` | - | Pocket-ID first-claim lock on/off |
| `deploy.sh` | - | the whole thing, idempotent |

`*.tmpl` files are rendered with `envsubst` and an **explicit** variable list (see
`COVENANT_VARS` in `deploy.sh`), so nginx's own `$host`, `$request_uri`, ... survive.

### site.env variables used

Shared: `SPARK_DOMAIN SPARK_CHAT_HOST SPARK_API_HOST SPARK_ID_HOST SPARK_TELEMETRY_HOST
LETSENCRYPT_EMAIL EDGE_WG_IP BACKEND_WG_IP WG_PORT ADMIN_SOURCE_IPS TELEMETRY_GROUP`
(`EDGE_PUBLIC_IP` is only needed for DNS / the backend's WireGuard `Endpoint`).

Covenant section: `WG_SUBNET` (fail2ban ignoreip), `WG_BACKEND_PUBLIC_KEY` (wg0 peer),
`WEBUI_PORT POCKETID_PORT LITELLM_PORT TELEMETRY_PORT` (upstreams on `BACKEND_WG_IP`),
`OAUTH2_PROXY_CLIENT_ID` (Pocket-ID client id for the telemetry gate). All are required.

Optional digest site: `SPARK_DIGEST_HOST` switches it on. Then `DIGEST_PORT` (default 3300),
`DIGEST_GROUP` (default `digest-viewers`) and `OAUTH2_PROXY_DIGEST_CLIENT_ID` (default `digest`)
are added to `COVENANT_VARS`. With `SPARK_DIGEST_HOST` empty none of them is needed and the deploy
is exactly the six-site one, plus a single `digest: off` line.

Optional traces site: `SPARK_TRACES_HOST` switches it on, with `TRACES_CONSOLE_PORT` (default 3400),
`TRACES_GROUP` (default `traces-viewers`) and `OAUTH2_PROXY_TRACES_CLIENT_ID` (default `traces`), in
the same way; off, the deploy prints one `traces: off` line.

Optional web harness site: `SPARK_HARNESS_HOST` switches it on, with `HARNESS_PORT` (default 3500),
`HARNESS_GROUP` (default `harness-users`) and `OAUTH2_PROXY_HARNESS_CLIENT_ID` (default `harness`); off,
one `harness: off` line. Its name must be one no other site serves, `SPARK_DOMAIN` included: the deploy
stops before rendering otherwise.

Optional WISP site: `SPARK_WISP_HOST` switches it on, with `WISP_PORT` (default 3600), `WISP_GROUP` (default
`wisp-users`) and `OAUTH2_PROXY_WISP_CLIENT_ID` (default `wisp`); off, one `wisp: off` line. The same rule
applies to its name.

The client ids must be the ids Pocket-ID really has, which are not always the client names (see
[Pocket-ID clients and groups](#pocket-id-clients-and-groups)). They are not secrets.

### The edge's site values: a covenant slice

The edge needs only the keys above, not the whole `site.env` (judge, client, lab and Walter-only
keys). The workstation writes a **slice** with exactly the keys that
[`contracts/site-keys.yaml`](../contracts/site-keys.yaml) assigns to covenant, and `deploy.sh` reads
it with `--env`:

```bash
# workstation: reads the site env in the deck order (--site-env > $SITE_ENV > ~/.config/deck/site.env
# > <repo>/site.env); writes mode 600; prints key names and counts, never values
bin/deck env slice covenant -o ~/covenant.env
scp -p ~/covenant.env <edge>:covenant.env && ssh <edge> chmod 600 covenant.env
sha256sum ~/covenant.env; ssh <edge> sha256sum covenant.env        # must match
# edge, from the repo checkout
sudo covenant/deploy.sh --env ~/covenant.env --dry-run
```

Every `deploy.sh` command in this README passes the same `--env ~/covenant.env`, including
`--set-client-secret`, which checks the env like a full run. `deploy.sh` hands that file to the
secrets spec too (`gen-secrets.sh covenant --site-env FILE`), so a digest switched on in the slice
gets its cookie secret. After any change to `site.env`, slice again and copy the new file. A slice
renders exactly what the full `site.env` renders (the lines are copied verbatim, and `deck env
slice` refuses a value that would change, such as one that refers to a key outside the slice).
Without `--env`, `deploy.sh` reads `site.env` next to `covenant/` as before; once the slice works,
the full `site.env` no longer needs to be on the edge (`shred -u` it).

## Secrets

Generated on the host by `scripts/gen-secrets.sh covenant` (`scripts/secrets.d/covenant.sh`),
which `deploy.sh` calls. Existing files are never overwritten; values are never printed.

| Name | Path | Mode | Source |
|---|---|---|---|
| oauth2-proxy cookie secret | `/etc/oauth2-proxy/cookie-secret` | root:root 0600 | 32 random bytes, URL-safe base64, no newline |
| oauth2-proxy client secret | `/etc/oauth2-proxy/client-secret` | root:root 0600 | **from Pocket-ID** when the `OAUTH2_PROXY_CLIENT_ID` client is created; store with `deploy.sh --set-client-secret` |
| oauth2-proxy digest cookie secret | `/etc/oauth2-proxy-digest/cookie-secret` | root:root 0600 | ditto; the digest instance, only when `SPARK_DIGEST_HOST` is set |
| oauth2-proxy digest client secret | `/etc/oauth2-proxy-digest/client-secret` | root:root 0600 | **from Pocket-ID** for the `OAUTH2_PROXY_DIGEST_CLIENT_ID` client; store with `deploy.sh --set-client-secret --instance digest` |
| oauth2-proxy traces cookie and client secret | `/etc/oauth2-proxy-traces/{cookie-secret,client-secret}` | root:root 0600 | as for the digest; only when `SPARK_TRACES_HOST` is set; `deploy.sh --set-client-secret --instance traces` |
| oauth2-proxy harness cookie and client secret | `/etc/oauth2-proxy-harness/{cookie-secret,client-secret}` | root:root 0600 | as for the digest; only when `SPARK_HARNESS_HOST` is set; `deploy.sh --set-client-secret --instance harness` |
| oauth2-proxy WISP cookie and client secret | `/etc/oauth2-proxy-wisp/{cookie-secret,client-secret}` | root:root 0600 | as for the digest; only when `SPARK_WISP_HOST` is set; `deploy.sh --set-client-secret --instance wisp` |
| web harness edge secret | `/etc/nginx-secrets/harness-edge-auth.conf` | root:root 0600, dir 0700 | **from Walter** (`/srv/harness/secrets/app/edge-auth`), as one `proxy_set_header` line; store with `deploy.sh --set-edge-auth` (stdin, through a pipe). Outside `/etc/nginx` so the pre-deploy archive of that directory does not copy it |
| WireGuard private key | `/etc/wireguard/privatekey` (+ inlined into `wg0.conf`, 0600) | root:root 0600 | `wg genkey` |
| WireGuard public key | `/etc/wireguard/publickey` | 0644 | `wg pubkey`; not secret - give it to the backend |
| TLS keys | `/etc/letsencrypt/live/<name>/privkey.pem` | certbot | issued by `scripts/certs.sh` |

oauth2-proxy never reads the secret files directly: systemd's `LoadCredential=` hands the
unprivileged `oauth2-proxy` user a private copy under `%d`.

`--set-client-secret` (with `--instance digest`, `--instance traces`, `--instance harness` or `--instance wisp` for the other instances) reads the secret from
stdin with no echo, writes it root 0600 without a trailing newline, and restarts the instance. It
checks the env file like a full run, so pass the same `--env ~/covenant.env` (or run it from the
checkout that holds the edge's `site.env`). It
refuses to replace an existing secret unless `--force` is given. Piped input needs a trailing
newline: without one, `read` fails at the end of the input and the script exits without storing
anything. Rotation of every secret here: [docs/runbooks/rotate-secrets.md](../docs/runbooks/rotate-secrets.md).

## Pocket-ID clients and groups

Pocket-ID (on Walter) is the only identity provider. Every web app has **its own OIDC client and its
own group**, so access to one site never implies another:

| Site | Client id (`site.env`) | Group | Gate |
|---|---|---|---|
| `SPARK_CHAT_HOST` | `open-webui` | `CHAT_GROUP` (`chat-users`) | Open WebUI's own OIDC login (client secret on Walter) |
| `SPARK_TELEMETRY_HOST` | `OAUTH2_PROXY_CLIENT_ID` (`telemetry`) | `TELEMETRY_GROUP` (`telemetry-viewers`) | `oauth2-proxy` on 127.0.0.1:4180 |
| `SPARK_DIGEST_HOST` (optional) | `OAUTH2_PROXY_DIGEST_CLIENT_ID` (`digest`, or a UUID) | `DIGEST_GROUP` (`digest-viewers`) | `oauth2-proxy-digest` on 127.0.0.1:4181 |
| `SPARK_TRACES_HOST` (optional) | `OAUTH2_PROXY_TRACES_CLIENT_ID` (`traces`, or a UUID) | `TRACES_GROUP` (`traces-viewers`) | `oauth2-proxy-traces` on 127.0.0.1:4182 |
| `SPARK_HARNESS_HOST` (optional) | `OAUTH2_PROXY_HARNESS_CLIENT_ID` (`harness`, or a UUID) | `HARNESS_GROUP` (`harness-users`); the app's admins are also in `HARNESS_ADMIN_GROUP` | `oauth2-proxy-harness` on 127.0.0.1:4183 |
| `SPARK_WISP_HOST` (optional) | `OAUTH2_PROXY_WISP_CLIENT_ID` (`wisp`, or a UUID) | `WISP_GROUP` (`wisp-users`) | `oauth2-proxy-wisp` on 127.0.0.1:4184; the app also asks for a device token |

Every client is set up the same way: confidential (it has a client secret), PKCE on (oauth2-proxy
sends `code_challenge_method=S256`), callback `https://<site>/oauth2/callback` (Open WebUI:
`/oauth/oidc/callback`), launch URL `https://<site>`, and **allowed user groups** set to the one
group. The oauth2-proxy instances check the group a second time (`allowed_groups`), so a user
outside it is refused even if the client restriction is ever lost. Giving someone a site means
adding them to its group: [docs/runbooks/add-user.md](../docs/runbooks/add-user.md).

**Client id vs name.** Pocket-ID shows a client's name, but oauth2-proxy sends its **id**. When you
create a client in the UI, Pocket-ID generates a random id (a UUID) unless you set a custom one. The
telemetry and open-webui clients were created with custom ids; a client created without one needs
its real id in `site.env`. Check an id with Pocket-ID's public metadata endpoint (no login):

```
curl -s -w ' %{http_code}\n' https://SPARK_ID_HOST/api/oidc/clients/<client id>/meta
# 200 {"id":"<client id>","name":...,"launchURL":...}   or   404 "OIDC client not found"
```

`walter/webui/pocketid-bootstrap.py` creates the chat and telemetry groups and clients; the digest
group and client are created in the UI (or with the API method in walter/README.md), as described in
[docs/runbooks/digest-deploy.md](../docs/runbooks/digest-deploy.md#3-pocket-id-group-and-client).

## Pinned versions

| What | Version | Checksum |
|---|---|---|
| oauth2-proxy | v7.15.5 (`oauth2-proxy-v7.15.5.linux-amd64.tar.gz`) | tarball sha256 `f63f94bf72c5f46ab002a0a275aa8b3cf19b4d828aed08a13978cb9a62c3a1fd`; binary sha256 `ed5063f5a655560048a594974210f1c9e4f539bbfe81a834addb6fc740f3309d` (= live `/usr/local/bin/oauth2-proxy`) |
| distro packages | Ubuntu 24.04 apt, not pinned | live: nginx 1.24.0-2ubuntu7.18, certbot 2.9.0-1, fail2ban 1.0.2-3ubuntu0.1, ufw 0.36.2-6, wireguard-tools 1.0.20210914-1ubuntu4, unattended-upgrades 2.9.1+nmu4ubuntu1 |

## AWS (one-time, by hand)

- **Instance:** t3.small (2 vCPU / 2 GiB is plenty; oauth2-proxy is capped at 96M), Ubuntu 24.04, default `ubuntu` user with your key pair.
- **Elastic IP** associated with the instance = `EDGE_PUBLIC_IP`. Point DNS A records for
  `SPARK_DOMAIN`, `SPARK_CHAT_HOST`, `SPARK_API_HOST`, `SPARK_ID_HOST`, `SPARK_TELEMETRY_HOST`
  (and `SPARK_DIGEST_HOST` if the digest is on) at it.
- **Security group, inbound** (outbound: default allow-all):

  | Proto | Port | Source | Why |
  |---|---|---|---|
  | tcp | 22 | each of `ADMIN_SOURCE_IPS`/32 | SSH (ufw allows 22 from anywhere; the SG is the narrow gate) |
  | tcp | 80 | 0.0.0.0/0, ::/0 | ACME http-01 + redirect to https |
  | tcp | 443 | 0.0.0.0/0, ::/0 | sites |
  | udp | `WG_PORT` | 0.0.0.0/0 (or the backend's egress IP if it is static) | WireGuard. **udp only** - there is no tcp/WG_PORT rule |

## First deploy (fresh instance)

1. AWS as above; DNS resolving to the Elastic IP for all five names (six with the digest).
2. On the edge: clone the repo. On the workstation: fill in `site.env` (from `site.env.example`),
   then slice it and copy the slice to the edge as `~/covenant.env`
   ([a covenant slice](#the-edges-site-values-a-covenant-slice)).
   `WG_BACKEND_PUBLIC_KEY` comes from the backend (`wg pubkey < /etc/wireguard/privatekey` there).
   It must be the real key: with `CHANGEME` the dry run only warns, and the live run stops at step
   2/7.
3. `sudo covenant/deploy.sh --env ~/covenant.env --dry-run`, read it, then
   `sudo covenant/deploy.sh --env ~/covenant.env --setup-lock` (the lock is only for step 5's window). It runs, in order:
   1. packages, sshd hardening (`sshd -t` then reload), unattended-upgrades, secrets;
   2. WireGuard `wg0` (enabled + started);
   3. ufw (22, 80, 443/tcp, `WG_PORT`/udp; default deny in);
   4. nginx base config, then **TLS bootstrap**: because every 443 server needs a cert that
      does not exist yet, all sites are disabled and only `00-acme-bootstrap` (port 80:
      ACME webroot for all names, everything else 444) is enabled; `scripts/certs.sh`
      then issues one ECDSA cert per name:
      ```
      certbot certonly --webroot -w /var/www/letsencrypt --cert-name NAME -d NAME --key-type ecdsa \
        --deploy-hook /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh \
        -m "$LETSENCRYPT_EMAIL" --agree-tos --no-eff-email --non-interactive --keep-until-expiring
      ```
      (`--staging-certs` rehearses against the LE staging CA.) certbot's
      `options-ssl-nginx.conf` / `ssl-dhparams.pem` are seeded from the package because
      `certonly` never writes them and `tls-common.conf` includes them;
   5. the six full sites, seven with the digest (bootstrap link removed, `nginx -t`, reload; on failure `/etc/nginx`
      is restored from `/var/backups/covenant/nginx-<ts>.tar.gz`);
   6. oauth2-proxy (telemetry), plus oauth2-proxy-digest when the digest is on: system user,
      verified binary, configs, units (each started only once its client secret exists);
   7. fail2ban (`fail2ban-client --test`, restart).
4. Give the backend the edge public key (`/etc/wireguard/publickey`) and `EDGE_PUBLIC_IP:WG_PORT`
   as its peer endpoint. The backend initiates (it is behind NAT) and keeps the tunnel alive with
   `PersistentKeepalive`; the edge's peer entry deliberately has no `Endpoint`. Check: `sudo wg show`
   shows a recent handshake; `ping BACKEND_WG_IP`.
5. **Immediately** claim the Pocket-ID admin at `https://SPARK_ID_HOST/setup` from an admin IP
   (everyone else gets 403 while the lock is on), then `sudo covenant/deploy.sh --env ~/covenant.env` without
   `--setup-lock` (or `covenant/scripts/setup-lock.sh disable`).
6. In Pocket-ID create the OIDC client for the telemetry gate: client id `OAUTH2_PROXY_CLIENT_ID`,
   callback `https://SPARK_TELEMETRY_HOST/oauth2/callback`, confidential, PKCE on, allowed group
   `TELEMETRY_GROUP` (`walter/webui/pocketid-bootstrap.py` does this). Check the id with the `/meta`
   probe ([Pocket-ID clients and groups](#pocket-id-clients-and-groups)), then
   `sudo covenant/deploy.sh --env ~/covenant.env --set-client-secret` (paste; no echo) - this starts oauth2-proxy.
   The digest gate (optional) is set up the same way - see the Digest section below.

**Re-running on a live edge.** `deploy.sh` converges the whole edge, not just what you changed, so
read every dry run for unexpected lines. `install /etc/wireguard/wg0.conf` appears whenever the live
file differs from the render, even only in a comment, and without a diff (the file holds the private
key); compare the two with the key masked before the live run, which applies it with
`wg syncconf`. A few lines are printed by every dry run and are not changes: the `ufw` rule list, and
`+ systemctl start oauth2-proxy` (the dry run cannot see unit state).

Adding a new hostname later: add the site + its name to `deploy.sh`. A core name (in `NAMES`)
with a missing cert makes the next run fall back to the bootstrap site, which it refuses to do on
a live host unless you pass `--allow-bootstrap-downtime` (443 is down for the minute that takes).
An optional site instead goes in `OPT_SITE_HOST` with an ACME-only stub
`nginx/bootstrap/<site>-acme.tmpl`; like the digest, it is enabled without downtime (see below).

## Digest (optional; second oauth2-proxy instance)

The digest app on Walter ([walter/digest/README.md](../walter/digest/README.md)) is published by
`60-digest` and gated by a **second oauth2-proxy instance** on `127.0.0.1:4181`: the same binary,
with its own config dir (`/etc/oauth2-proxy-digest`, root:oauth2-proxy 0750), cookie and client
secrets, unit (`oauth2-proxy-digest`), OIDC client and group. A telemetry session does not open the
digest and vice versa. The owner checklist, with probes, is
[docs/runbooks/digest-deploy.md](../docs/runbooks/digest-deploy.md).

**Opt-in.** Everything below is skipped unless `SPARK_DIGEST_HOST` is set in `site.env`:
`60-digest` is neither rendered nor linked, no cert is requested for it, no digest secret is
generated, and `oauth2-proxy-digest` is not installed. The deploy prints one `digest: off` line and
is otherwise identical to a deploy without the feature. If the digest is off but
`sites-enabled/60-digest` still exists (a half-done rollback), deploy warns and leaves it alone.

Enabling it on a live edge:

1. `site.env`: set `SPARK_DIGEST_HOST` (and `DIGEST_GROUP` / `OAUTH2_PROXY_DIGEST_CLIENT_ID` if
   the defaults do not suit), then slice it again and copy the new `~/covenant.env` to the edge
   ([a covenant slice](#the-edges-site-values-a-covenant-slice)). The DNS A record must already resolve to `EDGE_PUBLIC_IP`. Create the
   Pocket-ID group and client (step 4) **before** the deploy, so that the client id in `site.env` is
   the real one (`/meta` probe) and the client secret is at hand for step 5.
2. **Do not issue the cert by hand first.** `00-default` does not answer ACME for the digest
   name: its `:80 default_server` returns 444 and its ACME block lists only the apex, chat, api
   and id names. The digest's own `:80` ACME block lives in `60-digest`, next to a `:443` server
   that needs the cert, so linking the full site before the cert exists fails `nginx -t`.
   `deploy.sh` resolves this itself, with no downtime and no manual nginx edit (step 3).
3. `sudo covenant/deploy.sh --env ~/covenant.env --dry-run`, read it, then `sudo covenant/deploy.sh --env ~/covenant.env`. With the core
   certs present and only the digest cert missing, step 4/7 prints
   `no cert yet for optional site(s): 60-digest (...); ACME-only stub, no downtime`, links
   `sites-enabled/60-digest` to the port-80-only stub `60-digest-acme`, runs `nginx -t` and a
   reload (all other sites stay up), then issues the cert with `scripts/certs.sh` (one ECDSA cert,
   like every other name). Step 5/7 then links the full `60-digest` and removes the stub. It also
   generates `/etc/oauth2-proxy-digest/cookie-secret`, installs the config and unit, and warns that
   the instance is not started (no client secret yet). In the dry run, step 5/7 says the full site
   is linked once step 4 has issued the cert.

   **From here until step 5 the full site is public and answers 500**: nginx's auth subrequest
   cannot reach 127.0.0.1:4181 yet. That is fail-closed (nothing reaches the backend), but run
   step 5 right away.

   If certbot fails (DNS not resolving yet, port 80 blocked), the deploy does not stop: the digest
   stays on the stub (the name answers ACME and nothing else) and deploy prints the next step,
   `certs.sh <digest host>` and then `deploy.sh` again. The re-run finds the cert and links the
   full site. Check the cert with
   `sudo certbot certificates --cert-name "$SPARK_DIGEST_HOST"` (`Key Type: ECDSA`).
4. The Pocket-ID group `DIGEST_GROUP` and OIDC client (do this before step 3, see step 1): callback
   `https://SPARK_DIGEST_HOST/oauth2/callback`, confidential, PKCE on, allowed group `DIGEST_GROUP`.
   If Pocket-ID gave it a UUID id, that UUID is `OAUTH2_PROXY_DIGEST_CLIENT_ID`. A wrong id is only
   fixed by correcting `site.env` and re-running `deploy.sh`: `--set-client-secret` does not
   re-render the config.
5. `sudo covenant/deploy.sh --env ~/covenant.env --set-client-secret --instance digest` (paste; no echo). It stores
   `/etc/oauth2-proxy-digest/client-secret` (root 0600) and restarts `oauth2-proxy-digest`, which
   ends the 500 window.

`--instance` takes `telemetry` (the default), `digest`, `traces`, `harness` or `wisp` and only matters with
`--set-client-secret`. It needs a value (`--instance` alone exits 2 with a message), and
`--instance digest` / `traces` / `harness` / `wisp` is refused while that site is off.

## Traces (optional; third oauth2-proxy instance)

The trace store on Walter ([walter/traces/README.md](../walter/traces/README.md)) is published by
`70-traces` and gated by a third oauth2-proxy instance on `127.0.0.1:4182` (config dir
`/etc/oauth2-proxy-traces`, unit `oauth2-proxy-traces`, its own cookie, client and group). It is
opt-in through `SPARK_TRACES_HOST` and deploys exactly like the digest above: ACME-only stub
(`70-traces-acme`) until the cert exists, then the full site, then
`deploy.sh --set-client-secret --instance traces`. Checklist:
[docs/runbooks/traces-deploy.md](../docs/runbooks/traces-deploy.md).

Two things differ from the digest:

- **The upstream shows full prompts and responses, and the store behind it has no authentication.**
  The site proxies the traces console (`${BACKEND_WG_IP}:${TRACES_CONSOLE_PORT}`,
  [walter/traces/README.md](../walter/traces/README.md#the-console)) and nothing else, as an
  allow-list: `/` and `/static/` (`GET`, `HEAD`), the console's read routes `/api/v1/me`, `/indexes`,
  `/overview`, `/sessions`, `/sessions/<id>` (`GET`, `HEAD`), its searches `/api/v1/search`, `/facets`,
  `/doc` (`POST`) and `/api/v1/ask` (`POST`, its own slower rate limit and a 150 s timeout), each behind
  `auth_request`. Any other path answers 404 and any other method 405. Quickwit itself is not
  reachable through the edge at all: no location names its port and Walter's firewall does not admit
  the edge to it. Keep it that way when editing the site (`covenant/tests/test_traces_site.py`).
- The console is told who is signed in (`X-Forwarded-User`, `X-Forwarded-Email`) from the
  `auth_request` answer only; a client's own copies are overwritten. It shows the name; access is
  decided here, by the group.
- Responses carry `Cache-Control: no-store`.

## Web harness (optional; fourth oauth2-proxy instance)

The web harness on Walter ([walter/harness/README.md](../walter/harness/README.md)) is published by
`80-harness` and gated by a fourth oauth2-proxy instance on `127.0.0.1:4183` (config dir
`/etc/oauth2-proxy-harness`, unit `oauth2-proxy-harness`, its own cookie, client and group). It is opt-in
through `SPARK_HARNESS_HOST` and deploys like the two above, with one more step. Checklist, cut-over onto
the chat name and rollback: [docs/runbooks/harness-deploy.md](../docs/runbooks/harness-deploy.md).

What differs from the other gated sites:

- **The app behind it authorises on what this site sends.** It has no login: the user is
  `X-Forwarded-User`, the admin role is a group in `X-Forwarded-Groups`, and it believes both only on a
  request that carries the shared secret `X-Harness-Edge-Auth`. Every proxied location sets the three
  identity headers from the `auth_request` answer only, blanks the client's cookie, `Authorization` and
  `X-Auth-Request-*`, and includes `/etc/nginx-secrets/harness-edge-auth.conf`, the one line that sets the
  secret (and so replaces a client's copy). This is contract C2's `auth_headers.authorising_sites`.
- **The secret is delivered, not generated here.** `deploy.sh --set-edge-auth` reads Walter's value on
  stdin, checks it is 32 to 256 characters of `[A-Za-z0-9_-]`, stores it root 0600 and never prints it;
  `--force` replaces it. Until the file exists the deploy links only the ACME stub for this site and says
  so, with or without the cert.
- **An allow-list of the app's routes**, each with its methods; anything else is 404, another method 405,
  a path with a decoded control character 400. `/healthz` and `/dev/login` are not proxied.
  `covenant/tests/test_harness_site.py` compares the list with the app's route table: a new route in the
  app needs a location here.
- **`/metrics` and `/readyz` have no location and must never get one.** They are for Walter's Prometheus,
  behind a bearer token of their own that is not the edge secret; the same test holds that.
- **One location takes a larger body**: the upload route (`/api/v1/conversations/<id>/files`) has
  `client_max_body_size 2m`, the app's own limit for it, and so has the sign-in check `= /oauth2/auth`,
  whose limit nginx applies to the upload too. Everything else keeps the site's 64k.
- **The event stream** (`/api/v1/turns/<id>/events`) is not buffered, not compressed, and may stay open
  for an hour; at most 12 streams per client address.
- **Response headers are the app's.** Each proxied location declares its own `add_header`
  (`Strict-Transport-Security` only), so the `X-Content-Type-Options` and `Referrer-Policy` of
  `tls-common.conf` are not added a second time to the app's own (its `Referrer-Policy` is stricter).

## WISP (optional; fifth oauth2-proxy instance)

The voice assistant on Walter ([walter/wisp/README.md](../walter/wisp/README.md)) is published by `90-wisp` and gated
by a fifth oauth2-proxy instance on `127.0.0.1:4184` (config dir `/etc/oauth2-proxy-wisp`, unit `oauth2-proxy-wisp`,
its own cookie, client and group). It is opt-in through `SPARK_WISP_HOST` and deploys like the traces site. Checklist
and rollback: [docs/runbooks/wisp-deploy.md](../docs/runbooks/wisp-deploy.md).

What differs from the other gated sites:

- **`= /ws/device` has no `auth_request`.** It is the only such path to a backend on a gated site (contract C2,
  `auth_headers.unauthenticated_paths`): a hardware kit cannot do a passkey sign-in, and the app checks the kit's own
  token. The edge refuses anything that is not a WebSocket upgrade with a well-formed bearer header and no `Origin`,
  and blanks the cookie and every identity header. Do not add a second one or widen it to a prefix
  (`covenant/tests/test_wisp_site.py`).
- **Its limits log below `error.log`'s level.** The `nginx-limit-req` jail bans an address from every site for an hour
  after ten such lines; a kit that retries every 3 s would get its household banned. The 429s are in `access.log`.
- **`= /ws` requires this site's own `Origin`** as well as the session: a browser sends the cookie with a WebSocket
  that any page opens. The session is checked at the handshake only, so removing somebody from the group does not
  close a connection ([what does](../docs/runbooks/wisp-deploy.md#6-devices)).
- **Tokens travel in `Authorization` and `Sec-WebSocket-Protocol`.** Never add either to a log format. Neither is shown
  to oauth2-proxy, and the session cookie is not forwarded to the app.

## Verify

```
sudo nginx -t && systemctl is-active nginx wg-quick@wg0 oauth2-proxy fail2ban ufw
systemctl is-active oauth2-proxy-digest   # only with the digest on (oauth2-proxy-traces, -harness, -wisp: with those on)
ss -ltn | grep -E ':418[01234] '          # 127.0.0.1:4180 (and :4181 with the digest, :4182 with traces, :4183 with the harness, :4184 with WISP)
ls -l /etc/nginx/sites-enabled/           # 00-default ... 50-telemetry (+ 60-digest, 70-traces, 80-harness, 90-wisp), all -> sites-available
sudo wg show wg0 latest-handshakes
sudo ufw status verbose                   # 22, 80, 443/tcp + WG_PORT/udp; plus any fail2ban REJECT lines
sudo fail2ban-client status            # jails: nginx-limit-req, recidive, sshd
sudo certbot certificates; sudo certbot renew --dry-run   # every cert Key Type: ECDSA
curl -sI https://SPARK_DOMAIN | grep -i location                     # -> https://SPARK_CHAT_HOST/...
curl -s -o /dev/null -w '%{http_code}\n' https://SPARK_API_HOST/v1/models   # 401 (no key)
curl -s -o /dev/null -w '%{http_code}\n' https://SPARK_API_HOST/metrics     # 404
curl -s https://SPARK_TELEMETRY_HOST/api/v1/telemetry                       # {"error":"unauthorized"}
curl -s https://SPARK_DIGEST_HOST/api/watches                                # {"error":"unauthorized"} (digest on)
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://SPARK_DIGEST_HOST/  # 302 -> SPARK_ID_HOST/authorize?client_id=...
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: nope' -k https://EDGE_PUBLIC_IP/   # 000 (444)
sudo sshd -T | grep -E 'permitrootlogin|passwordauthentication'               # no / no
```

Every renewal config in `/etc/letsencrypt/renewal/` should say `authenticator = webroot`,
`key_type = ecdsa`, the ACME v2 production `server`, and the `reload-nginx.sh` hook. A cert issued
outside `certs.sh` may also carry `installer = nginx`; that is harmless (renewal still uses the
webroot, and the installer only reloads nginx afterwards).

## Rollback

- nginx: each live deploy first snapshots `/etc/nginx` to `/var/backups/covenant/nginx-<ts>.tar.gz`;
  `tar -C / -xzf <that>` then `nginx -t && systemctl reload nginx`.
- oauth2-proxy: `systemctl disable --now oauth2-proxy` takes the telemetry site down to
  500s on auth_request (no data leaks); disable `sites-enabled/50-telemetry` to remove it.
  The digest instance is the same: `systemctl disable --now oauth2-proxy-digest` and remove
  `sites-enabled/60-digest` (whether it points at the full site or the `60-digest-acme` stub), then clear `SPARK_DIGEST_HOST` so later deploys skip it. Full removal
  (files, secrets dir, cert): [walter/digest/README.md#rollback](../walter/digest/README.md#rollback).
  The traces instance likewise: `oauth2-proxy-traces`, `sites-enabled/70-traces`, `SPARK_TRACES_HOST`.
  The web harness likewise: `oauth2-proxy-harness`, `sites-enabled/80-harness`, `SPARK_HARNESS_HOST`
  ([runbook](../docs/runbooks/harness-deploy.md#rollback)).
  WISP likewise: `oauth2-proxy-wisp`, `sites-enabled/90-wisp`, `SPARK_WISP_HOST`
  ([runbook](../docs/runbooks/wisp-deploy.md#rollback)).
- WireGuard / fail2ban / ufw: previous files are not kept by deploy.sh; they are small and fully
  described by this directory, so re-render from a known-good commit.

## Local test (no host needed)

```
DESTDIR=/tmp/covenant-stage covenant/deploy.sh --env /path/to/test-site.env
```
(a covenant slice of it stages the same files: `bin/deck env slice covenant --site-env
/path/to/test-site.env -o /tmp/covenant.env`, then `--env /tmp/covenant.env`)
installs every rendered file under the prefix (staging-quality dummy secrets, oauth2-proxy
downloaded and checksum-verified) and only prints the host commands. `--dry-run` shows unified
diffs against an existing tree (never for `wg0.conf`, which holds the private key).
