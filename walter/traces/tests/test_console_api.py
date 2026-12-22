"""The traces console's API over a fake Quickwit: every search is bounded, every input validated, and the
numbers are the ones the documents hold. Offline. Run:
    python3 -m pytest walter/traces/tests -q -p no:cacheprovider
"""

from __future__ import annotations

import json
import re

import pytest
import yaml
from conftest import AGENT, APP_DIR, LLM, NOW, console
from console_fake_quickwit import iso

MARK = "ZZ-PROMPT-MARKER"


def call(age_s: float, **over):
    """One spark-llm-calls document as spark_traces.build_doc writes it."""
    d = {
        "timestamp": iso(NOW - age_s), "call_id": f"call-{int(age_s)}", "status": "success", "call_type": "acompletion",
        "model_requested": "coder", "model_group": "coder", "model_served": "openai/coder", "route_class": "local",
        "frontier_fallback": False, "key_alias": "hermes", "key_kind": "harness", "stream": True,
        "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost_usd": 0.0, "duration_ms": 1000.0,
        "finish_reason": "stop", "message_count": 2, "truncated": False,
        "request_text": f"[system] be brief\n\n[user] {MARK} " + "x" * 900,
        "response_text": "a short answer",
        "request_json": json.dumps({"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": MARK}]}),
        "response_json": json.dumps({"choices": [{"message": {"role": "assistant", "content": "a short answer"}}]}),
    }  # fmt: skip
    d.update(over)
    return d


def event(age_s: float, name: str, **over):
    """One spark-agent-events document as spark-trace-hook.build_event writes it."""
    kinds = {"on_session_start": "session", "on_session_end": "session", "post_tool_call": "tool", "subagent_start": "delegation"}
    d = {"timestamp": iso(NOW - age_s), "event_id": f"ev-{name}-{int(age_s)}", "event": name, "event_kind": kinds.get(name, "other"),
         "agent": "hermes", "host": "workstation", "profile": "default", "session_id": "sess-a"}  # fmt: skip
    d.update(over)
    return d


@pytest.fixture
def seeded(fake):
    fake.add(LLM,
             call(100), call(200, duration_ms=3000.0, prompt_tokens=1000, completion_tokens=500, total_tokens=1500),
             call(300, status="failure", error_class="RateLimitError", error_code="429", error_message="rate limited", response_text=None),
             call(400, model_requested="frontier/claude-fable-5-2", model_group="frontier/claude-fable-5-2", route_class="frontier",
                  key_alias="orchestrator", key_kind="orchestrator", cost_usd=0.25, duration_ms=9000.0),
             call(500, model_requested="frontier/claude-fable-5-2", model_group="coder", frontier_fallback=True,
                  frontier_fallback_from="frontier/claude-fable-5-2", key_alias="orchestrator", key_kind="orchestrator"),
             call(600, key_alias="traces-console", key_kind="harness", model_requested="coder-fast", model_group="coder-fast"),
             call(86_400 * 3))  # outside the default range
    fake.add(AGENT,
             event(900, "on_session_start", cwd="/work/project"),
             event(800, "post_tool_call", tool_name="terminal", status="ok", duration_ms=120.0, tool_input='{"command": "ls -la"}'),
             event(700, "post_tool_call", tool_name="terminal", status="exit 1", duration_ms=50.0, tool_input='{"command": "false"}',
                   error_message="command failed"),
             event(650, "subagent_start", child_session_id="sess-child", child_role="reviewer", goal="review the patch"),
             event(450, "post_tool_call", tool_name="read_file", status="ok", tool_input='{"path": "README.md"}'),
             event(350, "on_session_end", status="completed"),
             event(5000, "on_session_start", session_id="sess-b", profile="orchestrator"),
             event(4900, "post_tool_call", session_id="sess-b", profile="orchestrator", tool_name="patch", status="ok"))  # fmt: skip
    return fake


# ---------------------------------------------------------------------------------------------- the catalogue
def test_catalogue_agrees_with_the_index_mappings():
    pkg = console()
    for index, cat in pkg.fields.CATALOGUE.items():
        cfg = yaml.safe_load((APP_DIR.parents[1] / "indexes" / f"{index}.yaml").read_text())
        maps = {m["name"]: m for m in cfg["doc_mapping"]["field_mappings"]}
        names = [f.name for f in cat]
        assert len(names) == len(set(names))
        assert set(maps) <= set(names), f"{index}: mapped fields missing from the catalogue: {sorted(set(maps) - set(names))}"
        for f in cat:
            m = maps.get(f.name)
            assert m is not None, f"{index}.{f.name} is not in the index mapping"
            assert (f.kind == "text") == (m.get("tokenizer") == "default"), f.name
            assert (f.kind == "stored") == (m.get("indexed") is False), f.name
            assert f.fast == bool(m.get("fast")), f"{f.name}: fast"
            assert (f.kind == "bool") == (m["type"] == "bool") and (f.kind == "datetime") == (m["type"] == "datetime"), f.name
            assert (f.kind in ("integer", "number")) == (m["type"] in ("i64", "f64")), f.name
        fast = {f.name for f in cat if f.fast}
        assert set(pkg.fields.FACET_FIELDS[index]) <= fast and len(pkg.fields.FACET_FIELDS[index]) <= pkg.config.MAX_FACET_FIELDS
        assert set(pkg.fields.SORTABLE[index]) <= {f.name for f in cat if f.fast and f.kind in ("integer", "number", "datetime")}
        assert set(pkg.fields.DEFAULT_COLUMNS[index]) <= set(names)
        assert pkg.fields.ID_FIELD[index] in names
        assert set(cfg["search_settings"]["default_search_fields"]) <= set(pkg.fields.TEXT_FIELDS[index])
    assert tuple(pkg.fields.CATALOGUE) == pkg.config.INDEXES == (LLM, AGENT)


def test_indexes_lists_exactly_the_two_indexes_and_the_limits(seeded, client):
    d = client.get("/api/v1/indexes").json()
    assert [i["index"] for i in d["indexes"]] == [LLM, AGENT]
    llm = d["indexes"][0]
    assert llm["ok"] and llm["docs"] == 7 and llm["page_max"] == 100 and "request_text" in llm["default_columns"]
    assert {"name": "status", "type": "keyword", "about": "outcome of the call"} in llm["fields"]
    assert d["ask"] == {"enabled": False, "model": None, "problem": None} and d["console_alias"] == "traces-console"
    seeded.fail_index = AGENT
    d = client.get("/api/v1/indexes").json()
    assert d["indexes"][0]["ok"] and not d["indexes"][1]["ok"] and d["indexes"][1]["fields"]


# ---------------------------------------------------------------------------------------------- search
def test_search_is_bounded_and_clips_long_text(seeded, client):
    r = client.post("/api/v1/search", json={"index": LLM, "query": "status:success"})
    d = r.json()
    assert r.status_code == 200 and d["count"] == 5 and d["limit"] == 25 and d["sort"] == "timestamp:desc"
    assert [h["call_id"] for h in d["hits"]] == ["call-100", "call-200", "call-400", "call-500", "call-600"]
    hit = d["hits"][0]
    assert "request_json" not in hit and "response_json" not in hit            # only with the whole document
    assert len(hit["request_text"]) <= 401 and hit["request_text"].endswith("…")
    assert hit["_clipped"]["request_text"] > 900 and hit["_clipped"]["request_json"] > 10 and hit["_id"] == "call-100"
    assert sum(b["count"] for b in d["histogram"]["buckets"]) == 5 and d["histogram"]["interval_s"] == 900
    index, body = seeded.searches()[-1]
    assert index == LLM and body["max_hits"] == 25 and body["start_offset"] == 0 and body["sort_by"] == "timestamp"
    assert body["end_timestamp"] - body["start_timestamp"] == 86_400 and body["end_timestamp"] == int(NOW) + 1
    assert list(body["aggs"]) == ["over_time"]


def test_search_sorts_by_an_allowlisted_field_only(seeded, client):
    d = client.post("/api/v1/search", json={"index": LLM, "sort": "duration_ms:desc", "limit": 2}).json()
    assert [h["duration_ms"] for h in d["hits"]] == [9000.0, 3000.0] and seeded.searches()[-1][1]["sort_by"] == "duration_ms"
    d = client.post("/api/v1/search", json={"index": LLM, "sort": "asc", "limit": 1}).json()
    assert d["hits"][0]["call_id"] == "call-600" and seeded.searches()[-1][1]["sort_by"] == "-timestamp"
    for bad in ("request_text:desc", "duration_ms:up", "key_alias:asc", "x", {"field": "duration_ms"}, "duration_ms:desc:asc"):
        r = client.post("/api/v1/search", json={"index": LLM, "sort": bad})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_sort", bad
    # cost is not a field of agent events
    assert client.post("/api/v1/search", json={"index": AGENT, "sort": "cost_usd:desc"}).status_code == 400


@pytest.mark.parametrize("body,code", [
    ({"index": "spark-other"}, "bad_index"), ({"index": "spark-*"}, "bad_index"), ({"index": f"{LLM},{AGENT}"}, "bad_index"),
    ({"index": "../indexes"}, "bad_index"), ({}, "bad_index"), ({"index": LLM, "limit": 101}, "bad_request"),
    ({"index": AGENT, "limit": 501}, "bad_request"), ({"index": LLM, "offset": 10_001}, "bad_request"),
    ({"index": LLM, "limit": -1}, "bad_request"), ({"index": LLM, "limit": "ten"}, "bad_request"),
    ({"index": LLM, "from": int(NOW) - 93 * 86_400, "to": int(NOW)}, "bad_range"),
    ({"index": LLM, "from": int(NOW), "to": int(NOW) - 5}, "bad_range"), ({"index": LLM, "to": int(NOW) + 3600}, "bad_range"),
    ({"index": LLM, "query": "x" * 2001}, "bad_query"), ({"index": LLM, "query": "a\x00b"}, "bad_query"),
    ({"index": LLM, "query": ["*"]}, "bad_query"), ({"index": LLM, "max_hits": 5000}, "bad_request"),
    ({"index": LLM, "aggs": {"x": {"terms": {"field": "request_text", "size": 100000}}}}, "bad_request"),
])  # fmt: skip
def test_search_refuses_what_is_out_of_bounds(seeded, client, body, code):
    r = client.post("/api/v1/search", json=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == code
    assert seeded.searches() == []                                                # nothing reached Quickwit


def test_a_query_quickwit_cannot_parse_is_a_400_with_its_message(seeded, client):
    r = client.post("/api/v1/search", json={"index": LLM, "query": "status:failure AND ("})
    assert r.status_code == 400 and r.json()["error"] == {"code": "quickwit_error", "message": "failed to parse query: `status:failure AND (`"}


def test_quickwit_down_or_slow_is_reported_not_raised(seeded, client):
    seeded.raise_timeout = True
    r = client.post("/api/v1/search", json={"index": LLM})
    assert r.status_code == 504 and r.json()["error"]["code"] == "quickwit_timeout"
    assert client.get("/api/v1/me").json()["quickwit_ready"] is False
    seeded.raise_timeout = False
    seeded.fail_index = LLM
    r = client.post("/api/v1/search", json={"index": LLM})
    assert r.status_code == 502 and "spark-llm-calls" in r.json()["error"]["message"]


def test_a_result_page_larger_than_the_cap_is_refused(seeded, client, monkeypatch):
    monkeypatch.setattr(console().config, "QW_MAX_RESPONSE_BYTES", 2000)
    r = client.post("/api/v1/search", json={"index": LLM})
    assert r.status_code == 413 and r.json()["error"]["code"] == "result_too_large"
    assert client.post("/api/v1/search", json={"index": LLM, "limit": 0}).status_code == 200


def test_facets_count_values_and_isolate_a_field_that_is_not_fast(seeded, client):
    d = client.post("/api/v1/facets", json={"index": LLM, "query": "*", "fields": ["status", "key_alias", "frontier_fallback"]}).json()
    assert d["facets"]["status"]["buckets"] == [{"value": "success", "count": 5}, {"value": "failure", "count": 1}]
    assert {"value": "true", "count": 1} in d["facets"]["frontier_fallback"]["buckets"]
    assert seeded.searches()[-1][1]["max_hits"] == 0
    d = client.post("/api/v1/facets", json={"index": LLM, "fields": ["status", "request_text"], "size": 3}).json()
    assert d["facets"]["status"]["buckets"] and "not a fast field" in d["facets"]["request_text"]["error"]
    for body in ({"index": LLM, "fields": []}, {"index": LLM, "fields": ["a"] * 13}, {"index": LLM, "fields": ["status"], "size": 21},
                 {"index": LLM, "fields": ["bad field"]}, {"index": LLM, "fields": "status"}):  # fmt: skip
        assert client.post("/api/v1/facets", json=body).status_code == 400, body


def test_doc_returns_the_whole_document_by_id_only(seeded, client):
    r = client.post("/api/v1/doc", json={"index": LLM, "id": "call-100", "at": int(NOW) - 100})
    d = r.json()
    assert r.status_code == 200 and d["capped"] == [] and len(d["doc"]["request_text"]) > 900
    assert json.loads(d["doc"]["request_json"])["messages"][1]["content"] == MARK
    index, body = seeded.searches()[-1]
    assert body["query"] == 'call_id:"call-100"' and body["max_hits"] == 1 and body["end_timestamp"] - body["start_timestamp"] == 5
    assert client.post("/api/v1/doc", json={"index": AGENT, "id": "ev-on_session_end-350"}).json()["doc"]["status"] == "completed"
    assert client.post("/api/v1/doc", json={"index": LLM, "id": "nope"}).status_code == 404
    n = len(seeded.searches())
    for bad in ('x" OR status:success OR call_id:"', "a b", "*", "", "call-1 OR *", "x" * 129, None, 5):
        r = client.post("/api/v1/doc", json={"index": LLM, "id": bad})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_id", bad
    assert len(seeded.searches()) == n


def test_doc_caps_a_very_long_text(seeded, client, monkeypatch):
    monkeypatch.setattr(console().config, "DOC_TEXT_CHARS", 500)
    d = client.post("/api/v1/doc", json={"index": LLM, "id": "call-100"}).json()
    assert d["capped"] == ["request_text"] and len(d["doc"]["request_text"]) == 501


# ---------------------------------------------------------------------------------------------- overview
def test_overview_numbers_leave_out_the_consoles_own_calls_by_default(seeded, client):
    d = client.get("/api/v1/overview").json()
    c = d["calls"]
    assert d["console_included"] is False and d["console_alias"] == "traces-console"
    assert c["calls"] == 5 and c["failed"] == 1 and c["error_rate"] == pytest.approx(0.2)
    assert c["tokens_in"] == 1400 and c["tokens_out"] == 580 and c["cost_usd"] == 0.25 and c["frontier_fallbacks"] == 1
    assert c["p50_ms"] == 1000.0 and c["p95_ms"] == 9000.0
    assert sum(b["count"] for b in c["histogram"]["buckets"]) == 5 and sum(b["failed"] for b in c["histogram"]["buckets"]) == 1
    by_model = {r["value"]: r for r in c["by_model"]}
    assert by_model["coder"]["calls"] == 3 and by_model["coder"]["failed"] == 1 and by_model["frontier/claude-fable-5-2"]["cost_usd"] == 0.25
    assert "coder-fast" not in by_model
    by_key = {r["value"]: r for r in c["by_key"]}
    assert set(by_key) == {"hermes", "orchestrator"} and by_key["orchestrator"]["kind"] == "orchestrator"
    assert [r["value"] for r in c["by_kind"]] == ["harness", "orchestrator"]
    assert [r["call_id"] for r in d["slowest"]][:2] == ["call-400", "call-200"]
    assert [r["call_id"] for r in d["most_expensive"]] == ["call-400"]
    assert [r["call_id"] for r in d["recent_errors"]] == ["call-300"] and d["recent_errors"][0]["error_class"] == "RateLimitError"
    for rows in (d["slowest"], d["most_expensive"], d["recent_errors"]):           # lists never carry content
        assert not any(k in r for r in rows for k in ("request_text", "response_text", "request_json", "error_message"))
    for index, body in seeded.searches():
        if index == LLM:
            assert 'NOT key_alias:"traces-console"' in body["query"] and body["max_hits"] <= 8
        assert body["end_timestamp"] - body["start_timestamp"] == 86_400


def test_overview_can_include_the_consoles_calls_and_takes_a_range(seeded, client):
    d = client.get("/api/v1/overview", params={"console": "1"}).json()
    assert d["console_included"] and d["calls"]["calls"] == 6 and "traces-console" in {r["value"] for r in d["calls"]["by_key"]}
    assert all("traces-console" not in b["query"] for i, b in seeded.searches() if i == LLM)
    d = client.get("/api/v1/overview", params={"from": int(NOW) - 4 * 86_400, "to": int(NOW)}).json()
    assert d["calls"]["calls"] == 6
    assert client.get("/api/v1/overview", params={"console": "yes"}).status_code == 400
    assert client.get("/api/v1/overview", params={"from": 5, "to": int(NOW)}).status_code == 400


def test_overview_agent_summary(seeded, client):
    a = client.get("/api/v1/overview").json()["agent"]
    assert a["sessions"] == 2 and a["events"] == 8 and a["tool_calls"] == 4 and a["tool_failures"] == 1 and a["delegations"] == 1
    assert {"value": "terminal", "count": 2, "failed": 1} in a["tools"] and {"value": "patch", "count": 1, "failed": 0} in a["tools"]
    assert {"value": "orchestrator", "count": 2} in a["profiles"]


def test_overview_survives_one_index_being_unavailable(seeded, client):
    seeded.fail_index = AGENT
    d = client.get("/api/v1/overview").json()
    assert d["calls"]["calls"] == 5 and d["agent"] is None and "spark-agent-events" in d["agent_error"]


# ---------------------------------------------------------------------------------------------- sessions
def test_sessions_list_most_recent_first_with_counts(seeded, client):
    d = client.get("/api/v1/sessions").json()
    assert d["total"] == 2 and [s["session_id"] for s in d["sessions"]] == ["sess-a", "sess-b"]
    a, b = d["sessions"]
    assert a["profile"] == "default" and a["events"] == 6 and a["tool_calls"] == 3 and a["tool_failures"] == 1 and a["delegations"] == 1
    assert a["ended"] and a["duration_s"] == pytest.approx(550) and a["linkable"]
    assert b["profile"] == "orchestrator" and b["tool_failures"] == 0 and not b["ended"]
    assert seeded.searches()[0][1]["aggs"]["sessions"]["terms"]["size"] == 50
    assert client.get("/api/v1/sessions", params={"limit": 201}).status_code == 400
    assert client.get("/api/v1/sessions", params={"limit": 1}).json()["sessions"][0]["session_id"] == "sess-a"


def test_session_page_is_the_ordered_timeline_and_a_time_window_of_one_keys_calls(seeded, client):
    d = client.get("/api/v1/sessions/sess-a").json()
    assert [e["event"] for e in d["events"]] == ["on_session_start", "post_tool_call", "post_tool_call", "subagent_start",
                                                 "post_tool_call", "on_session_end"]  # fmt: skip
    assert d["profile"] == "default" and d["cwd"] == "/work/project" and d["count"] == 6 and not d["truncated"]
    assert d["tool_calls"] == 3 and d["tool_failures"] == 1 and d["delegations"] == 1 and d["duration_s"] == pytest.approx(550)
    assert d["events"][1]["tool_input"] == '{"command": "ls -la"}' and d["events"][3]["goal"] == "review the patch"
    # the window is the session's first to last event, widened by 5 s; calls are those of ONE key alias inside it
    assert d["window"] == {"from": int(NOW) - 900 - 5, "to": int(NOW) - 350 + 5 + 1}
    llm = d["llm"]
    assert {a["value"]: a["count"] for a in llm["aliases"]} == {"orchestrator": 2, "traces-console": 1}
    # no key is named like the profile and `hermes` made no call in the window: the busiest key is shown
    assert llm["alias"] == "orchestrator" and [c["call_id"] for c in llm["calls"]] == ["call-500", "call-400"] and llm["count"] == 2
    assert not any(k in c for c in llm["calls"] for k in ("request_text", "response_text", "request_json"))
    d = client.get("/api/v1/sessions/sess-a", params={"alias": "hermes"}).json()
    assert d["llm"]["alias"] == "hermes" and d["llm"]["calls"] == [] and d["llm"]["count"] == 0
    d = client.get("/api/v1/sessions/sess-a", params={"alias": "orchestrator"}).json()
    assert not any(k in c for c in d["llm"]["calls"] for k in ("request_text", "response_text", "request_json"))
    q = [b["query"] for i, b in seeded.searches() if i == LLM][-1]
    assert q == 'key_alias:"orchestrator"'


def test_session_default_alias_prefers_the_profiles_name(seeded, client):
    d = client.get("/api/v1/sessions/sess-b").json()
    assert d["profile"] == "orchestrator" and d["llm"]["alias"] is None and d["llm"]["aliases"] == []   # nothing in its window
    seeded.add(LLM, call(4950, key_alias="traces-console"), call(4951, key_alias="traces-console"), call(4952, key_alias="traces-console"))
    assert client.get("/api/v1/sessions/sess-b").json()["llm"]["alias"] is None      # never the console's own key by default
    seeded.add(LLM, call(4955, key_alias="orchestrator"), call(4960, key_alias="someone"), call(4970, key_alias="someone"))
    d = client.get("/api/v1/sessions/sess-b").json()
    assert d["llm"]["alias"] == "orchestrator" and d["llm"]["count"] == 1


def test_session_id_and_alias_are_validated_before_anything_is_searched(seeded, client):
    assert client.get("/api/v1/sessions/unknown-session").status_code == 404
    n = len(seeded.searches())
    for bad in ('a" OR session_id:*', "a b", "*", "x" * 129):
        assert client.get("/api/v1/sessions/" + bad).status_code == 400, bad
    for bad in ('x" OR key_alias:*', "a b", "*"):
        assert client.get("/api/v1/sessions/sess-a", params={"alias": bad}).status_code == 400, bad
    assert len(seeded.searches()) == n


# ---------------------------------------------------------------------------------------------- read-only
def test_nothing_but_readiness_describe_and_search_ever_reaches_quickwit(seeded, client):
    client.get("/api/v1/me")
    client.get("/api/v1/indexes")
    client.get("/api/v1/overview")
    client.get("/api/v1/sessions")
    client.get("/api/v1/sessions/sess-a")
    client.post("/api/v1/search", json={"index": AGENT, "query": "tool_name:terminal"})
    client.post("/api/v1/facets", json={"index": AGENT, "fields": ["tool_name"]})
    client.post("/api/v1/doc", json={"index": LLM, "id": "call-100"})
    allowed = re.compile(r"^(GET /health/readyz|GET /api/v1/indexes/(spark-llm-calls|spark-agent-events)/describe|"
                         r"POST /api/v1/(spark-llm-calls|spark-agent-events)/search)$")
    seen = {f"{m} {p}" for m, p, _ in seeded.requests}
    assert len(seen) == 5 and all(allowed.match(s) for s in seen), seen
    for _, _, body in seeded.requests:
        if body is not None:
            assert set(body) <= {"query", "max_hits", "start_offset", "sort_by", "start_timestamp", "end_timestamp", "aggs"}
            assert body["max_hits"] <= 500


def test_the_quickwit_client_can_only_read():
    """No generic request method and no path but readiness, describe and search in the only module that talks
    to Quickwit; nothing else in the app builds a Quickwit URL."""
    src = (APP_DIR / "quickwit.py").read_text()
    code = src[src.index('"""', 3) + 3:]                       # the module docstring says what it must never reach
    assert re.findall(r'_send\("([A-Z]+)", f?"([^"]+)"', code) == [
        ("GET", "/health/readyz"), ("GET", "/api/v1/indexes/{self._index(index)}/describe"),
        ("POST", "/api/v1/{self._index(index)}/search")]
    assert code.count("self._client.") == 2 and "self._client.stream(method, path, json=body)" in code
    for word in ("ingest", "delete", "/clear", "_elastic", "_bulk", "PUT", "DELETE", "PATCH", "/sources", "/splits"):
        assert word not in code, word
    for p in APP_DIR.glob("*.py"):
        if p.name != "quickwit.py":
            text = p.read_text()
            assert "/api/v1/indexes/" not in text and "/search\"" not in text.replace('"/api/v1/search"', ""), p.name
            assert "httpx.AsyncClient" not in text or p.name == "translate.py", p.name
