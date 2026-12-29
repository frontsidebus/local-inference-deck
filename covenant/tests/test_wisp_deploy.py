"""covenant/deploy.sh and scripts/secrets.d/covenant.sh: the optional WISP site, exercised with --dry-run.

Same harness as test_deploy_traces.py: DESTDIR=<tmp> plus --dry-run prints what a deploy would do and changes
nothing. Run: python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import re

import pytest

from test_deploy_traces import deploy, env_file

HOST = "wisp.example.com"
OFF_LINE = "wisp: off (SPARK_WISP_HOST is empty in site.env); skipping 90-wisp, its cert and oauth2-proxy-wisp"


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    out = {}
    others = {"SPARK_HARNESS_HOST": "harness.example.com", "SPARK_TRACES_HOST": "traces.example.com",
              "SPARK_DIGEST_HOST": "digest.example.com"}
    for name, over in (("off", {}), ("on", {"SPARK_WISP_HOST": HOST}), ("others", others),
                       ("all", {**others, "SPARK_WISP_HOST": HOST})):
        tmp = tmp_path_factory.mktemp("cov-v-" + name)      # no "wisp" in the path
        rc, text = deploy(tmp, env_file(tmp, **over))
        assert rc == 0, text[-2000:]
        out[name] = text
    return out


@pytest.mark.parametrize("off", ["off", "others"])
def test_off_is_one_line_and_nothing_else(runs, off):
    assert runs[off].count(OFF_LINE) == 1
    rest = runs[off].replace(OFF_LINE, "")
    assert "wisp" not in rest.lower() and "4184" not in rest and "3600" not in rest


@pytest.mark.parametrize("off,on", [("off", "on"), ("others", "all")])
def test_on_adds_lines_and_changes_none(runs, off, on):
    def lines(text):
        return [l for l in text.splitlines() if "no cert yet for" not in l and OFF_LINE not in l and "==> done" not in l]
    a, b = lines(runs[off]), lines(runs[on])
    assert [l for l in a if l not in b] == []
    added = [l for l in b if l not in a]
    assert added and all(re.search(r"wisp|the cert for ", l) for l in added), added[:5]


def test_on_stages_site_cert_secret_and_instance(runs):
    on = runs["on"]
    assert "wisp: off" not in on
    assert "install /etc/nginx/sites-available/90-wisp (0644 root:root)" in on
    assert f"-d {HOST} --key-type ecdsa" in on
    assert "would create /etc/oauth2-proxy-wisp/cookie-secret (mode 0600)" in on
    assert "install /etc/oauth2-proxy-wisp/oauth2-proxy.cfg (0640 root:oauth2-proxy)" in on
    assert "+ systemctl enable oauth2-proxy-wisp" in on
    assert "oauth2-proxy-wisp NOT started: /etc/oauth2-proxy-wisp/client-secret missing" in on
    assert "--set-client-secret --instance wisp" in on and "+ systemctl start oauth2-proxy-wisp" not in on


def test_instance_needs_the_site_on(tmp_path):
    rc, out = deploy(tmp_path, env_file(tmp_path), "--set-client-secret", "--instance", "wisp")
    assert rc != 0 and "--instance wisp: the WISP site is off (set SPARK_WISP_HOST" in out


@pytest.mark.parametrize("key", ["SPARK_DOMAIN", "SPARK_CHAT_HOST", "SPARK_API_HOST", "SPARK_ID_HOST",
                                 "SPARK_TELEMETRY_HOST", "SPARK_DIGEST_HOST", "SPARK_TRACES_HOST", "SPARK_HARNESS_HOST"])
def test_host_must_not_be_a_name_another_site_serves(tmp_path, key):
    rc, out = deploy(tmp_path, env_file(tmp_path, **{key: "taken.example.com", "SPARK_WISP_HOST": "taken.example.com"}))
    assert rc != 0 and f"SPARK_WISP_HOST is the name {key} already serves" in out
    assert "install " not in out and not (tmp_path / "stage").exists()


@pytest.mark.parametrize("over,msg", [
    ({"SPARK_WISP_HOST": "Wisp.example.com"}, "SPARK_WISP_HOST must be a host name"),
    ({"SPARK_WISP_HOST": "https://wisp.example.com"}, "SPARK_WISP_HOST must be a host name"),
    ({"SPARK_WISP_HOST": HOST, "WISP_PORT": "3601"}, "WISP_PORT must be 3600"),
])
def test_bad_values_stop_the_deploy(tmp_path, over, msg):
    rc, out = deploy(tmp_path, env_file(tmp_path, **over))
    assert rc != 0 and msg in out and "install " not in out
