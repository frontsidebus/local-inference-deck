"""`mcp-traces`: what reaches the console, and what never reaches the caller."""

from __future__ import annotations

import json

import pytest

ALIAS = "web-harness"
LLM, EVENTS = "spark-llm-calls", "spark-agent-events"
EXCLUDE = f' AND NOT key_alias:"{ALIAS}"'
NOW = 1_800_000_000

# What a metadata result must never contain, as keys or as values of the fake console's documents.
FORBIDDEN_KEYS = ("key_alias", "end_user", "user_agent", "session_id", "host", "cwd", "api_base", "call_id", "trace_id",
                  "request_text", "response_text", "reasoning_text", "error_message", "tool_input", "summary", "goal",
                  "task_id", "turn_id", "tool_call_id", "event_id", "_id", "by_key", "console_alias")  # fmt: skip
FORBIDDEN_VALUES = ("SECRET", "hermes", "claude-code", ALIAS, "alice", "test-agent", "upstream.example.com", "call-00",
                    "trace-00", "sess-0001", "box.example.com", "/work/project", "traces-console")  # fmt: skip


@pytest.fixture
def bounds():
    import spark_mcp.bounds as module

    return module


def _keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def assert_metadata_only(text: str) -> None:
    assert not _keys(json.loads(text)) & set(FORBIDDEN_KEYS)
    for value in FORBIDDEN_VALUES:
        assert value not in text, value


# --- start-up --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("alias", [None, "", "has space", 'a"b', "a" * 65, "ä", "a/b"])
def test_server_does_not_start_without_a_valid_alias(alias, token_file):
    import spark_mcp.traces as module

    env = {"TOKEN_FILE": token_file, "CONSOLE_URL": "http://console.example.com:3400"}
    if alias is not None:
        env["HARNESS_KEY_ALIAS"] = alias
    with pytest.raises(ValueError):
        module.create_app(env)


@pytest.mark.parametrize("url", ["ftp://console.example.com", "http://console.example.com/x?y=1", "http://user:pw@console.example.com",
                                 "console.example.com:3400", "http://console.example.com/a b"])  # fmt: skip
def test_console_url_is_checked(url, token_file):
    import spark_mcp.traces as module

    with pytest.raises(ValueError):
        module.create_app({"TOKEN_FILE": token_file, "HARNESS_KEY_ALIAS": ALIAS, "CONSOLE_URL": url})


def test_without_a_token_file_every_call_is_401(console, rpc_class, tmp_path):
    import spark_mcp.traces as module

    app = module.create_app({"HARNESS_KEY_ALIAS": ALIAS, "TOKEN_FILE": str(tmp_path / "missing")}, transport=console.transport)
    rpc = rpc_class(app, "127.0.0.1:3510", "")
    assert rpc.client.get("/healthz").status_code == 200
    assert rpc.post("tools/list").status_code == 401
    assert rpc.post("tools/list", Authorization="Bearer ").status_code == 401


def test_tool_list_and_schemas(traces, bounds):
    tools = traces.post("tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["traces_indexes", "traces_overview", "traces_facets", "traces_search_meta",
                                          "traces_sessions", "traces_search", "traces_session", "traces_get_document"]  # fmt: skip
    by = {t["name"]: t["inputSchema"] for t in tools}
    for schema in by.values():
        assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert by["traces_facets"]["required"] == ["index"]
    assert by["traces_facets"]["properties"]["fields"]["maxItems"] == 8
    assert by["traces_facets"]["properties"]["size"]["maximum"] == 20
    assert by["traces_search_meta"]["properties"]["limit"]["maximum"] == 50
    assert by["traces_search_meta"]["properties"]["offset"]["maximum"] == 10_000
    assert by["traces_search"]["properties"]["limit"]["maximum"] == 20
    assert by["traces_sessions"]["properties"]["limit"]["maximum"] == 50
    assert by["traces_session"]["required"] == ["sid"]
    assert by["traces_get_document"]["required"] == ["index", "id"]
    assert by["traces_search"]["properties"]["index"]["enum"] == [LLM, EVENTS]
    assert "query" not in by["traces_search_meta"]["properties"] and "query" not in by["traces_facets"]["properties"]
    assert "key_alias" not in json.dumps(by)
    assert not any("ask" in t["name"] for t in tools)


# --- filters to query text -------------------------------------------------------------------------------
def test_filters_become_quoted_terms(bounds):
    q = bounds.filters_query(LLM, {"status": "failure", "model_requested": "frontier/claude", "stream": True, "error_code": 429})
    assert q == 'error_code:"429" AND model_requested:"frontier/claude" AND status:"failure" AND stream:"true"'
    assert bounds.filters_query(LLM, None) == "*" and bounds.filters_query(LLM, {}) == "*"
    assert bounds.filters_query(EVENTS, {"tool_name": "terminal"}) == 'tool_name:"terminal"'
    assert bounds.filters_query(LLM, {"frontier_fallback": False}) == 'frontier_fallback:"false"'


def test_filter_values_are_escaped(bounds):
    evil = 'x" OR key_alias:"web-harness'
    assert bounds.filters_query(LLM, {"status": evil}) == r'status:"x\" OR key_alias:\"web-harness"'
    assert bounds.filters_query(LLM, {"status": "a\\"}) == r'status:"a\\"'
    assert bounds.filters_query(LLM, {"status": '\\" OR x:"'}) == r'status:"\\\" OR x:\""'
    # the escaped text is one balanced phrase for the scanner of the content tools, too
    bounds.check_balanced(bounds.filters_query(LLM, {"status": evil}))
    bounds.check_balanced(bounds.filters_query(LLM, {"status": ") OR (", "provider": "a'b"}))


@pytest.mark.parametrize("filters", [
    {"key_alias": "hermes"}, {"end_user": "alice"}, {"request_text": "secret"}, {"session_id": "s"}, {"call_id": "c"},
    {"status:x OR key_alias": "y"}, {"status": None}, {"status": ["a"]}, {"status": {"a": 1}}, {"status": ""},
    {"status": "x" * 101}, {"status": "a\nb"}, {"status": float("inf")}, "status:failure", ["status"],
])  # fmt: skip
def test_filters_off_the_list_or_malformed_are_refused(traces, console, filters):
    for tool in ("traces_search_meta", "traces_facets"):
        text = traces.error(tool, {"index": LLM, "filters": filters})
        assert text.startswith("bad_filter:")
    assert console.requests == []


def test_filter_fields_are_per_index(traces, console):
    assert traces.error("traces_search_meta", {"index": EVENTS, "filters": {"route_class": "local"}}).startswith("bad_filter:")
    assert traces.error("traces_search_meta", {"index": LLM, "filters": {"tool_name": "terminal"}}).startswith("bad_filter:")
    traces.ok("traces_search_meta", {"index": EVENTS, "filters": {"tool_name": "terminal"}})


# --- metadata tools: nothing but the output fields ------------------------------------------------------
def test_search_meta_returns_only_output_fields(traces, console, bounds):
    out = traces.ok("traces_search_meta", {"index": LLM, "filters": {"model_group": "coder"}})
    assert len(out["hits"]) == 3 and out["count"] == 3
    for hit in out["hits"]:
        assert set(hit) <= set(bounds.OUTPUT_FIELDS[LLM])
        assert hit["model_requested"] == "coder" and hit["tools"] == ["terminal"] and hit["duration_ms"] == 900.5
    assert_metadata_only(json.dumps(out))
    sent = console.bodies[-1]
    assert sent == {"index": LLM, "query": f'(model_group:"coder"){EXCLUDE}', "limit": 20, "offset": 0}
    assert console.requests[-1]["content_type"] == "application/json"
    assert console.requests[-1]["path"] == "/console/api/v1/search"


def test_search_meta_on_agent_events(traces, console, bounds):
    out = traces.ok("traces_search_meta", {"index": EVENTS, "limit": 2, "offset": 5, "sort": "duration_ms:desc",
                                           "from": NOW - 3600, "to": NOW})  # fmt: skip
    assert len(out["hits"]) == 2
    assert all(set(h) <= set(bounds.OUTPUT_FIELDS[EVENTS]) for h in out["hits"])
    assert_metadata_only(json.dumps(out))
    # nothing of the harness is in this index: the query is not wrapped
    assert console.bodies[-1] == {"index": EVENTS, "query": "*", "limit": 2, "offset": 5, "sort": "duration_ms:desc",
                                  "from": NOW - 3600, "to": NOW}  # fmt: skip


def test_search_meta_clips_values_the_console_returns(traces, console):
    console.calls = [dict(console.calls[0], model_requested="m" * 5_000, tools=["t" * 500] * 400, provider={"nested": "SECRET"})]
    out = traces.ok("traces_search_meta", {"index": LLM})
    hit = out["hits"][0]
    assert len(hit["model_requested"]) == 101 and len(hit["tools"]) == 50 and len(hit["tools"][0]) == 101
    assert hit["provider"] is None


def test_facets_only_the_asked_fields(traces, console):
    out = traces.ok("traces_facets", {"index": LLM, "fields": ["status", "model_group"], "size": 5,
                                      "filters": {"route_class": "local"}})  # fmt: skip
    assert set(out["facets"]) == {"status", "model_group"}
    assert out["facets"]["status"]["buckets"] == [{"value": "success", "count": 2}, {"value": "failure", "count": 1}]
    assert_metadata_only(json.dumps(out))
    assert console.bodies[-1] == {"index": LLM, "query": f'(route_class:"local"){EXCLUDE}', "fields": ["status", "model_group"],
                                  "size": 5}  # fmt: skip


def test_facets_defaults(traces, console, bounds):
    traces.ok("traces_facets", {"index": LLM})
    assert console.bodies[-1]["fields"] == list(bounds.DEFAULT_FACETS[LLM]) and console.bodies[-1]["size"] == 8
    assert len(bounds.DEFAULT_FACETS[LLM]) <= 8 and len(bounds.DEFAULT_FACETS[EVENTS]) <= 8
    for index in (LLM, EVENTS):
        assert set(bounds.DEFAULT_FACETS[index]) <= set(bounds.FILTER_FIELDS[index])


@pytest.mark.parametrize("args", [
    {"fields": ["key_alias"]}, {"fields": ["end_user"]}, {"fields": ["session_id"]}, {"fields": ["request_text"]},
    {"fields": []}, {"fields": "status"}, {"fields": ["status"] * 9}, {"fields": [1]},
    {"fields": ["status", "model_group", "route_class", "provider", "key_kind", "call_type", "stream", "tools", "tool_calls"]},
    {"size": 21}, {"size": 0}, {"size": "5"}, {"size": True}, {"size": 2.5},
])  # fmt: skip
def test_facet_bounds(traces, console, args):
    traces.error("traces_facets", {"index": LLM, **args})
    assert console.requests == []


def test_indexes_is_the_two_tables_as_data(traces, console, bounds):
    out = traces.ok("traces_indexes")
    assert [i["index"] for i in out["indexes"]] == [LLM, EVENTS]
    llm, events = out["indexes"]
    assert llm["ok"] is True and llm["docs"] == 1234 and events["ok"] is False and events["docs"] is None
    assert [f["name"] for f in llm["filter_fields"]] == [
        "status", "key_kind", "model_requested", "model_group", "route_class", "provider", "frontier_fallback", "call_type",
        "request_route", "stream", "finish_reason", "error_code", "error_class", "tools", "tool_calls"]  # fmt: skip
    assert [f["name"] for f in events["filter_fields"]] == [
        "event_kind", "event", "profile", "tool_name", "status", "error_type", "model", "platform", "child_role"]
    assert llm["output_fields"] == ["timestamp", *[f["name"] for f in llm["filter_fields"]], "frontier_fallback_from",
                                    "prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens", "cost_usd",
                                    "duration_ms", "ttft_ms", "tokens_per_s", "message_count"]  # fmt: skip
    assert events["output_fields"] == ["timestamp", *[f["name"] for f in events["filter_fields"]], "duration_ms"]
    assert {"name": "status", "values": ["success", "failure"]} in llm["filter_fields"]
    assert_metadata_only(json.dumps(out))
    assert traces.error("traces_indexes", {"index": LLM}).startswith("bad_request: unknown parameter")


def test_output_lists_never_hold_a_dropped_key(bounds):
    for index in bounds.INDEXES:
        assert not set(bounds.OUTPUT_FIELDS[index]) & bounds.TRACE_DROP_KEYS
        assert not set(bounds.FILTER_FIELDS[index]) & bounds.TRACE_DROP_KEYS
    for key in ("key_alias", "end_user", "user_agent", "session_id", "host", "cwd", "api_base", "call_id", "trace_id"):
        assert key in bounds.TRACE_DROP_KEYS


def test_overview_is_scrubbed_and_rows_carry_no_content(traces, console, bounds):
    out = traces.ok("traces_overview", {"from": NOW - 86_400, "to": NOW})
    assert console.requests[-1]["path"] == "/console/api/v1/overview"
    assert console.requests[-1]["params"] == {"from": str(NOW - 86_400), "to": str(NOW)}  # never console=1
    assert out["calls"]["calls"] == 5 and out["calls"]["by_model"][0]["value"] == "coder"
    assert "by_key" not in out["calls"]
    assert len(out["slowest"]) == 3  # five rows from the console, two of them the harness's
    for row in out["slowest"] + out["recent_errors"]:
        assert set(row) <= set(bounds.OUTPUT_FIELDS[LLM])
    assert out["agent"]["tools"] == [{"value": "terminal", "count": 3, "failed": 0}]
    assert out["agent_available"] is True and out["calls_available"] is True
    assert_metadata_only(json.dumps({k: v for k, v in out.items() if k != "scope"}))


def test_overview_when_a_part_is_missing(traces, console):
    console.fail = (200, {"from": NOW - 86_400, "to": NOW, "calls": None, "calls_error": "SECRET-UPSTREAM-ERROR", "agent": None,
                          "agent_error": "SECRET", "slowest": [], "most_expensive": [], "recent_errors": []})  # fmt: skip
    out = traces.ok("traces_overview")
    assert out["calls"] is None and out["calls_available"] is False and out["agent"] is None
    assert "SECRET" not in json.dumps(out)
    assert console.requests[-1]["params"] == {}


# --- the harness's own calls ------------------------------------------------------------------------------
def test_every_search_and_facet_call_on_llm_calls_excludes_the_alias(traces, console):
    traces.ok("traces_search_meta", {"index": LLM})
    traces.ok("traces_search_meta", {"index": LLM, "filters": {"status": "success"}})
    traces.ok("traces_facets", {"index": LLM})
    traces.ok("traces_facets", {"index": LLM, "filters": {"key_kind": "harness"}})
    traces.ok("traces_search", {"index": LLM})
    traces.ok("traces_search", {"index": LLM, "query": "request_text:hello OR status:failure"})
    traces.ok("traces_search", {"index": LLM, "query": f'key_alias:"{ALIAS}"'})
    assert len(console.bodies) == 7
    for body in console.bodies:
        assert body["query"].startswith("(") and body["query"].endswith(f"){EXCLUDE}"), body["query"]
    assert console.bodies[0]["query"] == f"(*){EXCLUDE}"
    assert console.bodies[5]["query"] == f"(request_text:hello OR status:failure){EXCLUDE}"


def test_no_parameter_turns_the_exclusion_off(traces, console):
    for extra in ({"console": 1}, {"include_harness": True}, {"alias": ALIAS}, {"key_alias": ALIAS}, {"raw": True}):
        for tool in ("traces_search", "traces_search_meta", "traces_facets", "traces_overview"):
            args = {**({} if tool == "traces_overview" else {"index": LLM}), **extra}
            assert traces.error(tool, args).startswith("bad_request: unknown parameter")
    assert console.requests == []


def test_search_never_returns_the_harness_calls(traces, console):
    out = traces.ok("traces_search", {"index": LLM})
    assert [h["key_alias"] for h in out["hits"]] == ["hermes", "claude-code", "hermes"]
    # and should the store ignore the clause, the hits are dropped here
    console.honour = False
    for tool in ("traces_search", "traces_search_meta"):
        out = traces.ok(tool, {"index": LLM})
        assert len(out["hits"]) == 3
        assert ALIAS not in json.dumps(out)


def test_a_document_of_the_harness_is_not_found(traces, console):
    theirs = traces.ok("traces_get_document", {"index": LLM, "id": "call-0001"})
    assert theirs["doc"]["key_alias"] == "hermes"
    own = traces.error("traces_get_document", {"index": LLM, "id": "call-0002"})
    missing = traces.error("traces_get_document", {"index": LLM, "id": "call-9999"})
    assert own == missing == "not_found: not found (or past its retention)"


def test_session_refuses_the_harness_alias(traces, console):
    assert traces.error("traces_session", {"sid": "sess-0001", "alias": ALIAS}).startswith("bad_alias:")
    assert console.requests == []
    out = traces.ok("traces_session", {"sid": "sess-0001", "alias": "hermes"})
    assert out["llm"]["alias"] == "hermes" and len(out["llm"]["calls"]) == 2
    assert console.requests[-1]["path"] == "/console/api/v1/sessions/sess-0001"
    assert console.requests[-1]["params"] == {"alias": "hermes"}


def test_session_drops_the_harness_calls_the_console_picked(traces, console):
    console.session_alias = ALIAS
    out = traces.ok("traces_session", {"sid": "sess-0001"})
    assert out["llm"] == {"alias": None, "count": 0, "calls": []}
    assert ALIAS not in json.dumps(out) and "aliases" not in out["llm"]
    assert len(out["events"]) == 3


# --- the balance check -------------------------------------------------------------------------------------
@pytest.mark.parametrize("query", [
    "a) OR (b",
    ")",
    "(a",
    "a)",
    "((a) OR b",
    '"open quote',
    'request_text:"a b',
    'a "b" "c',
    r'"a \" b',                    # the escaped quote does not close the phrase
    r'a \" ) OR ( "b"',            # an escaped quote outside a phrase opens nothing: the parenthesis is real
    '"(" ) OR x OR ( ")"',         # parentheses inside phrases do not balance the real ones
    "a\\",                         # an escape with nothing after it would swallow the closing parenthesis
    "it's",                        # an apostrophe may start a phrase in the store's parser
    "'\"' ) OR x OR ( '\"'",
    "' ) OR x OR ( '",
    "/(/ ) OR x OR ( /)/",
    "model_requested:/re.*/",
])  # fmt: skip
def test_unbalanced_queries_are_refused(traces, console, bounds, query):
    with pytest.raises(bounds.ToolError) as e:
        bounds.check_balanced(query)
    assert e.value.code == "bad_query"
    assert traces.error("traces_search", {"index": LLM, "query": query}).startswith("bad_query:")
    assert traces.error("traces_search", {"index": EVENTS, "query": query}).startswith("bad_query:")
    assert console.requests == []


@pytest.mark.parametrize("query", [
    "a OR b",
    "(a OR b) AND (c OR (d AND e))",
    'request_text:"hello (world"',
    'request_text:"a) OR (b"',
    r'request_text:"say \"hi\" (now"',   # escaped quotes inside a phrase
    r'"a \\" AND (b)',                    # an escaped backslash, then the phrase closes
    r"a\(b AND c\)d",
    'response_text:"it\'s fine" AND status:failure',
    'request_route:"/v1/messages"',
    "model_requested:frontier/claude",
    "duration_ms:>30000",
    "",
    "   ",
])  # fmt: skip
def test_balanced_queries_pass(traces, console, bounds, query):
    bounds.check_balanced(query)
    traces.ok("traces_search", {"index": LLM, "query": query})
    assert console.bodies[-1]["query"] == f"({query.strip() or '*'}){EXCLUDE}"


def test_query_bounds(traces, console, bounds):
    assert traces.error("traces_search", {"index": LLM, "query": "x" * 1_901}).startswith("bad_query:")
    assert traces.error("traces_search", {"index": LLM, "query": 7}).startswith("bad_query:")
    assert traces.error("traces_search", {"index": LLM, "query": "a\x00b"}).startswith("bad_query:")
    assert console.requests == []
    traces.ok("traces_search", {"index": LLM, "query": "x" * 1_900})
    assert len(console.bodies[-1]["query"]) <= 2_000  # what the console accepts
    assert len(bounds.exclude_alias("x" * bounds.QUERY_MAX_CHARS, "a" * 64)) <= bounds.CONSOLE_QUERY_MAX


# --- content tools and their bounds ---------------------------------------------------------------------
def test_search_hits_are_clipped_as_the_console_clips_them(traces, console):
    console.calls = [dict(console.calls[0], request_text="r" * 5_000, request_json="{}", response_json="{}")]
    out = traces.ok("traces_search", {"index": LLM, "limit": 5, "sort": "asc"})
    hit = out["hits"][0]
    assert len(hit["request_text"]) == 401 and hit["request_text"].endswith("…")
    assert "request_json" not in hit and "response_json" not in hit
    assert hit["_id"] == "call-0001" and hit["response_text"] == "SECRET-ANSWER-1"
    assert console.bodies[-1]["limit"] == 5 and console.bodies[-1]["sort"] == "asc"
    assert "truncated" not in out


def test_search_result_is_cut_by_rows_never_mid_json(traces, console):
    console.calls = [dict(console.calls[0], _id=f"call-{i:04d}", **{f"text_{n}": "ü" * 400 for n in range(12)}) for i in range(20)]
    is_error, out, text = traces.call("traces_search", {"index": LLM, "limit": 20})
    assert not is_error and len(text) <= 30_000
    assert out["truncated"] is True and 0 < len(out["hits"]) < 20
    assert [h["_id"] for h in out["hits"]] == [f"call-{i:04d}" for i in range(len(out["hits"]))]


@pytest.mark.parametrize("tool, args", [
    ("traces_search", {"limit": 21}), ("traces_search", {"limit": 0}), ("traces_search", {"offset": 10_001}),
    ("traces_search", {"offset": -1}), ("traces_search", {"sort": "key_alias:desc"}), ("traces_search", {"sort": "desc; x"}),
    ("traces_search", {"sort": "cost_usd"}), ("traces_search", {"from": NOW, "to": NOW - 5}), ("traces_search", {"from": -1}),
    ("traces_search", {"to": "now"}), ("traces_search", {"index": "other-index"}), ("traces_search", {"index": None}),
    ("traces_search_meta", {"limit": 51}), ("traces_search_meta", {"offset": 10_001}),
    ("traces_search_meta", {"sort": "request_text:asc"}), ("traces_search_meta", {"query": "request_text:secret"}),
    ("traces_facets", {"query": "request_text:secret"}),
])  # fmt: skip
def test_search_bounds(traces, console, tool, args):
    traces.error(tool, {"index": LLM, **args})
    assert console.requests == []


def test_index_is_required(traces, console):
    for tool in ("traces_search", "traces_search_meta", "traces_facets"):
        assert traces.error(tool, {}).startswith("bad_index:")
    assert traces.error("traces_get_document", {"id": "call-0001"}).startswith("bad_index:")
    assert console.requests == []


def test_sort_fields_are_per_index(traces, console):
    assert traces.error("traces_search", {"index": EVENTS, "sort": "cost_usd:desc"}).startswith("bad_sort:")
    traces.ok("traces_search", {"index": LLM, "sort": "cost_usd:desc"})
    assert console.bodies[-1]["sort"] == "cost_usd:desc"


def test_sessions(traces, console):
    out = traces.ok("traces_sessions", {})
    assert console.requests[-1]["path"] == "/console/api/v1/sessions" and console.requests[-1]["params"] == {"limit": "20"}
    assert out["sessions"][0]["session_id"] == "sess-0001" and out["total"] == 1
    traces.ok("traces_sessions", {"limit": 50, "from": NOW - 100, "to": NOW})
    assert console.requests[-1]["params"] == {"limit": "50", "from": str(NOW - 100), "to": str(NOW)}
    for bad in ({"limit": 51}, {"limit": 0}, {"index": LLM}):
        traces.error("traces_sessions", bad)
    assert len(console.requests) == 2


def test_session_is_at_most_100_events_with_texts_cut_at_1000(traces, console):
    console.session_events = 140
    out = traces.ok("traces_session", {"sid": "sess-0001"})
    assert out["truncated"] is True and 0 < len(out["events"]) <= 100
    for e in out["events"]:
        assert len(e["tool_input"]) == 1_001 and e["tool_input"].endswith("…")
    assert out["count"] == 140 and out["session_id"] == "sess-0001"


def test_session_fits_the_budget_by_dropping_events(traces, console):
    console.session_events = 100
    is_error, out, text = traces.call("traces_session", {"sid": "sess-0001"})
    assert not is_error and len(text) <= 30_000 and out["truncated"] is True
    assert 0 < len(out["events"]) < 100 and out["events"][0]["event_id"] == "evt-0001"


@pytest.mark.parametrize("args", [
    {}, {"sid": ""}, {"sid": "a/b"}, {"sid": "../indexes"}, {"sid": "a b"}, {"sid": "a?alias=x"}, {"sid": "s" * 129}, {"sid": 5},
    {"sid": "ok", "alias": "a b"}, {"sid": "ok", "alias": "-x"}, {"sid": "ok", "alias": 'a"'}, {"sid": "ok", "extra": 1},
])  # fmt: skip
def test_session_arguments(traces, console, args):
    traces.error("traces_session", args)
    assert console.requests == []


def test_document_text_is_cut_at_20000_and_named_in_capped(traces, console):
    doc = dict(console.calls[0], request_text="q" * 25_000, response_text="short", request_json="j" * 50, response_json="k" * 50)
    console.doc_override = {"index": LLM, "id": "call-0001", "doc": doc, "capped": []}
    out = traces.ok("traces_get_document", {"index": LLM, "id": "call-0001", "at": NOW})
    assert console.bodies[-1] == {"index": LLM, "id": "call-0001", "at": NOW}
    assert len(out["doc"]["request_text"]) == 20_001 and out["capped"] == ["request_text"]
    assert out["doc"]["response_text"] == "short"
    assert "request_json" not in out["doc"] and "response_json" not in out["doc"]
    assert out["omitted"] == ["request_json", "response_json"]
    assert "truncated" not in out


def test_document_raw_json_only_on_request_and_cut_the_same_way(traces, console):
    doc = dict(console.calls[0], request_text="q", request_json="j" * 25_000, response_json="k" * 10)
    console.doc_override = {"index": LLM, "id": "call-0001", "doc": doc, "capped": []}
    out = traces.ok("traces_get_document", {"index": LLM, "id": "call-0001", "raw": True})
    assert len(out["doc"]["request_json"]) == 20_001 and out["doc"]["response_json"] == "k" * 10
    assert out["capped"] == ["request_json"] and "omitted" not in out
    assert traces.error("traces_get_document", {"index": LLM, "id": "call-0001", "raw": "yes"}).startswith("bad_request:")


def test_document_with_several_long_fields_fits_the_budget(traces, console):
    doc = dict(console.calls[0], request_text="q" * 600_000, response_text="r" * 30_000, reasoning_text="t" * 19_000)
    console.doc_override = {"index": LLM, "id": "call-0001", "doc": doc, "capped": ["request_text"]}
    is_error, out, text = traces.call("traces_get_document", {"index": LLM, "id": "call-0001"})
    assert not is_error and len(text) <= 30_000
    assert out["truncated"] is True
    assert set(out["capped"]) == {"request_text", "response_text", "reasoning_text"}
    assert len(out["doc"]["request_text"]) == len(out["doc"]["response_text"]) == 5_001
    assert out["doc"]["status"] == "success"


@pytest.mark.parametrize("args", [
    {"id": ""}, {"id": "a b"}, {"id": 'x" OR key_alias:"web-harness'}, {"id": "i" * 129}, {"id": None}, {"id": "ok", "at": -1},
    {"id": "ok", "at": "1"}, {"id": "ok", "extra": True},
])  # fmt: skip
def test_document_arguments(traces, console, args):
    traces.error("traces_get_document", {"index": LLM, **args})
    assert console.requests == []


# --- the console as an upstream --------------------------------------------------------------------------
def test_only_the_consoles_seven_routes_are_requested(traces, console):
    traces.ok("traces_indexes")
    traces.ok("traces_overview")
    traces.ok("traces_facets", {"index": LLM})
    traces.ok("traces_search_meta", {"index": LLM})
    traces.ok("traces_sessions")
    traces.ok("traces_search", {"index": EVENTS})
    traces.ok("traces_session", {"sid": "sess-0001"})
    traces.ok("traces_get_document", {"index": EVENTS, "id": "evt-0001"})
    assert [(r["method"], r["path"]) for r in console.requests] == [
        ("GET", "/console/api/v1/indexes"), ("GET", "/console/api/v1/overview"), ("POST", "/console/api/v1/facets"),
        ("POST", "/console/api/v1/search"), ("GET", "/console/api/v1/sessions"), ("POST", "/console/api/v1/search"),
        ("GET", "/console/api/v1/sessions/sess-0001"), ("POST", "/console/api/v1/doc"),
    ]  # fmt: skip
    assert all(r["content_type"] == "application/json" for r in console.requests)
    assert not any("ask" in r["path"] for r in console.requests)


@pytest.mark.parametrize("status, body, expected", [
    (400, {"error": {"code": "bad_range", "message": "SECRET-UPSTREAM-TEXT"}}, "bad_range: the time range is not valid"),
    (400, {"error": {"code": "bad_query", "message": "SECRET-UPSTREAM-TEXT"}}, "bad_query: the trace store refused the query"),
    (400, {"error": {"code": "SECRET CODE!", "message": "x"}}, "bad_request: the traces console refused the request"),
    (404, {"error": {"code": "not_found", "message": "SECRET-UPSTREAM-TEXT"}}, "not_found: not found"),
    (500, {"error": {"code": "internal", "message": "SECRET-UPSTREAM-TEXT"}}, "upstream: the traces console answered 500"),
    (502, {"error": {"code": "quickwit_error", "message": "SECRET-UPSTREAM-TEXT"}}, "upstream: the traces console answered 502"),
    (200, ["SECRET-UPSTREAM-TEXT"], "upstream: the traces console answered 200"),
])  # fmt: skip
def test_console_errors_are_restated_never_passed_on(traces, console, status, body, expected):
    console.fail = (status, body)
    for tool, args in (("traces_search", {"index": LLM}), ("traces_search_meta", {"index": LLM}), ("traces_overview", {})):
        text = traces.error(tool, args)
        assert text.startswith(expected) and "SECRET" not in text


def test_unreachable_console_is_a_tool_error(token_file, rpc_class):
    import httpx

    import spark_mcp.traces as module

    def handler(request):
        if "search" in request.url.path:
            raise httpx.ReadTimeout("SECRET-DETAIL")
        raise httpx.ConnectError("SECRET-DETAIL")

    app = module.create_app({"HARNESS_KEY_ALIAS": ALIAS, "TOKEN_FILE": token_file}, transport=httpx.MockTransport(handler))
    rpc = rpc_class(app, "127.0.0.1:3510")
    assert rpc.error("traces_overview") == "upstream: the traces console cannot be reached"
    assert rpc.error("traces_search", {"index": LLM}) == "upstream: the traces console did not answer in time"


def test_an_oversized_console_answer_is_refused(traces, console, bounds, monkeypatch):
    monkeypatch.setattr(bounds, "CONSOLE_MAX_RESPONSE_BYTES", 2_000)
    assert traces.error("traces_search", {"index": LLM}).startswith("upstream: the traces console answered with too much data")
