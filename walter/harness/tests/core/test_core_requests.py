"""Methods, content type, cross-site checks, body limits, security headers, static files, and text in a
request that is no Unicode text (7.1)."""

import json

import pytest

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")  # fmt: skip
SEC = {
    "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "x-frame-options": "DENY",
    "cross-origin-opener-policy": "same-origin", "cross-origin-resource-policy": "same-origin",
    "content-security-policy": CSP,
}  # fmt: skip


def assert_secure(response) -> None:
    for name, value in SEC.items():
        assert response.headers.get(name) == value, (name, response.status_code)
    assert "cache-control" in response.headers


def test_security_headers_on_every_response_errors_included(h, routes):
    assert_secure(h.client.get("/healthz"))
    for method, path in routes:
        for kwargs in ({}, {"user": "root-admin"}, {"secret": None}, {"user": "b ob"}, {"user": None}):
            r = h.request(method, path, **kwargs)
            assert_secure(r)
            if path.startswith("/api/") and not path.endswith("/events"):
                assert r.headers["cache-control"] == "no-store", (method, path)
    assert_secure(h.get("/no/such/route"))
    assert_secure(h.request("PUT", "/api/v1/me"))
    assert_secure(h.request("POST", "/api/v1/conversations", headers={"Content-Type": "text/plain"}))


def test_an_internal_error_is_fixed_text_with_the_headers(h):
    async def broken():
        raise RuntimeError("secret detail: sk-not-a-real-key")

    h.engine.catalogue = broken
    r = h.get("/api/v1/catalogue")
    assert r.status_code == 500
    assert r.json() == {"error": {"code": "internal", "message": "something went wrong on the server"}}
    assert_secure(r)


def test_unknown_routes_and_wrong_methods(h):
    r = h.get("/api/v1/nothing")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    for method, path in (("PUT", "/api/v1/me"), ("POST", "/api/v1/catalogue"), ("DELETE", "/api/v1/conversations"),
                         ("GET", "/api/v1/turns/t_00000000000000aa/stop"), ("POST", "/healthz"),
                         ("POST", "/api/v1/admin/settings")):  # fmt: skip
        r = h.request(method, path, user="root-admin")
        assert r.status_code == 405, (method, path)
        assert r.json()["error"]["code"] == "bad_request" and "allow" in r.headers


def test_state_changing_requests_need_json(h, routes):
    cid = h.conversation()
    for method, path in routes:
        if method == "GET":
            continue
        path = path.replace("c_00000000000000aa", cid)
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            headers = h.headers("root-admin")
            if content_type:
                headers["Content-Type"] = content_type
            r = h.client.request(method, path, headers=headers, content=b"{}")
            assert r.status_code == 415 and r.json()["error"]["code"] == "bad_content_type", (method, path, content_type)
    assert h.get(f"/api/v1/conversations/{cid}").status_code == 200  # the DELETE without JSON did nothing
    r = h.client.post("/api/v1/conversations", headers=h.headers() | {"Content-Type": "application/json; charset=utf-8"},
                      content=json.dumps({"mode": "single", "model": "coder"}))  # fmt: skip
    assert r.status_code == 201


def test_cross_site_requests_are_refused(h, routes):
    cid = h.conversation()
    for method, path in routes:
        if method == "GET":
            continue
        path = path.replace("c_00000000000000aa", cid)
        for site in ("cross-site", "same-site"):
            r = h.request(method, path, "root-admin", headers={"Sec-Fetch-Site": site})
            assert r.status_code == 403 and r.json()["error"]["code"] == "cross_site", (method, path, site)
    for site in ("same-origin", "none"):
        r = h.post("/api/v1/conversations", {"mode": "single", "model": "coder"}, headers={"Sec-Fetch-Site": site})
        assert r.status_code == 201
    assert h.get("/api/v1/me", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200  # reads change nothing


def test_body_limits(h):
    cid = h.conversation()
    url = f"/api/v1/conversations/{cid}/turns"
    big = json.dumps({"text": "x" * 70_000, "client_id": "big"})
    r = h.client.post(url, headers=h.headers() | {"Content-Type": "application/json"}, content=big)
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"

    def chunks():
        for _ in range(70):
            yield b" " * 1024

    r = h.client.post(url, headers=h.headers() | {"Content-Type": "application/json"}, content=chunks())
    assert r.status_code == 413  # no Content-Length to trust: the stream is counted

    assert h.start(cid, text="x" * 32_001).status_code == 413  # characters
    assert h.start(cid, text="\u20ac" * 16_385).status_code == 413  # 49,155 bytes as UTF-8 in 16,385 characters
    assert h.get(f"/api/v1/conversations/{cid}").json()["turns"] == []
    r = h.start(cid, text="\u20ac" * 16_384)  # exactly 48 KiB
    assert r.status_code == 202


@pytest.mark.parametrize("raw", [b"{", b"[1, 2]", b'"text"', b"\xff\xfe", b"null", b'{"text": "a", "client_id": "b"'])
def test_malformed_json_is_400(h, raw):
    cid = h.conversation()
    r = h.client.post(f"/api/v1/conversations/{cid}/turns", headers=h.headers() | {"Content-Type": "application/json"},
                      content=raw)  # fmt: skip
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


@pytest.mark.parametrize("body", [
    {}, {"text": "hello"}, {"client_id": "c1"}, {"text": "", "client_id": "c1"}, {"text": 5, "client_id": "c1"},
    {"text": "hello", "client_id": ""}, {"text": "hello", "client_id": "c" * 65}, {"text": "hello", "client_id": 7},
    {"text": "hello", "client_id": "c1", "model": "coder"}, {"text": ["hello"], "client_id": "c1"},
])  # fmt: skip
def test_turn_bodies_with_unknown_or_mistyped_fields_are_400(h, body):
    cid = h.conversation()
    r = h.post(f"/api/v1/conversations/{cid}/turns", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    assert h.engine.requests == []


@pytest.mark.parametrize("body", [
    {}, {"mode": "single"}, {"model": "coder"}, {"mode": "both", "model": "coder"}, {"mode": "single", "model": ""},
    {"mode": "single", "model": "has space"}, {"mode": "single", "model": "coder", "user_id": "bob"},
    {"mode": "single", "model": "coder", "title": ""}, {"mode": "single", "model": "coder", "title": "t" * 201},
    {"mode": "single", "model": "coder", "options": {"web": "yes"}},
    {"mode": "single", "model": "coder", "options": {"servers": ["unknown"]}},
    {"mode": "single", "model": "coder", "options": {"servers": "docs"}},
    {"mode": "single", "model": "coder", "options": {"web": True, "extra": 1}},
    {"mode": "single", "model": "coder", "options": []},
])  # fmt: skip
def test_conversation_bodies_are_validated(h, body):
    r = h.post("/api/v1/conversations", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", body


def test_conversation_options_default_and_opt_in(h):
    plain = h.post("/api/v1/conversations", {"mode": "single", "model": "coder"}).json()
    assert plain["options"] == {"web": True, "servers": []} and plain["title"] == "New chat" and plain["taint"] == []
    assert set(plain) == {"id", "title", "mode", "model", "options", "taint", "created", "updated"}
    opted = h.post("/api/v1/conversations", {"mode": "single", "model": "coder", "title": "  Log   retention ",
                                             "options": {"web": False, "servers": ["docs", "docs"]}}).json()  # fmt: skip
    assert opted["options"] == {"web": False, "servers": ["docs"]} and opted["title"] == "Log retention"
    r = h.request("PATCH", f"/api/v1/conversations/{opted['id']}", body={"options": {"servers": ["gone"]}})
    assert r.status_code == 400
    r = h.request("PATCH", f"/api/v1/conversations/{opted['id']}", body={})
    assert r.status_code == 400


def test_static_files(h, tmp_path):
    static = tmp_path / "static"
    (static / "js").mkdir(parents=True)
    (static / "fonts").mkdir()
    (static / "index.html").write_text("<!doctype html><title>harness</title>", encoding="utf-8")
    (static / "js" / "main.js").write_text("export {};", encoding="utf-8")
    (static / "app.css").write_text("body{}", encoding="utf-8")
    (static / "fonts" / "mono.woff2").write_bytes(b"wOF2")
    (static / ".hidden").write_text("no", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("no", encoding="utf-8")
    h.core.static_dir = static

    r = h.get("/", user=None)  # the page itself needs the edge, not a user
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html") and "harness" in r.text
    assert r.headers["cache-control"] == "no-cache"
    assert_secure(r)
    js = h.get("/static/js/main.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert js.headers["cache-control"] == "no-cache"
    assert h.get("/static/app.css").headers["content-type"].startswith("text/css")
    font = h.get("/static/fonts/mono.woff2")
    assert font.headers["content-type"] == "font/woff2" and "max-age" in font.headers["cache-control"]
    for path in ("/static/.hidden", "/static/../outside.txt", "/static/%2e%2e/outside.txt", "/static/js",
                 "/static/js/", "/static/missing.js", "/static/js/..%2f..%2foutside.txt", "/static//index.html"):  # fmt: skip
        assert h.get(path).status_code == 404, path
    assert h.client.get("/static/app.css").status_code == 401


def test_a_missing_static_directory_is_a_404_not_a_crash(h, tmp_path):
    h.core.static_dir = tmp_path / "nowhere"
    assert h.get("/").status_code == 404
    assert h.get("/static/app.css").status_code == 404


def test_catalogue_merges_engine_toolbox_and_core(h):
    body = h.get("/api/v1/catalogue").json()
    assert set(body) == {"models", "orchestrator", "tasks", "swarms", "files", "defaults", "tools", "budget", "limits"}
    assert [m["id"] for m in body["models"]] == ["coder", "frontier/claude-fable-5-2"]
    assert [t["type"] for t in body["tasks"]] == ["logs", "research", "review"]
    assert body["defaults"] == {"mode": "single", "model": "coder"}
    assert body["limits"] == {"turn_cost_usd": 1.0, "user_daily_cost_usd": 5.0, "user_spent_today_usd": 0.0,
                              "steps": 12, "turn_wall_s": 900, "worker_steps": 12, "delegations": 8,
                              "workers_parallel": 4, "swarm_rounds": 2, "team_goal_chars": 4000,
                              "teams_per_user": 20}  # fmt: skip
    assert body["tools"]["web"] == {"provider": "searxng", "fetch": True}
    # a non-admin sees no URL, no detail, and no disabled onboarded server
    assert body["tools"]["servers"] == [
        {"slug": "telemetry", "name": "Telemetry", "kind": "builtin", "state": "ok", "tools": 3, "detail": None},
        {"slug": "docs", "name": "Docs search", "kind": "onboarded", "state": "ok", "tools": 1, "detail": None},
    ]
    assert "example.com" not in json.dumps(body["tools"])
    admin = h.get("/api/v1/catalogue", "root-admin").json()["tools"]["servers"]
    assert [s["slug"] for s in admin] == ["telemetry", "docs", "old"] and admin[0]["detail"]


def test_list_conversations_pages_by_updated(h):
    ids = []
    for i in range(5):
        h.clock.advance(10)
        ids.append(h.conversation(title=f"chat {i}"))
    first = h.get("/api/v1/conversations?limit=2").json()
    assert [c["id"] for c in first["conversations"]] == [ids[4], ids[3]] and first["more"] is True
    assert set(first["conversations"][0]) == {"id", "title", "mode", "model", "updated", "running"}
    rest = h.get(f"/api/v1/conversations?limit=10&before={first['conversations'][-1]['updated']}").json()
    assert [c["id"] for c in rest["conversations"]] == [ids[2], ids[1], ids[0]] and rest["more"] is False
    assert h.get("/api/v1/conversations?limit=abc").status_code == 400
    assert h.get("/api/v1/conversations?before=yesterday").status_code == 400


# --- text that is no Unicode text (7.1) -------------------------------------------------------------------
def raw_post(h, method: str, path: str, raw: bytes):
    return h.client.request(method, path, headers={**h.headers(), "Content-Type": "application/json"}, content=raw)


@pytest.mark.parametrize("swarm", [
    b'{"team":"research-map","items":["a\\ud800b","c"]}',
    b'{"pattern":"map","roles":["review"],"items":["a\\ud800b","c"]}',
    b'{"pattern":"map","roles":["re\\udfffview"],"items":["a"]}',
    b'{"team":"review\\ud800panel"}',
])  # fmt: skip
def test_a_lone_surrogate_in_the_swarm_option_is_400_like_one_in_the_text(h, swarm):
    cid = h.conversation()
    path = f"/api/v1/conversations/{cid}/turns"
    r = raw_post(h, "POST", path, b'{"text":"go","client_id":"x1","swarm":' + swarm + b"}")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", r.text
    same = raw_post(h, "POST", path, b'{"text":"g\\ud800o","client_id":"x2"}')
    assert same.status_code == 400 and same.json()["error"]["code"] == "bad_request"
    assert h.engine.requests == [] and h.core.store.rows("SELECT 1 FROM turns") == []
    # a pair is a character, and passes
    ok = raw_post(h, "POST", path, b'{"text":"go","client_id":"x3","swarm":{"team":"review-panel","items":["\\ud83d\\ude00"]}}')
    assert ok.status_code == 202, ok.text
    h.wait_done(ok.json()["turn_id"])
