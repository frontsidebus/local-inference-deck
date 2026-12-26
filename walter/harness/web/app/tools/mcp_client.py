"""A small MCP client, tools only (ARCHITECTURE.md 11.3).

It speaks the stateless revision 2026-07-28 ("modern") and falls back to the session-based revisions
2025-03-26 to 2025-11-25 ("legacy"). One instance per server. No SDK: the client must connect only to a
vetted, pinned address and must cap what it reads.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Awaitable, Callable

import httpx

from ..contracts import VERSION
from . import netguard
from .schema import clean_text, has_invisible

MODERN_VERSION = "2026-07-28"
LEGACY_OFFER = "2025-06-18"
LEGACY_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
CLIENT_NAME = "spark-web-harness"
CONNECT_TIMEOUT_S = 5.0
PROBE_TIMEOUT_S = 10.0
BODY_MAX_BYTES = 2 * 1024 * 1024
LIST_PAGES_MAX = 10
LIST_TOOLS_MAX = 200
LIST_TTL_S = 300.0
ERROR_MESSAGE_MAX = 300
TOOL_NAME_MAX = 128
SCHEMA_MAX_BYTES = 64 * 1024
E_UNKNOWN_METHOD, E_UNSUPPORTED_VERSION, E_HEADER_MISMATCH = -32601, -32022, -32020
_SESSION_RE = re.compile(r"^[\x21-\x7e]{1,256}\Z")
_META = "io.modelcontextprotocol/"

Auth = Callable[[], "tuple[str, str] | None"]
Vet = Callable[[str], Awaitable[dict]]


class McpUnavailable(Exception):
    """The server cannot be used now. `state` is `down` or `auth_failed`; `detail` is safe to show."""

    def __init__(self, state: str, detail: str):
        super().__init__(f"{state}: {detail}")
        self.state, self.detail = state, detail


class McpTimeout(McpUnavailable):
    def __init__(self, detail: str = "the server did not answer in time"):
        super().__init__("down", detail)


class McpCallError(Exception):
    """One request failed; the server as such may be fine. `message` is safe to show."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _Reply:
    __slots__ = ("status", "rpc", "session")

    def __init__(self, status: int, rpc: dict | None, session: str | None):
        self.status, self.rpc, self.session = status, rpc, session

    @property
    def error_code(self) -> int | None:
        error = self.rpc.get("error") if self.rpc else None
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, int) and not isinstance(code, bool) else None

    @property
    def result(self) -> dict | None:
        result = self.rpc.get("result") if self.rpc else None
        return result if isinstance(result, dict) and "error" not in self.rpc else None

    def error_message(self) -> str:
        """What the model and the UI get instead of an upstream body."""
        error = self.rpc.get("error") if self.rpc else None
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = clean_text(error["message"], len(error["message"])).strip()[:ERROR_MESSAGE_MAX]
            if message:
                return message
        return f"the server answered {self.status}"


def encode_name_header(name: str) -> str:
    """`Mcp-Name`: the tool name, or `=?base64?<b64>?=` when it is not plain visible ASCII."""
    if name and all(0x21 <= ord(c) <= 0x7E for c in name) and not name.startswith("=?"):
        return name
    return "=?base64?" + base64.b64encode(name.encode("utf-8")).decode("ascii") + "?="


def result_to_text(result: dict) -> tuple[bool, str]:
    """(is_error, text) of a tools/call result."""
    if result.get("resultType") == "input_required":
        return True, "the server asked for input, which this client does not provide"
    parts: list[str] = []
    has_text = False
    content = result.get("content")
    for item in content if isinstance(content, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
            has_text = has_text or bool(item["text"])
        else:
            label = re.sub(r"[^A-Za-z0-9_-]", "", kind)[:32] if isinstance(kind, str) else ""
            parts.append(f"[{label or 'unknown'} content omitted]")
    if not has_text and result.get("structuredContent") is not None:
        text = json.dumps(result["structuredContent"], separators=(",", ":"), ensure_ascii=False)
    else:
        text = "\n\n".join(parts)
    return result.get("isError") is True, text


def _tool_definition(raw) -> dict | None:
    """One entry of tools/list as this client keeps it, or None when it is not usable."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not name or len(name) > TOOL_NAME_MAX or has_invisible(name):
        return None
    schema = raw.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    try:
        if len(json.dumps(schema, separators=(",", ":"))) > SCHEMA_MAX_BYTES:
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    description = raw.get("description")
    annotations = raw.get("annotations")
    return {"name": name, "description": description if isinstance(description, str) else "",
            "input_schema": schema, "annotations": annotations if isinstance(annotations, dict) else {}}  # fmt: skip


class McpClient:
    """Client of one MCP server.

    `auth` is called for every request and gives `(header name, value)` or None, so a replaced secret is
    used at once and no copy is kept here. `vet`, when given, is the egress guard: every request is
    resolved, checked and pinned anew. Without it (built-in servers, configured by the deployment) the URL
    is used as it is.
    """

    def __init__(self, url: str, *, http: httpx.AsyncClient, auth: Auth | None = None, vet: Vet | None = None,
                 call_timeout_s: float = 60.0, probe_timeout_s: float = PROBE_TIMEOUT_S,
                 versions: tuple[str, ...] = (MODERN_VERSION,)):  # fmt: skip
        self.url = url
        self._http, self._auth, self._vet = http, auth, vet
        self._call_timeout_s, self._probe_timeout_s = call_timeout_s, probe_timeout_s
        self._versions = versions
        self.era: str | None = None  # "modern" | "legacy"; None: probe before the next request
        self.version: str | None = None
        self.server_info: dict = {}
        self._session: str | None = None
        self._next_id = 0

    def reset(self) -> None:
        self.era, self.version, self._session = None, None, None

    # ---- transport ----------------------------------------------------------------------------------
    async def _post(self, body: dict, headers: dict[str, str], timeout_s: float) -> _Reply:
        """One POST. Raises McpUnavailable for a transport failure, McpCallError for an oversized answer."""
        send = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        send.update(headers)
        credentials = self._auth() if self._auth else None
        if credentials:
            send[credentials[0]] = credentials[1]
        url, extensions = self.url, {}
        if self._vet is not None:
            # raises contracts.EgressDenied, which the caller reports as it is
            url, pinned, extensions = netguard.pin(await self._vet(self.url))
            send.update(pinned)
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = self._http.build_request(
            "POST", url, content=payload, headers=send, extensions=extensions,
            timeout=httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S))  # fmt: skip
        try:
            async with asyncio.timeout(timeout_s):
                response = await self._http.send(request, stream=True, follow_redirects=False)
                try:
                    return await self._read(response, body.get("id"))
                finally:
                    await response.aclose()
        except (TimeoutError, httpx.TimeoutException):
            raise McpTimeout() from None
        except httpx.HTTPError:
            raise McpUnavailable("down", "the server could not be reached") from None

    async def _read(self, response: httpx.Response, request_id) -> _Reply:
        session = response.headers.get("mcp-session-id")
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type == "text/event-stream" and request_id is not None:
            return _Reply(response.status_code, await self._read_sse(response, request_id), session)
        raw, more = await netguard.read_capped(response, BODY_MAX_BYTES)
        if more:
            raise McpCallError("the server's answer was larger than 2 MiB")
        rpc = None
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except (ValueError, RecursionError):
                parsed = None
            rpc = parsed if isinstance(parsed, dict) else None
        return _Reply(response.status_code, rpc, session)

    @staticmethod
    async def _read_sse(response: httpx.Response, request_id) -> dict | None:
        """Read events until the response with the request's id; notifications before it are ignored."""
        size = 0
        buffer = b""
        data: list[bytes] = []

        def finish() -> dict | None:
            if not data:
                return None
            try:
                message = json.loads(b"\n".join(data))
            except (ValueError, RecursionError):
                return None
            finally:
                data.clear()
            if isinstance(message, dict) and message.get("id") == request_id and (
                    "result" in message or "error" in message):  # fmt: skip
                return message
            return None

        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > BODY_MAX_BYTES:
                raise McpCallError("the server's answer was larger than 2 MiB")
            buffer += chunk
            while True:
                cut = buffer.find(b"\n")
                if cut < 0:
                    break
                line, buffer = buffer[:cut].rstrip(b"\r"), buffer[cut + 1 :]
                if not line:
                    message = finish()
                    if message is not None:
                        return message
                elif line.startswith(b"data:"):
                    data.append(line[5:].removeprefix(b" "))
        if buffer.startswith(b"data:"):
            data.append(buffer[5:].removeprefix(b" "))
        return finish()

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    # ---- modern era ---------------------------------------------------------------------------------
    async def _modern(self, method: str, params: dict | None, timeout_s: float, version: str | None = None) -> _Reply:
        version = version or self.version or self._versions[0]
        params = dict(params or {})
        params["_meta"] = {_META + "protocolVersion": version,
                           _META + "clientInfo": {"name": CLIENT_NAME, "version": VERSION},
                           _META + "clientCapabilities": {}}  # fmt: skip
        headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
        if method == "tools/call":
            headers["Mcp-Name"] = encode_name_header(str(params.get("name", "")))
        body = {"jsonrpc": "2.0", "id": self._id(), "method": method, "params": params}
        return await self._post(body, headers, timeout_s)

    # ---- legacy era ---------------------------------------------------------------------------------
    def _legacy_headers(self) -> dict[str, str]:
        headers = {"MCP-Protocol-Version": self.version or LEGACY_OFFER}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        return headers

    async def _legacy_initialize(self) -> None:
        self._session = None
        body = {"jsonrpc": "2.0", "id": self._id(), "method": "initialize",
                "params": {"protocolVersion": LEGACY_OFFER, "capabilities": {},
                           "clientInfo": {"name": CLIENT_NAME, "version": VERSION}}}  # fmt: skip
        reply = await self._post(body, {}, self._probe_timeout_s)
        if reply.status in (401, 403):
            raise McpUnavailable("auth_failed", f"the server answered {reply.status}")
        result = reply.result
        if reply.status != 200 or result is None:
            raise McpUnavailable("down", "the server did not answer as an MCP server")
        version = result.get("protocolVersion")
        if version not in LEGACY_VERSIONS:
            raise McpUnavailable("down", "unsupported protocol version")
        if reply.session is not None and not _SESSION_RE.match(reply.session):
            raise McpUnavailable("down", "the server issued an invalid session id")
        self.version, self._session = version, reply.session
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        note = await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, self._legacy_headers(),
                                self._probe_timeout_s)  # fmt: skip
        if note.status in (401, 403):
            raise McpUnavailable("auth_failed", f"the server answered {note.status}")
        if not 200 <= note.status < 300:
            raise McpUnavailable("down", f"the server answered {note.status}")
        self.era = "legacy"

    async def _legacy(self, method: str, params: dict | None, timeout_s: float) -> _Reply:
        for attempt in (0, 1):
            body = {"jsonrpc": "2.0", "id": self._id(), "method": method, "params": dict(params or {})}
            reply = await self._post(body, self._legacy_headers(), timeout_s)
            if reply.status == 404 and self._session and attempt == 0:
                await self._legacy_initialize()  # the session expired: once
                continue
            return reply
        return reply

    # ---- choosing the era ---------------------------------------------------------------------------
    async def probe(self) -> str:
        """Find out which era the server speaks (the table of 11.3). Raises McpUnavailable."""
        if self.era:
            return self.era
        try:
            await self._probe()
        except McpCallError as exc:
            raise McpUnavailable("down", exc.message) from None
        return self.era

    async def _probe(self) -> None:
        version = self._versions[0]
        for attempt in (0, 1):
            reply = await self._modern("server/discover", None, self._probe_timeout_s, version)
            if reply.status in (401, 403):
                raise McpUnavailable("auth_failed", f"the server answered {reply.status}")
            code = reply.error_code
            if code == E_UNKNOWN_METHOD:
                self.era, self.version, self.server_info = "modern", version, {}
                return
            if code == E_UNSUPPORTED_VERSION:
                data = reply.rpc["error"].get("data")
                supported = data.get("supported") if isinstance(data, dict) else None
                known = [v for v in self._versions if isinstance(supported, list) and v in supported and v != version]
                if attempt == 0 and known:
                    version = known[0]
                    continue
                raise McpUnavailable("down", "unsupported protocol version")
            if code == E_HEADER_MISMATCH:
                raise McpUnavailable("down", "the server refused the request headers")
            if reply.status == 200 and reply.result is not None:
                meta = reply.result.get("_meta")
                info = meta.get(_META + "serverInfo") if isinstance(meta, dict) else None
                self.era, self.version = "modern", version
                self.server_info = info if isinstance(info, dict) else {}
                return
            if reply.status in (400, 404, 405):
                await self._legacy_initialize()
                return
            raise McpUnavailable("down", f"the server answered {reply.status}" if reply.status != 200
                                 else "the server did not answer as an MCP server")  # fmt: skip

    # ---- requests -----------------------------------------------------------------------------------
    async def _request(self, method: str, params: dict | None, timeout_s: float) -> dict:
        """The `result` of one request. Raises McpUnavailable or McpCallError."""
        try:
            await self.probe()
            if self.era == "modern":
                reply = await self._modern(method, params, timeout_s)
            else:
                reply = await self._legacy(method, params, timeout_s)
        except McpTimeout:
            raise
        except McpUnavailable:
            self.reset()  # probed again after a failure
            raise
        if reply.status in (401, 403):
            self.reset()
            raise McpUnavailable("auth_failed", f"the server answered {reply.status}")
        if reply.rpc is not None and "error" in reply.rpc:
            raise McpCallError(reply.error_message())
        if not 200 <= reply.status < 300:
            raise McpCallError(f"the server answered {reply.status}")
        if reply.result is None:
            raise McpCallError("the server did not answer as an MCP server")
        return reply.result

    async def list_tools(self) -> tuple[list[dict], float]:
        """(tool definitions, seconds the list may be cached). At most 10 pages and 200 tools."""
        tools: list[dict] = []
        seen: set[str] = set()
        ttl_s = LIST_TTL_S
        cursor = None
        for _ in range(LIST_PAGES_MAX):
            result = await self._request("tools/list", {"cursor": cursor} if cursor else None, self._probe_timeout_s)
            listed = result.get("tools")
            if not isinstance(listed, list):
                raise McpCallError("the server did not answer as an MCP server")
            for raw in listed:
                tool = _tool_definition(raw)
                if tool and tool["name"] not in seen and len(tools) < LIST_TOOLS_MAX:
                    seen.add(tool["name"])
                    tools.append(tool)
            ttl_ms = result.get("ttlMs")
            if isinstance(ttl_ms, (int, float)) and not isinstance(ttl_ms, bool) and ttl_ms >= 0:
                ttl_s = min(ttl_s, ttl_ms / 1000.0)
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or len(tools) >= LIST_TOOLS_MAX:
                break
        return tools, ttl_s

    async def call_tool(self, name: str, arguments: dict) -> tuple[bool, str]:
        """(is_error, text). Raises McpUnavailable or McpCallError."""
        result = await self._request("tools/call", {"name": name, "arguments": arguments}, self._call_timeout_s)
        return result_to_text(result)
