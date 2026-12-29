"""C2: the edge <-> backend port set is the same on both sides (no template edits, render only).

Covenant's nginx sites proxy to ${BACKEND_WG_IP}:<port>; Walter publishes/binds those ports on
BACKEND_WG_IP (compose), lets only the edge reach them (docker-user-rules.sh PORTS, and the ufw
rules for the host-network apps), and walter/deploy.sh pins DIGEST_PORT to 3300, TRACES_CONSOLE_PORT to 3400, TRACES_PORT to 7280,
HARNESS_PORT to 3500 and WISP_PORT to 3600. The ports
are fixed invariants: WebUI 3000, Pocket-ID 1411, LiteLLM 4000, telemetry 3200, digest 3300, traces 7280, the traces
console 3400, the web harness 3500, WISP 3600, read from
the C2 contract
contracts/edge.yaml (the trusted proxy, OIDC and header parts of C2 are in contracts/tests/test_c2_edge.py).

Everything is rendered with scripts/render.sh and site.env.example (digest, traces, the web harness and WISP turned on
with fake example hosts, as in test_deploy.env_on). Run:
    python3 -m pytest walter/tests -q -p no:cacheprovider
"""
import re
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml", reason="PyYAML (python3-yaml) reads contracts/edge.yaml")

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "site.env.example"
RENDER = REPO / "scripts" / "render.sh"

# The invariants come from the C2 contract (contracts/edge.yaml); this test checks the rendered files against it.
EDGE = yaml.safe_load((REPO / "contracts" / "edge.yaml").read_text())
INVARIANT = {k: v["port"] for k, v in EDGE["ports"].items()}
EDGE_PORTS = set(INVARIANT.values())
# telemetry, digest, traces, the web harness and WISP bind BACKEND_WG_IP themselves (ufw-gated); the others are published by compose
HOST_NETWORK = {v["port"] for v in EDGE["ports"].values() if v["backend"] == "host-network"}
# covenant site -> the backend port it must proxy to
SITE_PORT = {v["edge_site"]: v["port"] for v in EDGE["ports"].values()}
# walter stacks that serve the edge
# backend ports the edge must not be able to reach
NOT_PROXIED = {k: v["port"] for k, v in EDGE["not_proxied"].items()}
EDGE_STACKS = tuple(dict.fromkeys(v["stack"] for v in EDGE["ports"].values()))


def test_contract_pins_the_known_invariants():
    """A port change is a C2 major version: edge.yaml and this list change together, on purpose."""
    assert EDGE["contract"] == "edge" and EDGE["contract_version"].startswith("2.")
    assert INVARIANT == {"WEBUI_PORT": 3000, "POCKETID_PORT": 1411, "LITELLM_PORT": 4000,
                         "TELEMETRY_PORT": 3200, "DIGEST_PORT": 3300, "TRACES_CONSOLE_PORT": 3400,
                         "HARNESS_PORT": 3500, "WISP_PORT": 3600}
    assert HOST_NETWORK == {3200, 3300, 3400, 3500, 3600}
    # 2.0: Quickwit is a backend port the edge must not reach (it was the 70-traces row in 1.x)
    assert NOT_PROXIED == {"TRACES_PORT": 7280} and not set(NOT_PROXIED.values()) & EDGE_PORTS
    assert EDGE_STACKS == ("webui", "gateway", "telemetry", "digest", "traces", "harness", "wisp")


def _example_value(key):
    m = re.search(rf"^{key}=([^\s#]*)", EXAMPLE.read_text(), re.M)
    return m.group(1).strip('"') if m else None


BACKEND_WG_IP = _example_value("BACKEND_WG_IP")
EDGE_WG_IP = _example_value("EDGE_WG_IP")


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("c2")
    text = EXAMPLE.read_text()
    text = re.sub(r"^SPARK_DIGEST_HOST=.*$", 'SPARK_DIGEST_HOST="digest.example.com"', text, flags=re.M)
    text = re.sub(r"^SPARK_TRACES_HOST=.*$", 'SPARK_TRACES_HOST="traces.example.com"', text, flags=re.M)
    text = re.sub(r"^SPARK_HARNESS_HOST=.*$", 'SPARK_HARNESS_HOST="harness.example.com"', text, flags=re.M)
    text = re.sub(r"^SPARK_WISP_HOST=.*$", 'SPARK_WISP_HOST="wisp.example.com"', text, flags=re.M)
    text = re.sub(r"^HARNESS_SEARXNG=.*$", 'HARNESS_SEARXNG="1"', text, flags=re.M)
    env = tmp / "site.env"
    env.write_text(text)
    out = {}
    srcs = [*(REPO / "covenant/nginx/sites-available").glob("*.tmpl"),
            REPO / "walter/firewall/ufw-rules.sh.tmpl",
            REPO / "walter/firewall/docker-user-rules.sh.tmpl",
            REPO / "walter/traces/quickwit.yaml.tmpl",
            *(REPO / f"walter/{s}/compose.yaml.tmpl" for s in EDGE_STACKS)]
    for src in srcs:
        rel = src.relative_to(REPO).as_posix()
        dst = tmp / "out" / rel.removesuffix(".tmpl")
        r = subprocess.run(["bash", str(RENDER), "-e", str(env), str(src), str(dst)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"render {rel}: {r.stderr}"
        out[rel.removesuffix(".tmpl")] = dst.read_text()
    return out


def _proxy_ports(text):
    return {int(p) for p in re.findall(rf"proxy_pass\s+https?://{re.escape(BACKEND_WG_IP)}:(\d+)", text)}


def test_example_ports_are_the_invariants():
    for k, v in INVARIANT.items():
        assert _example_value(k) == str(v), k


def test_deploy_pins_digest_port():
    assert re.search(r"DIGEST_PORT:-3300\} != 3300", (REPO / "walter/deploy.sh").read_text())


def test_deploy_pins_traces_ports():
    text = (REPO / "walter/deploy.sh").read_text()
    assert re.search(r"TRACES_PORT:-7280\} != 7280", text) and re.search(r"TRACES_CONSOLE_PORT:-3400\} != 3400", text)
    assert _example_value("TRACES_PORT") == "7280"


def test_deploy_pins_harness_port():
    assert re.search(r"HARNESS_PORT:-3500\} == 3500 \]\] \\\n\s+\|\| die", (REPO / "walter/deploy.sh").read_text())
    assert _example_value("HARNESS_PORT") == "3500"


def test_deploy_pins_wisp_port():
    assert re.search(r"WISP_PORT:-3600\} == 3600 \]\] \\\n\s+\|\| die", (REPO / "walter/deploy.sh").read_text())
    assert _example_value("WISP_PORT") == "3600"


def test_wisp_speech_synthesis_is_loopback_only_never_admitted_and_has_no_egress(rendered):
    """It has no authentication and speaks what the assistant says: 127.0.0.1 only, in no rule and no site, and
    its bridge is the one docker-user-rules.sh drops new connections from."""
    compose = re.sub(r"(^|\s)#.*", "", rendered["walter/wisp/compose.yaml"])
    doc = yaml.safe_load(compose)
    assert doc["services"]["tts"]["ports"] == ["127.0.0.1:3610:8880"] and doc["services"]["tts"]["networks"] == ["tts"]
    assert "network_mode" not in doc["services"]["tts"] and "ports" not in doc["services"]["wisp"]
    bridge = doc["networks"]["tts"]["driver_opts"]["com.docker.network.bridge.name"]
    rules = rendered["walter/firewall/docker-user-rules.sh"]
    assert re.search(rf"^WISP_IF={re.escape(bridge)}$", rules, re.M)
    assert re.search(r'^\$IPT -w -A "\$WISP_CHAIN" -i "\$WISP_IF" .*-j DROP$', rules, re.M)
    assert "0.0.0.0" not in compose
    for name, text in rendered.items():
        if name.startswith("walter/firewall/") or "/sites-available/" in name:
            assert not re.search(r"\b(3610|8880)\b", re.sub(r"(^|\s)#.*", "", text)), name


# The web harness's other listeners: its MCP servers and its SearXNG. Loopback only, never admitted, never proxied.
HARNESS_LOOPBACK = {3510, 3511, 3520}


def test_harness_side_services_are_loopback_only_and_never_admitted(rendered):
    """Only the app's port leaves the backend. The MCP servers hold a bearer token each and SearXNG has no
    authentication at all, so none of the three may bind anything but 127.0.0.1, and no firewall rule and no edge
    site may name their ports. settings.yml and the compose file must agree on SearXNG's listener."""
    compose = rendered["walter/harness/compose.yaml"]
    assert sorted(re.findall(r"^\s*BIND: (\S+)\s*$", compose, re.M)) == sorted(
        [f"{BACKEND_WG_IP}:3500", "127.0.0.1:3510", "127.0.0.1:3511"])
    assert re.search(r"^\s*GRANIAN_HOST: 127\.0\.0\.1$", compose, re.M) and re.search(r'^\s*GRANIAN_PORT: "3520"$', compose, re.M)
    assert re.search(r"^\s*BIND_ADDRESS: 127\.0\.0\.1:3520$", compose, re.M)
    settings = (REPO / "walter/harness/staging/searxng/settings.yml").read_text()
    assert re.search(r'^  bind_address: "127\.0\.0\.1"$', settings, re.M) and re.search(r"^  port: 3520$", settings, re.M)
    assert "0.0.0.0" not in re.sub(r"#.*", "", compose) and "ports:" not in re.sub(r"#.*", "", compose)
    assert len(re.findall(r"^\s*network_mode: host$", compose, re.M)) == 1          # the anchor every service merges
    for name in ("walter/firewall/ufw-rules.sh", "walter/firewall/docker-user-rules.sh"):
        code = re.sub(r"(^|\s)#.*", "", rendered[name])
        for port in HARNESS_LOOPBACK:
            assert not re.search(rf"\b{port}\b", code), (name, port)
    for name, text in rendered.items():
        if "/sites-available/" in name:
            assert not re.search(r":(3510|3511|3520)\b", re.sub(r"#.*", "", text)), name
    assert not HARNESS_LOOPBACK & (EDGE_PORTS | set(NOT_PROXIED.values()))


def test_the_edge_cannot_reach_the_ports_it_must_not(rendered):
    """Quickwit's API has no authentication: no edge site names its port, and the backend firewall has no rule
    that admits the edge to it (the one rule on that port is for the gateway's docker subnet)."""
    for name, text in rendered.items():
        if "/sites-available/" in name:
            assert not _proxy_ports(text) & set(NOT_PROXIED.values()), name
            assert not re.search(r":7280\b", text), name
    ufw = rendered["walter/firewall/ufw-rules.sh"]
    for port in NOT_PROXIED.values():
        rules = re.findall(rf"^ufw allow .*\bport {port}\b.*$", ufw, re.M)
        assert len(rules) == 1 and EDGE_WG_IP not in rules[0] and " on wg0 " not in rules[0], rules


def test_edge_proxies_exactly_the_invariant_ports(rendered):
    sites = {k.rsplit("/", 1)[1]: v for k, v in rendered.items() if "/sites-available/" in k}
    for site, port in SITE_PORT.items():
        assert _proxy_ports(sites[site]) == {port}, site
    edge = set().union(*(_proxy_ports(t) for t in sites.values()))
    assert edge == EDGE_PORTS


def _compose_ports(text):
    """Host ports a compose file exposes on BACKEND_WG_IP: published ports and BIND addresses."""
    ip = re.escape(BACKEND_WG_IP)
    pub = re.findall(rf'^\s*-\s*"?{ip}:(\d+):\d+"?\s*$', text, re.M)
    bind = re.findall(rf"^\s*BIND:\s*{ip}:(\d+)\s*$", text, re.M)
    # WISP takes the address and the port in two variables
    bind += re.findall(rf'^\s*WISP_BIND:\s*{ip}\n\s*WISP_PORT:\s*"(\d+)"\s*$', text, re.M)
    return {int(p) for p in pub}, {int(p) for p in bind}


def test_quickwit_binds_only_the_tunnel_address(rendered):
    """Quickwit has no BIND variable: compose pins its one listen address (the image default is 0.0.0.0 and the
    environment wins over quickwit.yaml), and quickwit.yaml carries the REST port."""
    compose, conf = rendered["walter/traces/compose.yaml"], rendered["walter/traces/quickwit.yaml"]
    assert re.search(rf"^\s*QW_LISTEN_ADDRESS: {re.escape(BACKEND_WG_IP)}$", compose, re.M)
    assert re.search(rf"^listen_address: {re.escape(BACKEND_WG_IP)}$", conf, re.M)
    assert re.search(r"^rest:\n  listen_port: 7280$", conf, re.M)
    assert "0.0.0.0" not in re.sub(r"#.*", "", compose) and "0.0.0.0" not in re.sub(r"#.*", "", conf)
    assert "ports:" not in compose and "network_mode: host" in compose


def test_backend_compose_serves_the_invariant_ports(rendered):
    published, bound = set(), set()
    for s in EDGE_STACKS:
        p, b = _compose_ports(rendered[f"walter/{s}/compose.yaml"])
        published |= p
        bound |= b
    assert bound == HOST_NETWORK   # the traces stack's bound port is the console's; Quickwit: the test above
    assert published == EDGE_PORTS - HOST_NETWORK
    assert published | bound == EDGE_PORTS


def _docker_user_ports(text, digest=True, traces=True, harness=True, wisp=True):
    # walter/deploy.sh drops the digest / traces / harness / wisp blocks when that component's host key is empty
    for name, on in (("digest", digest), ("traces", traces), ("harness", harness), ("wisp", wisp)):
        if not on:
            text = re.sub(rf"^# >>> {name}.*?^# <<< {name}.*?$", "", text, flags=re.M | re.S)
    ports = set()
    for m in re.finditer(r'^PORTS="([^"]*)"', text, re.M):
        ports |= {int(p) for p in m.group(1).split() if p.isdigit()}
    return ports


def test_docker_user_guards_the_invariant_ports(rendered):
    text = rendered["walter/firewall/docker-user-rules.sh"]
    guarded = EDGE_PORTS | set(NOT_PROXIED.values())
    assert _docker_user_ports(text) == guarded
    assert _docker_user_ports(text, digest=False) == guarded - {3300}
    assert _docker_user_ports(text, traces=False) == guarded - {3400, 7280}
    assert _docker_user_ports(text, harness=False) == guarded - {3500}
    assert _docker_user_ports(text, wisp=False) == guarded - {3600}
    assert re.search(rf"^EDGE={re.escape(EDGE_WG_IP)}$", text, re.M)
    assert re.search(rf"^SVC_IP={re.escape(BACKEND_WG_IP)}$", text, re.M)


def test_ufw_admits_only_the_edge_to_host_network_ports(rendered):
    text = rendered["walter/firewall/ufw-rules.sh"]
    rx = (rf"^ufw allow in on wg0 proto tcp from {re.escape(EDGE_WG_IP)} "
          rf"to {re.escape(BACKEND_WG_IP)} port (\d+)\b")
    allowed = {int(p) for p in re.findall(rx, text, re.M)}
    # Of the edge ports, ufw opens exactly the host-network ones; the published ones are gated by
    # DOCKER-USER. (Other edge rules, such as SSH on 22, are not part of C2.)
    assert allowed & EDGE_PORTS == HOST_NETWORK
