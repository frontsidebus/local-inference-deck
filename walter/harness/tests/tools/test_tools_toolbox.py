import asyncio
import inspect
import json

import pytest
from starlette.responses import Response

from web_harness import contracts
from web_harness.tools import Toolbox, build_toolbox

TRACES_TOOLS = ["traces_indexes", "traces_overview", "traces_search_meta", "traces_search", "traces_get_document"]
TELEMETRY_TOOLS = ["telemetry_snapshot", "metrics_query", "alerts"]
SPEC_KEYS = {"name", "description", "parameters", "server", "kind", "data_class", "open_world", "policy"}
RESULT_KEYS = {"ok", "text", "data_class", "truncated", "chars", "duration_ms", "error", "urls"}


def on(toolbox, slug, tool, **more):
    """What the admin page sends to enable a tool: `enabled` with the hash of the definition it shows now."""
    server = toolbox._registry.get(slug)
    record = next((t for t in (server.tools if server else []) if t["name"] == tool), None)
    return {"enabled": True, "hash": record["hash"] if record else "0" * 64, **more}


def stack(kit, fake_mcp, make_tool, *, external_token="ext-tok", onboarded=True):
    """Telemetry and traces (built-in), one external connection and one onboarded server with one tool on."""
    kit.telemetry = fake_mcp([make_tool(n) for n in TELEMETRY_TOOLS], token="Bearer tel-tok", ttl_ms=300000)
    kit.traces = fake_mcp([make_tool(n) for n in TRACES_TOOLS], token="Bearer tr-tok")
    kit.sectel = fake_mcp([make_tool("search"), make_tool("report")], token="Bearer ext-tok", discover=404, legacy=True)
    kit.router.add("127.0.0.1:3511", kit.telemetry.app)
    kit.router.add("127.0.0.1:3510", kit.traces.app)
    kit.serve("sectel.example.net", kit.sectel)
    builtin = [
        {"slug": "telemetry", "name": "Telemetry", "url": "http://127.0.0.1:3511/mcp", "token": "tel-tok", "kind": "builtin"},
        {"slug": "traces", "name": "Traces", "url": "http://127.0.0.1:3510/mcp", "token": "tr-tok", "kind": "builtin"},
        {"slug": "ext-sectel", "name": "sectel", "url": "https://sectel.example.net/mcp", "token": external_token,
         "kind": "external"},
    ]
    toolbox = kit.build(builtin)
    if onboarded:
        kit.docs = kit.serve("docs.example.com", fake_mcp([make_tool("search"), make_tool("write")]))

        async def setup():
            await toolbox.add_server({"name": "docs", "url": "https://docs.example.com/mcp", "auth": None}, "alice")
            await toolbox.set_tool("docs", "search", on(toolbox, "docs", "search"), "alice")

        asyncio.run(setup())
    return toolbox


def listed(toolbox, ctx):
    offered, withheld = asyncio.run(toolbox.list_tools(ctx))
    return [t["name"] for t in offered], withheld


def test_build_toolbox_has_the_signature_and_the_methods_of_the_interface(kit):
    parameters = inspect.signature(build_toolbox).parameters
    assert list(parameters) == ["state_dir", "secrets_dir", "builtin", "egress_private_allow", "settings", "audit",
                                "transport", "resolver", "clock", "searxng_url"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in parameters.values())
    toolbox = kit.build()
    assert isinstance(toolbox, Toolbox)
    for name in ("list_tools", "call", "status", "servers", "add_server", "update_server", "remove_server",
                 "refresh_server", "set_tool", "test_search", "aclose"):
        assert inspect.iscoroutinefunction(getattr(toolbox, name)), name
    for name in ("decide", "frontier_block", "web_status", "set_search_secret", "known_server"):
        assert callable(getattr(toolbox, name)) and not inspect.iscoroutinefunction(getattr(toolbox, name)), name
    asyncio.run(toolbox.aclose())


def test_the_list_of_a_single_mode_root_run(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool)
    kit.settings.set(search__provider="searxng")
    offered, withheld = asyncio.run(toolbox.list_tools(kit.ctx(options={"web": True, "servers": ["docs"]})))
    assert [t["name"] for t in offered] == [
        "web_search", "telemetry__telemetry_snapshot", "telemetry__metrics_query", "telemetry__alerts",
        "traces__traces_indexes", "traces__traces_overview", "traces__traces_search_meta",
        "ext-sectel__search", "ext-sectel__report", "docs__search"]
    assert withheld == [{"name": "traces__traces_search", "reason": "admin_only"},
                        {"name": "traces__traces_get_document", "reason": "admin_only"}]
    by_name = {t["name"]: t for t in offered}
    assert all(set(t) == SPEC_KEYS for t in offered)
    assert all(len(t["name"]) <= 64 and t["parameters"]["type"] == "object" for t in offered)
    row = lambda n: tuple(by_name[n][k] for k in ("server", "kind", "data_class", "open_world", "policy"))
    assert row("web_search") == (None, "harness", "external", True, "auto")
    assert row("telemetry__alerts") == ("telemetry", "builtin", "internal", False, "auto")
    assert row("traces__traces_search_meta") == ("traces", "builtin", "internal", False, "auto")
    assert row("ext-sectel__search") == ("ext-sectel", "external", "hostile", False, "auto")
    assert row("docs__search") == ("docs", "onboarded", "external", True, "ask")
    assert all(w["reason"] in contracts.WITHHELD_REASONS for w in withheld)
    # the built-in servers are not behind the guard; the external connection and the onboarded server are
    hosts = {r.headers["host"]: r for r in kit.router.seen}
    assert str(hosts["127.0.0.1:3511"].url) == "http://127.0.0.1:3511/mcp"
    assert "sni_hostname" not in hosts["127.0.0.1:3511"].extensions
    assert hosts["127.0.0.1:3511"].headers["authorization"] == "Bearer tel-tok"
    assert hosts["sectel.example.net"].url.host == "8.8.8.8" and hosts["sectel.example.net"].extensions["sni_hostname"] == "sectel.example.net"
    assert hosts["sectel.example.net"].headers["authorization"] == "Bearer ext-tok"
    assert hosts["docs.example.com"].url.host == "8.8.8.8" and "authorization" not in hosts["docs.example.com"].headers
    assert [h for h in kit.resolver.calls if h[0].startswith("127.")] == []


def test_an_admin_on_a_local_model_gets_the_content_tools(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    names, withheld = listed(toolbox, kit.ctx(is_admin=True))
    assert "traces__traces_search" in names and "traces__traces_get_document" in names and withheld == []
    kit.settings.set(privacy__private_tools="everyone")
    assert "traces__traces_search" in listed(toolbox, kit.ctx())[0]


def test_a_frontier_bound_run(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    names, withheld = listed(toolbox, kit.ctx(is_admin=True, frontier_bound=True))
    assert names == ["telemetry__telemetry_snapshot", "telemetry__metrics_query", "telemetry__alerts",
                     "traces__traces_indexes", "traces__traces_overview", "traces__traces_search_meta"]
    assert withheld == [{"name": "traces__traces_search", "reason": "frontier_private"},
                        {"name": "traces__traces_get_document", "reason": "frontier_private"},
                        {"name": "ext-sectel/*", "reason": "frontier_hostile"}]  # a whole server: one line
    kit.settings.set(privacy__private_to_frontier=True, privacy__hostile_to_frontier=True)
    names, withheld = listed(toolbox, kit.ctx(is_admin=True, frontier_bound=True))
    assert "traces__traces_search" in names and "ext-sectel__search" in names and withheld == []


def test_selectors_choose_the_sources_of_a_worker(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool)
    kit.settings.set(search__provider="searxng", search__fetch_enabled=True)
    worker = dict(role="worker", interactive=False, options={"web": True, "servers": ["docs"]})
    names, withheld = listed(toolbox, kit.ctx(selectors=["mcp:telemetry", "mcp:traces", "mcp:external"], **worker))
    assert names == ["telemetry__telemetry_snapshot", "telemetry__metrics_query", "telemetry__alerts",
                     "traces__traces_indexes", "traces__traces_overview", "traces__traces_search_meta",
                     "ext-sectel__search", "ext-sectel__report"]
    assert withheld == [{"name": "traces__traces_search", "reason": "admin_only"},
                        {"name": "traces__traces_get_document", "reason": "admin_only"}]
    assert listed(toolbox, kit.ctx(selectors=["mcp:telemetry"], **worker)) == (
        ["telemetry__telemetry_snapshot", "telemetry__metrics_query", "telemetry__alerts"], [])
    assert listed(toolbox, kit.ctx(selectors=[], **worker)) == ([], [])
    # a worker has nobody to ask: the onboarded tool (policy ask) is not offered to it
    names, withheld = listed(toolbox, kit.ctx(selectors=["web", "mcp:onboarded"], **worker))
    assert names == ["web_search", "web_fetch"] and withheld == [{"name": "docs/*", "reason": "needs_approval"}]
    asyncio.run(toolbox.set_tool("docs", "search", {"policy": "auto"}, "alice"))
    assert listed(toolbox, kit.ctx(selectors=["web", "mcp:onboarded"], **worker))[0] == ["web_search", "web_fetch", "docs__search"]
    # ... and after private data it gets nothing that leaves the system
    names, withheld = listed(toolbox, kit.ctx(selectors=["web", "mcp:onboarded"], taint=["private"], **worker))
    assert names == [] and withheld == [{"name": "web_search", "reason": "needs_approval"},
                                        {"name": "web_fetch", "reason": "needs_approval"},
                                        {"name": "docs/*", "reason": "tainted"}]
    # an interactive run with the same taint keeps the web tools (it will be asked) but not the onboarded one
    names, withheld = listed(toolbox, kit.ctx(taint=["private"], is_admin=True, options={"web": True, "servers": ["docs"]}))
    assert "web_search" in names and "docs__search" not in names and {"name": "docs/*", "reason": "tainted"} in withheld


def test_onboarded_servers_are_opt_in_per_conversation(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool)
    assert toolbox.known_server("docs") is True and toolbox.known_server("nope") is False
    assert toolbox.known_server("traces") is False and toolbox.known_server(None) is False
    before = len(kit.docs.log)
    plain = kit.ctx(run_id="r_00000000000000aa")
    names, withheld = listed(toolbox, plain)
    assert not any(n.startswith("docs__") for n in names) and {"name": "docs/*", "reason": "not_selected"} in withheld
    assert len(kit.docs.log) == before  # a conversation that did not opt in does not even reach the server
    assert toolbox.decide(plain, "docs__search", {}) == {"action": "deny", "reason": "not_offered", "rule": "not_offered"}
    result = asyncio.run(toolbox.call(plain, "docs__search", {"q": "x"}))
    assert result["ok"] is False and result["error"]["code"] == "not_offered" and len(kit.docs.log) == before

    opted = kit.ctx(run_id="r_00000000000000bb", options={"web": True, "servers": ["docs"]})
    names, _ = listed(toolbox, opted)
    assert "docs__search" in names and "docs__write" not in names  # only what an admin enabled
    assert toolbox.decide(opted, "docs__search", {"q": "x"})["action"] == "ask"
    assert toolbox.decide(opted, "docs__write", {})["rule"] == "not_offered"
    result = asyncio.run(toolbox.call(opted, "docs__search", {"q": "x"}))
    assert result["ok"] is True and result["data_class"] == "external"
    assert json.loads(result["text"]) == {"tool": "search", "arguments": {"q": "x"}}
    # the first run's list did not change because another run opted in
    assert toolbox.decide(plain, "docs__search", {})["rule"] == "not_offered"


def test_decide_uses_the_list_the_run_was_given_and_the_live_context(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool)
    kit.settings.set(search__provider="searxng", search__fetch_enabled=True)
    ctx = kit.ctx(is_admin=True, options={"web": True, "servers": ["docs"]})
    assert toolbox.decide(ctx, "web_search", {"query": "x"})["rule"] == "not_offered"  # no list yet
    asyncio.run(toolbox.list_tools(ctx))
    run = {"action": "run", "reason": "", "rule": "none"}
    assert toolbox.decide(ctx, "web_search", {"query": "x"}) == run
    assert toolbox.decide(ctx, "traces__traces_search", {"query": "x"}) == run
    assert toolbox.decide(ctx, "delegate", {}) ["rule"] == "not_offered"
    assert toolbox.decide(ctx, "web_fetch", {"url": "https://a.example.com/"}) == run
    assert toolbox.decide(ctx, "web_fetch", "not a dict")["action"] == "run"
    # the taint grows during the run: the list stays, decide enforces
    tainted = dict(ctx, taint=["external"], known_urls=["https://hit.example.com/a"])
    assert toolbox.decide(tainted, "web_fetch", {"url": "https://hit.example.com/a"}) == run
    assert toolbox.decide(tainted, "web_fetch", {"url": "https://a.example.com/"})["rule"] == "egress"
    private = dict(ctx, taint=["private"])
    assert toolbox.decide(private, "web_search", {"query": "x"})["rule"] == "exfiltration"
    assert toolbox.decide(private, "docs__search", {}) == {"action": "deny", "reason": "tainted", "rule": "tainted"}
    assert toolbox.decide(dict(private, interactive=False), "web_search", {"query": "x"}) == {
        "action": "deny", "reason": "needs_approval", "rule": "needs_approval"}
    # a setting changed mid-run is enforced as well
    kit.settings.set(privacy__private_tools="admins")
    assert toolbox.decide(dict(ctx, is_admin=False), "traces__traces_search", {})["rule"] == "admin_only"
    assert toolbox.frontier_block(["private"]) == "private" and toolbox.frontier_block(["external"]) is None
    kit.settings.set(privacy__private_to_frontier=True)
    assert toolbox.frontier_block(["private", "hostile"]) == "hostile"


def test_calls_reach_the_right_server_with_the_original_tool_name(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    ctx = kit.ctx(is_admin=True)

    async def go():
        await toolbox.list_tools(ctx)
        return [await toolbox.call(ctx, name, {"q": "x"}) for name in
                ("telemetry__metrics_query", "traces__traces_search", "ext-sectel__report")]

    telemetry, traces, external = asyncio.run(go())
    for result in (telemetry, traces, external):
        assert set(result) == RESULT_KEYS and result["ok"] is True and result["error"] is None
        assert result["urls"] == [] and result["chars"] == len(result["text"]) and isinstance(result["duration_ms"], int)
    assert [r["data_class"] for r in (telemetry, traces, external)] == ["internal", "private", "hostile"]
    assert json.loads(traces["text"])["tool"] == "traces_search"
    assert kit.telemetry.methods()[-1] == kit.traces.methods()[-1] == kit.sectel.methods()[-1] == "tools/call"
    assert kit.router.seen[-1].headers["mcp-session-id"] == "sess-1"  # the external one speaks the legacy era


def test_tool_errors_keep_the_tools_class_and_harness_errors_do_not_taint(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    kit.sectel.handlers["search"] = lambda a: {"content": [{"type": "text", "text": "attacker text"}], "isError": True}
    kit.sectel.handlers["report"] = lambda a: Response("secret upstream body", status_code=500)
    ctx = kit.ctx()

    async def go():
        await toolbox.list_tools(ctx)
        return (await toolbox.call(ctx, "ext-sectel__search", {}), await toolbox.call(ctx, "ext-sectel__report", {}),
                await toolbox.call(ctx, "ext-sectel__search", ["not", "an", "object"]),
                await toolbox.call(ctx, "ext-sectel__nope", {}))

    is_error, status, bad, unknown = asyncio.run(go())
    assert (is_error["ok"], is_error["text"], is_error["data_class"]) == (False, "attacker text", "hostile")
    assert is_error["error"] == {"code": "tool_error", "message": "attacker text"}
    assert (status["ok"], status["text"], status["error"]["code"]) == (False, "the server answered 500", "tool_error")
    assert (bad["error"]["code"], bad["data_class"]) == ("bad_arguments", "internal")
    assert (unknown["error"]["code"], unknown["data_class"]) == ("not_offered", "internal")


def test_a_builtin_servers_error_line_is_our_own_text(kit, fake_mcp, make_tool):
    """`spark_mcp` answers a failed call with one line it wrote itself (`bad_index: index must be one of …`),
    never with a document. So the error of a private tool of a built-in server is not private data: it has the
    class `internal`, which adds nothing to the taint. The same tool's result is private as ever."""
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    refusal = "bad_index: index must be one of: spark-llm-calls, spark-agent-events"
    ctx = kit.ctx(is_admin=True)

    async def go():
        await toolbox.list_tools(ctx)
        hit = await toolbox.call(ctx, "traces__traces_search", {"q": "x"})
        kit.traces.handlers["traces_search"] = lambda a: {"content": [{"type": "text", "text": refusal}], "isError": True}
        kit.telemetry.handlers["metrics_query"] = lambda a: {"content": [{"type": "text", "text": "bad_promql: no"}], "isError": True}
        return hit, await toolbox.call(ctx, "traces__traces_search", {}), await toolbox.call(ctx, "telemetry__metrics_query", {})

    hit, refused, telemetry = asyncio.run(go())
    assert (hit["ok"], hit["data_class"]) == (True, "private")
    assert (refused["ok"], refused["text"], refused["data_class"]) == (False, refusal, "internal")
    assert refused["error"] == {"code": "tool_error", "message": refusal} and set(refused) == RESULT_KEYS
    assert (telemetry["ok"], telemetry["data_class"]) == (False, "internal")


def test_a_result_is_cut_to_the_result_limit(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    kit.telemetry.handlers["alerts"] = lambda a: {"content": [{"type": "text", "text": "r" * 50_000}]}
    ctx = kit.ctx()

    async def go():
        await toolbox.list_tools(ctx)
        return await toolbox.call(ctx, "telemetry__alerts", {}), await toolbox.call(ctx, "telemetry__metrics_query", {})

    big, small = asyncio.run(go())
    cap = int(contracts.limit("TOOL_RESULT_CHARS"))
    assert (len(big["text"]), big["chars"], big["truncated"], big["ok"]) == (cap, cap, True, True)
    assert small["truncated"] is False


def test_call_never_raises(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    ctx = kit.ctx()
    asyncio.run(toolbox.list_tools(ctx))

    async def boom(slug, tool, arguments):
        raise RuntimeError("arguments: secret-in-exception")

    toolbox._registry.call = boom
    result = asyncio.run(toolbox.call(ctx, "telemetry__alerts", {}))
    assert (result["ok"], result["text"], result["error"]["code"]) == (False, "the tool failed unexpectedly", "internal")
    assert "secret" not in json.dumps(result)
    for bad_ctx in ({}, {"run_id": None}, {"run_id": "r_unknown"}):
        assert asyncio.run(toolbox.call(bad_ctx, "telemetry__alerts", {}))["error"]["code"] == "not_offered"
        assert toolbox.decide(bad_ctx, "telemetry__alerts", {})["rule"] == "not_offered"


def test_a_slow_tool_is_a_timeout_and_the_server_stays_up(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)

    async def slow(arguments):
        await asyncio.sleep(30)

    kit.telemetry.handlers["alerts"] = slow
    toolbox._registry.get("telemetry").client._call_timeout_s = 0.05
    ctx = kit.ctx()

    async def go():
        await toolbox.list_tools(ctx)
        return await toolbox.call(ctx, "telemetry__alerts", {}), await toolbox.call(ctx, "telemetry__metrics_query", {})

    slow_result, next_result = asyncio.run(go())
    assert slow_result["error"] == {"code": "timeout", "message": "the tool did not answer in time"}
    assert slow_result["data_class"] == "internal" and next_result["ok"] is True
    assert [s["state"] for s in asyncio.run(toolbox.status()) if s["slug"] == "telemetry"] == ["ok"]


def test_status_and_the_states_of_the_servers(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, external_token="")
    asyncio.run(toolbox.set_tool("docs", "write", on(toolbox, "docs", "write"), "alice"))
    status = asyncio.run(toolbox.status())
    assert status == [
        {"slug": "telemetry", "name": "Telemetry", "kind": "builtin", "state": "ok", "tools": 3, "detail": None},
        {"slug": "traces", "name": "Traces", "kind": "builtin", "state": "ok", "tools": 5, "detail": None},
        {"slug": "ext-sectel", "name": "sectel", "kind": "external", "state": "unconfigured", "tools": 0,
         "detail": "no token is installed for this connection"},
        {"slug": "docs", "name": "docs", "kind": "onboarded", "state": "ok", "tools": 2, "detail": None}]
    assert all(s["state"] in contracts.SERVER_STATES and "url" not in s for s in status)
    assert kit.sectel.log == []  # no token: never contacted
    # the rest works, and the unconfigured connection is not reported on every run
    names, withheld = listed(toolbox, kit.ctx(is_admin=True))
    assert "telemetry__alerts" in names and withheld == [{"name": "docs/*", "reason": "not_selected"}]
    servers = asyncio.run(toolbox.servers())
    assert [s["slug"] for s in servers] == ["telemetry", "traces", "ext-sectel", "docs"]
    by_slug = {s["slug"]: s for s in servers}
    assert by_slug["traces"]["data_class"] == "private" and by_slug["telemetry"]["data_class"] == "internal"
    assert by_slug["ext-sectel"]["data_class"] == "hostile" and by_slug["ext-sectel"]["has_secret"] is False
    assert by_slug["telemetry"]["era"] == "modern" and by_slug["telemetry"]["tools"][0]["exposed_as"] == "telemetry__telemetry_snapshot"
    assert by_slug["telemetry"]["tools"][0]["read_only_hint"] is True
    assert "tel-tok" not in json.dumps(servers) and "tr-tok" not in json.dumps(servers)


def test_a_server_that_is_down_never_fails_a_turn_and_recovers(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    ctx = kit.ctx()
    assert "telemetry__alerts" in listed(toolbox, ctx)[0]
    kit.router.remove("127.0.0.1:3511")  # the server stops

    # a run that already has the tool: the call fails as a result, and the server is marked down
    result = asyncio.run(toolbox.call(ctx, "telemetry__alerts", {}))
    assert (result["ok"], result["error"]["code"], result["data_class"]) == (False, "server_down", "internal")
    status = {s["slug"]: s for s in asyncio.run(toolbox.status())}
    assert (status["telemetry"]["state"], status["telemetry"]["tools"]) == ("down", 0)
    assert status["telemetry"]["detail"] == "the server could not be reached" and status["traces"]["state"] == "ok"
    # the next run is told, and gets everything else
    names, withheld = listed(toolbox, kit.ctx(run_id="r_0000000000000002"))
    assert names == ["traces__traces_indexes", "traces__traces_overview", "traces__traces_search_meta",
                     "ext-sectel__search", "ext-sectel__report"]
    assert {"name": "telemetry/*", "reason": "server_down"} in withheld

    # it is retried at most every 30 seconds
    kit.router.add("127.0.0.1:3511", kit.telemetry.app)
    before = len(kit.telemetry.log)
    kit.clock.advance(29)
    assert {s["slug"]: s["state"] for s in asyncio.run(toolbox.status())}["telemetry"] == "down"
    assert len(kit.telemetry.log) == before
    kit.clock.advance(2)
    status = {s["slug"]: s for s in asyncio.run(toolbox.status())}
    assert (status["telemetry"]["state"], status["telemetry"]["tools"], status["telemetry"]["detail"]) == ("ok", 3, None)
    assert kit.telemetry.methods()[before:] == ["server/discover", "tools/list"]  # the era was probed again
    assert "telemetry__alerts" in listed(toolbox, kit.ctx(run_id="r_0000000000000003"))[0]


def test_a_server_that_stops_shows_down_in_the_status_within_the_recheck_time(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    assert {s["state"] for s in asyncio.run(toolbox.status())} == {"ok"}
    kit.router.remove("127.0.0.1:3511")
    kit.clock.advance(10)
    assert {s["slug"]: s["state"] for s in asyncio.run(toolbox.status())}["telemetry"] == "ok"  # checked 10 s ago
    kit.clock.advance(25)
    assert {s["slug"]: s["state"] for s in asyncio.run(toolbox.status())}["telemetry"] == "down"


def test_an_auth_failure_is_its_own_state(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    kit.traces.token = "Bearer rotated"
    kit.clock.advance(301)
    names, withheld = listed(toolbox, kit.ctx())
    assert not any(n.startswith("traces__") for n in names) and {"name": "traces/*", "reason": "server_down"} in withheld
    status = {s["slug"]: s for s in asyncio.run(toolbox.status())}
    assert (status["traces"]["state"], status["traces"]["detail"]) == ("auth_failed", "the server answered 401")
    assert kit.traces.initializes == 0  # no legacy fallback after a 401


def test_the_tool_list_is_cached_for_five_minutes_or_the_servers_ttl(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    kit.traces.ttl_ms = 60_000
    count = lambda server: server.methods().count("tools/list")
    listed(toolbox, kit.ctx())
    kit.traces.tools.append(make_tool("traces_facets"))
    kit.clock.advance(59)
    listed(toolbox, kit.ctx())
    assert (count(kit.telemetry), count(kit.traces)) == (1, 1)
    kit.clock.advance(250)
    names, _ = listed(toolbox, kit.ctx())
    assert (count(kit.telemetry), count(kit.traces)) == (2, 2) and "traces__traces_facets" in names
    assert kit.telemetry.methods().count("server/discover") == 1  # the era is cached


def test_a_tool_the_class_table_does_not_know_is_private(kit, fake_mcp, make_tool):
    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)
    kit.telemetry.tools.append(make_tool("brand_new_tool"))
    kit.clock.advance(301)
    names, withheld = listed(toolbox, kit.ctx())
    assert "telemetry__brand_new_tool" not in names and {"name": "telemetry__brand_new_tool", "reason": "admin_only"} in withheld


def test_descriptions_and_schemas_are_reduced_for_the_model_but_not_for_the_admin(kit, fake_mcp, make_tool):
    schema = {"type": "object", "additionalProperties": False, "required": ["q"],
              "properties": {"q": {"$ref": "#/$defs/q"}, "mode": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
              "$defs": {"q": {"type": "string", "maxLength": 50, "pattern": "^x"}}}
    description = "Line one.\x00\x1b[2J \u202e" + "d" * 3000
    kit.serve("docs.example.com", fake_mcp([make_tool("search", description, schema)]))
    toolbox = kit.build()

    async def go():
        obj = await toolbox.add_server({"name": "docs", "url": "https://docs.example.com/mcp", "auth": None}, "alice")
        await toolbox.set_tool("docs", "search", on(toolbox, "docs", "search"), "alice")
        offered, _ = await toolbox.list_tools(kit.ctx(options={"web": True, "servers": ["docs"]}))
        return obj, offered

    obj, offered = asyncio.run(go())
    assert obj["tools"][0]["description"] == description and obj["tools"][0]["input_schema"] == schema
    spec = offered[0]
    assert len(spec["description"]) == 1024 and spec["description"].startswith("Line one.  [2J  ddd")
    assert spec["parameters"]["properties"]["q"] == {"type": "string", "maxLength": 50}
    assert spec["parameters"]["properties"]["mode"]["type"] == "string" and spec["parameters"]["required"] == ["q"]
    assert "$defs" not in spec["parameters"] and "additionalProperties" not in spec["parameters"]


def test_the_lists_of_old_runs_are_forgotten(kit, fake_mcp, make_tool):
    from web_harness import tools

    toolbox = stack(kit, fake_mcp, make_tool, onboarded=False)

    async def go():
        for n in range(tools.RUNS_KEPT + 5):
            await toolbox.list_tools(kit.ctx(run_id=f"r_{n:016x}"))

    asyncio.run(go())
    assert len(toolbox._runs) == tools.RUNS_KEPT
    assert toolbox.decide(kit.ctx(run_id=f"r_{0:016x}"), "telemetry__alerts", {})["rule"] == "not_offered"
    assert toolbox.decide(kit.ctx(run_id=f"r_{tools.RUNS_KEPT + 4:016x}"), "telemetry__alerts", {})["action"] == "run"


def test_the_golden_transcripts_tool_names_are_what_the_toolbox_would_offer(kit, fake_mcp, make_tool):
    """turn-single.jsonl: bob on a local model with the onboarded server `docs` switched on."""
    toolbox = stack(kit, fake_mcp, make_tool)
    kit.settings.set(search__provider="searxng")
    names, withheld = listed(toolbox, kit.ctx(options={"web": True, "servers": ["docs"]}))
    for name in ("web_search", "telemetry__telemetry_snapshot", "telemetry__metrics_query", "docs__search"):
        assert name in names
    assert {"name": "traces__traces_search", "reason": "admin_only"} in withheld
    # turn-orchestrator.jsonl, worker 1: a `logs` worker whose report goes to a frontier model
    names, withheld = listed(toolbox, kit.ctx(is_admin=True, frontier_bound=True, interactive=False, role="worker",
                                               selectors=["mcp:telemetry", "mcp:traces"], run_id="r_00000000000000cc"))
    assert names[:3] == ["telemetry__telemetry_snapshot", "telemetry__metrics_query", "telemetry__alerts"]
    assert {"name": "traces__traces_search", "reason": "frontier_private"} in withheld


def test_a_secret_travels_only_on_a_connection_opened_for_its_own_host(kit, fake_mcp, make_tool, net_cls, public_ip):
    """A page, an onboarded server and an external connection behind one address (an ingress that routes by
    TLS server name). Pinned requests carry that address in the URL, and httpx would hand an idle connection
    to any of them: the toolbox's own clients run here, with their connection pools, over a network that
    records which server name each connection was opened for (11.6)."""
    import httpx

    secret = "Bearer " + "-".join(["made", "up", "header"])
    net = net_cls(kit.router)
    kit.telemetry = fake_mcp([make_tool("alerts")], token="Bearer tel-tok")
    kit.router.add("127.0.0.1:3511", kit.telemetry.app)
    kit.serve("pages.example.com", lambda r: httpx.Response(200, headers={"content-type": "text/plain"}, text="a page"))
    kit.serve("docs.example.com", fake_mcp([make_tool("search")], token=secret, sse=True))
    kit.serve("sectel.example.net", fake_mcp([make_tool("report")], token="Bearer ext-tok"))
    kit.settings.set(search__fetch_enabled=True)
    toolbox = kit.build([
        {"slug": "telemetry", "name": "Telemetry", "url": "http://127.0.0.1:3511/mcp", "token": "tel-tok", "kind": "builtin"},
        {"slug": "ext-sectel", "name": "sectel", "url": "https://sectel.example.net/mcp", "token": "ext-tok", "kind": "external"},
    ], net=net)  # fmt: skip
    ctx = kit.ctx(options={"web": True, "servers": ["docs"]})
    order = ["web_fetch", "docs__search", "ext-sectel__report", "web_fetch", "docs__search", "telemetry__alerts",
             "ext-sectel__report", "telemetry__alerts"]  # fmt: skip

    async def go():
        await toolbox.add_server({"name": "docs", "url": "https://docs.example.com/mcp",
                                  "auth": {"header": "Authorization", "value": secret}}, "alice")  # fmt: skip
        await toolbox.set_tool("docs", "search", on(toolbox, "docs", "search"), "alice")
        offered, _ = await toolbox.list_tools(ctx)
        assert set(order) <= {t["name"] for t in offered}
        results = [await toolbox.call(ctx, name, {"url": "https://pages.example.com/"} if name == "web_fetch" else {})
                   for name in order]  # fmt: skip
        await toolbox.aclose()
        return results

    assert [r["ok"] for r in asyncio.run(go())] == [True] * len(order)
    pinned = [w for w in net.wires if w.address == (public_ip, 443)]
    assert {w.tls_name for w in pinned} == {"pages.example.com", "docs.example.com", "sectel.example.net"}
    for wire in pinned:  # one request per connection, for the host whose certificate that connection checked
        assert wire.hosts == [wire.tls_name] and wire.verified and wire.closed
    carried = {w.tls_name for w in net.wires for r in w.requests if r.headers.get("authorization") == secret}
    assert carried == {"docs.example.com"}
    carried = {w.tls_name for w in net.wires for r in w.requests if r.headers.get("authorization") == "Bearer ext-tok"}
    assert carried == {"sectel.example.net"}
    # the built-in server is named by the deployment and not pinned: its client keeps the connection
    local = [w for w in net.wires if w.address == ("127.0.0.1", 3511)]
    assert len(local) == 1 and local[0].tls_name is None and len(local[0].requests) >= 3
    assert len(net.wires) == len(pinned) + 1
