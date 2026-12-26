"""What version 2 changes in front of the routes (7.7, 7.8, 13): one content-type rule with no
exception, the download policy as the only CSP a route may set, the two token routes outside the two
checks, the scrape token in the configuration, and the three new settings."""

import logging

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from web_harness import config as config_module
from web_harness import contracts
from web_harness.main import SEC_HEADERS, TOKEN_PATHS, Guard

PAGE_CSP = SEC_HEADERS["Content-Security-Policy"]
TOKEN = "t" * 32


# --- the content-type rule ----------------------------------------------------------------------------------
def test_guard_has_one_content_type_rule(h, routes):
    """7.7: an upload is JSON like everything else. No path, known or not, is excused: a multipart or a
    raw body is 415 before any route sees it."""
    paths = [(m, p) for m, p in routes if m in ("POST", "PUT", "PATCH", "DELETE")]
    paths += [
        ("POST", "/api/v1/conversations/c_00000000000000aa/files"),  # the upload route of 7.7
        ("PUT", "/api/v1/files/f_00000000000000aa"),
        ("POST", "/api/v1/files/f_00000000000000aa/restore"),
        ("DELETE", "/api/v1/files/f_00000000000000aa"),
        ("POST", "/api/v1/turns/t_00000000000000aa/save"),
        ("POST", "/metrics"), ("POST", "/no/such/path"),
    ]  # fmt: skip
    for content_type in ("multipart/form-data; boundary=x", "application/octet-stream", "text/plain",
                         "application/x-www-form-urlencoded", "text/markdown", "application/jsonx", ""):  # fmt: skip
        for method, path in paths:
            if path in TOKEN_PATHS:
                continue  # outside the two checks: the router answers (405 here)
            headers = h.headers("root-admin")
            if content_type:
                headers["Content-Type"] = content_type
            r = h.client.request(method, path, headers=headers, content=b"{}")
            assert r.status_code == 415 and r.json()["error"]["code"] == "bad_content_type", (method, path, content_type)
    # the one accepted type, with or without a parameter, in any case
    for content_type in ("application/json", "application/json; charset=utf-8", "Application/JSON"):
        r = h.client.post("/api/v1/conversations", headers={**h.headers(), "Content-Type": content_type},
                          content=b'{"mode": "single", "model": "coder"}')  # fmt: skip
        assert r.status_code == 201, content_type


def test_a_cross_site_upload_is_refused_like_any_other_request(h):
    r = h.request("POST", "/api/v1/conversations/c_00000000000000aa/files", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "cross_site"


# --- the route's own CSP ------------------------------------------------------------------------------------
def guarded(h, **csp_by_path) -> TestClient:
    def route(path, policy):
        async def endpoint(request):
            headers = {} if policy is None else {"Content-Security-Policy": policy}
            return PlainTextResponse("content", headers={**headers, "X-Frame-Options": "ALLOWALL"})

        return Route(path, endpoint)

    app = Starlette(routes=[route("/" + name, policy) for name, policy in csp_by_path.items()])
    return TestClient(Guard(app, h.core), base_url="https://harness.example.com")


def test_a_route_s_csp_is_kept_only_when_it_is_the_download_policy(h):
    assert contracts.DOWNLOAD_CSP == "default-src 'none'; sandbox"
    client = guarded(h, download=contracts.DOWNLOAD_CSP, loose="default-src *; script-src 'unsafe-inline'",
                     near=contracts.DOWNLOAD_CSP + "; script-src 'self'", spaced=" " + contracts.DOWNLOAD_CSP,
                     empty="", none=None)  # fmt: skip
    seen = {}
    for name in ("download", "loose", "near", "spaced", "empty", "none"):
        r = client.get("/" + name, headers=h.headers())
        assert r.status_code == 200
        assert len(r.headers.get_list("content-security-policy")) == 1  # one policy, never two to choose from
        assert r.headers["x-frame-options"] == "DENY"  # every other security header is the Guard's
        seen[name] = r.headers["content-security-policy"]
    assert seen["download"] == contracts.DOWNLOAD_CSP  # stricter than the page's: kept
    for name in ("loose", "near", "spaced", "empty", "none"):
        assert seen[name] == PAGE_CSP, name  # anything else a route sets is replaced


def test_no_route_of_the_core_answers_with_the_download_policy(h, routes):
    for method, path in routes:
        r = h.request(method, path, "root-admin")
        assert r.headers["content-security-policy"] == PAGE_CSP, (method, path)


# --- /metrics and /readyz -------------------------------------------------------------------------------------
def test_the_token_routes_are_outside_the_two_checks_and_nothing_else_is(h):
    """7.8: they have their own check (the observe module's routes). The Guard lets them through with no
    edge secret and no identity; while no module serves them the router answers 404."""
    assert TOKEN_PATHS == ("/metrics", "/readyz")
    for path in TOKEN_PATHS:
        r = h.client.get(path)  # no edge secret, no identity
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"  # the router's answer, not a 401
        assert r.headers["content-security-policy"] == PAGE_CSP and r.headers["x-frame-options"] == "DENY"
        r = h.client.post(path, content=b"x", headers={"Content-Type": "text/plain", "Sec-Fetch-Site": "cross-site"})
        assert r.status_code in (404, 405)
    # nothing near them is excused
    for path in ("/metrics/", "/metrics/x", "/readyz/", "/api/v1/metrics", "/Metrics", "/metricsz", "/api/v1/me", "/",
                 "/static/app.js"):  # fmt: skip
        r = h.client.get(path)
        assert r.status_code == 401 and r.json()["error"]["code"] == "no_edge_auth", path


def test_a_token_route_gets_no_identity_from_the_guard(h):
    """What a module mounts there sees a request the Guard did not identify: forged identity headers on a
    scrape are not an identity."""
    from web_harness import api

    seen = []

    async def endpoint(request):
        seen.append(request.scope.get(api.IDENTITY_KEY))
        return PlainTextResponse("ok")

    client = TestClient(Guard(Starlette(routes=[Route("/metrics", endpoint)]), h.core), base_url="https://harness.example.com")
    assert client.get("/metrics", headers=h.headers("root-admin")).status_code == 200
    assert seen == [None]


def test_an_answered_scrape_is_not_in_the_access_log(h, caplog):
    async def endpoint(request):
        return PlainTextResponse("ok")

    client = TestClient(Guard(Starlette(routes=[Route("/metrics", endpoint)]), h.core), base_url="https://harness.example.com")
    with caplog.at_level(logging.INFO, logger="web_harness.access"):
        client.get("/metrics")  # 200: every few seconds and always the same
        client.get("/readyz")  # 404 here: logged
        client.get("/healthz")
    lines = [r.getMessage() for r in caplog.records if r.name == "web_harness.access"]
    assert len(lines) == 1 and lines[0].startswith("GET /readyz 404")


# --- METRICS_TOKEN_FILE ---------------------------------------------------------------------------------------
def base_env(tmp_path) -> dict:
    edge = tmp_path / "edge-auth"
    edge.write_text("e" * 32 + "\n", encoding="utf-8")
    return {"STATE_DIR": str(tmp_path / "state"), "EDGE_AUTH_FILE": str(edge), "HARNESS_ENGINE": "dev"}


def test_metrics_token_file_is_in_the_configuration(tmp_path):
    env = base_env(tmp_path)
    config = config_module.load(env)
    assert config.metrics_token_file is None and config_module.read_metrics_token(config) is None  # the routes are off
    config = config_module.load({**env, "METRICS_TOKEN_FILE": ""})
    assert config.metrics_token_file is None

    path = tmp_path / "metrics-token"
    config = config_module.load({**env, "METRICS_TOKEN_FILE": str(path)})  # a file that is not there yet: no error
    assert config.metrics_token_file == path and config_module.read_metrics_token(config) is None
    path.write_text(TOKEN + "\n", encoding="utf-8")
    assert config_module.read_metrics_token(config) == TOKEN  # read when asked: the file can change
    path.write_text("t" * 31 + "\n", encoding="utf-8")
    assert config_module.read_metrics_token(config) is None  # shorter than 32 characters: off
    path.write_text("", encoding="utf-8")
    assert config_module.read_metrics_token(config) is None


def test_the_metrics_token_never_opens_a_route_of_the_app(harness, tmp_path):
    """It is not the edge secret: presenting it where the edge secret belongs is 401."""
    path = tmp_path / "metrics-token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    h = harness(env={"METRICS_TOKEN_FILE": str(path)})
    assert h.core.config.metrics_token_file == path
    headers = {**h.headers(), "X-Harness-Edge-Auth": TOKEN, "Authorization": f"Bearer {TOKEN}"}
    r = h.client.get("/api/v1/me", headers=headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "no_edge_auth"
    assert TOKEN not in h.get("/api/v1/admin/status", "root-admin").text


# --- the settings of version 2 ----------------------------------------------------------------------------------
def test_the_three_new_settings(h):
    body = h.admin("GET", "/api/v1/admin/settings").json()
    assert body["settings"]["swarm.allow_local_root"] is True and body["schema"]["swarm.allow_local_root"]["type"] == "bool"
    assert body["settings"]["files.enabled"] is True and body["schema"]["files.enabled"]["type"] == "bool"
    assert body["settings"]["uploads.default_class"] == "external"
    assert body["schema"]["uploads.default_class"]["enum"] == ["external", "confidential"]
    for key in ("swarm.allow_local_root", "files.enabled", "uploads.default_class"):
        assert body["schema"][key]["default"] == body["settings"][key]

    r = h.admin("PUT", "/api/v1/admin/settings", {"swarm.allow_local_root": False, "files.enabled": False,
                                                  "uploads.default_class": "confidential"})  # fmt: skip
    assert r.status_code == 200
    assert h.core.settings.get("swarm.allow_local_root") is False and h.core.settings.get("files.enabled") is False
    assert h.core.settings.get("uploads.default_class") == "confidential"


@pytest.mark.parametrize("change", [
    {"swarm.allow_local_root": "yes"}, {"swarm.allow_local_root": 1}, {"files.enabled": None}, {"files.enabled": "false"},
    {"uploads.default_class": "internal"}, {"uploads.default_class": "private"}, {"uploads.default_class": "hostile"},
    {"uploads.default_class": ""}, {"uploads.default_class": True}, {"uploads.default_class": ["external"]},
])  # fmt: skip
def test_a_bad_value_of_a_new_setting_is_refused(h, change):
    """An upload is never less than `external` and never classed by a word outside the two choices."""
    r = h.admin("PUT", "/api/v1/admin/settings", change)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_setting", change
    assert h.core.settings.get("uploads.default_class") == "external" and h.core.settings.get("files.enabled") is True


def test_the_catalogue_says_whether_files_are_on(h):
    catalogue = h.get("/api/v1/catalogue").json()
    assert catalogue["files"]["enabled"] is False  # no file store in this app: nothing can be uploaded
    assert catalogue["files"]["default_class"] == "external"
    for key, name in (("upload_chars", "UPLOAD_CHARS"), ("upload_bytes", "UPLOAD_BYTES"), ("per_turn", "FILES_PER_TURN"),
                      ("per_conversation", "FILES_PER_CONVERSATION")):  # fmt: skip
        assert catalogue["files"][key] == contracts.limit(name), key
    limits = catalogue["limits"]
    for key in ("worker_steps", "delegations", "workers_parallel", "swarm_rounds"):
        assert limits[key] == h.core.settings.get("limits." + key), key
    assert limits["team_goal_chars"] == contracts.limit("DELEGATE_GOAL_CHARS")
    assert limits["teams_per_user"] == contracts.limit("TEAMS_PER_USER")
    # with a file store, the setting decides
    h.fake_files()
    assert h.get("/api/v1/catalogue").json()["files"]["enabled"] is True
    h.admin("PUT", "/api/v1/admin/settings", {"files.enabled": False, "uploads.default_class": "confidential"})
    files = h.get("/api/v1/catalogue").json()["files"]
    assert files["enabled"] is False and files["default_class"] == "confidential"
