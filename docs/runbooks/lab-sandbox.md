# Turn on the sandbox key (`LAB_SANDBOX`)

The `lab-sandbox` key is the one key whose lab requests keep function tools
([walter/README.md](../../walter/README.md), "The one exception"). It is for an eval harness that
runs every tool call in a sandbox without a network. This runbook turns it on, optionally adds a
lab model for the harness, and gets the key to the harness.

Everything under "On Walter" runs **on Walter, as root, from Walter's checkout**, which has its own
`site.env`. Never run `sudo walter/deploy.sh` on the workstation: it would converge the workstation
as if it were Walter.

## What it interrupts

| Step | Restarts | Effect |
|---|---|---|
| First deploy (new hook) | the gateway stack (LiteLLM, Postgres) | every request in flight fails: harness sessions, the judge, eval and gate runs |
| Deploy after `enable` (new llama-swap entry) | llama-swap reloads its config | loaded models restart; with `LAB_WEBUI` on, the Open WebUI stack is recreated too |

Pick a quiet window.

## 0. Before each deploy

On the workstation, no eval or gate run is live (both must print nothing):

```bash
pgrep -af 'evals/run\.py|evals/tools/gpu-guard\.sh'
for f in ~/src/deck/sec-evals/evals/results/_runs/*/*.pid; do
  [ -e "$f" ] && kill -0 "$(awk '{print $1; exit}' "$f")" 2>/dev/null && echo "LIVE $f"
done
```

On the hypervisor, `~/bin/gpu-mode status` shows AI mode (a `gpu1` lab model cannot load in game mode).

On Walter:

```bash
nvidia-smi --query-gpu=index,utilization.gpu --format=csv   # two GPUs, about 0 %
sudo spark-model-agent status                               # "running lab models: none"
```

`deploy.sh` stops part-way when a lab model is loaded and the llama-swap config changes. If it says
`not reachable`, that guard is skipped: find out why first.

## 1. On Walter: update the checkout and `site.env`

```bash
cd <walter's checkout>
git status --short                     # clean
git fetch origin && git merge --ff-only origin/main && git log -1 --oneline
cp -p site.env site.env.bak-$(date -u +%Y%m%dT%H%M%SZ)
```

Edit `site.env` in an editor:

- add the line `LAB_SANDBOX="1"` after the `LAB_WEBUI` line (there is no line to change; any
  non-empty value is on, `"0"` included);
- to pull a model from a new org, add its exact name inside the quotes of `LAB_HF_ORGS`, separated
  by a space.

Check without printing values:

```bash
grep -c '^LAB_SANDBOX="1"' site.env      # 1
grep -c '^LAB_SANDBOX' site.env          # 1
grep -c '^LAB_HF_ORGS=' site.env         # 1
stat -c %a site.env                      # 600
```

## 2. On Walter: deploy

```bash
sudo walter/deploy.sh --dry-run
```

Read every line. Expect, and nothing unrelated beside them:

- `new /srv/gateway/hooks/spark_hooks.py` and `new /srv/gateway/provision-keys.py`;
- `force-recreate: yes (changed in this run: ...spark_hooks.py...)` for the gateway;
- `lab-sandbox key: LAB_SANDBOX is ON`;
- `would create harness key lab-sandbox (..., lab, lab_tools) unless the alias exists` and
  `missing lab-sandbox: no key with this alias in LiteLLM (would be created)`.

Stop if it prints `would update lab-sandbox`, `ok lab-sandbox` or `WARN lab-sandbox`: a key with
that alias already exists in LiteLLM and is not Walter's. Delete or rename it in the LiteLLM UI
first. provision-keys does not give such a key the lab flags.

```bash
sudo walter/deploy.sh
sudo test -s /srv/gateway/keys/lab-sandbox.key && echo present
```

**Always check that the running gateway has the new hook.** A deploy that stopped part-way and was
re-run installs the file but may not recreate the container, and the old hook strips every tool:

```bash
sudo sha256sum /srv/gateway/hooks/spark_hooks.py
sudo docker compose -f /srv/gateway/compose.yaml exec -T litellm \
  python3 -c "import hashlib;print(hashlib.sha256(open('/app/spark_hooks.py','rb').read()).hexdigest())"
```

If the two differ: `sudo docker compose -f /srv/gateway/compose.yaml up -d --force-recreate --no-deps litellm`,
then compare again.

## 3. Optional: a lab model for the harness

The key reaches lab models only, so a base model that is compared with a lab model has to be a lab
model too (class `base`). From the workstation
([walter/models/README.md](../../walter/models/README.md)):

```bash
clients/bin/spark-model status                      # "orgs" lists the org
clients/bin/spark-model ls                          # the files are not already registered under another id
clients/bin/spark-model pull <org/repo> --id <id> --placement gpu0|gpu1|both --class base [--image ...]
```

The first run prints the plan and writes nothing. Stop on any refusal or on "the same files are
already registered". Then repeat with `--yes`, and:

```bash
clients/bin/spark-model enable <id>
clients/bin/spark-model render                      # the diff the next deploy installs
```

Give the pair the same `--placement`, `--image` and `--ctx`, and after the deploy compare the two
entries: their llama-server commands should differ in the `-m` path only.

Repeat step 0, then on Walter `sudo walter/deploy.sh --dry-run` and `sudo walter/deploy.sh`.
`sudo spark-model-agent status` must then say the config is in sync.

## 4. Get the key to the harness, and nowhere else

**Preferred: no key file at all.** [walter/sandbox-key](../../walter/sandbox-key/README.md) puts the
key in AWS Secrets Manager: Walter pushes it, the harness fetches it for each run with a role that
needs MFA, and a kill switch outside the stack disables the key within about a minute. With it,
skip the copy below.

Holding the key is the whole control. A file the operator's user can read is readable by every
interactive agent that runs as that user, and those run their tools on the operator's machine.
Prefer a separate Unix account that only the eval harness runs as; never put the key in a repo
checkout.

```bash
install -d -m 700 <dest dir>
( umask 077; ssh ${BACKEND_SSH_USER}@${BACKEND_LAN_IP} "sudo cat /srv/gateway/keys/lab-sandbox.key" > <dest dir>/lab-sandbox.key )
test -s <dest dir>/lab-sandbox.key && wc -c < <dest dir>/lab-sandbox.key
```

If sudo asks for a password, do not add `ssh -t` (the prompt would land in the file). On Walter:
`sudo install -m 0600 -o "$USER" -g "$USER" /srv/gateway/keys/lab-sandbox.key ~/lab-sandbox.key`,
copy it with `scp -p` under `umask 077`, then `rm ~/lab-sandbox.key` on Walter.

## 5. Verify

With the sandbox key, one request to a lab model with a function tool returns a tool call. With any
other lab key, the same request returns text and the gateway log has
`removed tools from a lab request`. The gateway log line for the sandbox key is
`lab request keeps its function tools for sandbox key alias 'lab-sandbox'`.

## Turn it off

Remove the value (`LAB_SANDBOX=""`), deploy. provision-keys prints `LAB_SANDBOX is off` and
`lab true -> false; lab_tools true -> false` for the key, which then reaches nothing. Delete the
copies of the key file.
