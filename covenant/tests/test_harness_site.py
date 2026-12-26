"""covenant/nginx/sites-available/80-harness.tmpl: the login-gated site of the web harness.

The app behind this site has no login of its own: it keys each user's data on X-Forwarded-User, takes the
admin role from X-Forwarded-Groups, and trusts both only on a request that carries the shared edge secret.
So the site must be an allow-list of the app's routes in which every proxied location needs a session,
names its methods, sets the identity headers from auth_request only and includes the secret. Offline: the
template is rendered with scripts/render.sh and site.env.example (harness on, fake example host) and its text
is checked; request paths are matched against the rendered location patterns the way nginx selects them
(helpers of test_traces_site.py). Run:
    python3 -m pytest covenant/tests -q -p no:cacheprovider
"""
import re

import pytest

import test_traces_site as ts
from test_traces_site import COV, REPO, allowed_methods, example_value, locations, render, tls_server

HOST = "harness.example.com"
APP = REPO / "walter/harness/web/app"
EDGE_AUTH = "/etc/nginx-secrets/harness-edge-auth.conf"
IDS = {"cid": "c_0123456789abcdef", "tid": "t_0123456789abcdef", "aid": "a_0123456789abcdef",
       "kid": "k_0123456789abcdef", "slug": "sectel-2", "tool": "search_calls", "path:path": "js/app.js",
       "fid": "f_0123456789abcdef", "name": "review-2"}
SSE = "^/api/v1/turns/t_[0-9a-f]{16}/events$"
UPLOAD = "^/api/v1/conversations/c_[0-9a-f]{16}/files$"
# Routes of the app that the edge must never serve: the backend's healthcheck, the development login, and the
# two scrape routes, which have a bearer token of their own instead of the edge secret (ARCHITECTURE.md 7.8).
NOT_PROXIED = ("/healthz", "/dev/login", "/metrics", "/readyz")
N_LOCATIONS = 23                  # proxied locations: 14 of version 1, 9 of version 2 (ARCHITECTURE.md 15.2)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    r, text = render(tmp_path_factory.mktemp("harness-site"), COV / "nginx/sites-available/80-harness.tmpl",
                     SPARK_HARNESS_HOST=HOST)
    assert r.returncode == 0, r.stderr
    return text


def backend(site):
    wg = example_value("BACKEND_WG_IP")
    return [(mod, pat, body) for mod, pat, body in locations(site) if f"proxy_pass http://{wg}" in body]


def verdict(site, method, path):
    """What the site does with METHOD PATH (the decoded path, nginx's $uri) for a signed-in user."""
    guard = re.search(r'^    if \(\$uri ~ "([^"]+)"\) \{ return (\d+); \}$', tls_server(site), re.M)
    if guard and re.search(guard.group(1), path):          # server-level: runs before a location is chosen
        return int(guard.group(2))
    return ts.verdict(locations(site), method, path)


def app_routes():
    """(path, method) of every route the app declares, production and development."""
    out = []
    for name, prefix in (("api.py", ""), ("api_admin.py", "/api/v1/admin"), ("api_files.py", ""),
                         ("api_observe.py", "")):
        text = (APP / name).read_text()
        # the handler is a name or one call (`handler(core, trace)`)
        for m in re.finditer(r'\b[Rr]oute\("(/[^"]*)",\s*(?:\w+\([^()]*\)|\w+),\s*(?:methods=)?\["(\w+)"\]', text):
            out.append((prefix + m.group(1), m.group(2)))
    return out


def concrete(path):
    return re.sub(r"\{([^}]+)\}", lambda m: IDS[m.group(1)], path)


def test_renders_only_its_own_variables_and_proxies_only_the_app(site):
    assert "${" not in site and "@@" not in site
    assert site.count(f"server_name {HOST};") == 2
    wg, port = example_value("BACKEND_WG_IP"), example_value("HARNESS_PORT")
    assert port == "3500" and site.count(f"proxy_pass http://{wg}:{port}$uri$is_args$args;") == N_LOCATIONS
    assert not re.search(r"proxy_pass http://(?!127\.0\.0\.1:4183|" + re.escape(f"{wg}:{port}") + r")", site)
    # the app's side services are loopback on Walter: the edge has no route to them
    for port in ("3510", "3511", "3520", "4000", "3400", "7280"):
        assert port not in re.sub(r"#.*", "", site), port
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", (COV / "nginx/sites-available/80-harness.tmpl").read_text()))
    assert used == {"SPARK_HARNESS_HOST", "BACKEND_WG_IP", "HARNESS_PORT", "OAUTH2_PROXY_HARNESS_CLIENT_ID",
                    "HARNESS_GROUP"}


def test_every_backend_location_needs_a_session_names_its_methods_and_carries_the_secret(site):
    locs = backend(site)
    assert len(locs) == N_LOCATIONS
    for mod, pat, body in locs:
        assert "auth_request /oauth2/auth;" in body, pat
        assert allowed_methods(body), pat
        # the method check comes first, and nginx evaluates `if ... return` in the rewrite phase
        assert body.index("if ($request_method") < body.index("auth_request") < body.index("proxy_pass"), pat
        assert "$request_uri" not in body, pat                  # $uri: the normalized path the location matched
        assert re.search(r"limit_req zone=harness_(req|turn) ", body), pat
        assert f"include {EDGE_AUTH};" in body, pat
        assert body.index("include snippets/proxy-common.conf;") < body.index(f"include {EDGE_AUTH};"), pat
        assert "error_page 401 = @" in body, pat
    # no location that reaches the app is outside the list above: the only other proxy target is oauth2-proxy
    for mod, pat, body in locations(site):
        if (mod, pat, body) not in locs:
            assert "nginx-secrets" not in body and "X-Forwarded-User" not in body, pat
            assert "proxy_pass http://127.0.0.1:4183;" in body or re.search(r"return (401|404)", body), pat


def test_identity_reaches_the_app_only_from_auth_request(site):
    """The user id keys every conversation and the groups decide who is an admin. Both come from the auth_request
    subrequest's answer (oauth2-proxy) and from nowhere else: a client's own copy of any identity header, of the
    edge secret or of a credential is overwritten or cleared in every proxied location."""
    tls = tls_server(site)
    assert "auth_request_set $auth_user  $upstream_http_x_auth_request_user;" in tls
    assert "auth_request_set $auth_email $upstream_http_x_auth_request_email;" in tls
    assert "auth_request_set $auth_groups $upstream_http_x_auth_request_groups;" in tls
    assert len(re.findall(r"\$auth_(user|email|groups)\b", tls)) == 3 + 3 * N_LOCATIONS
    for mod, pat, body in backend(site):
        set_ = dict(re.findall(r"proxy_set_header\s+([\w-]+)\s+(\S+);", body))
        assert set_["X-Forwarded-User"] == "$auth_user" and set_["X-Forwarded-Email"] == "$auth_email", pat
        assert set_["X-Forwarded-Groups"] == "$auth_groups", pat
        for h in ("X-Auth-Request-User", "X-Auth-Request-Email", "X-Auth-Request-Groups",
                  "X-Auth-Request-Preferred-Username", "X-HTTP-Method-Override", "Cookie", "Authorization"):
            assert set_.get(h) == '""', (pat, h)
        # no header of the request is copied into an identity header
        assert not re.search(r"proxy_set_header X-(Forwarded-(User|Email|Groups)|Harness-\S+)\s+\$(http|arg|cookie)_", body), pat
        # the secret's header is set by the include and by nothing in the site: a value never appears here
        assert "X-Harness-Edge-Auth" not in body, pat
    assert "X-Harness-Edge-Auth" not in re.sub(r"#.*", "", site)
    # nginx does not pass a request header on once proxy_set_header names it, so the include replaces a
    # client's X-Harness-Edge-Auth. What the include holds is checked in test_harness_deploy.py.


def test_the_site_serves_exactly_the_routes_the_app_has(site):
    """Every production route of the app (walter/harness/web/app/api.py, api_admin.py, api_files.py,
    api_observe.py) passes the edge with the methods it takes and with no other. /healthz is the backend's
    healthcheck, /dev/login exists only in development mode, /metrics and /readyz are for the backend's own
    Prometheus: none of the four is reachable."""
    routes = app_routes()
    assert len(routes) == 44 and all((path, "GET") in routes for path in NOT_PROXIED)
    # every declaration was read (one this parser cannot see would go unchecked), and no other module has routes
    calls = {p.name: len(re.findall(r'\b[Rr]oute\(\s*"/[^"]*",', p.read_text())) for p in APP.rglob("*.py")}
    assert {n for n, c in calls.items() if c} == {"api.py", "api_admin.py", "api_files.py", "api_observe.py"}
    assert sum(calls.values()) == len(routes)
    by_path = {}
    for path, method in routes:
        by_path.setdefault(path, set()).add(method)
    for path, methods in by_path.items():
        url = concrete(path)
        if path in NOT_PROXIED:
            for m in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
                assert verdict(site, m, url) == 404, (m, path)
            continue
        want = methods | ({"HEAD"} if "GET" in methods else set())
        for m in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"):
            assert verdict(site, m, url) == ("proxy" if m in want else 405), (m, path)
    # and nothing the app does not have: every backend location matches at least one route
    urls = [concrete(p) for p in by_path]
    for mod, pat, body in backend(site):
        assert [u for u in urls if ts.select(locations(site), u)[0] == pat], pat


@pytest.mark.parametrize("path", [
    "/healthz", "/dev/login", "/dev", "/index.html", "/favicon.ico", "/metrics", "/api", "/api/", "/api/v1",
    "/readyz", "/metrics/", "/readyz/", "/metrics/x", "/api/v1/metrics", "/api/v1/readyz", "/Metrics",
    "/api/v1/conversations/c_0123456789abcdef/files/", "/api/v1/conversations/c_0123456789abcdef/files/x",
    "/api/v1/conversations/c_0123456789abcdef/file", "/api/v1/conversations/f_0123456789abcdef/files",
    "/api/v1/conversations/c_0123456789abcdef/artifacts/", "/api/v1/conversations/c_0123456789abcdef/artifact",
    "/api/v1/files", "/api/v1/files/", "/api/v1/files/f_0123456789abcde", "/api/v1/files/f_0123456789abcdef0",
    "/api/v1/files/F_0123456789ABCDEF", "/api/v1/files/c_0123456789abcdef", "/api/v1/files/f_0123456789abcdef/",
    "/api/v1/files/f_0123456789abcdef/content/", "/api/v1/files/f_0123456789abcdef/raw",
    "/api/v1/files/f_0123456789abcdef/content/1", "/api/v1/files/../admin/routing/x",
    "/api/v1/turns/t_0123456789abcdef/trace/", "/api/v1/turns/t_0123456789abcdef/traces",
    "/api/v1/turns/c_0123456789abcdef/trace", "/api/v1/teams/", "/api/v1/teams/Review", "/api/v1/teams/2review",
    "/api/v1/teams/-review", "/api/v1/teams/my.review", "/api/v1/teams/a/b", "/api/v1/teams/a b",
    "/api/v1/teams/" + "a" * 25, "/api/v1/teams/review/", "/api/v1/admin/routing/", "/api/v1/admin/routing/hold/",
    "/api/v1/admin/routing/coder", "/api/v1/admin/routing/hold/coder", "/api/v1/routing",
    "/api/v1/", "/api/v2/me", "/api/v1/me/", "/api/v1/me.json", "/api/v1/admin", "/api/v1/admin/",
    "/api/v1/admin/settings/", "/api/v1/admin/audit/x", "/api/v1/admin/search", "/api/v1/admin/search/secret/x",
    "/api/v1/conversations/", "/api/v1/conversations/c_0123456789abcde", "/api/v1/conversations/c_0123456789abcdef0",
    "/api/v1/conversations/C_0123456789ABCDEF", "/api/v1/conversations/t_0123456789abcdef",
    "/api/v1/conversations/c_0123456789abcdef/", "/api/v1/conversations/c_0123456789abcdef/turns/",
    "/api/v1/conversations/c_0123456789abcdef/events", "/api/v1/conversations/../admin/settings",
    "/api/v1/turns", "/api/v1/turns/", "/api/v1/turns/t_0123456789abcdef/events/",
    "/api/v1/turns/t_0123456789abcdef/approvals", "/api/v1/turns/t_0123456789abcdef/approvals/k_0123456789abcdef",
    "/api/v1/turns/c_0123456789abcdef/events", "/api/v1/tool-calls", "/api/v1/tool-calls/a_0123456789abcdef",
    "/api/v1/admin/mcp", "/api/v1/admin/mcp/servers/", "/api/v1/admin/mcp/servers/-x", "/api/v1/admin/mcp/servers/UP",
    "/api/v1/admin/mcp/servers/a b", "/api/v1/admin/mcp/servers/a/b", "/api/v1/admin/mcp/servers/" + "a" * 65,
    "/api/v1/admin/mcp/servers/sectel/refresh/", "/api/v1/admin/mcp/servers/sectel/tools",
    "/api/v1/admin/mcp/servers/sectel/tools/", "/api/v1/admin/mcp/servers/sectel/tools/a/b",
    "/api/v1/admin/mcp/servers/sectel/tools/a\"b", "/api/v1/admin/mcp/servers/sectel/tools/" + "a" * 129,
    "/mcp", "/mcp/", "/search", "/static", "/oauth2", "/.env", "/.git/config",
])
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_a_path_the_app_does_not_have_is_not_proxied(site, method, path):
    assert verdict(site, method, path) == 404


@pytest.mark.parametrize("path", ["/api/v1/me\n", "/api/v1/me\r\n", "/api/v1/me\x00", "/static/a\nb", "/\n",
                                  "/api/v1/conversations\n", "/api/v1/admin/mcp/servers/sectel/tools/x\n",
                                  "/api/v1/turns/t_0123456789abcdef/events\n", "/api/v1/me\x7f", "/static/\t",
                                  "/api/v1/conversations/c_0123456789abcdef/files\n", "/api/v1/teams/review\n",
                                  "/api/v1/files/f_0123456789abcdef/content\n", "/api/v1/admin/routing/hold\n"])
def test_a_control_character_in_the_path_is_refused_before_any_location(site, path):
    """`$` in a location regex also matches before a final newline, and a prefix location matches anything: without
    the server-level check a path ending in %0A would reach the app's request line through $uri."""
    tls = tls_server(site)
    assert '    if ($uri ~ "[\\x00-\\x1f\\x7f]") { return 400; }' in tls
    assert tls.index("if ($uri ~") < tls.index("location ")
    for method in ("GET", "POST", "DELETE"):
        assert verdict(site, method, path) == 400
    # the check is what refuses it: the locations alone would have let a trailing newline through
    assert ts.select(locations(site), "/api/v1/me\n")[0] != "/"


def test_location_patterns_are_anchored_at_both_ends(site):
    for mod, pat, body in locations(site):
        if mod == "~":
            assert pat.startswith("^/api/v1/") and pat.endswith("$"), pat
            assert ".*" not in pat and ".+" not in pat and r"\S" not in pat and "[^" not in pat, pat


def test_the_event_stream_is_not_buffered_and_outlives_a_long_turn(site):
    by = {pat: body for mod, pat, body in locations(site)}
    sse = by[SSE]
    assert allowed_methods(sse) == {"GET", "HEAD"}
    for line in ("proxy_buffering    off;", "proxy_cache        off;", "gzip               off;",
                 "proxy_read_timeout 1h;", "proxy_send_timeout 1h;", 'proxy_set_header Connection "";',
                 "limit_conn harness_conn 12;"):
        assert line in sse, line
    assert "proxy_http_version 1.1;" in (COV / "nginx/snippets/proxy-common.conf").read_text()
    # the app sends a comment line every 15 s, far inside the read timeout; nothing here closes an idle stream
    assert '"HEARTBEAT_S": (15, None),' in (APP / "contracts.py").read_text()
    assert "limit_conn_zone $binary_remote_addr zone=harness_conn:1m;" in site
    # only this location is unbuffered or long-lived: an ordinary call keeps nginx's defaults or a short timeout
    for pat, body in by.items():
        if pat != SSE:
            assert "proxy_buffering" not in body and "1h" not in body and "limit_conn" not in body, pat
            t = re.search(r"proxy_read_timeout (\d+)s;", body)
            assert t is None or int(t.group(1)) <= 90, pat
    assert "proxy_request_buffering" not in site and "sub_filter" not in site


def test_the_apps_security_headers_reach_the_browser_once_and_unweakened(site):
    """The app sends its own CSP, X-Content-Type-Options, Referrer-Policy (no-referrer), X-Frame-Options,
    Cross-Origin-* and Cache-Control. tls-common.conf adds X-Content-Type-Options and a weaker Referrer-Policy at
    server level: a location with an add_header of its own does not inherit those, so each proxied location
    declares exactly one, the header the app cannot know."""
    main = (APP / "main.py").read_text()
    app_headers = set(re.findall(r'^\s+"([A-Z][\w-]+)":\s', main[main.index("SEC_HEADERS"):], re.M))
    assert {"Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options"} <= app_headers
    assert '"Referrer-Policy": "no-referrer"' in main
    common = (COV / "nginx/snippets/tls-common.conf").read_text()
    inherited = set(re.findall(r"^add_header (\S+)", common, re.M))
    assert inherited & app_headers == {"X-Content-Type-Options", "Referrer-Policy"}      # why the next lines matter
    for mod, pat, body in backend(site):
        added = re.findall(r"^\s*add_header (\S+) (.*);$", body, re.M)
        assert added == [("Strict-Transport-Security", '"max-age=31536000; includeSubDomains" always')], pat
    hsts = re.search(r"^add_header Strict-Transport-Security (.*);$", common, re.M).group(1)
    assert hsts == '"max-age=31536000; includeSubDomains" always'                     # the same value as elsewhere
    # nothing hides, rewrites or replaces a header of the app's
    code = re.sub(r"#.*", "", site)
    assert "proxy_hide_header" not in code and "more_set_headers" not in code and "proxy_cookie" not in code
    assert not [h for h in re.findall(r"add_header (\S+)", code) if h in app_headers]
    assert "Content-Security-Policy" not in code and "Cache-Control" not in code


def test_no_session_means_login_or_401_never_content(site):
    by = {(mod + " " + pat).strip(): body for mod, pat, body in locations(site)}
    assert "error_page 401 = @oauth2_signin;" in by["= /"]
    for pat, body in by.items():
        if "/api/" in pat or pat == "/static/":
            assert "error_page 401 = @api_unauthorized;" in body, pat
    assert "return 401" in by["@api_unauthorized"]
    for pat in ("/oauth2/", "= /oauth2/auth", "@oauth2_signin"):
        assert "proxy_pass http://127.0.0.1:4183;" in by[pat], pat
    assert "internal;" in by["= /oauth2/auth"]
    assert re.fullmatch(r"\s*(#[^\n]*\n\s*)*return 404;\s*", by["/"])


def test_bodies_are_small_and_turns_are_rate_limited(site):
    tls = tls_server(site)
    assert "client_max_body_size 64k;" in tls and "include snippets/tls-common.conf;" in tls
    assert '"BODY_BYTES": (65_536, None),' in (APP / "contracts.py").read_text()
    by = {pat: body for mod, pat, body in locations(site)}
    turn = by["^/api/v1/conversations/c_[0-9a-f]{16}/turns$"]
    assert "limit_req zone=harness_turn burst=10 nodelay;" in turn and allowed_methods(turn) == {"POST"}
    assert "limit_req_zone  $binary_remote_addr zone=harness_turn:1m rate=20r/m;" in site
    assert tls.count("limit_req zone=harness_auth") == 2
    for zone in ("harness_req", "harness_auth", "harness_turn", "harness_conn"):     # no other site's bucket
        assert site.count(f"zone={zone}:1m") == 1
    others = "".join(p.read_text() for p in (COV / "nginx").rglob("*.tmpl") if "harness" not in p.name)
    assert "harness" not in others and "4183" not in others


def test_only_the_upload_location_takes_a_larger_body_and_it_is_the_apps_own_limit(site):
    """An upload is a JSON body with the file's text (ARCHITECTURE.md 7.7): that one location takes the app's
    UPLOAD_BODY_BYTES, and every other location keeps the server's 64k."""
    contracts = (APP / "contracts.py").read_text()
    limit = int(re.search(r'"UPLOAD_BODY_BYTES": \(([\d_]+), None\),', contracts).group(1))
    assert limit == 2 * 1024 * 1024                                         # nginx reads `2m` as 2 * 1024 * 1024
    by = {pat: body for mod, pat, body in locations(site)}
    upload = by[UPLOAD]
    assert re.findall(r"client_max_body_size (\S+);", upload) == ["2m"]
    assert allowed_methods(upload) == {"GET", "HEAD", "POST"}
    assert "limit_req zone=harness_req burst=60 nodelay;" in upload        # the per-user upload limit is the app's
    # The sign-in check of an upload is a subrequest, and nginx holds the upload's Content-Length against the
    # limit of ITS location as well: with the server's 64k every larger upload is a 500.
    assert re.findall(r"client_max_body_size (\S+);", by["/oauth2/auth"]) == ["2m"]
    assert re.findall(r"^\s*client_max_body_size (\S+);", site, re.M) == ["64k", "2m", "2m"]
    for pat, body in by.items():
        if pat not in (UPLOAD, "/oauth2/auth"):
            assert "client_max_body_size" not in body, pat
    # saving an answer names a message and holds no text: it keeps the small limit
    assert "^/api/v1/conversations/c_[0-9a-f]{16}/artifacts$" in by


def test_the_scrape_routes_have_no_location(site):
    """/metrics and /readyz are behind a bearer token of their own, not the edge secret, and are scraped on the
    backend. A location for either would put them behind the gate with the edge secret attached, and every
    signed-in user could then try tokens against them: the site must not name them at all."""
    code = re.sub(r"#.*", "", site)
    assert "metrics" not in code and "readyz" not in code and "healthz" not in code
    for path in ("/metrics", "/readyz"):
        assert ts.select(locations(site), path)[0] == "/"                   # the catch-all, which is 404
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            assert verdict(site, method, path) == 404, (method, path)
    # the app does have them, without the edge's checks: that is why the edge must not
    observe = (APP / "api_observe.py").read_text()
    assert 'Route("/metrics", metrics, methods=["GET"])' in observe
    assert 'Route("/readyz", readyz, methods=["GET"])' in observe
    # no proxied location lets a client's Authorization through, so the scrape token cannot be tried through
    # another path either
    for mod, pat, body in backend(site):
        assert 'proxy_set_header Authorization "";' in body, pat


def test_version_2_routes_have_the_locations_and_methods_of_the_design(site):
    """The table of ARCHITECTURE.md 15.2, row by row."""
    want = {
        ("~", "^/api/v1/conversations/c_[0-9a-f]{16}/files$"): {"GET", "HEAD", "POST"},
        ("~", "^/api/v1/conversations/c_[0-9a-f]{16}/artifacts$"): {"POST"},
        ("~", "^/api/v1/files/f_[0-9a-f]{16}$"): {"GET", "HEAD", "PATCH", "DELETE"},
        ("~", "^/api/v1/files/f_[0-9a-f]{16}/content$"): {"GET", "HEAD"},
        ("~", "^/api/v1/turns/t_[0-9a-f]{16}/trace$"): {"GET", "HEAD"},
        ("=", "/api/v1/teams"): {"GET", "HEAD"},
        ("~", "^/api/v1/teams/[a-z][a-z0-9-]{0,23}$"): {"PUT", "DELETE"},
        ("=", "/api/v1/admin/routing"): {"GET", "HEAD"},
        ("=", "/api/v1/admin/routing/hold"): {"POST"},
    }
    have = {(mod, pat): allowed_methods(body) for mod, pat, body in backend(site)}
    for key, methods in want.items():
        assert have.get(key) == methods, key
    assert len(have) == N_LOCATIONS
    # the patterns are the app's own: a team name and a file id as the app defines them
    contracts = (APP / "contracts.py").read_text()
    assert 'TEAM_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}\\Z")' in contracts  # \Z: the app also refuses a trailing newline
    assert 'FILE_ID_RE = re.compile(r"^f_[0-9a-f]{16}$")' in contracts
    # a download is never rewritten here: the app's own sandbox CSP and Content-Disposition reach the browser
    content = dict((pat, body) for mod, pat, body in backend(site))["^/api/v1/files/f_[0-9a-f]{16}/content$"]
    assert "proxy_hide_header" not in content and "Content-Disposition" not in content


def test_port_80_is_acme_and_redirect_only(site):
    http = site[site.index("listen 80;"):site.index("listen 443 ssl")]
    assert "/.well-known/acme-challenge/" in http and "return 301 https://$host$request_uri;" in http
    assert "proxy_pass" not in http and "nginx-secrets" not in http


def test_acme_stub_serves_nothing_but_the_challenge_and_needs_no_secret(tmp_path):
    r, stub = render(tmp_path, COV / "nginx/bootstrap/80-harness-acme.tmpl", SPARK_HARNESS_HOST=HOST)
    assert r.returncode == 0 and f"server_name {HOST};" in stub
    assert "proxy_pass" not in stub and "listen 443" not in stub and "/.well-known/acme-challenge/" in stub
    assert "include" not in re.sub(r"#.*", "", stub)             # loads without the edge secret and without a cert


def test_oauth2_proxy_instance_is_separate_group_gated_and_sends_the_groups(tmp_path):
    r, cfg = render(tmp_path, COV / "oauth2-proxy/oauth2-proxy-harness.cfg.tmpl", SPARK_HARNESS_HOST=HOST)
    assert r.returncode == 0, r.stderr

    def val(k):
        return re.search(rf"^{k}\s*=\s*(.+)$", cfg, re.M).group(1).strip()
    assert val("http_address") == '"127.0.0.1:4183"' and val("allowed_groups") == '["harness-users"]'
    assert val("client_id") == '"harness"' and val("cookie_name") == '"_oauth2_proxy_harness"'
    assert val("redirect_url") == f'"https://{HOST}/oauth2/callback"'
    assert val("set_xauthrequest") == "true" and "groups" in val("scope")
    assert val("upstreams") == '["static://202"]'
    # the cookie is this host's alone: a session of another gated site opens nothing here
    assert val("cookie_domains") == f'["{HOST}"]' and val("cookie_secure") == "true"
    for other in ("oauth2-proxy.cfg.tmpl", "oauth2-proxy-digest.cfg.tmpl", "oauth2-proxy-traces.cfg.tmpl"):
        text = (COV / "oauth2-proxy" / other).read_text()
        assert "4183" not in text and "_oauth2_proxy_harness" not in text and "HARNESS" not in text, other
    unit = (COV / "oauth2-proxy/oauth2-proxy-harness.service.tmpl").read_text()
    assert "/etc/oauth2-proxy-harness/" in unit and "/etc/oauth2-proxy-traces" not in unit
    assert not re.search(r"^(client_secret|cookie_secret)\s*=", cfg, re.M)        # secrets come from files only
