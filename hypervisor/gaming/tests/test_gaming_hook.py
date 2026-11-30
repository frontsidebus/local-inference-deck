"""The linux-gaming qemu hook's allow-list and gaming-setup's disks_of, run straight out of gaming-setup.sh.

The allow-list is the Python program the hook embeds. It also checks things outside the XML (the gaming-nat
network file, other VMs' cgroups) that don't exist on a CI runner; those add their own reasons, so the tests
look for the disk reasons by text instead of the exit status.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parents[1] / "gaming-setup.sh"
SRC = SETUP.read_text()

m = re.search(r"out=\$\(python3 -I -c '\n(.*?)\n' \"\$\{2%%/\*\}\"\)", SRC, re.S)
assert m, "allow-list program not found in gaming-setup.sh"
ALLOW = m.group(1)

VMS = "/data/vms"
DISK_FILE = f"""<disk type='file' device='disk'><driver name='qemu' type='raw'/>
  <source file='{VMS}/linux-gaming.raw'/><target dev='vda' bus='virtio'/></disk>"""


def block_disk(dev, raw=True):
    return f"""<disk type='block' device='disk'><driver name='qemu' type='{"raw" if raw else "qcow2"}'/>
  <source dev='{dev}'/><target dev='vdb' bus='virtio'/></disk>"""


def domain(*disks):
    return f"""<domain type='kvm'><name>linux-gaming</name>
  <os><type>hvm</type><loader>/usr/share/OVMF/OVMF_CODE_4M.fd</loader></os>
  <devices><emulator>/usr/bin/qemu-system-x86_64</emulator>{"".join(disks)}</devices></domain>"""


def reasons(xml, data_disk=""):
    env = dict(os.environ, VMS_DIR=VMS, GPU_PCI="0000:03:00.0 0000:03:00.1", HOST_CPUS="8-15,24-31",
               DATA_DISK=data_disk)
    r = subprocess.run(["python3", "-I", "-c", ALLOW, "prepare"], input=xml, env=env, capture_output=True,
                       text=True, timeout=30)
    return r.stderr


def mounted_bases():
    out = set()
    for f in ("/proc/self/mounts", "/proc/swaps"):
        for line in Path(f).read_text().splitlines():
            src = line.split()[0] if line.strip() else ""
            if src.startswith("/dev/"):
                out.add(os.path.basename(os.path.realpath(src)))
    return out


def free_whole_disk():
    """A /sys/block entry with a /dev node, nothing mounted from it or its partitions, and no holders."""
    used = mounted_bases()
    for base in sorted(os.listdir("/sys/block")):
        parts = {base} | {p for p in os.listdir(f"/sys/block/{base}") if p.startswith(base)}
        if parts & used or not os.path.exists(f"/dev/{base}"):
            continue
        if os.listdir(f"/sys/block/{base}/holders"):
            continue
        return base
    return None


def test_stray_block_device_is_refused():
    err = reasons(domain(DISK_FILE, block_disk("/dev/disk/by-id/some-other-disk")),
                  data_disk="/dev/disk/by-id/the-data-disk")
    assert "only GAMING_DATA_DISK may be a block device" in err


def test_no_block_device_allowed_without_data_disk():
    err = reasons(domain(DISK_FILE, block_disk("/dev/disk/by-id/the-data-disk")), data_disk="")
    assert "only GAMING_DATA_DISK may be a block device" in err


def test_file_disk_outside_vms_dir_still_refused():
    err = reasons(domain(DISK_FILE.replace(VMS, "/home")), data_disk="")
    assert "outside" in err


def test_missing_data_disk_is_refused():
    dev = "/dev/disk/by-id/does-not-exist-on-this-machine"
    err = reasons(domain(DISK_FILE, block_disk(dev)), data_disk=dev)
    assert "is not a whole disk" in err


def test_data_disk_must_be_raw(tmp_path):
    base = free_whole_disk()
    if base is None:
        pytest.skip("no unused whole disk on this machine")
    link = tmp_path / "by-id-data-disk"
    link.symlink_to(f"/dev/{base}")
    err = reasons(domain(DISK_FILE, block_disk(str(link), raw=False)), data_disk=str(link))
    assert "is not raw" in err


def test_unused_data_disk_is_accepted(tmp_path):
    base = free_whole_disk()
    if base is None:
        pytest.skip("no unused whole disk on this machine")
    link = tmp_path / "by-id-data-disk"
    link.symlink_to(f"/dev/{base}")
    err = reasons(domain(DISK_FILE, block_disk(str(link))), data_disk=str(link))
    assert "data disk" not in err and "block disk" not in err, err


def test_mounted_data_disk_is_refused(tmp_path):
    used = sorted(b for b in mounted_bases() if os.path.isdir(f"/sys/block/{b}"))
    # a partition is mounted: find its whole disk
    whole = None
    for base in sorted(os.listdir("/sys/block")):
        parts = {base} | {p for p in os.listdir(f"/sys/block/{base}") if p.startswith(base)}
        if parts & mounted_bases() and os.path.exists(f"/dev/{base}"):
            whole = base
            break
    if whole is None and not used:
        pytest.skip("no mounted block device on this machine")
    link = tmp_path / "by-id-system-disk"
    link.symlink_to(f"/dev/{whole or used[0]}")
    err = reasons(domain(DISK_FILE, block_disk(str(link))), data_disk=str(link))
    assert "is mounted or used as swap on the host" in err


def disks_of(xml):
    fn = re.search(r"^disks_of\(\) \{\n.*?^\}\n", SRC, re.S | re.M).group(0)
    r = subprocess.run(["bash", "-c", fn + "disks_of"], input=xml, capture_output=True, text=True, timeout=30,
                       check=True)
    return r.stdout.strip().splitlines()


def test_disks_of_lists_disks_and_skips_cdroms():
    cdrom = "<disk type='file' device='cdrom'><source file='/data/vms/x.iso'/></disk>"
    assert disks_of(domain(block_disk("/dev/disk/by-id/d"), DISK_FILE, cdrom)) == [
        "block /dev/disk/by-id/d", f"file {VMS}/linux-gaming.raw"]


def test_disks_of_changes_when_the_data_disk_is_added():
    assert disks_of(domain(DISK_FILE)) != disks_of(domain(DISK_FILE, block_disk("/dev/disk/by-id/d")))


def test_template_attaches_data_disk_to_setup_and_final_only():
    # the datadisk block is built in the non-install branch and placed after the system disk
    tmpl = SRC[SRC.index("write_vm_xml() {"):]
    assert "<source dev='$DATA_DISK'/>" in tmpl and "discard='unmap'" in tmpl
    install_branch = tmpl[tmpl.index("if [[ $mode == install ]]; then"):tmpl.index("    else\n        mem=24")]
    assert "datadisk=" not in install_branch
    assert re.search(r"<boot order='1'/>\n    </disk>\n\$datadisk\n", tmpl)


def test_site_value_validation():
    # gaming-setup refuses partitions and anything outside /dev/disk/by-id
    rx = re.search(r"\[\[ -z \$DATA_DISK \|\| \( \$DATA_DISK =~ (\S+) && ! \$DATA_DISK =~ (\S+) \) \]\]", SRC)
    assert rx
    ok, part = re.compile(rx.group(1)), re.compile(rx.group(2))
    good = "/dev/disk/by-id/nvme-VENDOR_MODEL_EXAMPLE"
    assert ok.search(good) and not part.search(good)
    assert part.search(good + "-part1")
    assert not ok.search("/dev/nvme9n1") and not ok.search("/dev/disk/by-id/../../nvme9n1 x")


# --- the guest's VPN exit (GAMING_VPN_CONF): vpn_conf, the guard's VPN variant, the network hook -----------
KEY_A, KEY_B, KEY_C = ("A" * 43 + "=", "B" * 43 + "=", "C" * 43 + "=")   # key-shaped placeholders, not keys
VPN_ENV = ("NET=gaming-nat BR=virbr-gaming SUBNET=192.168.150 WG_IF=wg-gaming VPN_TABLE=51888 VPN_PRIO=5188 "
           "WG_UNIT=wg-quick@wg-gaming.service VPN_STATUS=/run/gaming-vpn.status\n")


def bash_fn(name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", SRC, re.S | re.M).group(0)


def provider_conf(tmp_path, iface="", peer="", dns="DNS = 10.64.0.1, fc00::1", allowed="0.0.0.0/0, ::/0",
                  endpoint="198.51.100.2:51820"):
    f = tmp_path / "provider.conf"
    f.write_text(f"""[Interface]
PrivateKey = {KEY_A}
Address = 10.66.0.2/32, fc00:bbbb::2/128
{dns}
{iface}
[Peer]
PublicKey = {KEY_B}   # comment
AllowedIPs = {allowed}
Endpoint = {endpoint}
{peer}
""")
    return f


def vpn_conf(mode, path):
    return subprocess.run(["bash", "-c", VPN_ENV + bash_fn("vpn_conf") + 'vpn_conf "$1" "$2"', "-", mode, str(path)],
                          capture_output=True, text=True, timeout=30)


def guard(dns="", mtu=""):
    r = subprocess.run(["bash", "-c", VPN_ENV + f"VPN_DNS={dns} VPN_MTU={mtu}\n" + bash_fn("write_guard_nft")
                        + "write_guard_nft /dev/stdout"], capture_output=True, text=True, timeout=30, check=True)
    return r.stdout


def test_vpn_conf_meta_takes_the_first_ipv4_resolver():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        r = vpn_conf("meta", provider_conf(Path(d), iface="PostUp = touch /x\nTable = auto"))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["10.64.0.1", "1420", "198.51.100.2:51820", "postup,table"]


def test_vpn_conf_render_carries_only_allow_listed_fields(tmp_path):
    src = provider_conf(tmp_path, iface="PostUp = touch /x\nPreDown = rm -rf /\nTable = auto\nMTU = 1380\nFwMark = 7",
                        peer=f"PresharedKey = {KEY_C}")
    out = vpn_conf("render", src).stdout
    assert "touch" not in out and "rm -rf" not in out and "FwMark" not in out and "fc00" not in out
    assert "\nDNS" not in out                      # wg-quick must never set the host's resolver
    assert "Table = off" in out and "MTU = 1380" in out
    assert "AllowedIPs = 0.0.0.0/0\n" in out and "Address = 10.66.0.2/32\n" in out
    assert f"PrivateKey = {KEY_A}" in out and f"PublicKey = {KEY_B}" in out and f"PresharedKey = {KEY_C}" in out
    # only the gaming bridge looks the tunnel's table up; the rule goes away with the tunnel
    assert "PostUp = ip -4 route replace default dev %i table 51888" in out
    assert "PostUp = ip -4 rule add iif virbr-gaming lookup 51888 priority 5188" in out
    assert "PreDown = ip -4 rule del iif virbr-gaming lookup 51888 priority 5188" in out
    # every executable line is one this script wrote
    hooks = [l for l in out.splitlines() if re.match(r"(Pre|Post)(Up|Down)", l)]
    assert len(hooks) == 5 and all(re.match(r"(PostUp|PreDown) = (ip -4 |sysctl -qw net\.ipv4\.conf\.%i\.)", l) for l in hooks)


@pytest.mark.parametrize("kw, reason", [
    (dict(dns=""), "needs a 'DNS = <IPv4>' line"),
    (dict(dns="DNS = fc00::1"), "needs a 'DNS = <IPv4>' line"),
    (dict(allowed="10.0.0.0/8"), "must contain 0.0.0.0/0"),
    (dict(endpoint="198.51.100.2:51820; touch /x"), "Endpoint must be host:port"),
    (dict(endpoint="$(id):51820"), "Endpoint must be host:port"),
    (dict(iface="MTU = 9000"), "MTU must be 1280-1500"),
    (dict(peer="[Peer]\nPublicKey = " + KEY_C), "exactly one [Peer]"),
    (dict(peer="[Hook]\nx = y"), "unknown section"),
])
def test_vpn_conf_refuses(tmp_path, kw, reason):
    for mode in ("meta", "render"):
        r = vpn_conf(mode, provider_conf(tmp_path, **kw))
        assert r.returncode != 0 and reason in r.stderr and r.stdout == ""


def test_vpn_conf_refuses_a_bad_key_without_printing_it(tmp_path):
    f = provider_conf(tmp_path)
    f.write_text(f.read_text().replace(KEY_A, "not-a-key $(id)"))
    r = vpn_conf("render", f)
    assert r.returncode != 0 and "PrivateKey is missing or not a WireGuard key" in r.stderr
    assert "not-a-key" not in r.stderr + r.stdout


def test_plain_guard_is_unchanged_without_vpn():
    g = guard()
    assert "wg-gaming" not in g and "dnat" not in g and "masquerade" not in g
    assert 'iifname "virbr-gaming" ip daddr 192.168.150.1 udp dport 53 accept' in g
    assert g.rstrip().endswith("}") and g.count("{") == g.count("}")


def test_vpn_guard_has_the_kill_switch_before_any_accept():
    g = guard(dns="10.64.0.1", mtu="1420")
    fwd = g[g.index("chain forward"):g.index("chain dns")]
    rules = [l.strip() for l in fwd.splitlines() if l.strip().startswith(("iifname", "oifname"))]
    assert rules[0].startswith('iifname "virbr-gaming" oifname != "wg-gaming" counter drop')
    # the only accept is the VPN's resolver on port 53; private ranges stay dropped after it
    accepts = [r for r in rules if " accept" in r]
    assert len(accepts) == 1 and "ip daddr 10.64.0.1" in accepts[0] and "th dport 53" in accepts[0]
    assert rules.index(accepts[0]) < next(i for i, r in enumerate(rules) if "@nonpublic4" in r)
    assert "maxseg size set 1380" in fwd                                   # MTU 1420 - 40
    # all of the guest's DNS goes to the VPN's resolver, and the host's dnsmasq no longer answers it
    assert 'iifname "virbr-gaming" meta l4proto { tcp, udp } th dport 53 counter dnat ip to 10.64.0.1' in g
    assert "udp dport 53 accept" not in g and "tcp dport 53 accept" not in g
    # nothing from the tunnel's far side reaches the host
    inp = g[g.index("chain input"):g.index("chain forward")]
    assert 'iifname "wg-gaming" counter drop' in inp
    assert g.count("{") == g.count("}")


def test_vpn_hook_acts_on_gaming_nat_only(tmp_path):
    hook = tmp_path / "hook"
    subprocess.run(["bash", "-c", VPN_ENV + bash_fn("write_vpn_hook") + 'write_vpn_hook "$1"', "-", str(hook)], check=True)
    subprocess.run(["sh", "-n", str(hook)], check=True)
    # a stub systemctl records any call: other networks and other operations must not reach it
    stub = tmp_path / "bin"; stub.mkdir()
    (stub / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >>{tmp_path}/calls\n"); (stub / "systemctl").chmod(0o755)
    env = dict(os.environ, PATH=f"{stub}:{os.environ['PATH']}")
    for args in (["default", "start", "begin"], ["walter-net", "stopped", "end"], ["gaming-nat", "started", "begin"],
                 ["gaming-nat", "port-created", "begin"]):
        assert subprocess.run(["sh", str(hook), *args, "-"], env=env, stdin=subprocess.DEVNULL).returncode == 0
    assert not (tmp_path / "calls").exists()
    text = hook.read_text()
    assert "oifname != \"wg-gaming\"" in text and text.index("nft list table") < text.index("systemctl start")


def test_vpn_site_value_validation():
    rx = re.search(r"\[\[ -z \$VPN_SRC \|\| \( \$VPN_SRC =~ (\S+) && ", SRC)
    assert rx
    ok = re.compile(rx.group(1))
    assert ok.search("/etc/wireguard/gaming-exit.conf")
    assert not ok.search("relative.conf") and not ok.search("/etc/wireguard/x.conf; id") and not ok.search("/etc/a b")


# --- the exit's allow list (GAMING_VPN_ALLOW_CONF): gaming-vpn-allow and its place in the hook --------------
ALLOW_SCRIPT = Path(__file__).resolve().parents[1] / "gaming-vpn-allow"


def allow_mod():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("gaming_vpn_allow", str(ALLOW_SCRIPT))
    spec = importlib.util.spec_from_loader("gaming_vpn_allow", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def allow_conf(tmp_path, **over):
    v = dict(region="us-east-1", group_id="sg-0123456789abcdef0", rule_id="sgr-0123456789abcdef0", port="51820",
             access_key_id="AKIDEXAMPLEEXAMPLE00", secret_access_key="x" * 40)
    v.update(over)
    f = tmp_path / "allow.conf"
    f.write_text("# comment\n" + "".join(f"{k}={val}\n" for k, val in v.items() if val is not None))
    return f


def test_allow_conf_is_read_as_data(tmp_path):
    m = allow_mod()
    assert m.read_conf(str(allow_conf(tmp_path)))["rule_id"] == "sgr-0123456789abcdef0"
    for over, field in ((dict(rule_id=None), "rule_id"), (dict(group_id="sg-1; id"), "group_id"),
                        (dict(region="us-east-1.evil.example"), "region"), (dict(secret_access_key="short"), "secret_access_key")):
        with pytest.raises(m.Refused) as e:
            m.read_conf(str(allow_conf(tmp_path, **over)))
        assert field in str(e.value) and "short" not in str(e.value)
    f = allow_conf(tmp_path)
    f.write_text(f.read_text() + "endpoint=https://evil.example\n")
    with pytest.raises(m.Refused):
        m.read_conf(str(f))


@pytest.mark.parametrize("text, ok", [("8.8.8.8\n", True), ("192.168.1.5", False), ("10.0.0.1", False),
                                      ("127.0.0.1", False), ("192.0.2.1", False), ("0.0.0.0", False),
                                      ("8.8.8.8/0", False), ("<html>", False), ("2001:db8::1", False)])
def test_allow_only_a_single_public_ipv4_address(text, ok):
    m = allow_mod()
    if ok:
        assert m.public_v4(text) == text.strip()
    else:
        with pytest.raises(m.Refused):
            m.public_v4(text)


def test_allow_request_changes_one_rule_to_one_address(tmp_path):
    import datetime
    from urllib.parse import parse_qs
    m = allow_mod()
    conf = m.read_conf(str(allow_conf(tmp_path)))
    q = parse_qs(m.request_body(conf, "198.51.100.7/32").decode())
    assert q["Action"] == ["ModifySecurityGroupRules"] and q["GroupId"] == ["sg-0123456789abcdef0"]
    assert q["SecurityGroupRule.1.SecurityGroupRuleId"] == ["sgr-0123456789abcdef0"]
    assert q["SecurityGroupRule.1.SecurityGroupRule.CidrIpv4"] == ["198.51.100.7/32"]
    assert q["SecurityGroupRule.1.SecurityGroupRule.IpProtocol"] == ["udp"]
    assert q["SecurityGroupRule.1.SecurityGroupRule.FromPort"] == q["SecurityGroupRule.1.SecurityGroupRule.ToPort"] == ["51820"]
    assert not any(k.startswith("SecurityGroupRule.2") for k in q)
    # the request goes to the region's EC2 endpoint and nowhere else; the secret is in no header
    host, h = m.signed_headers(conf, b"x", datetime.datetime(2026, 1, 2, 3, 4, 5))
    assert host == "ec2.us-east-1.amazonaws.com" and "x" * 40 not in str(h)
    assert re.fullmatch(r"AWS4-HMAC-SHA256 Credential=AKIDEXAMPLEEXAMPLE00/20260102/us-east-1/ec2/aws4_request, "
                        r"SignedHeaders=content-type;host;x-amz-date, Signature=[0-9a-f]{64}", h["Authorization"])
    assert m.CLOSED == "192.0.2.1/32"


def test_allow_usage_errors_touch_nothing(tmp_path):
    for args in ([], ["open"], ["--conf", "/nonexistent", "frobnicate"], ["--conf", "/nonexistent", "close", "extra"]):
        assert subprocess.run([str(ALLOW_SCRIPT), *args], capture_output=True, timeout=30).returncode == 2
    r = subprocess.run([str(ALLOW_SCRIPT), "--conf", "/nonexistent", "close"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "cannot read" in r.stderr
    r = subprocess.run([str(ALLOW_SCRIPT), "--conf", str(allow_conf(tmp_path)), "open", "10.1.2.3"], capture_output=True,
                       text=True, timeout=30)
    assert r.returncode == 1 and "not a public address" in r.stderr


def vpn_hook_text(tmp_path, allow_conf_path=""):
    hook = tmp_path / "hook"
    subprocess.run(["bash", "-c", VPN_ENV + f"ALLOW_UNIT=gaming-vpn-allow.service ALLOW_BIN=/usr/local/sbin/gaming-vpn-allow ALLOW_CONF={allow_conf_path}\n"
                    + bash_fn("write_vpn_hook") + 'write_vpn_hook "$1"', "-", str(hook)], check=True)
    subprocess.run(["sh", "-n", str(hook)], check=True)
    return hook.read_text()


def test_vpn_hook_opens_before_the_tunnel_and_closes_after_it(tmp_path):
    t = vpn_hook_text(tmp_path, "/etc/wireguard/gaming-exit-allow.conf")
    opened = t.index("systemctl restart gaming-vpn-allow.service")
    closed = t.index("systemctl stop gaming-vpn-allow.service")
    assert t.index("nft list table") < opened < t.index("systemctl start wg-quick@") \
        < t.index("systemctl stop wg-quick@") < closed
    # never run from the hook itself: libvirtd's AppArmor profile denies a hook the exec of /usr/local/sbin/*
    assert "/usr/local/" not in t and "--conf" not in t
    assert "gaming-vpn-allow" not in vpn_hook_text(tmp_path)          # without the key the hook never calls it


def test_allow_unit_opens_on_start_and_closes_on_stop():
    out = subprocess.run(["bash", "-c", "ALLOW_BIN=/usr/local/sbin/gaming-vpn-allow ALLOW_CONF=/etc/wireguard/a.conf\n"
                          + bash_fn("allow_unit_text") + "allow_unit_text"], check=True, capture_output=True,
                         text=True).stdout
    assert "ExecStart=/usr/local/sbin/gaming-vpn-allow --conf /etc/wireguard/a.conf open\n" in out
    assert "ExecStop=/usr/local/sbin/gaming-vpn-allow --conf /etc/wireguard/a.conf close\n" in out
    assert "Type=oneshot\nRemainAfterExit=yes\n" in out            # "started" = open, so stop runs ExecStop
    assert "[Install]" not in out                                   # on demand only, never at boot


def test_networkmanager_conf_unmanages_only_the_tunnel():
    fn = re.search(r"^nm_conf_text\(\) \{.*\}$", SRC, re.M).group(0)
    out = subprocess.run(["bash", "-c", "WG_IF=wg-gaming\n" + fn + "\nnm_conf_text"], check=True, capture_output=True,
                         text=True).stdout
    lines = [ln for ln in out.splitlines() if not ln.startswith("#")]
    # a [device] section of its own: an unmanaged-devices list here would replace the lists in other files
    assert lines == ["[device-gaming-vpn]", "match-device=interface-name:wg-gaming", "managed=0"]
    assert "unmanaged-devices" not in SRC.split("nm_conf_text() {")[1].split("\n")[0]
    # the file goes when GAMING_VPN_CONF is unset
    assert 'run rm -f "$WG_CONF" "$VPN_HOOK" "$VPN_STATUS" "$ALLOW_BIN" "$ALLOW_UNIT_FILE" "$NM_CONF"' in SRC
