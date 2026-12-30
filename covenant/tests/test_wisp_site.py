"""covenant/nginx/sites-available/90-wisp.tmpl: the voice assistant's site, and its oauth2-proxy instance.

The site is an allow-list with one deliberate hole: /ws/device reaches the backend without a session, because a
hardware kit cannot do a passkey sign-in (contracts/edge.yaml, unauthenticated_paths). These tests hold the hole to
that one path and everything else to the session. Offline, with the helpers of test_traces_site.py: rendered with
site.env.example (WISP on, fake example host); paths are matched the way nginx selects locations. Run:
    python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import re

import pytest

import test_traces_site as ts
from test_traces_site import COV, allowed_methods, example_value, locations, render, tls_server

HOST = "wisp.example.com"
FILES = ("app.js", "eye.js", "link.js", "resample.js", "worklets.js", "style.css", "eye-spec.json")   # the web client


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    r, text = render(tmp_path_factory.mktemp("wisp-site"), COV / "nginx/sites-available/90-wisp.tmpl",
                     SPARK_WISP_HOST=HOST)
    assert r.returncode == 0, r.stderr
    return text


def body(site, pattern):
    (found,) = [b for mod, pat, b in locations(site) if mod == "=" and pat == pattern]
    return found


def headers(b):
    return dict(re.findall(r"proxy_set_header\s+([\w-]+)\s+(\S+);", b))


def verdict(site, method, path):
    guard = re.search(r'^    if \(\$uri ~ "([^"]+)"\) \{ return (\d+); \}$', tls_server(site), re.M)
    if re.search(guard.group(1), path):
        return int(guard.group(2))
    return ts.verdict(locations(site), method, path)


def test_renders_only_its_own_variables_and_proxies_only_the_app(site):
    assert "${" not in site and "@@" not in site and site.count(f"server_name {HOST};") == 2
    wg = example_value("BACKEND_WG_IP")
    assert set(re.findall(r"proxy_pass http://([^/$;]+)", site)) == {"127.0.0.1:4184", f"{wg}:3600"}
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", (COV / "nginx/sites-available/90-wisp.tmpl").read_text()))
    assert used == {"SPARK_WISP_HOST", "BACKEND_WG_IP", "WISP_PORT", "OAUTH2_PROXY_WISP_CLIENT_ID", "WISP_GROUP"}


@pytest.mark.parametrize("path", ["/", "/ws", "/ws/device", *("/" + f for f in FILES)])
def test_what_the_site_serves(site, path):
    assert verdict(site, "GET", path) == "proxy"
    for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
        assert verdict(site, method, path) == 405
    assert verdict(site, "HEAD", path) == (405 if path.startswith("/ws") else "proxy")


@pytest.mark.parametrize("path", ["/health", "/index.html", "/ws/", "/ws/device/", "/ws/devices", "/ws/other", "/WS",
                                  "/dev/check.mjs", "/dev/a.js", "/.env", "/.a.js", "/app.py", "/requirements.txt",
                                  "/app.js/x", "/app.js.map", "/devices.json/", "/docs", "//app.js"])
def test_everything_else_is_404(site, path):
    assert verdict(site, "GET", path) == 404


@pytest.mark.parametrize("path", ["/app.js\n", "/ws/device\n", "/\x00", "/ws\r"])
def test_control_characters_are_refused_before_any_location(site, path):
    assert verdict(site, "GET", path) == 400


def test_every_backend_location_but_the_kits_needs_a_session(site):
    wg = example_value("BACKEND_WG_IP")
    backend = {pat: b for _, pat, b in locations(site) if f"proxy_pass http://{wg}" in b}
    assert len(backend) == 4
    assert [p for p, b in backend.items() if "auth_request /oauth2/auth;" not in b] == ["/ws/device"]
    for pat, b in backend.items():
        h = headers(b)
        assert h["Cookie"] == '""' and allowed_methods(b) and "$request_uri" not in b, pat     # no session cookie upstream
        assert re.search(r"limit_req +zone=wisp_\w+ ", b), pat
        assert ("error_page 401 = @oauth2_signin;" in b) == (pat == "/"), pat
        if pat not in ("/", "/ws/device"):
            assert "error_page 401 = @api_unauthorized;" in b, pat


def test_browser_websocket_needs_this_sites_origin_and_keeps_its_token_from_oauth2_proxy(site):
    b = body(site, "/ws")
    guard = f'if ($http_origin != "https://{HOST}") {{ return 403; }}'
    assert guard in b and b.index(guard) < b.index("auth_request") < b.index("proxy_pass")
    h = headers(b)
    assert h["Upgrade"] == "$http_upgrade" and h["Connection"] == "$connection_upgrade"
    assert "Sec-WebSocket-Protocol" not in h                    # it carries the device token the app checks
    assert re.search(r"limit_conn wisp_conn \d+;", b) and "proxy_read_timeout    1h;" in b
    assert re.search(r"proxy_pass http://[\d.]+:3600\$uri;", b)  # no query string
    auth = headers(body(site, "/oauth2/auth"))
    assert auth["Authorization"] == '""' and auth["Sec-WebSocket-Protocol"] == '""' and "Cookie" not in auth


def test_kit_path_refuses_what_is_no_kit_and_forwards_no_identity(site):
    b = body(site, "/ws/device")
    guards = ["if ($request_method !~ ^(GET)$) { return 405; }",
              'if ($http_upgrade !~* "^websocket$") { return 426; }',
              'if ($http_origin != "") { return 403; }']
    for g in guards:
        assert g in b
    rx = re.search(r'if \(\$http_authorization !~ "([^"]+)"\) \{ return 401; \}', b).group(1)
    token = "ab12" * 16                              # the shape the app makes: 64 hex digits
    assert re.search(rx, f"Bearer {token}")
    for bad in ("", token, "Bearer ", "Bearer short", f"Basic {token}", f"Bearer {token} x", "Bearer " + "a" * 300):
        assert not re.search(rx, bad), bad
    h = headers(b)
    for name in ("X-Forwarded-User", "X-Forwarded-Email", "X-Forwarded-Groups", "X-Auth-Request-User",
                 "X-Auth-Request-Email", "X-Auth-Request-Groups", "X-Auth-Request-Preferred-Username", "Cookie"):
        assert h[name] == '""', name
    # the app must be able to see both, to check the one and refuse the other
    assert "Authorization" not in h and "Origin" not in h
    assert re.search(r"proxy_pass http://[\d.]+:3600\$uri;", b)


def test_kit_limits_bound_a_flood_without_locking_a_kit_out(site):
    """A kit tries again every 3 s for ever and several share one home address. The sustained rate must cover a few of
    them, the burst all of them returning at once, and a refusal must not reach fail2ban, whose nginx-limit-req jail
    reads error.log and bans the address from every site."""
    b = body(site, "/ws/device")
    rate = re.search(r"limit_req_zone\s+\$binary_remote_addr zone=wisp_device:\w+ rate=(\d+)r/s;", site)
    assert int(rate.group(1)) * 3 >= 3
    assert int(re.search(r"limit_req +zone=wisp_device burst=(\d+) nodelay;", b).group(1)) >= 8
    assert re.search(r"limit_req_log_level +info;", b) and re.search(r"limit_conn_log_level +info;", b)
    jail = (COV / "fail2ban/jail.local.tmpl").read_text()
    assert "[nginx-limit-req]" in jail and "/var/log/nginx/error.log" in jail
    assert not re.search(r"^\s*error_log\s+\S+\s+(info|notice|debug)", (COV / "nginx/nginx.conf").read_text(), re.M)
    # a kit that lost power holds its old slot for up to 40 s: the app allows 4 connections per device, 32 in all
    per_ip = int(re.search(r"limit_conn wisp_device_conn (\d+);", b).group(1))
    overall = int(re.search(r"limit_conn wisp_device_all (\d+);", b).group(1))
    assert re.search(r"limit_conn_zone \$server_name\s+zone=wisp_device_all:", site)
    assert per_ip >= 8 and 32 <= overall <= 100


def test_no_log_format_names_a_header_that_carries_a_token():
    for f in [COV / "nginx/nginx.conf", *(COV / "nginx").rglob("*.conf*"), *(COV / "nginx").rglob("*.tmpl")]:
        code = re.sub(r"(^|\s)#.*", "", f.read_text())
        for m in re.finditer(r"log_format\b[^;]*;|access_log\b[^;]*;", code):
            assert not re.search(r"authorization|sec_websocket|cookie", m.group(0), re.I), f.name


def test_limit_zones_are_this_sites_own(site):
    mine = set(re.findall(r"zone=(\w+):", site))
    assert mine and all(z.startswith("wisp_") for z in mine)
    for f in (COV / "nginx").rglob("*"):
        if f.is_file() and not f.name.startswith("90-wisp"):
            assert "wisp" not in f.read_text(), f.name


def test_acme_stub_is_port_80_only(tmp_path):
    r, text = render(tmp_path, COV / "nginx/bootstrap/90-wisp-acme.tmpl", SPARK_WISP_HOST=HOST)
    assert r.returncode == 0 and f"server_name {HOST};" in text and "/.well-known/acme-challenge/" in text
    assert "listen 80;" in text and "listen 443" not in text and "proxy_pass" not in text


def test_oauth2_proxy_instance_is_separate(tmp_path):
    r, cfg = render(tmp_path, COV / "oauth2-proxy/oauth2-proxy-wisp.cfg.tmpl", SPARK_WISP_HOST=HOST)
    assert r.returncode == 0
    for line in ('http_address = "127.0.0.1:4184"', 'client_id = "wisp"', 'allowed_groups = ["wisp-users"]',
                 f'redirect_url = "https://{HOST}/oauth2/callback"', 'cookie_name = "_oauth2_proxy_wisp"',
                 f'cookie_domains = ["{HOST}"]', 'cookie_expire = "12h"', 'cookie_refresh = "0s"'):
        assert line in cfg, line
    unit = (COV / "oauth2-proxy/oauth2-proxy-wisp.service.tmpl").read_text()
    assert unit.count("/etc/oauth2-proxy-wisp/") >= 3 and "harness" not in unit
    for other in ("oauth2-proxy", "oauth2-proxy-digest", "oauth2-proxy-traces", "oauth2-proxy-harness"):
        text = (COV / f"oauth2-proxy/{other}.cfg.tmpl").read_text()
        assert "4184" not in text and "_oauth2_proxy_wisp" not in text
