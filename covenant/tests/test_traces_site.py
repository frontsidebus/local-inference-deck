"""covenant/nginx/sites-available/70-traces.tmpl: a read-only, login-gated window onto Quickwit.

Quickwit's REST API has no authentication and the store holds full prompts and responses, so this site must
stay an allow-list: every proxied location is behind auth_request and restricts the method; index management,
ingest and delete are not proxied at all. Offline: the template is rendered with scripts/render.sh and
site.env.example (traces on, fake example host) and its text is checked; request paths are matched against
the rendered location patterns the way nginx selects them. Run:
    python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "site.env.example"
RENDER = REPO / "scripts" / "render.sh"
COV = REPO / "covenant"


def example_value(key):
    return re.search(rf"^{key}=([^\s#]*)", EXAMPLE.read_text(), re.M).group(1).strip('"')


def render(tmp, src, **over):
    text = EXAMPLE.read_text()
    for k, v in over.items():
        text, n = re.subn(rf"^{k}=.*$", f'{k}="{v}"', text, flags=re.M)
        assert n == 1, k
    env = tmp / "site.env"
    env.write_text(text)
    dst = tmp / src.name.removesuffix(".tmpl")
    r = subprocess.run(["bash", str(RENDER), "-e", str(env), str(src), str(dst)], capture_output=True, text=True,
                       timeout=60)
    return r, (dst.read_text() if r.returncode == 0 else "")


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    r, text = render(tmp_path_factory.mktemp("traces-site"), COV / "nginx/sites-available/70-traces.tmpl",
                     SPARK_TRACES_HOST="traces.example.com")
    assert r.returncode == 0, r.stderr
    return text


def tls_server(text):
    return text[text.index("listen 443 ssl"):]


def locations(text):
    """(modifier, pattern, body) of every location in the TLS server block."""
    out = []
    for m in re.finditer(r'^    location\s+(?:(=|~|\^~)\s+)?("[^"]+"|\S+)\s*\{\n(.*?)^    \}', tls_server(text), re.M | re.S):
        out.append((m.group(1) or "", m.group(2).strip('"'), m.group(3)))
    return out


def select(locs, path):
    """nginx location selection for these blocks: exact, then regex in file order, then longest prefix."""
    for mod, pat, body in locs:
        if mod == "=" and pat == path:
            return pat, body
    for mod, pat, body in locs:
        if mod == "~" and re.search(pat, path):
            return pat, body
    best = None
    for mod, pat, body in locs:
        if mod == "" and not pat.startswith("@") and path.startswith(pat):
            if best is None or len(pat) > len(best[0]):
                best = (pat, body)
    return best


def allowed_methods(body):
    m = re.search(r"if \(\$request_method !~ \^\(([A-Z|]+)\)\$\) \{ return 405; \}", body)
    return set(m.group(1).split("|")) if m else None


def verdict(locs, method, path):
    """What the site does with METHOD PATH for a signed-in user: 'proxy', or the status it returns."""
    pat, body = select(locs, path)
    if "proxy_pass http://" + example_value("BACKEND_WG_IP") not in body:
        m = re.search(r"return (\d+)", body)
        return int(m.group(1)) if m else "oauth2"
    methods = allowed_methods(body)
    assert methods, f"{pat}: proxied to the backend without a method restriction"
    return "proxy" if method in methods else 405


def test_renders_only_its_own_variables(site):
    assert "${" not in site
    assert "server_name traces.example.com;" in site
    wg, port = example_value("BACKEND_WG_IP"), example_value("TRACES_PORT")
    assert port == "7280" and site.count(f"proxy_pass http://{wg}:{port}$uri$is_args$args;") == 3
    assert not re.search(r"proxy_pass http://(?!127\.0\.0\.1:4182|" + re.escape(f"{wg}:{port}") + r")", site)


def test_every_backend_location_needs_a_session_and_restricts_methods(site):
    wg = example_value("BACKEND_WG_IP")
    backend = [(mod, pat, body) for mod, pat, body in locations(site) if f"proxy_pass http://{wg}" in body]
    assert len(backend) == 3
    for mod, pat, body in backend:
        assert "auth_request /oauth2/auth;" in body, pat
        methods = allowed_methods(body)
        assert methods and methods <= {"GET", "HEAD", "POST"}, pat
        # the method check comes before anything is proxied, and nginx evaluates `if ... return` in the rewrite phase
        assert body.index("if ($request_method") < body.index("proxy_pass"), pat
        # $uri is the normalized path the location matched: no raw request line reaches Quickwit
        assert "$request_uri" not in body, pat
        assert 'proxy_set_header X-HTTP-Method-Override "";' in body, pat
        assert 'proxy_set_header X-Auth-Request-User  "";' in body, pat
    post = [pat for mod, pat, body in backend if "POST" in allowed_methods(body)]
    assert post == ["^/api/v1/[A-Za-z0-9_*,-]+/search$"]          # POST only to search, which writes nothing


def test_catch_all_is_404_and_nothing_else_is_proxied(site):
    locs = locations(site)
    by = {(mod + " " + pat).strip(): body for mod, pat, body in locs}
    assert re.fullmatch(r"\s*return 404;\s*", by["/"])
    assert sorted(by) == sorted([
        "/oauth2/", "= /oauth2/auth", "@oauth2_signin", "@api_unauthorized",
        "~ ^/api/v1/[A-Za-z0-9_*,-]+/search$",
        "~ ^/api/v1/(version|cluster|config|indexes(/[A-Za-z0-9_-]+(/(describe|splits))?)?)$",
        "/ui/", "/", "= /", "= /ui"])
    assert "internal;" in by["= /oauth2/auth"] and len(by) == len(locs)


READS = ["/ui/search", "/ui/indexes/spark-llm-calls", "/ui/static/js/main.js", "/api/v1/version", "/api/v1/cluster",
         "/api/v1/config", "/api/v1/indexes", "/api/v1/indexes/spark-llm-calls",
         "/api/v1/indexes/spark-llm-calls/describe", "/api/v1/indexes/spark-llm-calls/splits",
         "/api/v1/spark-llm-calls/search", "/api/v1/spark-agent-events/search", "/api/v1/spark-*/search",
         "/api/v1/spark-llm-calls,spark-agent-events/search"]


@pytest.mark.parametrize("path", READS)
def test_the_ui_and_search_are_served_read_only(site, path):
    locs = locations(site)
    assert verdict(locs, "GET", path) == "proxy" and verdict(locs, "HEAD", path) == "proxy"
    for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
        assert verdict(locs, method, path) == 405, (method, path)
    is_search = path.startswith("/api/v1/") and path.endswith("/search")
    assert verdict(locs, "POST", path) == ("proxy" if is_search else 405)


WRITES = [   # Quickwit 0.9 endpoints that change or expose more than a search
    "/api/v1/spark-llm-calls/ingest", "/api/v1/spark-llm-calls/ingest?commit=force",
    "/api/v1/indexes/spark-llm-calls/clear", "/api/v1/indexes/spark-llm-calls/sources",
    "/api/v1/indexes/spark-llm-calls/sources/_ingest-api-source/toggle",
    "/api/v1/indexes/spark-llm-calls/sources/x/reset-checkpoint",
    "/api/v1/indexes/spark-llm-calls/splits/mark-for-deletion", "/api/v1/indexes/spark-llm-calls/splits/x",
    "/api/v1/spark-llm-calls/delete-tasks", "/api/v1/spark-llm-calls/search/stream",
    "/api/v1/_elastic/_bulk", "/api/v1/_elastic/spark-llm-calls/_search", "/api/v1/_elastic/_search",
    "/api/v1/otlp/v1/traces", "/api/v1/otlp/v1/logs", "/api/v1/templates", "/api/v1/templates/x",
    "/api/v1/analyze", "/api/v1/parse-query", "/api/v1/indexes/spark-llm-calls/describe/x",
    "/api/v1/spark-llm-calls/search/", "/api/v1//search", "/api/v1/spark-llm-calls/search.json",
    "/api/v1/indexes/", "/api/v2/indexes", "/api/developer/debug", "/api/developer/pprof/profile",
    "/metrics", "/health/livez", "/health/readyz", "/openapi.json", "/api/v1", "/api/v1/", "/favicon.ico",
    "/api/v1/spark-llm-calls/search%2f..%2fingest", "/api/v1/spark llm/search", "/api/v1/a/b/search",
]


@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE"])
def test_management_and_ingest_are_not_reachable(site, method, path):
    assert verdict(locations(site), method, path.split("?")[0]) == 404


def test_index_delete_and_update_are_refused_on_the_readable_paths(site):
    locs = locations(site)
    assert verdict(locs, "DELETE", "/api/v1/indexes/spark-llm-calls") == 405
    assert verdict(locs, "PUT", "/api/v1/indexes/spark-llm-calls") == 405
    assert verdict(locs, "POST", "/api/v1/indexes") == 405                    # index create


def test_no_session_means_login_or_401_never_content(site):
    by = {pat: body for mod, pat, body in locations(site)}
    assert "error_page 401 = @oauth2_signin;" in by["/ui/"]
    for pat, body in by.items():
        if pat.startswith("^/api/"):
            assert "error_page 401 = @api_unauthorized;" in body
    assert "return 401" in by["@api_unauthorized"]
    for pat in ("/oauth2/", "/oauth2/auth", "@oauth2_signin"):
        assert "proxy_pass http://127.0.0.1:4182;" in by[pat], pat
    assert verdict(locations(site), "GET", "/") == 302 and verdict(locations(site), "GET", "/ui") == 302


def test_responses_are_not_cached_and_bodies_are_small(site):
    tls = tls_server(site)
    assert 'add_header Cache-Control "no-store" always;' in tls
    assert "client_max_body_size 64k;" in tls
    assert "add_header" not in "".join(body for _, _, body in locations(site))   # a location add_header would drop it
    assert "include snippets/tls-common.conf;" in tls
    assert tls.count("limit_req zone=traces_req") == 3 and "limit_req zone=traces_auth" in tls


def test_port_80_is_acme_and_redirect_only(site):
    http = site[site.index("listen 80;"):site.index("listen 443 ssl")]
    assert "/.well-known/acme-challenge/" in http and "return 301 https://$host$request_uri;" in http
    assert "proxy_pass" not in http


def test_acme_stub_serves_nothing_but_the_challenge(tmp_path):
    r, stub = render(tmp_path, COV / "nginx/bootstrap/70-traces-acme.tmpl", SPARK_TRACES_HOST="traces.example.com")
    assert r.returncode == 0 and "server_name traces.example.com;" in stub
    assert "proxy_pass" not in stub and "listen 443" not in stub and "/.well-known/acme-challenge/" in stub


def test_oauth2_proxy_instance_is_separate_and_group_gated(tmp_path):
    r, cfg = render(tmp_path, COV / "oauth2-proxy/oauth2-proxy-traces.cfg.tmpl", SPARK_TRACES_HOST="traces.example.com")
    assert r.returncode == 0, r.stderr

    def val(k):
        return re.search(rf"^{k}\s*=\s*(.+)$", cfg, re.M).group(1).strip()
    assert val("http_address") == '"127.0.0.1:4182"' and val("allowed_groups") == '["traces-viewers"]'
    assert val("client_id") == '"traces"' and val("cookie_name") == '"_oauth2_proxy_traces"'
    assert val("redirect_url") == '"https://traces.example.com/oauth2/callback"'
    digest = (COV / "oauth2-proxy/oauth2-proxy-digest.cfg.tmpl").read_text()
    telemetry = (COV / "oauth2-proxy/oauth2-proxy.cfg.tmpl").read_text()
    for other in (digest, telemetry):                       # no shared listener or cookie: a session opens one site
        assert "4182" not in other and "_oauth2_proxy_traces" not in other
    unit = (COV / "oauth2-proxy/oauth2-proxy-traces.service.tmpl").read_text()
    assert "/etc/oauth2-proxy-traces/" in unit and "/etc/oauth2-proxy-digest" not in unit
    assert not re.search(r"^(client_secret|cookie_secret)\s*=", cfg, re.M)        # secrets come from files only


def test_dark_mode_is_one_inline_style_on_the_ui_page_only(site):
    """The dark scheme is CSS added to the UI's HTML, only when the browser prefers dark; no
    script, no external resource, and only in the /ui/ location."""
    tls = tls_server(site)
    assert tls.count("sub_filter '") == 1
    rule = re.search(r"sub_filter '</head>' '([^']*)';", tls).group(1)
    assert rule.startswith("<style>@media (prefers-color-scheme: dark){") and rule.endswith("</style></head>")
    assert "<script" not in rule and "url(" not in rule and "http" not in rule and "$" not in rule
    ui = next(body for _mod, pattern, body in locations(site) if pattern == "/ui/")
    assert "sub_filter" in ui and 'proxy_set_header Accept-Encoding "";' in ui
