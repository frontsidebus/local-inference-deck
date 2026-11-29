# vpn-exit: your own exit for the gaming VM's VPN

Terraform for one small AWS instance that does nothing but WireGuard and NAT: the far end of the tunnel described in [VPN exit](../README.md#vpn-exit-hide-the-hosts-address-optional). Game servers, peers and mod sites see this instance's Elastic IP instead of your home address.

Read [What it hides, and what it doesn't](../README.md#what-it-hides-and-what-it-doesnt) first. The address is yours alone and the AWS account is billed to you: this hides your home address and ISP from the services the guest talks to, not your identity from AWS. A commercial WireGuard VPN is a drop-in replacement later (only the file in `GAMING_VPN_CONF` changes).

## What it creates

| Resource | Notes |
|---|---|
| `aws_instance.exit` | Ubuntu 24.04 arm64, `t4g.small` by default, in the default VPC. No SSH, no key pair, no IAM role; IMDSv2 only; standard CPU credits; encrypted 8 GiB root disk |
| `aws_security_group.exit` | in: the WireGuard UDP port from `client_cidrs` (default: anywhere). Nothing else |
| `aws_eip.exit` (+ association) | the tunnel's endpoint. It survives a replacement of the instance |

**On the instance** ([user-data.sh.tftpl](user-data.sh.tftpl), run once at first boot):
- WireGuard `wg0` with one peer, the hypervisor. The server's private key is made on the instance and never leaves it; nothing secret is in the user data or the Terraform state.
- nftables: input is dropped except WireGuard; only the one peer is forwarded, only to public addresses (never the instance metadata service or the VPC), masqueraded as the instance.
- `unattended-upgrades` with an automatic reboot at `reboot_time` (UTC) when an update needs one. A reboot drops the tunnel for about a minute.
- WireGuard keeps no connection log, and nothing else on the instance logs the guest's traffic.

There is no way to log in. To change something, change the code and apply: the instance is replaced.

## Cost

- The instance and its public IPv4 address: roughly 16 USD a month in `us-east-1` with the defaults (`t4g.micro` or `t4g.nano` is less).
- **Data transfer out is billed per GB** beyond the account's monthly free allowance (100 GB at the time of writing). Everything the guest uploads counts, and so does everything it **downloads**, because the instance sends it on to you: a 100 GB game download through the tunnel is 100 GB of transfer out. For a big download, see [Large downloads](#large-downloads).
- The instance type's baseline bandwidth caps sustained throughput (`variables.tf`).

## Deploy

On the hypervisor, as the operator, with AWS credentials and Terraform 1.9 or newer:

```bash
cd hypervisor/gaming/vpn-exit
# 1. the client's key (stays on the hypervisor) and its public half
./client-conf.sh key ~/.config/deck/gaming-exit.key          # prints the public key
# 2. variables (gitignored)
cp terraform.tfvars.example terraform.tfvars                 # set region and client_public_key
# 3. create it
terraform init && terraform plan && terraform apply
# 4. the server's public key, a minute or two later (the output is the command to run)
terraform output -raw server_public_key_command | sh         # WG_EXIT_PUBLIC_KEY=...
# 5. the client config for GAMING_VPN_CONF
./client-conf.sh conf ~/.config/deck/gaming-exit.key "$(terraform output -raw endpoint)" <server public key> ~/.config/deck/gaming-exit.conf
sudo install -d -m 700 /etc/wireguard
sudo install -o root -g root -m 600 ~/.config/deck/gaming-exit.conf /etc/wireguard/gaming-exit.conf
shred -u ~/.config/deck/gaming-exit.conf
```

Then continue with [Setup](../README.md#setup), step 2 (`GAMING_VPN_CONF=/etc/wireguard/gaming-exit.conf`, `gaming-setup.sh --apply guard vpn`). Its `vpn` step proves the tunnel with a handshake.

`client-conf.sh` puts `DNS = 9.9.9.9` in the config: the guest's DNS goes through the tunnel to that resolver, which sees the exit's address. Set `VPN_EXIT_DNS` to use another.

## Files and secrets

| Name | Path | Mode | Notes |
|---|---|---|---|
| the client's private key | `~/.config/deck/gaming-exit.key` | 0600 | made by `client-conf.sh key`; keep it to rebuild the config after the instance is replaced |
| the client config (same key) | `/etc/wireguard/gaming-exit.conf` | root 0600 | what `GAMING_VPN_CONF` names |
| the server's private key | `/etc/wireguard/server.key` on the instance | root 0600 | never leaves the instance; a replaced instance makes a new one |
| `terraform.tfvars`, `terraform.tfstate` | this directory | gitignored | no secret, but the account id and the exit's address: never commit them. The state is local: keep a copy |

## Change, rotate, replace

- **A new address** (the old one got flagged or blocked): `terraform apply -replace=aws_eip.exit`, then steps 5 onwards with the new endpoint, then `sudo ./gaming-setup.sh --apply guard vpn`.
- **A new instance or new keys:** `terraform apply -replace=aws_instance.exit` (after `./client-conf.sh key` on a new key file and a new `client_public_key`, to rotate the client's key too). The server's key is new: repeat steps 4 onwards.
- **Another region:** change `region`. Everything is recreated, with a new address.

## Large downloads

To keep a big game download off the transfer bill, take the VPN off for it: remove `GAMING_VPN_CONF` from site.env and run `sudo ./gaming-setup.sh --apply vpn guard` (see [Undo](../README.md#undo)), download, then set the key and apply `guard vpn` again. During that time the guest uses your home address: do it only for downloads you don't mind being tied to it (a Steam download on your own account already is).

## Destroy

`terraform destroy`, after removing `GAMING_VPN_CONF` as in [Undo](../README.md#undo). Then delete `~/.config/deck/gaming-exit.key` and `/etc/wireguard/gaming-exit.conf`.
