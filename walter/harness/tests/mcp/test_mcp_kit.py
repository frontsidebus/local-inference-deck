"""The server kit: transport rules, authentication, the protocol revision, and what a tool call may return."""

from __future__ import annotations

import base64
import json
import logging

import pytest

HOST = "mcp.example.com:3510"
TOKEN = "-".join(["kit", "token", "0123456789"])  # a made-up value
VERSION = "2026-07-28"


@pytest.fixture
def kit():
    import spark_mcp.kit as module

    return module


@pytest.fixture
def rpc(kit, rpc_class):
    from spark_mcp.bounds import ToolError

    async def echo(args):
        return {"echo": args}

    async def text(args):
        return "plain text"

    async def refuse(args):
        raise ToolError("bad_query", "the query\nhas an unclosed quote " + "x" * 600)

    async def crash(args):
        raise RuntimeError("SECRET-UPSTREAM-BODY")

    async def huge(args):
        return {"rows": ["x" * 100] * 1000}

    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    tools = [kit.Tool(n, n.title(), f"the {n} tool", schema, h)
             for n, h in (("echo", echo), ("text", text), ("refuse", refuse), ("crash", crash), ("huge", huge),
                          ("größe", echo))]  # fmt: skip
    app = kit.create_mcp_app(name="kit-test", version="9.9.9", instructions="for tests", tools=tools, token=TOKEN,
                             allowed_hosts=(HOST,))  # fmt: skip
    return rpc_class(app, HOST, TOKEN)


def _error(r):
    body = r.json()
    assert body["jsonrpc"] == "2.0" and "result" not in body
    return body["error"]


# --- transport -------------------------------------------------------------------------------------------
def test_healthz_needs_no_authentication(rpc):
    r = rpc.client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_get_and_delete_are_405(rpc):
    for method in ("GET", "DELETE", "PUT"):
        r = rpc.client.request(method, "/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 405, method
        assert r.headers["allow"] == "POST"


def test_unknown_path_is_404(rpc):
    assert rpc.client.post("/other", content="{}", headers=rpc.headers("tools/list")).status_code == 404
    assert rpc.client.post("/mcp/", content="{}", headers=rpc.headers("tools/list")).status_code == 404
    assert rpc.client.post("/mcp/x", content="{}", headers=rpc.headers("tools/list")).status_code == 404


@pytest.mark.parametrize("auth", [None, "", "Bearer", "Bearer wrong", "Bearer " + TOKEN + "x", "Basic " + TOKEN, TOKEN,
                                  "Bearer " + TOKEN[:-1]])  # fmt: skip
def test_wrong_or_missing_token_is_401(rpc, auth):
    r = rpc.post("tools/list", Authorization=auth)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert "tools" not in r.text


def test_bearer_scheme_is_case_insensitive(rpc):
    assert rpc.post("tools/list", Authorization="bearer " + TOKEN).status_code == 200


def test_empty_server_token_refuses_everything(kit, rpc_class):
    app = kit.create_mcp_app(name="n", version="1", instructions="", tools=[], token="", allowed_hosts=(HOST,))
    for auth in ("Bearer ", "Bearer", None, "Bearer x"):
        assert rpc_class(app, HOST, "").post("tools/list", Authorization=auth).status_code == 401


def test_host_outside_the_list_is_421(kit, rpc, rpc_class):
    other = rpc_class(rpc.client.app, "attacker.example.com", TOKEN)
    assert other.post("tools/list").status_code == 421
    assert rpc_class(rpc.client.app, "mcp.example.com", TOKEN).post("tools/list").status_code == 421  # no port
    assert rpc_class(rpc.client.app, "MCP.example.com:3510", TOKEN).post("tools/list").status_code == 200


def test_any_origin_header_is_403(rpc):
    for origin in (f"http://{HOST}", "https://attacker.example.com", "null"):
        assert rpc.post("tools/list", Origin=origin).status_code == 403


def test_content_type_must_be_json(rpc):
    assert rpc.post("tools/list", Content_Type="text/plain").status_code == 415
    assert rpc.post("tools/list", Content_Type="application/json; charset=utf-8").status_code == 200


def test_body_cap_is_64_kib(rpc):
    pad = "x" * (64 * 1024)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"pad": pad}})
    r = rpc.client.post("/mcp", content=body, headers=rpc.headers("tools/list"))
    assert r.status_code == 413 and _error(r)["code"] == -32600
    fits = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"pad": "x" * 60_000}})
    assert len(fits) <= 64 * 1024
    assert rpc.client.post("/mcp", content=fits, headers=rpc.headers("tools/list")).status_code == 200


def test_body_cap_holds_without_a_content_length(rpc):
    def chunks():
        yield b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"pad":"'
        for _ in range(70):
            yield b"x" * 1024
        yield b'"}}'

    r = rpc.client.post("/mcp", content=chunks(), headers=rpc.headers("tools/list"))
    assert r.status_code == 413


@pytest.mark.parametrize("body, code", [
    ("{not json", -32700),
    ("", -32700),
    ('[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]', -32600),  # a batch
    ('"tools/list"', -32600),
    ('{"id":1,"method":"tools/list"}', -32600),
    ('{"jsonrpc":"1.0","id":1,"method":"tools/list"}', -32600),
    ('{"jsonrpc":"2.0","id":1,"method":7}', -32600),
    ('{"jsonrpc":"2.0","id":true,"method":"tools/list"}', -32600),
    ('{"jsonrpc":"2.0","id":null,"method":"tools/list"}', -32600),
    ('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":[1]}', -32602),
])  # fmt: skip
def test_malformed_messages_are_400(rpc, body, code):
    r = rpc.client.post("/mcp", content=body, headers=rpc.headers("tools/list"))
    assert r.status_code == 400 and _error(r)["code"] == code


# --- protocol revision and headers ---------------------------------------------------------------------
@pytest.mark.parametrize("version", [None, "2025-06-18", "2025-11-25", "2026-07-29", ""])
def test_other_protocol_version_is_32022_with_supported(rpc, version):
    r = rpc.post("tools/list", MCP_Protocol_Version=version)
    assert r.status_code == 400
    err = _error(r)
    assert err["code"] == -32022 and err["data"] == {"supported": [VERSION]}
    assert r.json()["id"] == rpc.next_id


def test_legacy_initialize_is_refused(rpc):
    """What a client of an older revision sends first: no version header, no Mcp-Method."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}}}  # fmt: skip
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}  # fmt: skip
    r = rpc.client.post("/mcp", content=json.dumps(body), headers=headers)
    assert r.status_code == 400 and _error(r)["code"] == -32022
    assert "mcp-session-id" not in r.headers
    # and with the right version header it is simply not a method of this server
    r = rpc.post("initialize", body["params"])
    assert r.status_code == 404 and _error(r)["code"] == -32601


def test_mcp_method_header_must_match(rpc):
    for value in (None, "tools/call", "TOOLS/LIST", ""):
        r = rpc.post("tools/list", Mcp_Method=value)
        assert r.status_code == 400 and _error(r)["code"] == -32020, value


def test_mcp_name_header_must_match(rpc):
    for value in (None, "text", "Echo", ""):
        r = rpc.post("tools/call", {"name": "echo", "arguments": {}}, Mcp_Name=value)
        assert r.status_code == 400 and _error(r)["code"] == -32020, value


def test_mcp_name_in_base64_form(rpc):
    encoded = "=?base64?" + base64.b64encode("größe".encode()).decode() + "?="
    r = rpc.post("tools/call", {"name": "größe", "arguments": {}}, Mcp_Name=encoded)
    assert r.status_code == 200 and r.json()["result"]["isError"] is False
    r = rpc.post("tools/call", {"name": "echo", "arguments": {}}, Mcp_Name="=?base64?!!!?=")
    assert r.status_code == 400 and _error(r)["code"] == -32020


def test_meta_version_must_agree_with_the_header(rpc):
    meta = {"io.modelcontextprotocol/protocolVersion": "2025-06-18"}
    r = rpc.post("tools/list", {"_meta": meta})
    assert r.status_code == 400 and _error(r)["code"] == -32020
    meta = {"io.modelcontextprotocol/protocolVersion": VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "spark-web-harness", "version": "0.1.0"},
            "io.modelcontextprotocol/clientCapabilities": {}}  # fmt: skip
    assert rpc.post("tools/list", {"_meta": meta}).status_code == 200


def test_unknown_method_is_404_32601(rpc):
    for method in ("resources/list", "prompts/list", "ping", "tools/unknown"):
        r = rpc.post(method)
        assert r.status_code == 404 and _error(r)["code"] == -32601


def test_notification_is_202_without_a_body(rpc):
    for method in ("notifications/initialized", "notifications/cancelled", "tools/list"):
        body = json.dumps({"jsonrpc": "2.0", "method": method})
        r = rpc.client.post("/mcp", content=body, headers=rpc.headers(method))
        assert r.status_code == 202 and r.content == b""


# --- methods ---------------------------------------------------------------------------------------------
def test_discover(rpc):
    r = rpc.post("server/discover")
    assert r.status_code == 200 and r.headers["content-type"] == "application/json"
    assert r.headers["cache-control"] == "no-store"
    result = r.json()["result"]
    assert result["supportedVersions"] == [VERSION]
    assert result["capabilities"] == {"tools": {}}
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"] == {"name": "kit-test", "version": "9.9.9"}
    assert result["instructions"] == "for tests"
    assert r.json()["id"] == rpc.next_id


def test_tools_list_is_one_page_with_ttl_and_annotations(rpc):
    result = rpc.post("tools/list").json()["result"]
    assert result["ttlMs"] == 300_000 and "nextCursor" not in result
    assert [t["name"] for t in result["tools"]] == ["echo", "text", "refuse", "crash", "huge", "größe"]
    for t in result["tools"]:
        assert t["annotations"] == {"readOnlyHint": True, "openWorldHint": False}
        assert t["inputSchema"]["type"] == "object" and t["inputSchema"]["additionalProperties"] is False
        assert set(t) == {"name", "title", "description", "inputSchema", "annotations"}


def test_the_server_holds_no_session(rpc):
    for method in ("server/discover", "tools/list"):
        r = rpc.post(method)
        assert "mcp-session-id" not in r.headers and "set-cookie" not in r.headers
    # a tool call works with no discover before it, on a fresh client
    assert rpc.post("tools/call", {"name": "text", "arguments": {}}).status_code == 200


def test_string_ids_are_echoed(rpc):
    body = json.dumps({"jsonrpc": "2.0", "id": "abc-1", "method": "tools/list"})
    assert rpc.client.post("/mcp", content=body, headers=rpc.headers("tools/list")).json()["id"] == "abc-1"


# --- tools/call ------------------------------------------------------------------------------------------
def test_call_returns_one_text_item_of_compact_json(rpc):
    r = rpc.post("tools/call", {"name": "echo", "arguments": {"a": 1, "b": "ü"}})
    result = r.json()["result"]
    assert result == {"content": [{"type": "text", "text": '{"echo":{"a":1,"b":"ü"}}'}], "isError": False,
                      "resultType": "complete"}  # fmt: skip


def test_call_with_a_string_result_and_without_arguments(rpc):
    r = rpc.post("tools/call", {"name": "text"})
    assert r.json()["result"]["content"] == [{"type": "text", "text": "plain text"}]


def test_unknown_tool_is_a_protocol_error(rpc):
    r = rpc.post("tools/call", {"name": "nope", "arguments": {}})
    assert r.status_code == 400 and _error(r)["code"] == -32602
    r = rpc.post("tools/call", {"arguments": {}}, Mcp_Name="echo")
    assert r.status_code == 400 and _error(r)["code"] == -32020


def test_arguments_must_be_an_object(rpc):
    result = rpc.post("tools/call", {"name": "echo", "arguments": [1, 2]}).json()["result"]
    assert result["isError"] is True and result["content"][0]["text"].startswith("bad_request:")


def test_a_tool_error_is_one_line(rpc):
    text = rpc.error("refuse")
    assert text.startswith("bad_query: the query has an unclosed quote")
    assert len(text) == 300


def test_a_crash_never_shows_its_text(rpc, caplog):
    with caplog.at_level(logging.INFO, logger="spark_mcp"):
        r = rpc.post("tools/call", {"name": "crash", "arguments": {"secret": "ARGUMENT-VALUE"}})
    assert r.status_code == 200
    assert r.json()["result"] == {"content": [{"type": "text", "text": "internal: the tool failed"}], "isError": True,
                                  "resultType": "complete"}  # fmt: skip
    assert "SECRET-UPSTREAM-BODY" not in r.text and "Traceback" not in r.text
    assert "SECRET-UPSTREAM-BODY" not in caplog.text and "ARGUMENT-VALUE" not in caplog.text


def test_a_result_over_the_budget_is_an_error_not_a_cut(rpc):
    text = rpc.error("huge")
    assert text.startswith("too_large:")


def test_each_call_is_logged_as_one_line_without_arguments_or_results(rpc, caplog):
    with caplog.at_level(logging.INFO, logger="spark_mcp"):
        rpc.ok("echo", {"needle": "ARGUMENT-VALUE"})
        rpc.error("refuse", {"needle": "ARGUMENT-VALUE"})
    lines = [r.getMessage() for r in caplog.records if r.name == "spark_mcp"]
    assert len(lines) == 2
    assert lines[0].startswith("tool=echo ms=") and lines[0].endswith("error=-") and "chars=" in lines[0]
    assert lines[1].startswith("tool=refuse ms=") and lines[1].endswith("error=bad_query")
    assert "ARGUMENT-VALUE" not in caplog.text and "needle" not in caplog.text


# --- the factory -----------------------------------------------------------------------------------------
def test_factory_refuses_duplicate_names_and_open_schemas(kit):
    async def h(args):
        return {}

    closed = {"type": "object", "properties": {}, "additionalProperties": False}
    a = kit.Tool("a", "A", "a", closed, h)
    with pytest.raises(ValueError):
        kit.create_mcp_app(name="n", version="1", instructions="", tools=[a, a], token="t", allowed_hosts=("h",))
    for schema in ({"type": "object", "properties": {}}, {"type": "string", "additionalProperties": False}):
        with pytest.raises(ValueError):
            kit.create_mcp_app(name="n", version="1", instructions="", tools=[kit.Tool("b", "B", "b", schema, h)],
                               token="t", allowed_hosts=("h",))  # fmt: skip


def test_read_token(kit, tmp_path):
    good = tmp_path / "t"
    good.write_text("  abc123\n", encoding="utf-8")
    assert kit.read_token(str(good)) == "abc123"
    for content in ("", "\n", "two words", "a\nb", "x" * 600, "tök"):
        bad = tmp_path / "bad"
        bad.write_text(content, encoding="utf-8")
        assert kit.read_token(str(bad)) == ""
    assert kit.read_token(str(tmp_path / "missing")) == ""
    assert kit.read_token("") == ""


def test_hosts_for(kit):
    assert kit.hosts_for("127.0.0.1:3510") == ("127.0.0.1:3510", "localhost:3510")
    assert kit.hosts_for("192.0.2.10:3510") == ("192.0.2.10:3510",)
    assert kit.hosts_for("192.0.2.10:3510", "mcp.example.com:3510, Other.example.com:1") == (
        "192.0.2.10:3510", "mcp.example.com:3510", "other.example.com:1")  # fmt: skip
    assert kit.hosts_for("[::1]:3510")[0] == "[::1]:3510"
    for bind in ("3510", "host", "host:0", "host:99999", ":3510", "host:port"):
        with pytest.raises(ValueError):
            kit.hosts_for(bind)
