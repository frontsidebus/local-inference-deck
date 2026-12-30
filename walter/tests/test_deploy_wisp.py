"""walter/deploy.sh: the optional voice assistant (walter/wisp), exercised with --destdir only.

Same harness as test_deploy.py (its helpers are used here). The component is off unless SPARK_WISP_HOST is set, and
off must mean that nothing new is rendered, installed or said. Its source is not in this repo: without it, or without
its gateway key, the rest of the deploy must go on. Run:
    python3 -m pytest walter/tests -q -p no:cacheprovider
"""
import os
import re
import subprocess

import pytest
import yaml

import test_deploy as td

REPO = td.REPO
HOST = "wisp.example.com"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
KEYS = "claude-code codex hermes opencode open-webui wisp"
OFF_LINE = "  wisp: off (SPARK_WISP_HOST is empty in site.env); skipping walter/wisp, its firewall rules and its stack\n"
FIREWALL = ("usr/local/sbin/ufw-rules.sh", "usr/local/sbin/docker-user-rules.sh")
TTS_IMAGE = ("ghcr.io/remsky/kokoro-fastapi-cpu:v0.10.0"
             "@sha256:f54c5960c2b9387f6349080a9944f8bc7e8cdb98a4ef9238cb0b0f9ff9795f44")


def wisp_env(tmp_path, **over):
    over.setdefault("HARNESS_KEYS", KEYS)
    return td.write_env(tmp_path, "site-on.env", SPARK_WISP_HOST=HOST, **over)


def ready_root(tmp_path, source=True, key=True, commit=COMMIT):
    root = tmp_path / "root"
    if source:
        core = root / "srv/wisp/src/core"
        core.mkdir(parents=True)
        (core / "Dockerfile").write_text("FROM scratch\n")
        if commit:
            (core.parent / "COMMIT").write_text(commit + "\n")
    if key:
        (root / "srv/gateway/keys").mkdir(parents=True)
        (root / "srv/gateway/keys/wisp.key").write_text("dummy-wisp-key\n")
    return root


# ---- off ----------------------------------------------------------------------------------------------

def test_off_installs_nothing_and_says_so_once(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("off")                                          # no "wisp" in the path
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path, WISP_PORT="1", WISP_GROUP="a b"))     # the switch is the host alone
    assert out.count(OFF_LINE) == 1
    assert "wisp" not in out.replace(OFF_LINE, "").lower()
    assert not (root / "srv/wisp").exists()
    for f in root.rglob("*"):
        if f.is_file():
            assert "wisp" not in f.name.lower() and b"wisp" not in f.read_bytes().lower(), f
    for f in FIREWALL:
        assert "3600" not in (root / f).read_text()


@pytest.mark.parametrize("name", ["ufw-rules.sh", "docker-user-rules.sh"])
def test_off_firewall_is_the_template_without_its_wisp_blocks(tmp_path, name):
    root, env = tmp_path / "root", td.write_env(tmp_path)
    td.deploy(root, env)
    text = (REPO / "walter/firewall" / (name + ".tmpl")).read_text()
    text, n = re.subn(r"^# >>> wisp.*?^# <<< wisp[^\n]*\n", "", text, flags=re.M | re.S)
    assert n == {"ufw-rules.sh": 1, "docker-user-rules.sh": 2}[name] and "wisp" not in text.lower()
    for block in ("digest", "traces", "harness"):
        text = re.sub(rf"^# >>> {block}.*?^# <<< {block}[^\n]*\n", "", text, flags=re.M | re.S)
    plain = tmp_path / (name + ".tmpl")
    plain.write_text(text)
    assert td.render(env, str(plain), str(tmp_path / name)).returncode == 0
    assert (root / "usr/local/sbin" / name).read_bytes() == (tmp_path / name).read_bytes()


def test_off_leaves_an_existing_stack_alone_and_says_so(tmp_path):
    root = ready_root(tmp_path)
    td.deploy(root, wisp_env(tmp_path))
    out = td.deploy(root, td.write_env(tmp_path))
    assert "wisp: off, but /srv/wisp/compose.yaml exists (left alone" in out
    assert (root / "srv/wisp/src/core/Dockerfile").exists() and not td.compose_lines(out, "wisp")


# ---- on -----------------------------------------------------------------------------------------------

def test_on_installs_the_stack_copies_the_key_and_records_the_commit(tmp_path):
    root = ready_root(tmp_path)
    out = td.deploy(root, wisp_env(tmp_path))
    w = root / "srv/wisp"
    assert sorted(p.name for p in w.iterdir()) == [".build-hash", "DEPLOYED_COMMIT", "README.md", "compose.yaml",
                                                   "secrets", "src", "state"]
    assert (w / "DEPLOYED_COMMIT").read_text() == COMMIT + "\n" and f"source commit: {COMMIT}" in out
    assert (w / "secrets/litellm-key").read_text() == "dummy-wisp-key\n" and "dummy-wisp-key" not in out
    assert (w / "secrets/litellm-key").stat().st_mode & 0o777 == 0o440
    assert (w / "state").stat().st_mode & 0o777 == 0o700 and (w / "secrets").stat().st_mode & 0o777 == 0o750
    (line,) = td.compose_lines(out, "wisp")
    assert line.endswith("up -d --force-recreate --build")
    assert out.index("== LiteLLM keys") < out.index("== wisp key") < out.index("== wisp\n")
    again = td.deploy(root, wisp_env(tmp_path))
    (line,) = td.compose_lines(again, "wisp")
    assert "--build" not in line and "--force-recreate" not in line and "same as /srv/gateway/keys/wisp.key" in again


def test_new_source_rebuilds_and_a_new_key_recreates(tmp_path):
    root, env = ready_root(tmp_path), wisp_env(tmp_path)
    td.deploy(root, env)
    (root / "srv/wisp/src/core/Dockerfile").write_text("FROM scratch\n# next\n")
    (root / "srv/wisp/src/COMMIT").write_text("f" * 40 + "\n")
    out = td.deploy(root, env)
    assert "--build" in td.compose_lines(out, "wisp")[0]
    assert (root / "srv/wisp/DEPLOYED_COMMIT").read_text() == "f" * 40 + "\n"
    (root / "srv/gateway/keys/wisp.key").write_text("dummy-second-key\n")
    out = td.deploy(root, env)
    (line,) = td.compose_lines(out, "wisp")
    assert "--force-recreate" in line and "--build" not in line
    assert (root / "srv/wisp/secrets/litellm-key").read_text() == "dummy-second-key\n"


@pytest.mark.parametrize("source,key,said", [
    (False, True, "missing its source (/srv/wisp/src/core/Dockerfile)"),
    (True, False, "missing its gateway key (/srv/gateway/keys/wisp.key"),
    (False, False, "HARNESS_KEYS?) and its source"),
])
def test_without_source_or_key_it_warns_and_the_deploy_goes_on(tmp_path, source, key, said):
    root = ready_root(tmp_path, source, key)
    out = td.deploy(root, wisp_env(tmp_path))                 # td.deploy asserts exit code 0
    assert "WARN: wisp not started" in out and said in out and "docs/runbooks/wisp-deploy.md" in out
    assert not td.compose_lines(out, "wisp") and "== done" in out
    assert (root / "srv/wisp/compose.yaml").is_file() and not (root / "srv/wisp/DEPLOYED_COMMIT").exists()


def test_a_missing_commit_file_is_only_a_warning(tmp_path):
    root = ready_root(tmp_path, commit=None)
    out = td.deploy(root, wisp_env(tmp_path))
    assert "WARN: wisp: /srv/wisp/src/COMMIT does not hold a commit id" in out and td.compose_lines(out, "wisp")
    assert (root / "srv/wisp/DEPLOYED_COMMIT").read_text() == "unknown\n"


def test_a_failed_build_is_not_recorded_and_does_not_stop_the_deploy(tmp_path):
    """The step runs in a subshell so that set -e holds inside it: run the real code with a compose_up that fails."""
    text = (REPO / "walter/deploy.sh").read_text()
    build = re.search(r"^build_hash\(\) \{.*?^\}\n.*?^compose_build_up\(\) \{.*?^\}\n", text, re.M | re.S).group(0)
    step = re.search(r"^      set \+e\n.*?^      fi\n", text[text.index("wisp_commit="):], re.M | re.S).group(0)
    root = ready_root(tmp_path)
    (root / "srv/wisp/compose.yaml").write_text("services: {}\n")
    script = f"""set -euo pipefail
T={root} DRY=0 REBUILD=0 wisp_commit={COMMIT}; declare -A CHANGED=() DOCS=(); EXTRA_UP=(); MORE_TAGS=()
say() {{ echo "$*"; }}; warn() {{ echo "WARN: $*"; }}; compose_up() {{ return 17; }}
{build}
{step}
echo went-on
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert r.returncode == 0, r.stderr
    assert "WARN: wisp failed to build or start (rc 17)" in r.stdout and r.stdout.endswith("went-on\n")
    assert not (root / "srv/wisp/.build-hash").exists() and not (root / "srv/wisp/DEPLOYED_COMMIT").exists()


def test_turn_records_go_to_the_trace_store_only_when_it_is_on(tmp_path):
    def environment(name, **over):
        td.deploy(tmp_path / name, wisp_env(tmp_path, **over))
        text = (tmp_path / name / "srv/wisp/compose.yaml").read_text()
        assert "@@" not in text
        return yaml.safe_load(text)["services"]["wisp"]["environment"]
    off, on = environment("off"), environment("on", SPARK_TRACES_HOST="traces.example.com")
    assert on == {**off, "WISP_TRACES_URL": "http://10.100.0.2:7280"} and "WISP_TRACES_URL" not in off


def test_compose_is_hardened_bound_and_limited_as_designed(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, wisp_env(tmp_path))
    doc = yaml.safe_load((root / "srv/wisp/compose.yaml").read_text())
    c = doc["services"]
    assert list(c) == ["wisp", "tts"]
    for name, svc in c.items():
        assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"] and svc["restart"] == "unless-stopped", name
        assert svc["security_opt"] == ["no-new-privileges:true"] and "privileged" not in svc, name
        assert {"mem_limit", "pids_limit", "healthcheck", "logging"} <= set(svc), name
        assert svc["cpus"] <= 4 and svc["cpu_shares"] < 1024, name     # speech work gives way to the inference stack
    app, tts = c["wisp"], c["tts"]
    assert app["user"] == "10006:10006" and app["network_mode"] == "host" and app["build"] == {"context": "./src/core"}
    assert app["environment"] == {
        "WISP_BIND": "10.100.0.2", "WISP_PORT": "3600", "WISP_DEVICES_FILE": "/state/devices.json",
        "WISP_ALLOWED_ORIGINS": f"https://{HOST}", "WISP_LLM_BASE_URL": "http://10.100.0.2:4000/v1",
        "WISP_LLM_MODEL": "coder-fast", "WISP_LLM_THINKING_TOKENS": "4000", "WISP_LLM_KEY_FILE": "/run/secrets/litellm-key",
        "WISP_TTS_URL": "http://127.0.0.1:3610"}
    assert app["volumes"] == ["./state:/state", "./secrets:/run/secrets:ro"]
    assert tts["image"] == TTS_IMAGE and tts["user"] == "1000:1000" and "volumes" not in tts
    assert tts["environment"] == {"API_LOG_LEVEL": "WARNING"}
    assert tts["ports"] == ["127.0.0.1:3610:8880"] and tts["dns"] == ["127.0.0.1"]
    assert any(t.startswith("/tmp:") and "exec" in t for t in tts["tmpfs"])
    assert doc["networks"]["tts"]["driver_opts"]["com.docker.network.bridge.name"] == "br-wisp"


def test_uid_is_used_by_no_other_stack():
    """The state directory and the key are readable by uid 10006 alone."""
    for f in (REPO / "walter").rglob("*"):
        if f.is_file() and f.suffix != ".pyc" and re.search(r"\b10006\b", f.read_text(errors="replace")):
            rel = f.relative_to(REPO).as_posix()
            assert "wisp" in rel or rel in ("walter/deploy.sh", "walter/README.md"), rel
    assert re.search(r"^WISP_UID=10006\b", (REPO / "walter/deploy.sh").read_text(), re.M)


def test_firewall_admits_the_edge_to_the_app_only(tmp_path):
    root = tmp_path / "root"
    td.deploy(root, wisp_env(tmp_path))
    ufw, docker_user = ((root / f).read_text() for f in FIREWALL)
    assert re.findall(r"^ufw allow .*\b3600\b.*$", ufw, re.M) == [
        "ufw allow in on wg0 proto tcp from 10.100.0.1 to 10.100.0.2 port 3600 comment 'covenant -> wisp (host-network)'"]
    assert ufw.index("port 3600 ") < ufw.index("ufw --force enable")
    assert 'PORTS="$PORTS 3600"' in docker_user and "WISP_IF=br-wisp" in docker_user


def test_wisp_changes_no_file_of_another_stack(tmp_path):
    off, on = tmp_path / "off", tmp_path / "on"
    td.deploy(off, td.write_env(tmp_path, HARNESS_KEYS=KEYS))
    td.deploy(on, wisp_env(tmp_path))

    def files(root):
        return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
    a, b = files(off), files(on)
    volatile = re.compile(r"(^|/)(\.env|pocket-id\.env|.*secret.*|.*password.*|api-key|privatekey|publickey|wg0\.conf|"
                          r"\.build-hash|fstab(\.bak.*)?)$")
    assert not set(a) - set(b) and all(p.startswith("srv/wisp/") for p in set(b) - set(a))
    assert sorted(p for p in a if not volatile.search(p) and a[p].read_bytes() != b[p].read_bytes()) == [
        "srv/gateway/provision-keys.py", "usr/local/sbin/docker-user-rules.sh", "usr/local/sbin/ufw-rules.sh"]


# ---- validation ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("over,msg", [
    ({"SPARK_WISP_HOST": "Wisp.example.com"}, "SPARK_WISP_HOST must be a host name"),
    ({"SPARK_WISP_HOST": HOST, "WISP_PORT": "3601"}, "WISP_PORT must be 3600"),
    ({"SPARK_WISP_HOST": HOST, "SPARK_CHAT_HOST": HOST}, "SPARK_WISP_HOST is the name SPARK_CHAT_HOST already serves"),
    ({"SPARK_WISP_HOST": HOST, "SPARK_TRACES_HOST": HOST}, "SPARK_WISP_HOST is the name SPARK_TRACES_HOST already serves"),
])
def test_bad_values_stop_the_deploy(tmp_path, over, msg):
    root = tmp_path / "root"
    out = td.deploy(root, td.write_env(tmp_path, **over), check=False)
    assert msg in out and "== done" not in out and not (root / "srv").exists()


def test_forgotten_key_name_is_a_warning(tmp_path):
    out = td.deploy(tmp_path / "root", wisp_env(tmp_path, HARNESS_KEYS="hermes"))
    assert "'wisp' is not in HARNESS_KEYS" in out
