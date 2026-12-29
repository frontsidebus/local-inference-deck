"""covenant/deploy.sh and scripts/secrets.d/covenant.sh: the optional traces site, exercised with --dry-run only.

DESTDIR=<tmp> plus --dry-run prints what a deploy would do and changes nothing: no package, no download, no
systemd, no certbot. Site values are site.env.example with fake example hosts. Run:
    python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "site.env.example"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def env_file(tmp_path, **over):
    text = EXAMPLE.read_text()
    for k, v in over.items():
        text, n = re.subn(rf"^{k}=.*$", f'{k}="{v}"', text, flags=re.M)
        assert n == 1, k
    p = tmp_path / "site.env"
    p.write_text(text)
    return p


def deploy(tmp_path, env, *args):
    e = dict(os.environ, DESTDIR=str(tmp_path / "stage"))
    r = subprocess.run(["bash", str(REPO / "covenant/deploy.sh"), "--env", str(env), "--dry-run", *args],
                       capture_output=True, text=True, timeout=120, env=e)
    return r.returncode, ANSI.sub("", r.stdout + r.stderr)


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    out = {}
    for name, over in (("off", {}), ("on", {"SPARK_TRACES_HOST": "traces.example.com"}),
                       ("digest", {"SPARK_DIGEST_HOST": "digest.example.com"}),
                       ("both", {"SPARK_TRACES_HOST": "traces.example.com", "SPARK_DIGEST_HOST": "digest.example.com"})):
        tmp = tmp_path_factory.mktemp("cov-" + name)
        rc, text = deploy(tmp, env_file(tmp, **over))
        assert rc == 0, text[-2000:]
        assert not (tmp / "stage").exists() or not any((tmp / "stage").rglob("*traces*"))   # a dry run writes nothing
        out[name] = text
    return out


def test_off_is_one_line_and_nothing_else(runs):
    off = runs["off"]
    assert off.count("traces: off (SPARK_TRACES_HOST is empty in site.env)") == 1
    rest = off.replace("traces: off (SPARK_TRACES_HOST is empty in site.env); skipping 70-traces, its cert and "
                       "oauth2-proxy-traces", "")
    assert "traces" not in rest and "4182" not in rest and "7280" not in rest and "3400" not in rest
    assert "traces: off" in runs["digest"] and "60-digest" in runs["digest"]      # the digest is not affected


def test_on_stages_site_cert_secret_and_instance(runs):
    on = runs["on"]
    assert "traces: off" not in on
    assert "install /etc/nginx/sites-available/70-traces (0644 root:root)" in on
    assert "-d traces.example.com --key-type ecdsa" in on                       # its own ECDSA cert
    assert "would create /etc/oauth2-proxy-traces/cookie-secret (mode 0600)" in on
    assert "install /etc/oauth2-proxy-traces/oauth2-proxy.cfg (0640 root:oauth2-proxy)" in on
    assert "install /etc/systemd/system/oauth2-proxy-traces.service" in on
    assert "+ systemctl enable oauth2-proxy-traces" in on
    # no client secret yet: the instance is not started, and the operator is told the exact command
    assert "oauth2-proxy-traces NOT started: /etc/oauth2-proxy-traces/client-secret missing" in on
    assert "--set-client-secret --instance traces" in on
    assert "+ systemctl start oauth2-proxy-traces" not in on and "+ systemctl restart oauth2-proxy-traces" not in on
    # the full site is linked only once its cert exists (ACME-only stub until then)
    assert "link /etc/nginx/sites-enabled/70-traces -> /etc/nginx/sites-available/70-traces once step 4 has issued" in on
    assert "digest: off" in on and "60-digest" not in on.replace("skipping 60-digest", "")


def test_digest_and_traces_together_keep_separate_instances(runs):
    both = runs["both"]
    for unit, d in (("oauth2-proxy-digest", "/etc/oauth2-proxy-digest"), ("oauth2-proxy-traces", "/etc/oauth2-proxy-traces")):
        assert f"install {d}/oauth2-proxy.cfg" in both and f"+ systemctl enable {unit}" in both
    assert "install /etc/nginx/sites-available/60-digest" in both
    assert "install /etc/nginx/sites-available/70-traces" in both
    # everything the digest-only run prints is still printed with traces on as well
    digest_lines = {l for l in runs["digest"].splitlines()
                    if "digest" in l and "traces" not in l and "no cert yet for:" not in l and "==> done" not in l}
    assert digest_lines <= set(both.splitlines()), sorted(digest_lines - set(both.splitlines()))[:5]


def test_set_client_secret_instance_traces_needs_the_site_on(tmp_path):
    rc, out = deploy(tmp_path, env_file(tmp_path), "--set-client-secret", "--instance", "traces")
    assert rc != 0 and "--instance traces: the traces site is off (set SPARK_TRACES_HOST" in out
    rc, out = deploy(tmp_path, env_file(tmp_path), "--instance", "nope")
    assert rc == 2 and "telemetry, digest, traces, harness or wisp" in out


def test_traces_host_must_differ_from_the_digest_host(tmp_path):
    rc, out = deploy(tmp_path, env_file(tmp_path, SPARK_TRACES_HOST="same.example.com",
                                        SPARK_DIGEST_HOST="same.example.com"))
    assert rc != 0 and "SPARK_TRACES_HOST" in out and "SPARK_DIGEST_HOST" in out


def test_templates_use_only_variables_deploy_substitutes():
    text = (REPO / "covenant/deploy.sh").read_text()
    allowed = set()
    for name in ("COVENANT_VARS", "TRACES_VARS"):
        allowed |= set(re.search(rf"^{name}=\(([^)]*)\)", text, re.M).group(1).split())
    for f in ("nginx/sites-available/70-traces.tmpl", "nginx/bootstrap/70-traces-acme.tmpl",
              "oauth2-proxy/oauth2-proxy-traces.cfg.tmpl", "oauth2-proxy/oauth2-proxy-traces.service.tmpl"):
        used = set(re.findall(r"\$\{([A-Z0-9_]+)\}", (REPO / "covenant" / f).read_text()))
        assert used <= allowed, (f, sorted(used - allowed))
