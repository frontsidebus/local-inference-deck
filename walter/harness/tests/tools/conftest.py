"""Fakes for the tools tests: a host-routing transport, a fake MCP server (ASGI), settings, a resolver, and
a fake network under httpx's own connection pool."""

import asyncio
import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

MODERN = "2026-07-28"
PUBLIC_IP = "8.8.8.8"  # any global address; nothing here opens a socket


class Router(httpx.AsyncBaseTransport):
    """Dispatches on the `Host` header (pinned requests carry the IP in the URL) and records requests."""

    def __init__(self):
        self.routes = {}
        self.seen = []

    def add(self, host, target):
        """target: an ASGI app, or a function (httpx.Request) -> httpx.Response (may be async)."""
        if isinstance(target, Starlette):
            self.routes[host] = httpx.ASGITransport(app=target)
        else:
            self.routes[host] = httpx.MockTransport(target)
        return self

    def remove(self, host):
        self.routes.pop(host, None)

    async def handle_async_request(self, request):
        self.seen.append(request)
        target = self.routes.get(request.headers.get("host", ""))
        if target is None:
            raise httpx.ConnectError("connection refused", request=request)
        return await target.handle_async_request(request)


class Wire:
    """One connection of the fake network (the stream interface of httpx's connection pool): what was asked of TLS when it was opened, and the requests
    that were written to it. Each request is answered by the router, as HTTP/1.1."""

    def __init__(self, net, address):
        self.net, self.address = net, address
        self.tls_name = None  # the server name of the handshake; None on a plain connection
        self.verified = None  # whether that handshake would have checked the certificate against the name
        self.requests = []  # httpx.Request, in the order they arrived
        self.closed = False
        self._in, self._out, self._ready, self._eof = bytearray(), bytearray(), asyncio.Event(), False

    @property
    def hosts(self):
        return [r.headers["host"] for r in self.requests]

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        import ssl

        self.tls_name = server_hostname
        self.verified = ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        return self

    def get_extra_info(self, info):
        return None

    async def write(self, buffer, timeout=None):
        assert not self.closed, "a request was written to a closed connection"
        self._in += buffer
        while True:
            head, separator, rest = bytes(self._in).partition(b"\r\n\r\n")
            if not separator:
                return
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = [tuple(line.split(": ", 1)) for line in lines[1:]]
            length = int(next((v for k, v in headers if k.lower() == "content-length"), 0))
            if len(rest) < length:
                return
            self._in = bytearray(rest[length:])
            scheme = "https" if self.tls_name else "http"
            request = httpx.Request(method, f"{scheme}://{self.address[0]}:{self.address[1]}{target}",
                                    headers=headers, content=rest[:length])
            self.requests.append(request)
            try:
                response = await self.net.router.handle_async_request(request)
                status, sent, body = response.status_code, response.headers.items(), await response.aread()
            except httpx.ConnectError:
                status, sent, body = 502, [], b""
            close = request.headers.get("connection", "").lower() == "close"
            out = [f"HTTP/1.1 {status} X"]
            out += [f"{k}: {v}" for k, v in sent if k.lower() not in ("content-length", "transfer-encoding", "connection")]
            out += [f"content-length: {len(body)}"] + (["connection: close"] if close else [])
            self._out += "\r\n".join(out).encode("latin-1") + b"\r\n\r\n" + body
            self._eof = self._eof or close
            self._ready.set()

    async def read(self, max_bytes, timeout=None):
        while not self._out and not self._eof and not self.closed:
            self._ready.clear()
            await self._ready.wait()
        data = bytes(self._out[:max_bytes])
        del self._out[:max_bytes]
        return data

    async def aclose(self):
        self.closed = True
        self._ready.set()


class Net:
    """A network that records every connection (the network backend interface of httpx's connection pool).
    `install` puts it under a real httpx client, so that the client's own connection pool, with the limits
    the client was built with, decides what is reused. Nothing here opens a socket."""

    def __init__(self, router):
        self.router = router
        self.wires = []

    def install(self, client):
        pool = getattr(getattr(client, "_transport", None), "_pool", None)
        assert hasattr(pool, "_network_backend"), "httpx keeps its connection pool elsewhere: point this fake at it"
        pool._network_backend = self
        return client

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        wire = Wire(self, (host, port))
        self.wires.append(wire)
        return wire

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("nothing here uses a unix socket")

    async def sleep(self, seconds):
        await asyncio.sleep(0)

    def to(self, host):
        """The connections that carried a request for this host."""
        return [w for w in self.wires if host in w.hosts]


def _rpc_error(status, code, message, request_id=None, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error}, status_code=status)


class FakeMcp:
    """A tools-only MCP server whose behaviour is set by attributes.

    discover: "ok" | "unknown" (404 + -32601) | "version" (-32022) | "mismatch" (-32020) | an int status
              without a JSON-RPC error | "garbage" (200, not JSON-RPC) | "legacy" (400 with -32600)
    legacy:   whether `initialize` is answered; session: the session id it issues (None: none)
    """

    def __init__(self, tools=None, *, discover="ok", legacy=False, session="sess-1", token=None,
                 header="authorization", sse=False, page_size=None, supported=(MODERN,), ttl_ms=None,
                 legacy_version="2025-06-18"):
        self.tools = tools if tools is not None else [tool_def("echo"), tool_def("add")]
        self.discover, self.legacy, self.session, self.token, self.header = discover, legacy, session, token, header
        self.sse, self.page_size, self.supported, self.ttl_ms = sse, page_size, supported, ttl_ms
        self.legacy_version = legacy_version
        self.handlers = {}
        self.log = []  # (method, headers)
        self.status = None  # an int: every request is answered with it
        self.expire_session = False
        self.initializes = 0
        self.app = Starlette(routes=[Route("/mcp", self.endpoint, methods=["POST", "GET", "DELETE"])])

    def methods(self):
        return [m for m, _ in self.log]

    def _answer(self, request_id, result):
        message = {"jsonrpc": "2.0", "id": request_id, "result": result}
        if not self.sse:
            return JSONResponse(message)
        note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
        other = {"jsonrpc": "2.0", "id": 999999, "result": {"tools": [], "content": []}}
        body = "".join(f"event: message\r\ndata: {json.dumps(m)}\r\n\r\n" for m in (note, other, message))
        return Response(body + ": trailing comment\n\n", media_type="text/event-stream")

    async def endpoint(self, request):
        if request.method != "POST":
            return Response(status_code=405)
        body = json.loads(await request.body())
        method, request_id = body.get("method"), body.get("id")
        headers = dict(request.headers)
        self.log.append((method, headers))
        if self.token is not None and headers.get(self.header) != self.token:
            return Response("secret upstream body: unauthorised", status_code=401)
        if self.status is not None:
            return Response("secret upstream body", status_code=self.status)
        version = headers.get("mcp-protocol-version")

        if method == "initialize":
            if not self.legacy:
                return _rpc_error(400, -32022, "unsupported", request_id, {"supported": list(self.supported)})
            self.initializes += 1
            self.expire_session = False
            out = self._answer(request_id, {"protocolVersion": self.legacy_version, "capabilities": {"tools": {}},
                                            "serverInfo": {"name": "fake-legacy", "version": "1"}})
            if self.session is not None:
                out.headers["Mcp-Session-Id"] = self.session
            return out
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "server/discover":
            if self.discover == "ok" and version in self.supported:
                return self._answer(request_id, {
                    "supportedVersions": list(self.supported), "capabilities": {"tools": {}},
                    "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "fake", "version": "1"}}})
            if self.discover == "unknown":
                return _rpc_error(404, -32601, "unknown method", request_id)
            if self.discover == "version" or (self.discover == "ok" and version not in self.supported):
                return _rpc_error(400, -32022, "unsupported version", request_id, {"supported": list(self.supported)})
            if self.discover == "mismatch":
                return _rpc_error(400, -32020, "header mismatch", request_id)
            if self.discover == "garbage":
                return Response("<html>hello</html>", media_type="text/html")
            if self.discover == "legacy":
                return _rpc_error(400, -32600, "Bad Request: no valid session", request_id)
            return Response("nothing here", status_code=int(self.discover))

        if self.legacy:
            if self.session is not None and (headers.get("mcp-session-id") != self.session or self.expire_session):
                return Response("session not found", status_code=404)
            if version != self.legacy_version:
                return _rpc_error(400, -32600, "bad protocol version header", request_id)
        else:
            if version not in self.supported:
                return _rpc_error(400, -32022, "unsupported version", request_id, {"supported": list(self.supported)})
            if headers.get("mcp-method") != method:
                return _rpc_error(400, -32020, "header mismatch", request_id)
            meta = (body.get("params") or {}).get("_meta") or {}
            if meta.get("io.modelcontextprotocol/protocolVersion") != version:
                return _rpc_error(400, -32020, "meta mismatch", request_id)

        params = body.get("params") or {}
        if method == "tools/list":
            start = int(params.get("cursor") or 0)
            size = self.page_size or len(self.tools) or 1
            result = {"tools": self.tools[start:start + size]}
            if start + size < len(self.tools):
                result["nextCursor"] = str(start + size)
            if self.ttl_ms is not None:
                result["ttlMs"] = self.ttl_ms
            return self._answer(request_id, result)
        if method == "tools/call":
            name = params.get("name")
            if not self.legacy and headers.get("mcp-name") != _name_header(name):
                return _rpc_error(400, -32020, "name header mismatch", request_id)
            handler = self.handlers.get(name)
            if handler is not None:
                result = handler(params.get("arguments") or {})
                if asyncio.iscoroutine(result):
                    result = await result
                if isinstance(result, Response):
                    return result
                return self._answer(request_id, result)
            if not any(t["name"] == name for t in self.tools):
                return _rpc_error(200, -32602, "unknown tool " + "x" * 400, request_id)
            text = json.dumps({"tool": name, "arguments": params.get("arguments")}, sort_keys=True)
            return self._answer(request_id, {"content": [{"type": "text", "text": text}], "isError": False})
        return _rpc_error(404, -32601, "unknown method", request_id)


def _name_header(name):
    import base64

    if all(0x21 <= ord(c) <= 0x7E for c in name):
        return name
    return "=?base64?" + base64.b64encode(name.encode()).decode() + "?="


def tool_def(name, description=None, schema=None, **extra):
    out = {"name": name, "description": description if description is not None else f"The {name} tool.",
           "inputSchema": schema or {"type": "object", "properties": {"q": {"type": "string"}}},
           "annotations": {"readOnlyHint": True, "openWorldHint": False}}
    out.update(extra)
    return out


class Settings:
    DEFAULTS = {
        "privacy.private_tools": "admins", "privacy.private_to_frontier": False,
        "privacy.hostile_to_frontier": False, "search.provider": "off", "search.searxng_url": "",
        "search.max_results": 5, "search.daily_calls": 200, "search.fetch_enabled": False,
        "search.fetch_max_chars": 20000, "search.blocked_domains": [], "logs.reader_only": False,
    }

    def __init__(self, **values):
        self.values = dict(self.DEFAULTS)
        self.set(**values)

    def set(self, **values):
        self.values.update({k.replace("__", "."): v for k, v in values.items()})

    def get(self, key):
        return self.values[key]


class Resolver:
    """host -> addresses; unknown hosts have no A record. Counts the lookups."""

    def __init__(self, table=None):
        self.table = dict(table or {})
        self.calls = []

    async def __call__(self, host, port):
        self.calls.append((host, port))
        return list(self.table.get(host, []))


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Kit:
    """Everything one test needs to build a toolbox against fakes."""

    def __init__(self, tmp_path):
        self.state_dir, self.secrets_dir = tmp_path / "state", tmp_path / "secrets"
        self.state_dir.mkdir()
        self.secrets_dir.mkdir(mode=0o700)
        self.router = Router()
        self.settings = Settings()
        self.resolver = Resolver()
        self.clock = Clock()
        self.audit = []
        self.allow = frozenset()
        self.searxng_url = ""
        self.toolbox = None

    def serve(self, host, target, ip=PUBLIC_IP):
        """Route a host name to a fake and give it an address."""
        self.router.add(host, target.app if isinstance(target, FakeMcp) else target)
        if ip:
            self.resolver.table[host.split(":")[0]] = [ip]
        return target

    def build(self, builtin=(), *, net=None):
        """The toolbox on the router. With `net`, on its own httpx clients and their connection pools,
        over that fake network (which answers from the same router)."""
        from web_harness.tools import build_toolbox

        self.toolbox = build_toolbox(
            state_dir=self.state_dir, secrets_dir=self.secrets_dir, builtin=list(builtin),
            egress_private_allow=self.allow, settings=self.settings,
            audit=lambda actor, action, detail: self.audit.append((actor, action, detail)),
            transport=None if net is not None else self.router, resolver=self.resolver, clock=self.clock,
            searxng_url=self.searxng_url)
        if net is not None:
            clients = [v for v in vars(self.toolbox).values() if isinstance(v, httpx.AsyncClient)]
            assert clients, "the toolbox holds no httpx client"
            for client in clients:
                net.install(client)
        return self.toolbox

    def ctx(self, **over):
        ctx = {"user_id": "alice", "is_admin": False, "conversation_id": "c_0000000000000001",
               "turn_id": "t_0000000000000001", "run_id": "r_0000000000000001", "role": "root",
               "interactive": True, "frontier_bound": False, "taint": [], "selectors": None,
               "options": {"web": True, "servers": []}, "known_urls": []}
        ctx.update(over)
        return ctx


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


@pytest.fixture
def fake_mcp():
    return FakeMcp


@pytest.fixture
def make_tool():
    return tool_def


@pytest.fixture
def router():
    return Router()


@pytest.fixture
def net_cls():
    return Net


@pytest.fixture
def resolver_cls():
    return Resolver


@pytest.fixture
def settings_cls():
    return Settings


@pytest.fixture
def public_ip():
    return PUBLIC_IP


@pytest.fixture
def mcp_client(router):
    """factory(host_or_url, **kwargs) -> McpClient on the router, unguarded unless `vet` is given."""
    from web_harness.tools.mcp_client import McpClient

    made = []

    def factory(url="http://mcp.example.com/mcp", **kwargs):
        http = httpx.AsyncClient(transport=router, follow_redirects=False, trust_env=False)
        made.append(http)
        kwargs.setdefault("call_timeout_s", 5.0)
        kwargs.setdefault("probe_timeout_s", 5.0)
        return McpClient(url, http=http, **kwargs)

    return factory
