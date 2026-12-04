# Sandbox key in AWS Secrets Manager, with a kill switch

Optional. On when `SANDBOX_KEY_SECRET` is set in site.env. It needs the `lab-sandbox` key
(`LAB_SANDBOX`, [docs/runbooks/lab-sandbox.md](../../docs/runbooks/lab-sandbox.md)).

What it gives:

- **The eval harness fetches the key for each run** from one secret, with a role that needs MFA. No
  key file on the workstation.
- **Walter pushes the key** to that secret whenever it changes, so a rotated key reaches the harness
  on its next run.
- **A kill switch outside the stack.** One SSM parameter. Set it to anything but `true` (console,
  CLI, phone) and Walter takes the lab flags off the key within about a minute. The key then
  reaches nothing, including for someone who already has a copy.

| piece | where |
|---|---|
| secret | `SANDBOX_KEY_SECRET` (default name `spark/lab-sandbox-key`), region `SANDBOX_KEY_REGION` |
| kill switch | SSM parameter `SANDBOX_KEY_FLAG` (default `/spark/lab-sandbox/enabled`): `true` = enabled |
| Walter's identity | IAM user `spark-sandbox-key-walter`: its only permission is to assume the writer role |
| writer role | `spark-sandbox-key-writer`: `PutSecretValue` on the secret, `GetParameter` on the switch. It cannot read the secret |
| reader role | `spark-sandbox-key-reader`: `GetSecretValue` on the secret; assumable only with MFA, at most an hour old |
| on Walter | `/usr/local/sbin/spark-sandbox-key.py`, `spark-sandbox-key.{service,timer}` (every minute), `/etc/spark-sandbox-key/aws.env` (root 0600, dir 0700), state in `/var/lib/spark-sandbox-key/` |
| marker | `/srv/gateway/keys/lab-sandbox.disabled`: while it exists, provision-keys treats the sandbox key as off, on every deploy too |

## What the switch does and does not do

- Disabling takes effect on Walter's next run (at most a minute) plus the time LiteLLM keeps a key in
  its own cache. Check with the request in "Verify".
- **It fails closed.** When Walter cannot read the parameter (no network, AWS down, credentials
  gone), it keeps the last value for 15 minutes, then disables the key until a read succeeds. Before
  the first successful read the key is disabled. An eval that runs through a longer outage stops.
- Removing someone's access to the *secret* only stops new fetches. The *switch* is what stops a key
  that was already fetched.
- Whoever can write the parameter can turn the key back on. Keep that to the account's admins.

## 1. AWS (one time, from an admin workstation)

```bash
cd walter/sandbox-key/terraform
cp terraform.tfvars.example terraform.tfvars     # optional: region, reader_principals
terraform init && terraform plan                 # 8 to add: 1 secret, 1 parameter, 1 user, 2 roles, 3 policies
terraform apply
```

The state holds no secret (the key's value never passes through Terraform), but it holds the account
id: it is gitignored. Keep a copy.

Walter's access key is made with the CLI, so it is in no state file, and goes straight to Walter:

```bash
WALTER=${BACKEND_SSH_USER}@${BACKEND_LAN_IP}
ssh "$WALTER" 'sudo install -d -m 0700 -o root -g root /etc/spark-sandbox-key'
{ aws iam create-access-key --user-name "$(terraform output -raw walter_user)" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text |
    awk '{print "AWS_ACCESS_KEY_ID=" $1 "\nAWS_SECRET_ACCESS_KEY=" $2}'
  echo "SANDBOX_KEY_ROLE_ARN=$(terraform output -raw writer_role_arn)"
} | ssh "$WALTER" 'sudo install -m 0600 -o root -g root /dev/stdin /etc/spark-sandbox-key/aws.env'
```

If sudo on Walter asks for a password, run the two `sudo install` commands in an interactive session
there instead and paste nothing into a logged terminal.

## 2. Walter

In Walter's `site.env` (back it up first, as for any edit): `SANDBOX_KEY_SECRET` = the
`secret_name` output; `SANDBOX_KEY_FLAG` and `SANDBOX_KEY_REGION` if they differ from the defaults.
Then `sudo walter/deploy.sh --dry-run`, `sudo walter/deploy.sh`. It installs the script and units and
starts the timer. Nothing else restarts for this change.

```bash
sudo systemctl start spark-sandbox-key.service; journalctl -u spark-sandbox-key -n 5 --no-pager
```

Expect `lab-sandbox key is now enabled` and `pushed the current key to the secret` on the first
run, then silence while nothing changes.

## 3. The eval harness

A profile in `~/.aws/config` on the machine that runs the harness (`reader_role_arn` output; the MFA
device of the identity that signs in):

```
[profile spark-sandbox]
role_arn = <reader_role_arn>
source_profile = default
mfa_serial = arn:aws:iam::<account>:mfa/<device>
region = us-east-1
```

The harness then runs with `AWS_PROFILE=spark-sandbox` and the secret's name; the CLI asks for the
MFA code. The key lives in that process's environment only.

## Kill switch

```bash
aws ssm put-parameter --name /spark/lab-sandbox/enabled --type String --overwrite --value false   # off
aws ssm put-parameter --name /spark/lab-sandbox/enabled --type String --overwrite --value true    # on again
```

Or edit the parameter in the console (Systems Manager, Parameter Store). On Walter the journal says
`lab-sandbox key is now DISABLED (kill switch: ...)`, and `sudo /srv/gateway/provision-keys.py --dry-run`
prints `on, but the key is DISABLED by the kill switch`.

## Rotate

Rotate `lab-sandbox` as any key ([rotate-secrets.md](../../docs/runbooks/rotate-secrets.md)). The next
timer run pushes the new key. Walter's AWS access key: `aws iam create-access-key` as in section 1,
then `aws iam delete-access-key` for the old id.

## Verify

- `aws secretsmanager describe-secret --secret-id <name> --query LastChangedDate` moves after a rotation.
- With the switch off, a lab request with the sandbox key gets 403 (`needs a lab-enabled key`).
- `sudo cat /var/lib/spark-sandbox-key/state.json` holds a flag, two timestamps and a hash of the
  key, never the key.

## Turn it off

`SANDBOX_KEY_SECRET=""` and deploy: the timer is disabled and the switch is no longer watched. A
marker that exists stays (remove `/srv/gateway/keys/lab-sandbox.disabled` and run
`sudo /srv/gateway/provision-keys.py` to lift it). `terraform destroy` removes the AWS side; delete
Walter's access key first.
