"""Server kit: a Starlette app factory for a tools-only MCP server.

It speaks protocol revision 2026-07-28 (stateless: every message is its own POST) and nothing older.
The server holds no session, answers `application/json` only, and never returns an upstream body or a
traceback: a tool fails with one line of our own text.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .bounds import BODY_MAX_BYTES, ERROR_TEXT_CHARS, PROTOCOL_VERSION, RESULT_MAX_CHARS, TOOLS_TTL_MS, ToolError, compact

log = logging.getLogger("spark_mcp")

SUPPORTED_VERSIONS: tuple[str, ...] = (PROTOCOL_VERSION,)
ANNOTATIONS = {"readOnlyHint": True, "openWorldHint": False}
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022
_ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[dict], Awaitable[dict | str]]


def _json(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    return Response(body, status_code=status, media_type="application/json",
                    headers={"Cache-Control": "no-store", **(headers or {})})  # fmt: skip


def _plain(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> Response:
    """A refusal before any JSON-RPC message was read."""
    return _json({"error": {"code": code, "message": message}}, status, headers)


def _rpc_error(status: int, code: int, message: str, ident: Any = None, data: dict[str, Any] | None = None) -> Response:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return _json({"jsonrpc": "2.0", "id": ident, "error": err}, status)


def _rpc_result(ident: Any, result: dict[str, Any]) -> Response:
    return _json({"jsonrpc": "2.0", "id": ident, "result": result})


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:ERROR_TEXT_CHARS]


def _tool_result(text: str, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error, "resultType": "complete"}


def _header_name(value: str) -> str | None:
    """The tool name of an `Mcp-Name` header: as written, or from its `=?base64?<b64>?=` form."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
    return value


def _valid_id(ident: Any) -> bool:
    return isinstance(ident, (str, int, float)) and not isinstance(ident, bool)


def create_mcp_app(*, name: str, version: str, instructions: str, tools: list[Tool],
                   token: str, allowed_hosts: tuple[str, ...]) -> Starlette:  # fmt: skip
    by_name: dict[str, Tool] = {}
    for tool in tools:
        if tool.name in by_name:
            raise ValueError(f"duplicate tool {tool.name}")
        if tool.input_schema.get("type") != "object" or tool.input_schema.get("additionalProperties") is not False:
            raise ValueError(f"{tool.name}: the input schema must be an object with additionalProperties false")
        by_name[tool.name] = tool
    hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
    expected = token.encode("utf-8") if token else b""
    listing = [
        {"name": t.name, "title": t.title, "description": t.description, "inputSchema": t.input_schema,
         "annotations": dict(ANNOTATIONS)}
        for t in tools
    ]  # fmt: skip

    def authorised(request: Request) -> bool:
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if not expected or scheme.lower() != "bearer":
            return False
        return hmac.compare_digest(given.strip().encode("utf-8", "surrogatepass"), expected)

    async def read_body(request: Request) -> bytes | None:
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > BODY_MAX_BYTES):
            return None
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > BODY_MAX_BYTES:
                return None
        return raw

    async def call_tool(ident: Any, params: dict[str, Any]) -> Response:
        tool = by_name.get(params.get("name")) if isinstance(params.get("name"), str) else None
        if tool is None:
            return _rpc_error(400, INVALID_PARAMS, "unknown tool", ident)
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        began = time.monotonic()
        error: str | None = None
        if not isinstance(arguments, dict):
            text, error = "bad_request: arguments must be an object", "bad_request"
        else:
            try:
                out = await tool.handler(arguments)
                text = out if isinstance(out, str) else compact(out)
                if len(text) > RESULT_MAX_CHARS:  # a tool cuts its own result; this is the backstop
                    text, error = "too_large: the result is too large; narrow the request", "too_large"
            except ToolError as e:
                text, error = _one_line(f"{e.code}: {e.message}"), e.code
            except Exception as e:  # noqa: BLE001  (never a traceback or an upstream text to the caller)
                log.error("tool=%s failed with %s", tool.name, type(e).__name__)
                text, error = "internal: the tool failed", "internal"
        log.info("tool=%s ms=%d chars=%d error=%s", tool.name, round((time.monotonic() - began) * 1000), len(text),
                 error or "-")  # fmt: skip
        return _rpc_result(ident, _tool_result(text, error is not None))

    async def mcp(request: Request) -> Response:
        if request.headers.get("host", "").strip().lower() not in hosts:
            return _plain(421, "bad_host", "this host name is not served here")
        if "origin" in request.headers:
            return _plain(403, "browser_refused", "requests from a browser are not accepted")
        if request.method != "POST":
            return _plain(405, "method_not_allowed", "POST only", {"Allow": "POST"})
        if not authorised(request):
            return _plain(401, "unauthorized", "a valid bearer token is required", {"WWW-Authenticate": "Bearer"})
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return _plain(415, "bad_content_type", "Content-Type must be application/json")
        raw = await read_body(request)
        if raw is None:
            return _rpc_error(413, INVALID_REQUEST, "request body too large")
        try:
            msg = json.loads(raw)
        except (ValueError, RecursionError):
            return _rpc_error(400, PARSE_ERROR, "body must be JSON")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _rpc_error(400, INVALID_REQUEST, "body must be one JSON-RPC 2.0 request object")
        notification = "id" not in msg
        ident = msg.get("id")
        if not notification and not _valid_id(ident):
            return _rpc_error(400, INVALID_REQUEST, "id must be a string or a number")
        method, params = msg["method"], msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(400, INVALID_PARAMS, "params must be an object", ident)

        if request.headers.get("mcp-protocol-version") != PROTOCOL_VERSION:
            return _rpc_error(400, UNSUPPORTED_VERSION, "unsupported protocol version", ident,
                              {"supported": list(SUPPORTED_VERSIONS)})  # fmt: skip
        meta = params.get("_meta")
        if isinstance(meta, dict) and META_VERSION in meta and meta[META_VERSION] != PROTOCOL_VERSION:
            return _rpc_error(400, HEADER_MISMATCH, "MCP-Protocol-Version does not match the message", ident)
        if request.headers.get("mcp-method") != method:
            return _rpc_error(400, HEADER_MISMATCH, "Mcp-Method does not match the message", ident)
        if method == "tools/call":
            given = request.headers.get("mcp-name")
            if given is None or _header_name(given) != params.get("name"):
                return _rpc_error(400, HEADER_MISMATCH, "Mcp-Name does not match the message", ident)
        if notification:
            return Response(status_code=202)

        if method == "server/discover":
            return _rpc_result(ident, {
                "supportedVersions": list(SUPPORTED_VERSIONS),
                "capabilities": {"tools": {}},
                "instructions": instructions,
                "_meta": {META_SERVER_INFO: {"name": name, "version": version}},
            })  # fmt: skip
        if method == "tools/list":
            return _rpc_result(ident, {"tools": listing, "ttlMs": TOOLS_TTL_MS})
        if method == "tools/call":
            return await call_tool(ident, params)
        return _rpc_error(404, METHOD_NOT_FOUND, "unknown method", ident)

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})

    async def not_found(request: Request, exc: Exception) -> Response:
        return _plain(404, "not_found", "not found")

    async def not_allowed(request: Request, exc: Exception) -> Response:
        return _plain(405, "method_not_allowed", "method not allowed")

    async def failed(request: Request, exc: Exception) -> Response:
        log.error("request failed with %s", type(exc).__name__)
        return _plain(500, "internal", "internal error")

    app = Starlette(
        routes=[Route("/mcp", mcp, methods=_ALL_METHODS), Route("/healthz", healthz, methods=["GET"])],
        exception_handlers={404: not_found, 405: not_allowed, Exception: failed},
    )
    app.router.redirect_slashes = False
    app.state.tools = by_name
    return app


# --- what both servers need to start --------------------------------------------------------------------
def read_token(path: str) -> str:
    """The bearer token of a server, or "" (then every call is answered 401). Never logged."""
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read(4096).strip()
    except (OSError, UnicodeError):
        return ""
    if not raw or len(raw) > 512 or any(ord(c) < 33 or ord(c) > 126 for c in raw):
        return ""
    return raw


def split_bind(bind: str) -> tuple[str, int]:
    host, sep, port = bind.strip().rpartition(":")
    if not sep or not host or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("BIND must be host:port")
    return host.strip("[]"), int(port)


def hosts_for(bind: str, extra: str = "") -> tuple[str, ...]:
    """The `Host` values a server answers to: its bind address, `localhost` for a loopback bind, and
    whatever ALLOWED_HOSTS adds (space or comma separated `host:port`)."""
    host, port = split_bind(bind)
    out = [f"[{host}]:{port}" if ":" in host else f"{host}:{port}"]
    if host in ("127.0.0.1", "::1", "localhost"):
        out += [f"127.0.0.1:{port}", f"localhost:{port}"]
    out += [h for h in extra.replace(",", " ").split() if h]
    return tuple(dict.fromkeys(h.lower() for h in out))


def serve(app: Starlette, bind: str) -> None:
    import uvicorn

    host, port = split_bind(bind)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False, proxy_headers=False,
                server_header=False, timeout_graceful_shutdown=3)  # fmt: skip
