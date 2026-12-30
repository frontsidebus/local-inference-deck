"""The apex site (10-apex) is retired: no site, certificate or DNS record of SPARK_DOMAIN is needed on the edge.

Run: python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import re
from pathlib import Path

from test_deploy_traces import deploy, env_file

COV = Path(__file__).resolve().parents[1]
APEX = "example.com"


def test_no_nginx_file_uses_the_apex_name():
    for f in (COV / "nginx").rglob("*"):
        if f.is_file():
            assert "SPARK_DOMAIN" not in f.read_text(), f


def test_catch_all_needs_no_certificate():
    text = (COV / "nginx/sites-available/00-default.tmpl").read_text()
    tls = next(b for b in re.findall(r"^server \{\n(.*?)^\}", text, re.M | re.S) if "443" in b)
    assert "default_server" in tls and "ssl_reject_handshake on;" in tls and "ssl_certificate" not in tls


def test_a_new_edge_asks_for_no_apex_certificate(tmp_path):
    rc, out = deploy(tmp_path, env_file(tmp_path, SPARK_DOMAIN=APEX))
    assert rc == 0, out[-2000:]
    assert "10-apex" not in out and f"-d {APEX} " not in out and "certbot delete" not in out


def test_an_old_edge_loses_the_site_and_is_told_about_the_certificate(tmp_path):
    root = tmp_path / "stage"                         # DESTDIR in deploy()
    for d in ("etc/nginx/sites-available", "etc/nginx/sites-enabled", f"etc/letsencrypt/live/{APEX}"):
        (root / d).mkdir(parents=True)
    (root / "etc/nginx/sites-available/10-apex").write_text("old\n")
    (root / "etc/nginx/sites-enabled/10-apex").symlink_to("/etc/nginx/sites-available/10-apex")
    (root / f"etc/letsencrypt/live/{APEX}/fullchain.pem").write_text("cert\n")
    rc, out = deploy(tmp_path, env_file(tmp_path, SPARK_DOMAIN=APEX))
    assert rc == 0, out[-2000:]
    assert "remove /etc/nginx/sites-enabled/10-apex" in out and "remove /etc/nginx/sites-available/10-apex" in out
    assert f"sudo certbot delete --cert-name {APEX}" in out
