"""walter/deploy.sh and scripts/secrets.d/walter.sh: the optional web harness (walter/harness), exercised with
--destdir only.

Same harness as test_deploy.py (its helpers are used here): --destdir installs under a temp prefix and skips
every system action, site values are site.env.example with fake example values. The component is off unless
SPARK_HARNESS_HOST is set, and off must mean that nothing new is rendered, installed or said. Run:
    python3 -m pytest walter/tests -q -p no:cacheprovider
"""
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

import test_deploy as td

REPO = td.REPO
HOST = "harness.example.com"
# every template outside walter/harness that carries an @@if SPARK_HARNESS_HOST@@ block
HARNESS_TEMPLATES = ("walter/monitoring/prometheus/prometheus.yml.tmpl", "walter/backup/spark-backup.sh.tmpl",
                     "walter/backup/RESTORE.md.tmpl", "walter/monitoring/compose.yaml.tmpl",
                     "walter/monitoring/prometheus/rules/spark-alerts.yml.tmpl",
                     "walter/monitoring/README.md.tmpl")
# what Prometheus presents to the app's /metrics, and the app's copy of it (ARCHITECTURE.md 7.8, 15.2)
SCRAPE_FILE = "srv/monitoring/secrets/harness-metrics.token"
SCRAPE_MOUNT = "./secrets/harness-metrics.token:/etc/prometheus/secrets/harness-metrics.token:ro"
FIREWALL = ("usr/local/sbin/ufw-rules.sh", "usr/local/sbin/docker-user-rules.sh")
SEARXNG_IMAGE = ("searxng/searxng:2026.12.22-3d7dbb6a3"
                 "@sha256:56b2e6d3c3d1ba7dc91d85404a84fadf9138e7ccb88bdd55571f2840390354e6")


def harness_env(tmp_path, name="site-harness.env", **over):
    over.setdefault("FRONTIER_GATEWAY", "1")       # the app's key is the orchestrator key
    over.setdefault("SPARK_HARNESS_HOST", HOST)
    return td.write_env(tmp_path, name, **over)


def full_env(tmp_path, **over):
    """Harness on with both optional services: the trace tools and SearXNG."""
    return harness_env(tmp_path, "site-harness-full.env", SPARK_TRACES_HOST="traces.example.com",
                       HARNESS_SEARXNG="1", **over)


def frontier_root(tmp_path, name="root"):
    """A destdir where FRONTIER_GATEWAY=1 passes its check (dummy provider keys) and the orchestrator key exists."""
    root = tmp_path / name
    (root / "srv/gateway/keys").mkdir(parents=True)
    (root / "srv/gateway/frontier.env").write_text(
        "ANTHROPIC_API_KEY=dummy-a\nOPENAI_API_KEY=dummy-o\nGEMINI_API_KEY=dummy-g\n")
    (root / "srv/gateway/frontier.env").chmod(0o600)
    (root / "srv/gateway/keys/orchestrator.key").write_text("dummy-orchestrator-key\n")
    return root


def services(root):
    return yaml.safe_load((root / "srv/harness/compose.yaml").read_text())["services"]


def mode(path):
    return path.stat().st_mode & 0o777


# ---- off: nothing new ---------------------------------------------------------------------------------

def test_harness_off_installs_nothing_and_says_so(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path))
    assert out.count("harness: off (SPARK_HARNESS_HOST is empty in site.env)") == 1
    rest = out.replace("  harness: off (SPARK_HARNESS_HOST is empty in site.env); skipping walter/harness, its "
                       "firewall rule and its stack\n", "").replace(str(tmp_path), "")
    assert "harness" not in rest.replace("harness key ", "").replace("HARNESS_KEYS", "") and "3500" not in rest
    assert "searxng" not in rest.lower() and "edge-auth" not in rest
    assert not (root / "srv/harness").exists()
    installed = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    assert not [p for p in installed if "harness" in p or "searxng" in p]
    for f in (*FIREWALL, "srv/monitoring/prometheus/prometheus.yml", "usr/local/sbin/spark-backup.sh",
              "srv/monitoring/compose.yaml", "srv/monitoring/prometheus/rules/spark-alerts.yml",
              "srv/monitoring/README.md"):
        text = (root / f).read_text()
        assert "3500" not in text and "harness" not in text and "@@" not in text, f
    for port in ("3510", "3511", "3520"):
        assert all(port not in (root / f).read_text() for f in FIREWALL)
    assert "harness" not in (root / "models/backups/RESTORE.md").read_text()


def test_harness_off_ignores_every_other_harness_key(tmp_path):
    """The switch is the host name alone: the other keys are not even looked at while it is empty."""
    env = td.write_env(tmp_path, HARNESS_PORT="3501", HARNESS_SEARXNG="1", HARNESS_ADMINS="not valid!",
                       HARNESS_EXTERNAL_MCP="nonsense", HARNESS_ADMIN_GROUP="a b")
    root = tmp_path / "root"
    out = td.deploy(root, env)
    assert "harness: off" in out and not (root / "srv/harness").exists()
    assert "searxng" not in out.lower()


@pytest.mark.parametrize("tmpl", HARNESS_TEMPLATES)
def test_harness_off_render_is_the_template_without_its_harness_blocks(tmp_path, tmpl):
    """Off must be byte-identical to a deck that never had the component: render the template, and render a copy
    with every SPARK_HARNESS_HOST block cut out by hand (keeping an @@else@@ branch); the two must be equal."""
    src = (REPO / tmpl).read_text()
    assert "@@if SPARK_HARNESS_HOST@@" in src

    def cut(m):
        return m.group(2) or ""
    stripped, n = re.subn(r"^[^\n]*@@if SPARK_HARNESS_HOST@@[^\n]*\n(.*?)(?:^[^\n]*@@else@@[^\n]*\n(.*?))?^[^\n]*@@endif@@[^\n]*\n",
                          cut, src, flags=re.M | re.S)
    assert n >= 1 and "HARNESS" not in stripped and "harness" not in stripped
    plain = tmp_path / Path(tmpl).name
    plain.write_text(stripped)
    env = td.write_env(tmp_path)
    for s, d in ((REPO / tmpl, "real"), (plain, "stripped")):
        r = td.render(env, str(s), str(tmp_path / d))
        assert r.returncode == 0, r.stderr
    assert (tmp_path / "real").read_bytes() == (tmp_path / "stripped").read_bytes()
    r = td.render(harness_env(tmp_path), str(REPO / tmpl), str(tmp_path / "on"))
    assert r.returncode == 0 and (tmp_path / "on").read_bytes() != (tmp_path / "real").read_bytes()


def test_harness_off_firewall_is_the_template_without_its_harness_block(tmp_path):
    """The firewall scripts carry the rule between markers that deploy.sh cuts: installed with the harness off they
    are the render of a template that never had the block."""
    root, env = tmp_path / "root", td.write_env(tmp_path)
    td.deploy(root, env)
    for name in ("ufw-rules.sh", "docker-user-rules.sh"):
        src = (REPO / "walter/firewall" / (name + ".tmpl")).read_text()
        stripped, n = re.subn(r"^# >>> harness.*?^# <<< harness[^\n]*\n", "", src, flags=re.M | re.S)
        assert n == 1 and "harness" not in stripped and "3500" not in stripped, name
        for block in ("digest", "traces", "wisp"):       # all off in site.env.example: deploy.sh cuts them too
            stripped = re.sub(rf"^# >>> {block}.*?^# <<< {block}[^\n]*\n", "", stripped, flags=re.M | re.S)
        plain = tmp_path / (name + ".tmpl")
        plain.write_text(stripped)
        r = td.render(env, str(plain), str(tmp_path / name))
        assert r.returncode == 0, r.stderr
        assert (root / "usr/local/sbin" / name).read_bytes() == (tmp_path / name).read_bytes(), name


def test_harness_changes_no_file_of_another_stack(tmp_path):
    """Turning the harness on adds /srv/harness and the scrape token Prometheus presents, and changes exactly six
    other installed files (the two firewall scripts, the scrape configuration, the monitoring compose file that
    mounts the token, the alert rules, the backup script) plus RESTORE.md and the monitoring README. Everything
    else is byte for byte the same."""
    off, on = tmp_path / "off", frontier_root(tmp_path, "on")
    td.deploy(frontier_root(tmp_path, "off"), td.write_env(tmp_path, "site-off.env", FRONTIER_GATEWAY="1"))
    td.deploy(on, harness_env(tmp_path))

    def files(root):
        return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
    a, b = files(off), files(on)
    volatile = re.compile(r"(^|/)(\.env|pocket-id\.env|.*secret.*|.*password.*|api-key|privatekey|publickey|wg0\.conf|"
                          r"\.build-hash|fstab(\.bak.*)?)$")
    new = set(b) - set(a)
    assert SCRAPE_FILE in new and all(p.startswith("srv/harness/") for p in new - {SCRAPE_FILE})
    assert not set(a) - set(b)
    changed = sorted(p for p in a if not volatile.search(p) and a[p].read_bytes() != b[p].read_bytes())
    assert changed == ["models/backups/RESTORE.md", "srv/monitoring/README.md", "srv/monitoring/compose.yaml",
                       "srv/monitoring/prometheus/prometheus.yml", "srv/monitoring/prometheus/rules/spark-alerts.yml",
                       "usr/local/sbin/docker-user-rules.sh", "usr/local/sbin/spark-backup.sh",
                       "usr/local/sbin/ufw-rules.sh"]


# ---- on: the stack ------------------------------------------------------------------------------------

def test_harness_on_installs_the_stack(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, full_env(tmp_path))
    assert "harness: off" not in out
    h = root / "srv/harness"
    for f in ("compose.yaml", "README.md", "config/model-index.toml", "config/searxng/settings.yml",
              "build/web/Dockerfile", "build/web/requirements.txt", "build/web/app/main.py",
              "build/mcp/Dockerfile", "build/mcp/requirements.txt", "build/mcp/spark_mcp/kit.py"):
        assert (h / f).is_file(), f
    assert (h / "config/log-source").is_dir() and not list((h / "config/log-source").iterdir())   # the operator's
    # the two build contexts are the repo's, byte for byte, and nothing else of the component is installed
    for ctx in ("web", "mcp"):
        src = REPO / "walter/harness" / ctx
        want = sorted(p.relative_to(src) for p in src.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        have = sorted(p.relative_to(h / "build" / ctx) for p in (h / "build" / ctx).rglob("*") if p.is_file())
        assert have == want, ctx
        for f in want:
            assert (h / "build" / ctx / f).read_bytes() == (src / f).read_bytes(), f
    assert (h / "config/model-index.toml").read_bytes() == (REPO / "walter/harness/model-index.toml").read_bytes()
    assert (h / "config/searxng/settings.yml").read_bytes() == \
        (REPO / "walter/harness/staging/searxng/settings.yml").read_bytes()
    top = sorted(p.name for p in h.iterdir())
    assert top == [".build-hash", "README.md", "build", "compose.yaml", "config", "secrets", "state"]
    assert not list(h.rglob("__pycache__")) and not list(h.rglob("compose.staging.yaml"))
    assert not list(h.rglob("ARCHITECTURE.md")) and not (h / "demo").exists() and not (h / "tests").exists()
    assert mode(h / "state") == 0o750 and mode(h / "secrets") == 0o700
    assert mode(h / "secrets/app") == 0o750 and mode(h / "secrets/mcp") == 0o750
    assert mode(h / "secrets/searxng") == 0o700
    for f in sorted(h.rglob("*")):
        if f.is_file() and f.suffix in (".yaml", ".yml", ".toml", ".sh"):
            assert "@@" not in f.read_text(), f
    # last of the stacks: the gateway, its keys and the traces console come first
    assert out.index("== LiteLLM keys") < out.index("== traces console\n") < out.index("== harness key") \
        < out.index("== harness\n")
    (line,) = td.compose_lines(out, "harness")
    assert line.endswith("up -d --force-recreate --build")
    assert "harness-edge" not in out and "docs/runbooks/harness-deploy.md, steps 5 and 6" in out


def test_harness_compose_is_production_mode_hardened_and_bound_as_designed(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, full_env(tmp_path, HARNESS_ADMINS="alice 0b7c2d4e-admin", HARNESS_ADMIN_GROUP="deck-admins",
                             HARNESS_EXTERNAL_MCP="sectel=https://sectel.example.net/mcp"))
    c = services(root)
    assert list(c) == ["app", "mcp-traces", "mcp-telemetry", "searxng"]
    for name, svc in c.items():
        assert svc["network_mode"] == "host" and svc["read_only"] is True and svc["cap_drop"] == ["ALL"], name
        assert svc["security_opt"] == ["no-new-privileges:true"] and svc["restart"] == "unless-stopped", name
        assert "ports" not in svc and "privileged" not in svc and "healthcheck" in svc, name
        assert svc["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}, name
        assert svc["user"] not in ("0", "0:0", "root") and {"mem_limit", "cpus", "pids_limit"} <= set(svc), name
        assert not [v for v in svc.get("volumes", []) if "docker" in str(v)], name
        assert "0.0.0.0" not in json.dumps(svc), name
    app = c["app"]
    assert app["environment"] == {
        "BIND": "10.100.0.2:3500", "STATE_DIR": "/state", "SECRETS_DIR": "/secrets",
        "LITELLM_URL": "http://10.100.0.2:4000/v1", "LITELLM_KEY_FILE": "/run/secrets/litellm-key",
        "FALLBACK_MODEL": "coder", "EDGE_AUTH_FILE": "/run/secrets/edge-auth",
        "MODEL_INDEX_FILE": "/config/model-index.toml", "LOG_SOURCE_DIR": "/config/log-source", "ADMIN_GROUP": "deck-admins",
        "ADMIN_USERS": "alice 0b7c2d4e-admin", "MCP_TRACES_URL": "http://127.0.0.1:3510/mcp",
        "MCP_TRACES_TOKEN_FILE": "/run/secrets/mcp-traces.token", "MCP_TELEMETRY_URL": "http://127.0.0.1:3511/mcp",
        "MCP_TELEMETRY_TOKEN_FILE": "/run/secrets/mcp-telemetry.token",
        "EXTERNAL_MCP": "sectel=https://sectel.example.net/mcp", "SEARXNG_URL": "http://127.0.0.1:3520",
        "METRICS_TOKEN_FILE": "/run/secrets/metrics.token"}
    # production mode: no development switch in any service's environment, in whatever spelling
    for name, svc in c.items():
        assert not [k for k in svc.get("environment", {}) if k.startswith("DEV_") or k == "HARNESS_ENGINE"], name
    code = re.sub(r"^\s*#.*$", "", (root / "srv/harness/compose.yaml").read_text(), flags=re.M)
    assert "DEV_IDENTITY" not in code and "dev/login" not in code and "EGRESS_PRIVATE_ALLOW" not in code
    assert app["user"] == "10004:10004" and app["build"] == {"context": "./build/web"}
    assert app["volumes"] == ["./state:/state", "harness-secrets:/secrets",
                              "./config/model-index.toml:/config/model-index.toml:ro",
                              "./config/log-source:/config/log-source:ro", "./secrets/app:/run/secrets:ro"]
    assert "http://10.100.0.2:3500/healthz" in app["healthcheck"]["test"][-1]
    for name, bind in (("mcp-traces", "127.0.0.1:3510"), ("mcp-telemetry", "127.0.0.1:3511")):
        assert c[name]["environment"]["BIND"] == bind and c[name]["user"] == "10005:10005"
        assert c[name]["volumes"] == ["./secrets/mcp:/run/secrets:ro"]            # the MCP tokens, not the app's keys
    # the alias the trace tools leave out is the alias of the key the app really holds
    assert c["mcp-traces"]["environment"]["HARNESS_KEY_ALIAS"] == "orchestrator"
    assert c["mcp-traces"]["environment"]["CONSOLE_URL"] == "http://10.100.0.2:3400"
    assert "build" not in c["mcp-traces"] and c["mcp-telemetry"]["build"] == {"context": "./build/mcp"}
    s = c["searxng"]
    assert s["image"] == SEARXNG_IMAGE and s["user"] == "977:977"
    assert s["environment"] == {"GRANIAN_HOST": "127.0.0.1", "GRANIAN_PORT": "3520",
                                "BIND_ADDRESS": "127.0.0.1:3520", "FORCE_OWNERSHIP": "false"}
    assert s["env_file"] == [{"path": "./secrets/searxng/env", "required": False}]
    assert s["volumes"] == ["./config/searxng/settings.yml:/etc/searxng/settings.yml:ro"]
    assert "SEARXNG_SECRET" not in (root / "srv/harness/compose.yaml").read_text().replace("SEARXNG_SECRET=<value>", "")


def test_harness_optional_services_follow_their_switches(tmp_path):
    """mcp-traces only with the trace store, searxng only with HARNESS_SEARXNG, and the app is told about neither
    when it is off. The default admin group applies when the key is absent or empty."""
    root = tmp_path / "root"
    out = td.deploy(root, harness_env(tmp_path, HARNESS_ADMIN_GROUP=""))
    c = services(root)
    assert list(c) == ["app", "mcp-telemetry"]
    env = c["app"]["environment"]
    assert not [k for k in env if "TRACES" in k or "SEARXNG" in k or k in ("ADMIN_USERS", "EXTERNAL_MCP")]
    assert env["ADMIN_GROUP"] == "harness-admins"
    assert "its trace tools (the mcp-traces server) are not rendered" in out
    assert not (root / "srv/harness/config/searxng").exists() and not (root / "srv/harness/secrets/searxng").exists()
    code = re.sub(r"^\s*#.*$", "", (root / "srv/harness/compose.yaml").read_text(), flags=re.M)
    assert "searxng" not in code.lower() and "3520" not in code and "3510" not in code
    for f in ("mcp/mcp-traces.token", "app/mcp-traces.token"):
        assert not (root / "srv/harness/secrets" / f).exists()
    root2 = tmp_path / "root2"
    td.deploy(root2, harness_env(tmp_path, "site-search.env", HARNESS_SEARXNG="1"))
    assert list(services(root2)) == ["app", "mcp-telemetry", "searxng"]
    assert services(root2)["app"]["environment"]["SEARXNG_URL"] == "http://127.0.0.1:3520"


def test_production_services_are_the_staging_services(tmp_path):
    """The staging project ran; production must be the same containers. Everything that is not the bind address,
    the development mode or the location of a file is equal in both compose files."""
    root = tmp_path / "root"
    td.deploy(root, full_env(tmp_path))
    prod = services(root)
    stag = yaml.safe_load((REPO / "walter/harness/staging/compose.staging.yaml").read_text())["services"]
    assert set(prod) == set(stag)
    same = ("image", "user", "command", "restart", "network_mode", "read_only", "cap_drop", "security_opt",
            "logging", "tmpfs", "mem_limit", "cpus", "pids_limit")
    for name in prod:
        for k in same:
            if name == "searxng" and k == "image":
                continue
            assert prod[name].get(k) == stag[name].get(k), (name, k)
        for k in ("interval", "timeout", "retries", "start_period"):
            assert prod[name]["healthcheck"][k] == stag[name]["healthcheck"][k], (name, k)
    assert "profiles" not in json.dumps(prod)             # a site switch, not a compose profile
    assert prod["searxng"]["image"].split("@")[0] in stag["searxng"]["image"]        # the tag that ran on staging
    assert set(prod["app"]["environment"]) == set(stag["app"]["environment"]) - {"DEV_IDENTITY", "ADMIN_USERS",
                                                                                    "EXTERNAL_MCP",
                                                                                    "EGRESS_PRIVATE_ALLOW"}
    assert prod["searxng"]["environment"] == stag["searxng"]["environment"]


def test_searxng_image_is_pinned_by_tag_and_digest():
    text = (REPO / "walter/harness/compose.yaml.tmpl").read_text()
    images = re.findall(r"^\s*image:\s*(\S+)$", text, re.M)
    assert SEARXNG_IMAGE in images
    for image in images:
        assert image.endswith(":local") or re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), image


# ---- firewall, probe, backup --------------------------------------------------------------------------

def test_harness_firewall_admits_the_edge_to_the_app_port_only(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, full_env(tmp_path))
    ufw = (root / "usr/local/sbin/ufw-rules.sh").read_text()
    assert re.findall(r"^ufw allow .*\b3500\b.*$", ufw, re.M) == [
        "ufw allow in on wg0 proto tcp from 10.100.0.1 to 10.100.0.2 port 3500 comment 'covenant -> web harness (host-network)'"]
    assert ufw.index("port 3500 ") < ufw.index("ufw --force enable")
    rules = re.sub(r"^\s*#.*$", "", ufw, flags=re.M)
    for port in ("3510", "3511", "3520"):
        assert port not in rules, port
    docker_user = (root / "usr/local/sbin/docker-user-rules.sh").read_text()
    assert 'PORTS="$PORTS 3500"' in docker_user
    assert not re.search(r"35(10|11|20)", re.sub(r"\s#.*$", "", docker_user, flags=re.M))


def test_harness_probe_is_one_internal_healthz_target(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, harness_env(tmp_path))
    prom = yaml.safe_load((root / "srv/monitoring/prometheus/prometheus.yml").read_text())
    (job,) = [j for j in prom["scrape_configs"] if j["job_name"] == "blackbox-http"]
    internal = [g["targets"] for g in job["static_configs"] if g["labels"] == {"scope": "internal"}]
    assert internal and "http://10.100.0.2:3500/healthz" in internal[0]
    public = [t for g in job["static_configs"] if g["labels"] == {"scope": "public"} for t in g["targets"]]
    assert not [t for t in public if HOST in t]              # the public name answers a sign-in, not a 200


def test_harness_metrics_are_scraped_with_their_own_token(tmp_path):
    """ARCHITECTURE.md 15.2: one scrape job for the app's address with the token file as
    authorization.credentials_file. The file is mounted into Prometheus alone, and it is not the edge secret."""
    root = tmp_path / "root"
    td.deploy(root, harness_env(tmp_path))
    prom = yaml.safe_load((root / "srv/monitoring/prometheus/prometheus.yml").read_text())
    (job,) = [j for j in prom["scrape_configs"] if j["job_name"] == "harness"]
    assert job == {"job_name": "harness", "metrics_path": "/metrics",
                   "authorization": {"type": "Bearer",
                                     "credentials_file": "/etc/prometheus/secrets/harness-metrics.token"},
                   "static_configs": [{"targets": ["10.100.0.2:3500"], "labels": {"instance": "walter"}}]}
    # the app's address and nothing else of the stack: the loopback services have no metrics route
    targets = json.dumps([j.get("static_configs") for j in prom["scrape_configs"]])
    assert not re.search(r":35(10|11|20)\b", targets) and "/readyz" not in targets
    # no credential is written into the configuration: a file, and only this job reads it
    text = (root / "srv/monitoring/prometheus/prometheus.yml").read_text()
    assert "credentials:" not in text and "bearer_token:" not in text
    assert text.count("harness-metrics.token") == 1 and "edge-auth" not in text
    mon = yaml.safe_load((root / "srv/monitoring/compose.yaml").read_text())["services"]
    assert SCRAPE_MOUNT in mon["prometheus"]["volumes"]
    for name, svc in mon.items():
        if name != "prometheus":
            assert "harness" not in json.dumps(svc), name
    # the app is told where its copy is, in the directory it already mounts
    app = services(root)["app"]
    assert app["environment"]["METRICS_TOKEN_FILE"] == "/run/secrets/metrics.token"
    assert "./secrets/app:/run/secrets:ro" in app["volumes"]
    # nothing of the harness's own secrets is mounted into the monitoring stack
    assert "srv/harness" not in json.dumps(mon) and "/srv/harness" not in text


def test_harness_metrics_token_is_made_once_for_prometheus_and_copied_to_the_app(tmp_path):
    root, env = tmp_path / "root", harness_env(tmp_path)
    out = td.deploy(root, env)
    prom, app = root / SCRAPE_FILE, root / "srv/harness/secrets/app/metrics.token"
    assert mode(prom) == 0o400 and mode(app) == 0o440
    token = prom.read_text()
    assert app.read_text() == token and token.strip() not in out
    assert re.fullmatch(r"[0-9a-f]{64}", token.strip())
    # the app serves /metrics only with a token of at least the edge secret's minimum length
    config = (REPO / "walter/harness/web/app/config.py").read_text()
    assert "return token if len(token) >= EDGE_SECRET_MIN_CHARS else None" in config
    floor = int(re.search(r"^EDGE_SECRET_MIN_CHARS\s*(?::\s*\w+\s*)?=\s*(\d+)", config, re.M).group(1))
    assert len(token.strip()) >= floor == 32
    # never the edge secret: Prometheus must not hold the value that lets a request name its user
    assert token != (root / "srv/harness/secrets/app/edge-auth").read_text()
    assert "created /srv/monitoring/secrets/harness-metrics.token (0400 65534:65534)" in out
    assert "created /srv/harness/secrets/app/metrics.token (0440 root:10004)" in out
    assert mode(root / "srv/harness/secrets/app") == 0o750 and mode(root / "srv/harness/secrets") == 0o700
    assert mode(root / "srv/monitoring/secrets") == 0o700
    # a second run keeps both
    out = td.deploy(root, env)
    assert prom.read_text() == token and app.read_text() == token
    assert "keep    /srv/monitoring/secrets/harness-metrics.token (exists)" in out
    # after a restore /srv/monitoring is back and /srv/harness/secrets is not: the app's copy is made from
    # the token Prometheus already holds, so the two never differ
    app.unlink()
    td.deploy(root, env)
    assert app.read_text() == token and prom.read_text() == token


def test_harness_metrics_scrape_has_an_alert_and_off_has_neither(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, harness_env(tmp_path))
    rules = yaml.safe_load((root / "srv/monitoring/prometheus/rules/spark-alerts.yml").read_text())
    (svc,) = [g for g in rules["groups"] if g["name"] == "services"]
    (alert,) = [r for r in svc["rules"] if r["alert"] == "HarnessTargetDown"]
    assert alert["expr"] == 'up{job="harness"} == 0 or absent(up{job="harness"})'
    assert alert["for"] == "5m" and alert["labels"] == {"severity": "warning"}
    off = tmp_path / "off"
    td.deploy(off, td.write_env(tmp_path))
    prom = yaml.safe_load((off / "srv/monitoring/prometheus/prometheus.yml").read_text())
    assert "harness" not in [j["job_name"] for j in prom["scrape_configs"]]
    rules = yaml.safe_load((off / "srv/monitoring/prometheus/rules/spark-alerts.yml").read_text())
    assert not [r for g in rules["groups"] for r in g["rules"] if "arness" in r["alert"]]
    mon = yaml.safe_load((off / "srv/monitoring/compose.yaml").read_text())["services"]
    assert SCRAPE_MOUNT not in mon["prometheus"]["volumes"]
    assert not (off / SCRAPE_FILE).exists()               # a mount of a missing file would become a directory


def test_harness_backup_copies_the_database_and_leaves_out_live_files_and_secrets(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, harness_env(tmp_path))
    script = root / "usr/local/sbin/spark-backup.sh"
    text = script.read_text()
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    assert 'sqlite_backup "$HARNESS_STATE" harness.db "$WORK/harness.db"' in text
    assert "HARNESS_STATE=/srv/harness/state" in text
    # a harness that has not started yet must not fail the nightly backup
    assert re.search(r'if \[\[ -f \$HARNESS_STATE/harness\.db \]\]; then\n  sqlite_backup .*\nelse\n  log "harness: no', text)
    assert text.count("\nvol_path() {") == 1 and "case $1 in /*) printf" in text
    # the tar command as rendered, run on a fake /srv: state travels, the live database and the secrets do not
    cmd = re.search(r"^tar -C / (--numeric-owner .*?) -cf - \"\$\{cfg\[@\]\}\"", text, re.M | re.S).group(1)
    excludes = re.findall(r"--exclude='([^']+)'", cmd)
    assert sorted(excludes) == ["srv/harness/secrets", "srv/harness/state/harness.db",
                                "srv/harness/state/harness.db-shm", "srv/harness/state/harness.db-wal"]
    fake = tmp_path / "fake"
    for f in ("srv/harness/compose.yaml", "srv/harness/state/harness.db", "srv/harness/state/harness.db-wal",
              "srv/harness/state/harness.db-shm", "srv/harness/state/user-salt", "srv/harness/state/tools/registry.json",
              "srv/harness/secrets/app/edge-auth", "srv/harness/secrets/app/litellm-key",
              "srv/harness/secrets/searxng/env", "srv/gateway/keys/claude-code.key"):
        (fake / f).parent.mkdir(parents=True, exist_ok=True)
        (fake / f).write_text("x")
    tar = subprocess.run(["tar", "-C", str(fake), *[f"--exclude={e}" for e in excludes], "-cf", "-", "srv/harness/",
                          "srv/gateway/"], capture_output=True, check=True).stdout
    names = subprocess.run(["tar", "-tf", "-"], input=tar, capture_output=True, check=True).stdout.decode().split()
    files = sorted(n for n in names if not n.endswith("/"))
    assert files == ["srv/gateway/keys/claude-code.key", "srv/harness/compose.yaml",
                     "srv/harness/state/tools/registry.json", "srv/harness/state/user-salt"]
    restore = (root / "models/backups/RESTORE.md").read_text()
    assert "## 4b. Web harness (`/srv/harness/state`)" in restore and "--set-edge-auth --force" in restore


# ---- secrets ------------------------------------------------------------------------------------------

def test_harness_secrets_are_generated_once_with_their_modes_and_never_printed(tmp_path):
    root, env = tmp_path / "root", full_env(tmp_path)
    out = td.deploy(root, env)
    sec = root / "srv/harness/secrets"
    want = {"app/edge-auth": 0o440, "app/mcp-telemetry.token": 0o440, "app/mcp-traces.token": 0o440,
            "mcp/mcp-telemetry.token": 0o440, "mcp/mcp-traces.token": 0o440, "searxng/env": 0o400,
            "app/metrics.token": 0o440}
    have = {p.relative_to(sec).as_posix(): mode(p) for p in sec.rglob("*") if p.is_file()}
    assert have == want
    values = {}
    for f in want:
        text = (sec / f).read_text()
        value = text.strip().removeprefix("SEARXNG_SECRET=")
        assert re.fullmatch(r"[0-9a-f]{64}", value), f                      # openssl rand -hex 32
        assert value not in out, f
        values[f] = text
    assert (sec / "searxng/env").read_text().startswith("SEARXNG_SECRET=") and \
        (sec / "searxng/env").read_text().count("\n") == 1
    # the app holds a copy of each MCP server's token, and the two servers' tokens differ
    assert values["app/mcp-telemetry.token"] == values["mcp/mcp-telemetry.token"]
    assert values["app/mcp-traces.token"] == values["mcp/mcp-traces.token"]
    assert len({values["app/edge-auth"], values["mcp/mcp-telemetry.token"], values["mcp/mcp-traces.token"],
                values["app/metrics.token"]}) == 4
    # the edge secret is what the app accepts and what covenant/deploy.sh --set-edge-auth accepts
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,256}", values["app/edge-auth"].strip())
    assert mode(sec) == 0o700 and mode(sec / "app") == 0o750 and mode(sec / "mcp") == 0o750
    assert mode(sec / "searxng") == 0o700
    assert "the edge needs the value of /srv/harness/secrets/app/edge-auth" in out
    # a second run never overwrites one
    out = td.deploy(root, env)
    for f in want:
        assert (sec / f).read_text() == values[f], f
        assert f"keep    /srv/harness/secrets/{f} (exists)" in out, f
    assert mode(sec / "app") == 0o750 and mode(sec / "searxng") == 0o700


def test_harness_secrets_dry_run_writes_nothing(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, full_env(tmp_path), "--dry-run")
    assert "would create /srv/harness/secrets/app/edge-auth (0440 root:10004)" in out
    assert "would create /srv/harness/secrets/searxng/env (0400 root:root)" in out
    assert "would create /srv/monitoring/secrets/harness-metrics.token (0400 65534:65534)" in out
    assert "would copy /srv/monitoring/secrets/harness-metrics.token -> /srv/harness/secrets/app/metrics.token" in out
    assert not (root / "srv/harness").exists() and not (root / SCRAPE_FILE).exists()


def test_secrets_spec_generates_nothing_for_the_harness_when_it_is_off(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path, HARNESS_SEARXNG="1"))
    assert not (root / "srv/harness").exists() and "edge-auth" not in out and "searxng" not in out
    assert not (root / SCRAPE_FILE).exists() and "metrics.token" not in out


def test_secrets_follow_the_deploys_site_env_not_the_operators_default_one(tmp_path, monkeypatch):
    """gen-secrets falls back to ~/.config/deck/site.env. A deploy must hand it its own site env, and a switch that
    is empty there is off: another site env on the machine (harness, traces and search all on) changes nothing."""
    home = tmp_path / "home"
    (home / ".config/deck").mkdir(parents=True)
    (home / ".config/deck/site.env").write_text(
        'SPARK_HARNESS_HOST="other.example.com"\nSPARK_TRACES_HOST="traces.example.com"\nHARNESS_SEARXNG="1"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SITE_ENV", raising=False)
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path))                              # harness off
    assert not (root / "srv/harness").exists() and "edge-auth" not in out
    root = tmp_path / "root-on"
    td.deploy(root, harness_env(tmp_path))                                     # on; traces and search off
    sec = root / "srv/harness/secrets"
    assert sorted(p.relative_to(sec).as_posix() for p in sec.rglob("*") if p.is_file()) == [
        "app/edge-auth", "app/mcp-telemetry.token", "app/metrics.token", "mcp/mcp-telemetry.token"]
    assert 'gs_args=(walter --site-env "$SITE_ENV_FILE")' in (REPO / "walter/deploy.sh").read_text()


# ---- the gateway key ----------------------------------------------------------------------------------

def test_harness_key_is_a_copy_of_the_orchestrator_key_and_follows_it(tmp_path):
    root, env = frontier_root(tmp_path), harness_env(tmp_path)
    out = td.deploy(root, env)
    key = root / "srv/harness/secrets/app/litellm-key"
    assert key.read_text() == "dummy-orchestrator-key\n" and mode(key) == 0o440
    assert "create   /srv/harness/secrets/app/litellm-key (copy of /srv/gateway/keys/orchestrator.key)" in out
    assert "dummy-orchestrator-key" not in out and "orchestrator.key is missing" not in out
    assert "FRONTIER_GATEWAY is not" not in out
    out = td.deploy(root, env)
    assert "keep     /srv/harness/secrets/app/litellm-key (same as /srv/gateway/keys/orchestrator.key)" in out
    assert td.compose_lines(out, "harness")[0].endswith("/srv/harness/compose.yaml up -d")
    # a rotated key reaches the app on the next deploy, and the app (which reads it at start) is recreated
    (root / "srv/gateway/keys/orchestrator.key").write_text("dummy-rotated-key\n")
    out = td.deploy(root, env)
    assert key.read_text() == "dummy-rotated-key\n" and mode(key) == 0o440
    assert "update   /srv/harness/secrets/app/litellm-key" in out and "dummy-rotated-key" not in out
    (line,) = td.compose_lines(out, "harness")
    assert line.endswith("up -d --force-recreate") and "rebuild: no" in out.split("== harness\n")[1]


def test_harness_without_the_orchestrator_key_starts_and_warns(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path, SPARK_HARNESS_HOST=HOST))            # FRONTIER_GATEWAY off
    assert 'harness is on but FRONTIER_GATEWAY is not "1"' in out
    assert "/srv/gateway/keys/orchestrator.key is missing" in out
    assert not (root / "srv/harness/secrets/app/litellm-key").exists()
    assert len(td.compose_lines(out, "harness")) == 1                         # started all the same
    # no key class of its own: provision-keys knows nothing about the web harness
    pk = (root / "srv/gateway/provision-keys.py").read_text()
    assert "web-harness" not in pk and "harness-admins" not in pk and HOST not in pk


def test_provision_keys_is_untouched_by_the_harness(tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    src = str(REPO / "walter/gateway/provision-keys.py.tmpl")
    assert td.render(td.write_env(tmp_path, "off.env", FRONTIER_GATEWAY="1"), src, str(a)).returncode == 0
    assert td.render(full_env(tmp_path), src, str(b)).returncode == 0
    strip = re.compile(r"^.*traces.*$\n", re.M | re.I)      # full_env also turns the trace store on
    assert strip.sub("", a.read_text()) == strip.sub("", b.read_text())


# ---- validation ---------------------------------------------------------------------------------------

def test_harness_port_is_pinned(tmp_path):
    r = td.deploy(tmp_path / "root", harness_env(tmp_path, HARNESS_PORT="3501"), check=False)
    assert "HARNESS_PORT must be 3500" in r and not (tmp_path / "root/srv/harness").exists()


@pytest.mark.parametrize("key", ["SPARK_CHAT_HOST", "SPARK_API_HOST", "SPARK_ID_HOST", "SPARK_TELEMETRY_HOST",
                                 "SPARK_DIGEST_HOST", "SPARK_TRACES_HOST"])
def test_harness_host_must_not_be_a_name_another_site_serves(tmp_path, key):
    """The harness is its own site. Taking over a name (the chat name, at cut-over) means giving the site that has
    it another name first: until then the deploy stops before it renders anything."""
    env = td.write_env(tmp_path, SPARK_HARNESS_HOST="taken.example.com", **{key: "taken.example.com"})
    root = tmp_path / "root"
    r = td.deploy(root, env, check=False)
    assert f"SPARK_HARNESS_HOST is the name {key} already serves" in r and "Cut-over" in r
    assert "== render templates" not in r and not root.exists()


def test_harness_cut_over_takes_the_chat_name_once_open_webui_has_another(tmp_path):
    """The cut-over of the runbook, as site values: Open WebUI moves to a new name, the harness takes the old one."""
    old = td.EXAMPLE.read_text()
    old_chat = re.search(r"^SPARK_CHAT_HOST=(\S+)", old, re.M).group(1)
    root = tmp_path / "root"
    out = td.deploy(root, harness_env(tmp_path, SPARK_CHAT_HOST="webui.example.com", SPARK_HARNESS_HOST=old_chat))
    assert "harness: off" not in out and (root / "srv/harness/compose.yaml").is_file()
    assert f"# /srv/harness/compose.yaml - Walter web harness ({old_chat} via Covenant)" in \
        (root / "srv/harness/compose.yaml").read_text()
    assert "WEBUI_URL=https://webui.example.com" in (root / "srv/webui/.env.example").read_text()


@pytest.mark.parametrize("over,msg", [
    ({"SPARK_HARNESS_HOST": "Harness.Example.com"}, "SPARK_HARNESS_HOST must be a host name"),
    ({"SPARK_HARNESS_HOST": "https://harness.example.com"}, "SPARK_HARNESS_HOST must be a host name"),
    ({"HARNESS_ADMINS": "alice bad;id"}, "HARNESS_ADMINS holds a user id outside"),
    ({"HARNESS_ADMIN_GROUP": "two words"}, "HARNESS_ADMIN_GROUP must be a group name"),
    ({"HARNESS_EXTERNAL_MCP": "sectel=http://sectel.example.net/mcp"}, "HARNESS_EXTERNAL_MCP must be"),
    ({"HARNESS_EXTERNAL_MCP": "Sectel=https://sectel.example.net/mcp"}, "HARNESS_EXTERNAL_MCP must be"),
    ({"HARNESS_EXTERNAL_MCP": "https://sectel.example.net/mcp"}, "HARNESS_EXTERNAL_MCP must be"),
    ({"HARNESS_EXTERNAL_MCP": "a=https://a.example.net/mcp a=https://b.example.net/mcp"}, "names the slug 'a' twice"),
])
def test_harness_values_the_app_would_refuse_stop_the_deploy_first(tmp_path, over, msg):
    root = tmp_path / "root"
    r = td.deploy(root, harness_env(tmp_path, **over), check=False)
    assert msg in r and not root.exists()


def test_external_connections_reach_the_app_and_their_tokens_are_never_made(tmp_path):
    root = tmp_path / "root"
    pairs = "sectel=https://sectel.example.net/mcp logs-2=https://logs.example.net:8443/mcp?v=1"
    td.deploy(root, harness_env(tmp_path, HARNESS_EXTERNAL_MCP=pairs))
    assert services(root)["app"]["environment"]["EXTERNAL_MCP"] == pairs
    # the token of each is a file the operator installs: deploy and gen-secrets create none (absent = unconfigured)
    assert not list((root / "srv/harness/secrets/app").glob("mcp-ext-*"))


# ---- restarts -----------------------------------------------------------------------------------------

def test_harness_second_run_recreates_nothing_and_each_change_does_what_it_must(tmp_path):
    repo, root, env = td.repo_copy(tmp_path), frontier_root(tmp_path), full_env(tmp_path)
    first = td.deploy(root, env, repo=repo)
    assert td.compose_lines(first, "harness")[0].endswith("up -d --force-recreate --build")
    second = td.deploy(root, env, repo=repo)
    assert td.changed_lines(second) == []
    assert td.compose_lines(second, "harness")[0].endswith("/srv/harness/compose.yaml up -d")
    # a doc: installed, nothing recreated
    td.append(repo / "walter/harness/README.md")
    out = td.deploy(root, env, repo=repo)
    assert td.changed_lines(out) == ["  new      /srv/harness/README.md"]
    assert td.compose_lines(out, "harness")[0].endswith("/srv/harness/compose.yaml up -d")
    # the model index is bind-mounted read-only and read at start: recreate, no rebuild
    td.append(repo / "walter/harness/model-index.toml", "# test change\n")
    out = td.deploy(root, env, repo=repo)
    assert td.changed_lines(out) == ["  new      /srv/harness/config/model-index.toml"]
    assert td.compose_lines(out, "harness")[0].endswith("up -d --force-recreate")
    assert "rebuild: no" in out.split("== harness\n")[1]
    # SearXNG's settings: the same
    td.append(repo / "walter/harness/staging/searxng/settings.yml", "# test change\n")
    out = td.deploy(root, env, repo=repo)
    assert td.compose_lines(out, "harness")[0].endswith("up -d --force-recreate")
    # code of either image: rebuild
    for f in ("web/app/main.py", "mcp/spark_mcp/kit.py"):
        td.append(repo / "walter/harness" / f, "# test change\n")
        out = td.deploy(root, env, repo=repo)
        assert td.compose_lines(out, "harness")[0].endswith("up -d --force-recreate --build"), f
    # files of the component that are not installed change nothing
    td.append(repo / "walter/harness/ARCHITECTURE.md")
    td.append(repo / "walter/harness/staging/compose.staging.yaml", "# test change\n")
    out = td.deploy(root, env, repo=repo)
    assert td.changed_lines(out) == [] and td.compose_lines(out, "harness")[0].endswith("compose.yaml up -d")
    assert td.compose_lines(td.deploy(root, env, "--rebuild", repo=repo), "harness")[0].endswith("up -d --build")
    # and no other stack was touched by any of it
    for stack in ("gateway", "webui", "monitoring", "telemetry"):
        assert "--force-recreate" not in td.compose_lines(out, stack)[0], stack


def test_harness_no_start_installs_and_starts_nothing(tmp_path):
    root = tmp_path / "root"
    out = td.deploy(root, harness_env(tmp_path), "--no-start")
    assert (root / "srv/harness/compose.yaml").is_file() and td.compose_lines(out, "harness") == []


def test_harness_off_after_on_deletes_nothing_and_says_what_is_left(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, full_env(tmp_path))
    salt = root / "srv/harness/state/user-salt"
    salt.write_text("kept\n")
    out = td.deploy(root, td.write_env(tmp_path))
    assert "harness: off" in out
    assert (root / "srv/harness/compose.yaml").is_file() and salt.read_text() == "kept\n"        # never deletes
    assert (root / "srv/harness/secrets/app/edge-auth").is_file()
    assert "harness: off, but /srv/harness/compose.yaml exists" in out
    assert td.compose_lines(out, "harness") == []
    for f in FIREWALL:
        assert "3500" not in (root / f).read_text(), f                        # the edge loses its way in
    assert "3500" not in (root / "srv/monitoring/prometheus/prometheus.yml").read_text()
    # Prometheus loses the job and the mount; the token itself is a secret and is left where it is
    assert SCRAPE_MOUNT not in (root / "srv/monitoring/compose.yaml").read_text()
    assert (root / SCRAPE_FILE).is_file()


def test_no_harness_template_reads_a_secret_or_a_development_switch():
    """The template is public and rendered from site values only: no secret has a place in it."""
    text = (REPO / "walter/harness/compose.yaml.tmpl").read_text()
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", text)) | set(re.findall(r"@@if ([A-Z][A-Z0-9_]*)@@", text))
    assert used == {"SPARK_HARNESS_HOST", "BACKEND_WG_IP", "EDGE_WG_IP", "HARNESS_ADMIN_GROUP", "HARNESS_ADMINS",
                    "SPARK_TRACES_HOST", "HARNESS_EXTERNAL_MCP", "HARNESS_SEARXNG"}
    assert not re.search(r"^\s*(DEV_IDENTITY|HARNESS_ENGINE|DEV_DELAY_S)\s*:", text, re.M)
