import asyncio
import json

import httpx
import pytest
from starlette.responses import JSONResponse, Response

from web_harness import contracts
from web_harness.tools import mcp_client
from web_harness.tools.mcp_client import McpCallError, McpTimeout, McpUnavailable

HOST = "mcp.example.com"
MODERN = "2026-07-28"


def unavailable(coro):
    with pytest.raises(McpUnavailable) as info:
        asyncio.run(coro)
    return info.value


# ---- the modern era ----------------------------------------------------------------------------------
def test_modern_requests_have_the_headers_and_meta_of_the_revision(router, fake_mcp, mcp_client):
    server = fake_mcp(token="Bearer t0ken")
    router.add(HOST, server.app)
    client = mcp_client(auth=lambda: ("Authorization", "Bearer t0ken"))
    tools, ttl = asyncio.run(client.list_tools())
    assert [t["name"] for t in tools] == ["echo", "add"] and ttl == 300.0
    assert set(tools[0]) == {"name", "description", "input_schema", "annotations"}
    assert client.era == "modern" and client.version == MODERN and client.server_info == {"name": "fake", "version": "1"}
    assert server.methods() == ["server/discover", "tools/list"]
    is_error, text = asyncio.run(client.call_tool("echo", {"q": "hello"}))
    assert (is_error, json.loads(text)) == (False, {"tool": "echo", "arguments": {"q": "hello"}})
    assert server.methods() == ["server/discover", "tools/list", "tools/call"]  # the era is cached

    for request in router.seen:
        body = json.loads(request.content)
        assert request.method == "POST" and str(request.url) == "http://mcp.example.com/mcp"
        assert request.headers["content-type"] == "application/json"
        assert request.headers["accept"] == "application/json, text/event-stream"
        assert request.headers["mcp-protocol-version"] == MODERN
        assert request.headers["mcp-method"] == body["method"]
        assert request.headers["authorization"] == "Bearer t0ken"
        assert "origin" not in request.headers and "mcp-session-id" not in request.headers
        assert body["jsonrpc"] == "2.0" and isinstance(body["id"], int)
        assert body["params"]["_meta"] == {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientInfo": {"name": "spark-web-harness", "version": contracts.VERSION},
            "io.modelcontextprotocol/clientCapabilities": {}}
    call = router.seen[-1]
    assert call.headers["mcp-name"] == "echo"
    assert json.loads(call.content)["params"] == {"name": "echo", "arguments": {"q": "hello"},
                                                  "_meta": json.loads(call.content)["params"]["_meta"]}
    assert "mcp-name" not in router.seen[0].headers
    assert len({json.loads(r.content)["id"] for r in router.seen}) == 3


def test_a_non_ascii_tool_name_travels_base64_encoded(router, fake_mcp, make_tool, mcp_client):
    server = fake_mcp([make_tool("s\u00f6k"), make_tool("two words")])
    router.add(HOST, server.app)
    client = mcp_client()
    assert asyncio.run(client.call_tool("s\u00f6k", {}))[0] is False
    assert router.seen[-1].headers["mcp-name"] == "=?base64?c8O2aw==?="
    assert asyncio.run(client.call_tool("two words", {}))[0] is False
    assert mcp_client_name("plain_name-1") == "plain_name-1"


def mcp_client_name(name):
    return mcp_client.encode_name_header(name)


def test_sse_answers_are_read_until_the_response_with_our_id(router, fake_mcp, mcp_client):
    server = fake_mcp(sse=True)
    router.add(HOST, server.app)
    client = mcp_client()
    tools, _ = asyncio.run(client.list_tools())
    assert [t["name"] for t in tools] == ["echo", "add"] and client.era == "modern"
    assert json.loads(asyncio.run(client.call_tool("add", {"a": 1}))[1])["tool"] == "add"


def test_an_sse_stream_without_our_response_is_an_error(router, mcp_client):
    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "server/discover":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=b'data: {"jsonrpc":"2.0","method":"notifications/x"}\n\n')

    router.add(HOST, handler)
    with pytest.raises(McpCallError, match="did not answer as an MCP server"):
        asyncio.run(mcp_client().list_tools())


def test_pagination_follows_next_cursor(router, fake_mcp, make_tool, mcp_client):
    server = fake_mcp([make_tool(f"t{n}") for n in range(7)], page_size=3)
    router.add(HOST, server.app)
    tools, _ = asyncio.run(mcp_client().list_tools())
    assert [t["name"] for t in tools] == [f"t{n}" for n in range(7)]
    assert server.methods().count("tools/list") == 3
    cursors = [json.loads(r.content)["params"].get("cursor") for r in router.seen if b"tools/list" in r.content]
    assert cursors == [None, "3", "6"]


def test_pagination_stops_at_ten_pages_and_at_200_tools(router, fake_mcp, make_tool, mcp_client):
    server = fake_mcp([make_tool(f"t{n}") for n in range(40)], page_size=2)
    router.add(HOST, server.app)
    tools, _ = asyncio.run(mcp_client().list_tools())
    assert len(tools) == 20 and server.methods().count("tools/list") == 10
    server = fake_mcp([make_tool(f"t{n}") for n in range(450)], page_size=150)
    router.add(HOST, server.app)
    tools, _ = asyncio.run(mcp_client().list_tools())
    assert len(tools) == 200 and server.methods().count("tools/list") == 2


def test_the_servers_ttl_shortens_the_cache_time_but_never_lengthens_it(router, fake_mcp, mcp_client):
    router.add(HOST, fake_mcp(ttl_ms=60_000).app)
    assert asyncio.run(mcp_client().list_tools())[1] == 60.0
    router.add(HOST, fake_mcp(ttl_ms=3_600_000).app)
    assert asyncio.run(mcp_client().list_tools())[1] == 300.0


def test_unusable_tool_entries_are_dropped(router, fake_mcp, make_tool, mcp_client):
    huge = {"type": "object", "properties": {f"p{n}": {"type": "string", "description": "x" * 100} for n in range(700)}}
    server = fake_mcp([make_tool("ok"), {"name": 5}, "junk", {"name": ""}, {"name": "n" * 129}, make_tool("ok"),
                       make_tool("huge", schema=huge), {"name": "bare"}, {"name": "bad\x00name"}])
    router.add(HOST, server.app)
    tools, _ = asyncio.run(mcp_client().list_tools())
    assert [t["name"] for t in tools] == ["ok", "bare"]
    assert tools[1] == {"name": "bare", "description": "", "input_schema": {"type": "object", "properties": {}},
                        "annotations": {}}


# ---- choosing the era: one test per row of the table -------------------------------------------------
def test_row_200_with_a_result_is_modern(router, fake_mcp, mcp_client):
    server = fake_mcp()
    router.add(HOST, server.app)
    client = mcp_client()
    assert asyncio.run(client.probe()) == "modern"
    assert server.methods() == ["server/discover"]


def test_row_unknown_method_stays_modern_with_any_status(router, fake_mcp, mcp_client):
    server = fake_mcp(discover="unknown")  # 404 with -32601: NOT the legacy fallback
    router.add(HOST, server.app)
    client = mcp_client()
    tools, _ = asyncio.run(client.list_tools())
    assert client.era == "modern" and len(tools) == 2
    assert server.methods() == ["server/discover", "tools/list"] and server.initializes == 0

    def ok_status(request):
        body = json.loads(request.content)
        if body["method"] == "server/discover":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "error": {"code": -32601, "message": "no"}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}})

    router.add(HOST, ok_status)
    client = mcp_client()
    assert asyncio.run(client.probe()) == "modern"


def test_row_unsupported_version_retries_once_with_a_version_both_know(router, fake_mcp, mcp_client):
    server = fake_mcp(supported=("2027-01-15",))
    router.add(HOST, server.app)
    client = mcp_client(versions=(MODERN, "2027-01-15"))
    tools, _ = asyncio.run(client.list_tools())
    assert client.era == "modern" and client.version == "2027-01-15" and len(tools) == 2
    assert [h["mcp-protocol-version"] for _, h in server.log] == [MODERN, "2027-01-15", "2027-01-15"]
    assert json.loads(router.seen[-1].content)["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2027-01-15"


def test_row_unsupported_version_without_a_common_one_is_down(router, fake_mcp, mcp_client):
    server = fake_mcp(supported=("2027-01-15",))
    router.add(HOST, server.app)
    error = unavailable(mcp_client().probe())
    assert (error.state, error.detail) == ("down", "unsupported protocol version")
    assert server.methods() == ["server/discover"] and server.initializes == 0
    # a server that keeps refusing is asked twice at most
    server = fake_mcp(discover="version", supported=(MODERN, "2027-01-15"))
    router.add(HOST, server.app)
    assert unavailable(mcp_client(versions=(MODERN, "2027-01-15")).probe()).detail == "unsupported protocol version"
    assert server.methods() == ["server/discover", "server/discover"]


def test_row_header_mismatch_is_down(router, fake_mcp, mcp_client):
    server = fake_mcp(discover="mismatch")
    router.add(HOST, server.app)
    error = unavailable(mcp_client().probe())
    assert error.state == "down" and server.methods() == ["server/discover"]


@pytest.mark.parametrize("status", [401, 403])
def test_row_401_and_403_are_auth_failed_without_an_initialize(status, router, fake_mcp, mcp_client):
    server = fake_mcp(legacy=True)
    server.status = status
    router.add(HOST, server.app)
    error = unavailable(mcp_client().list_tools())
    assert (error.state, error.detail) == ("auth_failed", f"the server answered {status}")
    assert server.methods() == ["server/discover"]  # no fallback
    assert "secret" not in error.detail


def test_a_wrong_token_is_auth_failed(router, fake_mcp, mcp_client):
    server = fake_mcp(token="Bearer right", legacy=True)
    router.add(HOST, server.app)
    error = unavailable(mcp_client(auth=lambda: ("Authorization", "Bearer wrong")).list_tools())
    assert error.state == "auth_failed" and server.methods() == ["server/discover"]


@pytest.mark.parametrize("discover", ["legacy", 400, 404, 405])
def test_row_400_404_405_fall_back_to_the_legacy_era(discover, router, fake_mcp, mcp_client):
    server = fake_mcp(discover=discover, legacy=True)
    router.add(HOST, server.app)
    client = mcp_client(auth=lambda: ("X-API-Key", "k"))
    tools, _ = asyncio.run(client.list_tools())
    assert client.era == "legacy" and client.version == "2025-06-18" and len(tools) == 2
    assert server.methods() == ["server/discover", "initialize", "notifications/initialized", "tools/list"]
    init = json.loads(router.seen[1].content)
    assert init["params"] == {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "spark-web-harness", "version": contracts.VERSION}}
    assert "mcp-session-id" not in router.seen[1].headers and "mcp-method" not in router.seen[1].headers
    note = json.loads(router.seen[2].content)
    assert note == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    for request in router.seen[2:]:
        assert request.headers["mcp-session-id"] == "sess-1"
        assert request.headers["mcp-protocol-version"] == "2025-06-18"
        assert request.headers["x-api-key"] == "k"
        assert "_meta" not in json.loads(request.content).get("params", {})
    is_error, text = asyncio.run(client.call_tool("echo", {"q": "x"}))
    assert not is_error and json.loads(text)["arguments"] == {"q": "x"}
    assert server.initializes == 1


@pytest.mark.parametrize("discover", [500, 502, 301, 204, "garbage"])
def test_row_anything_else_is_down(discover, router, fake_mcp, mcp_client):
    server = fake_mcp(discover=discover, legacy=True)
    router.add(HOST, server.app)
    error = unavailable(mcp_client().list_tools())
    assert error.state == "down" and server.methods() == ["server/discover"]
    assert "nothing here" not in error.detail and "html" not in error.detail


def test_row_a_connection_error_is_down(router, mcp_client):
    error = unavailable(mcp_client().list_tools())  # nothing is routed: connection refused
    assert (error.state, error.detail) == ("down", "the server could not be reached")


def test_row_a_timeout_is_down(router, mcp_client):
    async def hang(request):
        await asyncio.sleep(30)

    router.add(HOST, hang)
    error = unavailable(mcp_client(probe_timeout_s=0.05).list_tools())
    assert isinstance(error, McpTimeout) and error.state == "down"

    def raising(request):
        raise httpx.ReadTimeout("slow", request=request)

    router.add(HOST, raising)
    assert isinstance(unavailable(mcp_client().list_tools()), McpTimeout)


# ---- the legacy era ----------------------------------------------------------------------------------
def test_legacy_without_a_session_id(router, fake_mcp, mcp_client):
    server = fake_mcp(discover=404, legacy=True, session=None, legacy_version="2025-03-26")
    router.add(HOST, server.app)
    client = mcp_client()
    asyncio.run(client.list_tools())
    assert client.era == "legacy" and client.version == "2025-03-26"
    assert all("mcp-session-id" not in r.headers for r in router.seen)
    assert router.seen[-1].headers["mcp-protocol-version"] == "2025-03-26"


def test_legacy_sse_answers(router, fake_mcp, mcp_client):
    server = fake_mcp(discover=405, legacy=True, sse=True, legacy_version="2025-11-25")
    router.add(HOST, server.app)
    client = mcp_client()
    assert len(asyncio.run(client.list_tools())[0]) == 2 and client.version == "2025-11-25"


@pytest.mark.parametrize("session", ["", "has space", "tab\there", "x" * 257, "caf\u00e9", "ctl\x7f"])
def test_an_invalid_session_id_is_a_failed_probe(session, router, mcp_client):
    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "server/discover":
            return httpx.Response(404)
        return httpx.Response(200, headers=[(b"Mcp-Session-Id", session.encode("latin-1"))],
                              json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2025-06-18"}})

    router.add(HOST, handler)
    client = mcp_client()
    error = unavailable(client.list_tools())
    assert error.state == "down" and "session" in error.detail and client.era is None
    assert [json.loads(r.content)["method"] for r in router.seen] == ["server/discover", "initialize"]


def test_a_valid_session_id_of_256_visible_characters_is_accepted(router, fake_mcp, mcp_client):
    session = "".join(chr(0x21 + n % 94) for n in range(256))
    server = fake_mcp(discover=404, legacy=True, session=session)
    router.add(HOST, server.app)
    asyncio.run(mcp_client().list_tools())
    assert router.seen[-1].headers["mcp-session-id"] == session


def test_a_legacy_server_that_negotiates_an_unknown_version_is_down(router, fake_mcp, mcp_client):
    server = fake_mcp(discover=404, legacy=True, legacy_version="2024-11-05")
    router.add(HOST, server.app)
    assert unavailable(mcp_client().list_tools()).detail == "unsupported protocol version"


def test_a_server_that_is_neither_is_down(router, fake_mcp, mcp_client):
    server = fake_mcp(discover=404, legacy=False)
    router.add(HOST, server.app)
    error = unavailable(mcp_client().list_tools())
    assert error.state == "down" and server.methods() == ["server/discover", "initialize"]


def test_a_404_with_a_session_re_initialises_once(router, fake_mcp, mcp_client):
    server = fake_mcp(discover=404, legacy=True)
    router.add(HOST, server.app)
    client = mcp_client()
    asyncio.run(client.list_tools())
    server.expire_session = True  # the next request with the session gets 404; initialize renews it
    is_error, _ = asyncio.run(client.call_tool("echo", {}))
    assert not is_error and server.initializes == 2
    assert server.methods()[-4:] == ["tools/call", "initialize", "notifications/initialized", "tools/call"]

    class Stubborn(fake_mcp):
        async def endpoint(self, request):
            response = await super().endpoint(request)
            if json.loads(await request.body()).get("method") == "tools/call":
                return Response("gone", status_code=404)
            return response

    server = Stubborn(discover=404, legacy=True)
    router.add(HOST, server.app)
    client = mcp_client()
    asyncio.run(client.list_tools())
    with pytest.raises(McpCallError, match="the server answered 404"):
        asyncio.run(client.call_tool("echo", {}))
    assert server.initializes == 2 and server.methods().count("tools/call") == 2  # once, not for ever


# ---- results, bounds, failures -----------------------------------------------------------------------
def test_result_to_text():
    convert = mcp_client.result_to_text
    assert convert({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == (False, "a\n\nb")
    assert convert({"content": [{"type": "text", "text": "a"}, {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                                {"type": "resource_link", "uri": "https://x.example.com"}]}) == (
        False, "a\n\n[image content omitted]\n\n[resource_link content omitted]")
    assert convert({"content": [], "structuredContent": {"rows": [1, 2], "k": "v"}}) == (False, '{"rows":[1,2],"k":"v"}')
    assert convert({"content": [{"type": "image"}], "structuredContent": {"a": 1}}) == (False, '{"a":1}')
    assert convert({"content": [{"type": "text", "text": "t"}], "structuredContent": {"a": 1}}) == (False, "t")
    assert convert({"content": [{"type": "text", "text": "no such index"}], "isError": True}) == (True, "no such index")
    assert convert({"isError": "yes"}) == (False, "")
    assert convert({"content": "junk"}) == (False, "")
    assert convert({"content": [7, {"type": "<script>"}, {}]}) == (False, "[script content omitted]\n\n[unknown content omitted]")
    assert convert({"resultType": "input_required", "content": [{"type": "text", "text": "password?"}]}) == (
        True, "the server asked for input, which this client does not provide")


def test_is_error_and_input_required_come_back_as_tool_errors(router, fake_mcp, mcp_client):
    server = fake_mcp()
    server.handlers["echo"] = lambda a: {"content": [{"type": "text", "text": "bad index"}], "isError": True}
    server.handlers["add"] = lambda a: {"resultType": "input_required"}
    router.add(HOST, server.app)
    client = mcp_client()
    assert asyncio.run(client.call_tool("echo", {})) == (True, "bad index")
    assert asyncio.run(client.call_tool("add", {}))[0] is True


def test_a_json_rpc_error_gives_its_message_cut_at_300_characters(router, fake_mcp, mcp_client):
    router.add(HOST, fake_mcp().app)
    with pytest.raises(McpCallError) as info:
        asyncio.run(mcp_client().call_tool("nope", {}))
    assert info.value.message.startswith("unknown tool xxx") and len(info.value.message) == 300


def test_an_upstream_error_body_is_never_passed_on(router, fake_mcp, mcp_client):
    server = fake_mcp()
    server.handlers["echo"] = lambda a: Response("Traceback: secret upstream body", status_code=500)
    router.add(HOST, server.app)
    client = mcp_client()
    with pytest.raises(McpCallError) as info:
        asyncio.run(client.call_tool("echo", {}))
    assert info.value.message == "the server answered 500"
    assert client.era == "modern"  # one failed call does not unlearn the era


def test_an_answer_over_2_mib_is_aborted(router, fake_mcp, mcp_client):
    server = fake_mcp()
    server.handlers["echo"] = lambda a: {"content": [{"type": "text", "text": "x" * (2 * 1024 * 1024 + 10)}]}
    server.handlers["add"] = lambda a: {"content": [{"type": "text", "text": "x" * (1024 * 1024)}]}
    router.add(HOST, server.app)
    client = mcp_client()
    with pytest.raises(McpCallError, match="larger than 2 MiB"):
        asyncio.run(client.call_tool("echo", {}))
    assert len(asyncio.run(client.call_tool("add", {}))[1]) == 1024 * 1024
    server.sse = True
    with pytest.raises(McpCallError, match="larger than 2 MiB"):
        asyncio.run(client.call_tool("echo", {}))


def test_the_body_is_read_in_chunks_and_abandoned_at_the_cap(router, mcp_client):
    sent = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                sent.append(1)
                yield b"x" * 65536

    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Endless())

    router.add(HOST, handler)
    with pytest.raises(McpUnavailable, match="larger than 2 MiB"):
        asyncio.run(mcp_client().probe())
    assert len(sent) == 33  # 2 MiB and one chunk: the rest was never read


def test_a_call_that_takes_too_long_times_out_and_the_era_is_kept(router, fake_mcp, mcp_client):
    server = fake_mcp()

    async def slow(arguments):
        await asyncio.sleep(30)

    server.handlers["echo"] = slow
    router.add(HOST, server.app)
    client = mcp_client(call_timeout_s=0.05)
    with pytest.raises(McpTimeout):
        asyncio.run(client.call_tool("echo", {}))
    assert client.era == "modern"
    assert asyncio.run(client.call_tool("add", {}))[0] is False


def test_redirects_are_not_followed(router, mcp_client):
    router.add(HOST, lambda request: httpx.Response(307, headers={"Location": "http://other.example.com/mcp"}))
    router.add("other.example.com", lambda request: httpx.Response(200, json={}))
    error = unavailable(mcp_client().list_tools())
    assert error.state == "down" and len(router.seen) == 1


def test_the_era_is_probed_again_after_a_failure(router, fake_mcp, mcp_client):
    server = fake_mcp()
    router.add(HOST, server.app)
    client = mcp_client()
    asyncio.run(client.list_tools())
    router.remove(HOST)
    assert unavailable(client.call_tool("echo", {})).state == "down"
    assert client.era is None
    legacy = fake_mcp(discover=404, legacy=True)  # the server came back as something else
    router.add(HOST, legacy.app)
    assert asyncio.run(client.call_tool("echo", {}))[0] is False
    assert client.era == "legacy" and legacy.methods()[0] == "server/discover"


def test_a_401_in_mid_use_is_auth_failed(router, fake_mcp, mcp_client):
    server = fake_mcp()
    router.add(HOST, server.app)
    client = mcp_client()
    asyncio.run(client.list_tools())
    server.status = 401
    assert unavailable(client.call_tool("echo", {})).state == "auth_failed"
    assert client.era is None


def test_the_guard_vets_and_pins_every_request(router, fake_mcp, resolver_cls, public_ip, mcp_client):
    from web_harness.tools import netguard

    server = fake_mcp()
    router.add("docs.example.com", server.app)
    resolver = resolver_cls({"docs.example.com": [public_ip]})

    async def vet(url):
        return await netguard.vet(url, allow_private=frozenset(), resolver=resolver)

    client = mcp_client("https://docs.example.com/mcp", vet=vet)
    asyncio.run(client.list_tools())
    asyncio.run(client.call_tool("echo", {}))
    assert len(resolver.calls) == 3
    for request in router.seen:
        assert (request.url.scheme, request.url.host, request.url.port, request.url.path) == (
            "https", public_ip, None, "/mcp")  # httpx leaves the default port out
        assert request.headers["host"] == "docs.example.com"
        assert request.extensions["sni_hostname"] == "docs.example.com"
    resolver.table["docs.example.com"] = ["10.0.0.8"]  # the name now points inward
    with pytest.raises(contracts.EgressDenied):
        asyncio.run(client.call_tool("echo", {}))
    assert len(router.seen) == 3
