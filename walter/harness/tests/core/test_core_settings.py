"""Admin settings (section 13), their audit trail, and the other admin routes of 7.2."""

import json

import pytest

from web_harness import contracts, settings_schema

DEFAULTS = {
    "defaults.mode": "single", "defaults.model": "coder", "orchestrator.allow_local": False,
    "limits.steps": 12, "limits.delegations": 8, "limits.worker_steps": 12, "limits.tool_calls": 150,
    "limits.turn_cost_usd": 1.0,
    "limits.user_daily_cost_usd": 5.0,
    "privacy.private_tools": "admins", "privacy.private_to_frontier": False, "privacy.hostile_to_frontier": False,
    "search.provider": "off", "search.searxng_url": "", "search.max_results": 5, "search.daily_calls": 200,
    "search.fetch_enabled": False, "search.fetch_max_chars": 20_000, "search.blocked_domains": [],
    "limits.workers_parallel": 4, "limits.swarm_rounds": 2, "files.user_quota_mb": 50, "retention.journal_days": 30,
    "logs.reader_only": False, "swarm.allow_local_root": True, "files.enabled": True, "uploads.default_class": "external",
}  # fmt: skip


def test_the_schema_is_the_table_of_section_13(h):
    body = h.admin("GET", "/api/v1/admin/settings").json()
    assert set(body) == {"settings", "schema"}
    assert body["settings"] == DEFAULTS
    assert set(body["schema"]) == set(DEFAULTS)
    for key, spec in body["schema"].items():
        assert set(spec) == {"type", "min", "max", "enum", "default", "help"}, key
        assert spec["default"] == DEFAULTS[key] and spec["help"]
    ranges = {k: (s["min"], s["max"]) for k, s in body["schema"].items() if s["min"] is not None}
    assert ranges == {
        "limits.steps": (1, 30), "limits.delegations": (1, 20), "limits.worker_steps": (2, 30), "limits.tool_calls": (1, 400),
        "limits.turn_cost_usd": (0.01, 10.0),
        "limits.user_daily_cost_usd": (0.01, 100.0), "search.max_results": (1, 10), "search.daily_calls": (1, 10_000),
        "search.fetch_max_chars": (500, 20_000),
        "limits.workers_parallel": (1, 8), "limits.swarm_rounds": (1, 4), "files.user_quota_mb": (10, 1_000),
        "retention.journal_days": (1, 365),
    }  # fmt: skip
    assert body["schema"]["search.provider"]["enum"] == ["off", "searxng", "tavily"]
    assert body["schema"]["privacy.private_tools"]["enum"] == ["admins", "everyone"]
    assert body["schema"]["uploads.default_class"]["enum"] == ["external", "confidential"]  # never a lower class
    for setting, name in contracts.SETTING_LIMITS.items():  # defaults and hard maxima come from contracts.LIMITS
        default, hard = contracts.LIMITS[name]
        assert body["schema"][setting]["default"] == default and body["schema"][setting]["max"] == hard


GOOD = [
    ("defaults.mode", "orchestrator", "orchestrator"), ("defaults.model", "frontier/claude-fable-5-2", None),
    ("orchestrator.allow_local", True, True), ("limits.steps", 30, 30), ("limits.steps", 1, 1), ("limits.steps", 7.0, 7),
    ("limits.delegations", 20, 20), ("limits.turn_cost_usd", 0.01, 0.01), ("limits.turn_cost_usd", 10, 10.0),
    ("limits.user_daily_cost_usd", 100, 100.0), ("privacy.private_tools", "everyone", "everyone"),
    ("search.provider", "searxng", "searxng"), ("search.searxng_url", " https://search.example.com/ ", "https://search.example.com/"),
    ("search.searxng_url", "http://127.0.0.1:47401/search", None), ("search.searxng_url", "", ""),
    ("search.max_results", 10, 10), ("search.daily_calls", 10_000, 10_000), ("search.fetch_enabled", True, True),
    ("search.fetch_max_chars", 500, 500),
    ("search.blocked_domains", ["Ads.Example.com", "tracker.example.com.", "ads.example.com"], ["ads.example.com", "tracker.example.com"]),
]  # fmt: skip
BAD = [
    ("defaults.mode", "both"), ("defaults.mode", None), ("defaults.model", ""), ("defaults.model", "has space"),
    ("defaults.model", 5), ("orchestrator.allow_local", "true"), ("orchestrator.allow_local", 1),
    ("limits.steps", 0), ("limits.steps", 31), ("limits.steps", 2.5), ("limits.steps", "12"), ("limits.steps", True),
    ("limits.steps", None), ("limits.delegations", 21), ("limits.turn_cost_usd", 0), ("limits.turn_cost_usd", 10.01),
    ("limits.turn_cost_usd", "1"), ("limits.turn_cost_usd", True), ("limits.user_daily_cost_usd", 100.5),
    ("limits.user_daily_cost_usd", -1), ("privacy.private_tools", "nobody"), ("privacy.private_to_frontier", "no"),
    ("search.provider", "brave"), ("search.searxng_url", "ftp://search.example.com"), ("search.searxng_url", "search.example.com"),
    ("search.searxng_url", "https://user:pw@search.example.com/"), ("search.searxng_url", "https://"),
    ("search.searxng_url", 5), ("search.searxng_url", "https://search.example.com:port/"),
    ("search.max_results", 11), ("search.daily_calls", 0), ("search.fetch_max_chars", 499),
    ("search.fetch_max_chars", 20_001), ("search.blocked_domains", "ads.example.com"),
    ("search.blocked_domains", ["https://ads.example.com"]), ("search.blocked_domains", ["ads example.com"]),
    ("search.blocked_domains", [5]), ("search.blocked_domains", [f"h{i}.example.com" for i in range(201)]),
    ("no.such.key", 1), ("limits.turn_wall_s", 10),
    ("limits.steps", 10**400), ("limits.steps", -(10**400)),  # a JSON integer has no bound; a float has one
    ("limits.turn_cost_usd", 10**400), ("limits.user_daily_cost_usd", -(10**400)),
]  # fmt: skip


@pytest.mark.parametrize("key, value, stored", GOOD)
def test_valid_values(key, value, stored):
    assert settings_schema.validate(key, value) == (value if stored is None else stored)


@pytest.mark.parametrize("key, value", BAD)
def test_invalid_values_are_bad_setting_and_name_the_key(h, key, value):
    with pytest.raises(contracts.HarnessError) as exc:
        settings_schema.validate(key, value)
    assert exc.value.code == "bad_setting" and exc.value.status == 400
    r = h.admin("PUT", "/api/v1/admin/settings", {key: value})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_setting"
    assert r.json()["error"]["message"].startswith(key + ":")
    assert h.admin("GET", "/api/v1/admin/settings").json()["settings"] == DEFAULTS


def test_put_is_partial_all_or_nothing_and_names_the_first_invalid_key(h):
    r = h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 20, "search.max_results": 3})
    assert r.status_code == 200 and set(r.json()) == {"settings", "schema"}
    assert r.json()["settings"] == DEFAULTS | {"limits.steps": 20, "search.max_results": 3}
    r = h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 5, "limits.delegations": 99, "search.max_results": 99})
    assert r.status_code == 400 and r.json()["error"]["message"].startswith("limits.delegations:")
    assert h.core.settings.get("limits.steps") == 20  # nothing of the refused request was stored
    r = h.admin("PUT", "/api/v1/admin/settings", {"defaults.model": "not-in-the-index"})
    assert r.status_code == 400 and r.json()["error"]["message"].startswith("defaults.model:")
    assert h.admin("PUT", "/api/v1/admin/settings", {"defaults.model": "frontier/claude-fable-5-2"}).status_code == 200
    assert h.get("/api/v1/catalogue").json()["defaults"] == {"mode": "single", "model": "frontier/claude-fable-5-2"}
    assert h.get("/api/v1/catalogue").json()["limits"]["steps"] == 20


def test_every_change_is_audited_with_old_new_and_actor(h):
    h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 20, "search.provider": "searxng"})
    h.clock.advance(5)
    h.request("PUT", "/api/v1/admin/settings", "carol", groups="harness-admins", body={"limits.steps": 25})
    h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 25})  # no change: no entry
    h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 99})  # refused: no entry
    entries = h.admin("GET", "/api/v1/admin/audit").json()["entries"]
    assert [set(e) for e in entries] == [{"ts", "actor", "action", "detail"}] * 3
    assert [(e["actor"], e["action"], e["detail"]) for e in entries] == [  # newest first
        ("carol", "settings.set", {"key": "limits.steps", "old": 20, "new": 25}),
        ("root-admin", "settings.set", {"key": "search.provider", "old": "off", "new": "searxng"}),
        ("root-admin", "settings.set", {"key": "limits.steps", "old": 12, "new": 20}),
    ]
    assert entries[0]["ts"] == entries[1]["ts"] + 5
    assert len(h.admin("GET", "/api/v1/admin/audit?limit=1").json()["entries"]) == 1
    assert h.admin("GET", "/api/v1/admin/audit?limit=x").status_code == 400


def test_the_audit_function_given_to_the_toolbox_writes_the_table(h):
    h.core.store.audit("root-admin", "mcp.add", {"slug": "docs", "tools": 2}, h.clock())
    (entry,) = h.admin("GET", "/api/v1/admin/audit").json()["entries"]
    assert entry == {"ts": h.clock(), "actor": "root-admin", "action": "mcp.add", "detail": {"slug": "docs", "tools": 2}}


def test_settings_survive_a_restart_and_a_stored_value_outside_the_schema_falls_back(harness):
    h = harness()
    h.admin("PUT", "/api/v1/admin/settings", {"limits.steps": 20, "search.blocked_domains": ["ads.example.com"]})
    h.core.store._db.execute("UPDATE settings SET value = '999' WHERE key = 'limits.steps'")
    h.core.store._db.execute("INSERT INTO settings (key, value, updated) VALUES ('retired.key', '1', 0)")
    h.close()
    h2 = harness(path=h.tmp_path)
    assert h2.core.settings.get("limits.steps") == 12  # always a valid value
    assert h2.core.settings.get("search.blocked_domains") == ["ads.example.com"]
    assert set(h2.admin("GET", "/api/v1/admin/settings").json()["settings"]) == set(DEFAULTS)
    h2.core.settings.get("search.blocked_domains").append("mutated")
    assert h2.core.settings.get("search.blocked_domains") == ["ads.example.com"]  # the view hands out copies


# --- the other admin routes ----------------------------------------------------------------------------
def test_mcp_server_routes_pass_validated_input_to_the_toolbox(h):
    servers = h.admin("GET", "/api/v1/admin/mcp/servers").json()
    assert [s["slug"] for s in servers["servers"]] == ["docs"]
    spec = {"name": " Docs search ", "url": "https://mcp.example.com/mcp", "auth": {"header": "Authorization", "value": "Bearer t0ken"}}
    r = h.admin("POST", "/api/v1/admin/mcp/servers", spec)
    assert r.status_code == 201 and r.json()["slug"] == "docs" and "t0ken" not in r.text
    assert h.toolbox.calls[-1] == ("add_server", {"name": "Docs search", "url": "https://mcp.example.com/mcp",
                                                  "auth": {"header": "Authorization", "value": "Bearer t0ken"}}, "root-admin")  # fmt: skip
    assert h.admin("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp", "auth": None}).status_code == 201
    assert h.toolbox.calls[-1][1]["auth"] is None

    r = h.admin("PATCH", "/api/v1/admin/mcp/servers/docs", {"enabled": False, "name": "Docs"})
    assert r.status_code == 200 and h.toolbox.calls[-1] == ("update_server", "docs", {"name": "Docs", "enabled": False}, "root-admin")
    r = h.admin("POST", "/api/v1/admin/mcp/servers/docs/refresh", {})
    assert r.status_code == 200 and h.toolbox.calls[-1] == ("refresh_server", "docs", "root-admin")
    r = h.admin("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", {"enabled": True, "policy": "auto"})
    assert r.status_code == 200 and r.json()["exposed_as"] == "docs__search"
    assert h.toolbox.calls[-1] == ("set_tool", "docs", "search", {"enabled": True, "policy": "auto"}, "root-admin")
    # the hash of the definition the admin read goes to the toolbox, which decides (11.4 step 5)
    seen = {"enabled": True, "hash": "ab" * 32}
    assert h.admin("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", seen).status_code == 200
    assert h.toolbox.calls[-1] == ("set_tool", "docs", "search", seen, "root-admin")
    for bad in ({"hash": "ab" * 32}, {"enabled": True, "hash": "a" * 65}, {"enabled": True, "hash": 5}):
        r = h.admin("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", bad)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", bad
    assert h.toolbox.calls[-1][3] == seen
    r = h.admin("DELETE", "/api/v1/admin/mcp/servers/docs")
    assert r.status_code == 204 and r.content == b"" and h.toolbox.calls[-1] == ("remove_server", "docs", "root-admin")


def test_toolbox_refusals_keep_their_code_and_status(h):
    cases = [
        ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://private.example.com/mcp"}, 400, "url_not_allowed"),
        ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp",
                                               "auth": {"header": "Cookie", "value": "v"}}, 400, "bad_header"),
        ("DELETE", "/api/v1/admin/mcp/servers/telemetry", None, 400, "builtin_server"),
        ("PATCH", "/api/v1/admin/mcp/servers/docs/tools/one-too-many", {"enabled": True}, 409, "too_many_tools"),
    ]  # fmt: skip
    for method, path, body, status, code in cases:
        r = h.admin(method, path, body)
        assert r.status_code == status and r.json()["error"]["code"] == code, path


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/api/v1/admin/mcp/servers", {}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x"}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "", "url": "https://mcp.example.com/mcp"}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": 5}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp", "auth": "Bearer t"}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp", "auth": {"header": "Authorization"}}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp", "auth": {"header": "A", "value": ""}}),
    ("POST", "/api/v1/admin/mcp/servers", {"name": "x", "url": "https://mcp.example.com/mcp", "slug": "mine"}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs", {}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs", {"enabled": "yes"}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs", {"url": "https://other.example.com/mcp"}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", {}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", {"policy": "never"}),
    ("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search", {"enabled": 1}),
    ("POST", "/api/v1/admin/mcp/servers/docs/refresh", {"force": True}),
    ("PUT", "/api/v1/admin/search/secret", {"provider": "tavily"}),
    ("PUT", "/api/v1/admin/search/secret", {"provider": "tavily", "key": ""}),
    ("PUT", "/api/v1/admin/search/secret", {"provider": "../etc", "key": "k"}),
    ("POST", "/api/v1/admin/search/test", {}),
    ("POST", "/api/v1/admin/search/test", {"query": "q" * 401}),
])  # fmt: skip
def test_admin_bodies_are_validated_before_the_toolbox_sees_them(h, method, path, body):
    r = h.admin(method, path, body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", (path, body)
    assert h.toolbox.calls == []


def test_the_search_secret_route_returns_no_secret(h):
    r = h.admin("PUT", "/api/v1/admin/search/secret", {"provider": "tavily", "key": "tvly-not-a-real-key"})
    assert r.status_code == 200 and r.json() == {"provider": "tavily", "has_secret": True}
    assert h.toolbox.calls[-1] == ("set_search_secret", "tavily", "tvly-not-a-real-key", "root-admin")
    assert "tvly-not-a-real-key" not in json.dumps(h.admin("GET", "/api/v1/admin/audit").json())


def test_search_test_returns_at_most_three_results(h):
    r = h.admin("POST", "/api/v1/admin/search/test", {"query": "llama.cpp release"})
    body = r.json()
    assert r.status_code == 200 and set(body) == {"ok", "provider", "results", "error"}
    assert body["ok"] is True and body["provider"] == "searxng" and len(body["results"]) == 3


def test_model_index_is_read_only(h):
    body = h.admin("GET", "/api/v1/admin/model-index").json()
    assert set(body) == {"index", "problems"} and isinstance(body["problems"], list) and "tasks" in body["index"]
    for method in ("PUT", "POST", "PATCH", "DELETE"):
        assert h.admin(method, "/api/v1/admin/model-index", {}).status_code == 405


def test_with_an_instance_of_its_own_the_deployment_searches_by_default_and_an_admin_can_switch_it_off(harness):
    h = harness(env={"SEARXNG_URL": "http://127.0.0.1:3520"})
    body = h.admin("GET", "/api/v1/admin/settings").json()
    assert body["settings"] == {**DEFAULTS, "search.provider": "searxng"}
    assert body["schema"]["search.provider"]["default"] == "searxng"
    assert body["settings"]["search.searxng_url"] == "" and body["settings"]["search.fetch_enabled"] is False
    assert settings_schema.SCHEMA["search.provider"]["default"] == "off"  # the schema itself is untouched
    assert h.admin("PUT", "/api/v1/admin/settings", {"search.provider": "off"}).status_code == 200
    assert h.admin("GET", "/api/v1/admin/settings").json()["settings"]["search.provider"] == "off"
    h.close()
    again = harness(path=h.tmp_path, env={"SEARXNG_URL": "http://127.0.0.1:3520"})  # the stored value wins
    assert again.admin("GET", "/api/v1/admin/settings").json()["settings"]["search.provider"] == "off"


def test_the_own_instance_reaches_the_toolbox_and_search_is_off_without_it(harness):
    h = harness(fakes=False, env={"SEARXNG_URL": "http://127.0.0.1:3520"})
    assert h.toolbox.web_status() == {"provider": "searxng", "fetch": False}
    assert h.toolbox._searxng_url == "http://127.0.0.1:3520" and h.toolbox._searxng_allow == {"127.0.0.1:3520"}
    assert h.toolbox._allow_private == frozenset()
    h.close()
    (h.tmp_path / "plain").mkdir()
    plain = harness(path=h.tmp_path / "plain", fakes=False)
    assert plain.toolbox.web_status() == {"provider": "off", "fetch": False}
    assert plain.toolbox._searxng_url == "" and plain.toolbox._searxng_allow == frozenset()


def test_a_settings_default_of_the_deployment_must_pass_the_schema():
    with pytest.raises(contracts.HarnessError):
        settings_schema.Settings(None, lambda: 0.0, {"search.provider": "brave"})
