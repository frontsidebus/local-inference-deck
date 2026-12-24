"""covenant/deploy.sh and scripts/secrets.d/covenant.sh: the optional web harness site, exercised with --dry-run
(and, for the edge secret, a staged DESTDIR).

DESTDIR=<tmp> plus --dry-run prints what a deploy would do and changes nothing: no package, no download, no
systemd, no certbot. Site values are site.env.example with fake example hosts. Run:
    python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import os
import re
import subprocess

import pytest

from test_deploy_traces import ANSI, REPO, deploy, env_file

HOST = "harness.example.com"
EDGE_AUTH = "etc/nginx-secrets/harness-edge-auth.conf"
SECRET = "".join(("0123456789", "abcdef")) * 4          # the shape Walter generates (64 hex digits); a test value, not a secret
OFF_LINE = ("harness: off (SPARK_HARNESS_HOST is empty in site.env); skipping 80-harness, its cert, its edge secret "
            "and oauth2-proxy-harness")


def set_edge_auth(tmp_path, env, value, *args):
    """deploy.sh --set-edge-auth with the value on stdin, staged under DESTDIR (no nginx, no root)."""
    e = dict(os.environ, DESTDIR=str(tmp_path / "stage"))
    r = subprocess.run(["bash", str(REPO / "covenant/deploy.sh"), "--env", str(env), "--set-edge-auth", *args],
                       input=value, capture_output=True, text=True, timeout=120, env=e)
    return r.returncode, ANSI.sub("", r.stdout + r.stderr)


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    out = {}
    for name, over in (("off", {}), ("on", {"SPARK_HARNESS_HOST": HOST}),
                       ("traces", {"SPARK_TRACES_HOST": "traces.example.com"}),
                       ("all", {"SPARK_HARNESS_HOST": HOST, "SPARK_TRACES_HOST": "traces.example.com",
                                "SPARK_DIGEST_HOST": "digest.example.com"})):
        tmp = tmp_path_factory.mktemp("cov-h-" + name)     # no "harness" in the path
        rc, text = deploy(tmp, env_file(tmp, **over))
        assert rc == 0, text[-2000:]
        assert not (tmp / "stage").exists() or not any((tmp / "stage").rglob("*harness*"))   # a dry run writes nothing
        out[name] = text
    return out


def test_off_is_one_line_and_nothing_else(runs):
    off = runs["off"]
    assert off.count(OFF_LINE) == 1
    rest = off.replace(OFF_LINE, "")
    assert "harness" not in rest.lower() and "4183" not in rest and "3500" not in rest
    assert "nginx-secrets" not in rest and "edge-auth" not in rest
    # the other optional site is not affected, on or off
    assert OFF_LINE in runs["traces"] and "install /etc/nginx/sites-available/70-traces" in runs["traces"]


def test_off_changes_nothing_the_deploy_did_before(runs):
    """Everything a deploy prints with the harness off, it also prints with the harness on (the summary of missing
    certificates aside): the component adds lines and changes none."""
    def lines(text):
        return [l for l in text.splitlines() if "no cert yet for:" not in l and OFF_LINE not in l and "==> done" not in l]
    off, on = lines(runs["off"]), lines(runs["on"])
    assert [l for l in off if l not in on] == []
    added = [l for l in on if l not in off]
    assert added and all(re.search(r"harness|edge secret|^\s+the cert for |nginx-secrets", l) for l in added), \
        [l for l in added if not re.search(r"harness|edge secret|the cert for |nginx-secrets", l)][:5]


def test_on_stages_site_cert_secrets_and_instance(runs):
    on = runs["on"]
    assert "harness: off" not in on
    assert "install /etc/nginx/sites-available/80-harness (0644 root:root)" in on
    assert f"-d {HOST} --key-type ecdsa" in on                                   # its own ECDSA cert
    assert "would create /etc/oauth2-proxy-harness/cookie-secret (mode 0600)" in on
    assert "install /etc/oauth2-proxy-harness/oauth2-proxy.cfg (0640 root:oauth2-proxy)" in on
    assert "install /etc/systemd/system/oauth2-proxy-harness.service" in on
    assert "+ systemctl enable oauth2-proxy-harness" in on
    # no client secret yet: the instance is not started, and the operator is told the exact command
    assert "oauth2-proxy-harness NOT started: /etc/oauth2-proxy-harness/client-secret missing" in on
    assert "--set-client-secret --instance harness" in on
    assert "+ systemctl start oauth2-proxy-harness" not in on and "+ systemctl restart oauth2-proxy-harness" not in on
    # the full site is linked only once its cert exists and the edge secret is stored (ACME-only stub until then)
    assert "link /etc/nginx/sites-enabled/80-harness -> /etc/nginx/sites-available/80-harness once step 4 has issued" in on
    assert "and once the edge secret is stored: no edge secret (/etc/nginx-secrets/harness-edge-auth.conf)" in on
    assert "MISSING /etc/nginx-secrets/harness-edge-auth.conf" in on and "deploy.sh --set-edge-auth" in on
    assert "traces: off" in on and "70-traces" not in on.replace("skipping 70-traces", "")
    # the secret is never generated here: it is Walter's, delivered once
    assert "would create /etc/nginx-secrets" not in on


def test_all_optional_sites_together_keep_separate_instances(runs):
    text = runs["all"]
    for unit in ("oauth2-proxy-digest", "oauth2-proxy-traces", "oauth2-proxy-harness"):
        assert f"install /etc/{unit}/oauth2-proxy.cfg" in text and f"+ systemctl enable {unit}" in text
    for site in ("60-digest", "70-traces", "80-harness"):
        assert f"install /etc/nginx/sites-available/{site} " in text
    harness_lines = {l for l in runs["on"].splitlines()
                     if "harness" in l and "no cert yet for:" not in l and "==> done" not in l}
    assert harness_lines <= set(text.splitlines()), sorted(harness_lines - set(text.splitlines()))[:5]


def test_instance_and_edge_secret_need_the_site_on(tmp_path):
    env = env_file(tmp_path)
    rc, out = deploy(tmp_path, env, "--set-client-secret", "--instance", "harness")
    assert rc != 0 and "--instance harness: the web harness site is off (set SPARK_HARNESS_HOST" in out
    rc, out = set_edge_auth(tmp_path, env, SECRET + "\n")
    assert rc != 0 and "--set-edge-auth: the web harness site is off (set SPARK_HARNESS_HOST" in out
    assert not (tmp_path / "stage").exists()


@pytest.mark.parametrize("key", ["SPARK_DOMAIN", "SPARK_CHAT_HOST", "SPARK_API_HOST", "SPARK_ID_HOST",
                                 "SPARK_TELEMETRY_HOST", "SPARK_DIGEST_HOST", "SPARK_TRACES_HOST"])
def test_harness_host_must_not_be_a_name_another_site_serves(tmp_path, key):
    """Two server blocks for one name would leave the choice to nginx's load order. The deploy stops before it
    renders anything, and says where the cut-over procedure is."""
    rc, out = deploy(tmp_path, env_file(tmp_path, **{key: "taken.example.com", "SPARK_HARNESS_HOST": "taken.example.com"}))
    assert rc != 0 and f"SPARK_HARNESS_HOST is the name {key} already serves" in out
    assert "nothing was rendered" in out and "docs/runbooks/harness-deploy.md, Cut-over" in out
    assert "==>" not in out and "install " not in out and not (tmp_path / "stage").exists()


def test_cut_over_values_render_both_sites_under_their_new_names(tmp_path):
    """The runbook's cut-over: Open WebUI gets a new name, the harness takes the name it had."""
    chat = re.search(r"^SPARK_CHAT_HOST=(\S+)", (REPO / "site.env.example").read_text(), re.M).group(1)
    rc, out = deploy(tmp_path, env_file(tmp_path, SPARK_CHAT_HOST="webui.example.com", SPARK_HARNESS_HOST=chat))
    assert rc == 0, out[-1500:]
    assert "install /etc/nginx/sites-available/20-chat " in out and "install /etc/nginx/sites-available/80-harness " in out
    assert f"--cert-name {chat} -d {chat} " in out and "webui.example.com" in out


@pytest.mark.parametrize("over,msg", [
    ({"SPARK_HARNESS_HOST": "Harness.example.com"}, "SPARK_HARNESS_HOST must be a host name"),
    ({"SPARK_HARNESS_HOST": "harness.example.com/x"}, "SPARK_HARNESS_HOST must be a host name"),
    ({"SPARK_HARNESS_HOST": HOST, "HARNESS_PORT": "3501"}, "HARNESS_PORT must be 3500"),
])
def test_bad_values_stop_the_deploy(tmp_path, over, msg):
    rc, out = deploy(tmp_path, env_file(tmp_path, **over))
    assert rc != 0 and msg in out and "install " not in out


def test_defaults_apply_when_a_slice_lacks_the_optional_keys(tmp_path):
    """An edge slice written before these keys existed needs the host name only."""
    text = env_file(tmp_path, SPARK_HARNESS_HOST=HOST).read_text()
    text = re.sub(r"^(HARNESS_GROUP|HARNESS_PORT|OAUTH2_PROXY_HARNESS_CLIENT_ID)=.*\n", "", text, flags=re.M)
    env = tmp_path / "slice.env"
    env.write_text(text)
    rc, out = deploy(tmp_path, env)
    assert rc == 0 and "install /etc/nginx/sites-available/80-harness" in out


# ---- the edge secret ----------------------------------------------------------------------------------

def test_set_edge_auth_stores_one_header_line_root_only_and_prints_nothing_of_it(tmp_path):
    env = env_file(tmp_path, SPARK_HARNESS_HOST=HOST)
    rc, out = set_edge_auth(tmp_path, env, SECRET + "\n")
    assert rc == 0, out
    f = tmp_path / "stage" / EDGE_AUTH
    assert f.read_text() == f'proxy_set_header X-Harness-Edge-Auth "{SECRET}";\n'
    assert f.stat().st_mode & 0o777 == 0o600 and f.parent.stat().st_mode & 0o777 == 0o700
    assert SECRET not in out and "stored /etc/nginx-secrets/harness-edge-auth.conf (root 0600)" in out
    assert sorted(p.name for p in f.parent.iterdir()) == ["harness-edge-auth.conf"]       # no temp file left
    # outside /etc/nginx on purpose: the deploy archives that directory to /var/backups before every run
    text = (REPO / "covenant/deploy.sh").read_text()
    assert "EDGE_AUTH_CONF=/etc/nginx-secrets/harness-edge-auth.conf" in text
    assert re.search(r'^  tar -C / -czf "/var/backups/covenant/nginx-[^"]+" etc/nginx 2>', text, re.M)
    # a second delivery needs --force, and then replaces the value
    rc, out = set_edge_auth(tmp_path, env, "f" * 64 + "\n")
    assert rc != 0 and "exists; pass --force to replace it" in out and SECRET in f.read_text()
    rc, out = set_edge_auth(tmp_path, env, "f" * 64 + "\n", "--force")
    assert rc == 0 and f.read_text() == f'proxy_set_header X-Harness-Edge-Auth "{"f" * 64}";\n'
    assert "f" * 64 not in out


@pytest.mark.parametrize("value", [
    "", "\n", "short", "a" * 31, "a" * 257,
    "a" * 40 + '";proxy_pass', "a" * 40 + ";", "a" * 40 + "$host", "a" * 40 + "#", "a" * 40 + "\x01b",
    "a" * 40 + "\\", "a" * 40 + "{}", "a" * 40 + "'", "a" * 20 + "\n" + "a" * 20 + "\n",
])
def test_set_edge_auth_refuses_anything_that_is_not_a_plain_token(tmp_path, value):
    """The value lands inside a quoted nginx string. Only [A-Za-z0-9_-]{32,256} gets there; nothing else is written,
    and a refused value is never echoed."""
    rc, out = set_edge_auth(tmp_path, env_file(tmp_path, SPARK_HARNESS_HOST=HOST), value)
    assert rc != 0 and ("not an edge secret" in out or "empty secret" in out)
    assert not (tmp_path / "stage" / EDGE_AUTH).exists()
    if len(value) > 8:
        assert value.splitlines()[0][:40] not in out


def test_set_edge_auth_reads_the_first_line_only(tmp_path):
    rc, out = set_edge_auth(tmp_path, env_file(tmp_path, SPARK_HARNESS_HOST=HOST), SECRET + "\nsecond line\n")
    assert rc == 0 and (tmp_path / "stage" / EDGE_AUTH).read_text().count("\n") == 1


def test_set_edge_auth_does_not_run_as_a_dry_run(tmp_path):
    env = env_file(tmp_path, SPARK_HARNESS_HOST=HOST)
    e = dict(os.environ, DESTDIR=str(tmp_path / "stage"))
    r = subprocess.run(["bash", str(REPO / "covenant/deploy.sh"), "--env", str(env), "--set-edge-auth", "--dry-run"],
                       input=SECRET + "\n", capture_output=True, text=True, timeout=60, env=e)
    assert r.returncode != 0 and "does not run under --dry-run" in r.stderr + r.stdout
    assert not (tmp_path / "stage").exists()


def test_with_the_secret_stored_the_deploy_stops_asking_for_it(tmp_path):
    env = env_file(tmp_path, SPARK_HARNESS_HOST=HOST)
    assert set_edge_auth(tmp_path, env, SECRET + "\n")[0] == 0
    rc, out = deploy(tmp_path, env)
    assert rc == 0 and "keep    /etc/nginx-secrets/harness-edge-auth.conf (exists)" in out
    assert "MISSING /etc/nginx-secrets" not in out and "once the edge secret is stored" not in out
    assert SECRET not in out


def test_the_full_site_is_never_linked_without_cert_and_secret():
    """Structure of step 5: an optional site is linked in full only past both gates, and the secret gate falls back
    to the ACME stub, so nginx never loads an 80-harness whose include is missing."""
    text = (REPO / "covenant/deploy.sh").read_text()
    loop = text[text.index('for s in "${SITES[@]}"; do\n  if put "$BUILD/nginx/sites-available/$s"'):]
    loop = loop[:loop.index("\ndone\n")]
    cert, blocked, link = loop.index("has_cert"), loop.index('why=$(site_blocked "$s")', loop.index("has_cert")), \
        loop.rindex('symlink "/etc/nginx/sites-available/$s" "/etc/nginx/sites-enabled/$s"')
    assert cert < blocked < link
    gate = loop[loop.rindex("why=$(site_blocked", 0, link):link]
    assert 'symlink "/etc/nginx/sites-available/$s-acme" "/etc/nginx/sites-enabled/$s"' in gate and "continue" in gate
    assert re.search(r'site_blocked\(\) \{\n  if \[\[ \$1 == 80-harness \]\] && ! has_edge_auth; then', text)


def test_templates_use_only_variables_deploy_substitutes():
    text = (REPO / "covenant/deploy.sh").read_text()
    allowed = set()
    for name in ("COVENANT_VARS", "HARNESS_VARS"):
        allowed |= set(re.search(rf"^{name}=\(([^)]*)\)", text, re.M).group(1).split())
    for f in ("nginx/sites-available/80-harness.tmpl", "nginx/bootstrap/80-harness-acme.tmpl",
              "oauth2-proxy/oauth2-proxy-harness.cfg.tmpl", "oauth2-proxy/oauth2-proxy-harness.service.tmpl"):
        used = set(re.findall(r"\$\{([A-Z0-9_]+)\}", (REPO / "covenant" / f).read_text()))
        assert used <= allowed, (f, sorted(used - allowed))


def test_no_secret_is_in_a_template_or_a_rendered_site():
    for f in (REPO / "covenant").rglob("*.tmpl"):
        code = re.sub(r"#.*", "", f.read_text())
        assert "X-Harness-Edge-Auth" not in code, f
