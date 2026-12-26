"""The admin routes (section 7.2): settings, MCP servers, web search, the model index, routing and its
hold switch, the audit log.

Every route answers 403 `not_admin` without the role. No route returns a secret, and no handler logs a
body: auth header values and search keys pass straight to the toolbox, which writes them to files.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from .api import SLUG_RE, Core, bad_request, fields, handler, json_response, not_found, query_int, read_body, require_admin
from .contracts import HOLD_KINDS, HarnessError
from .settings_schema import MODEL_ID_RE

NAME_MAX_CHARS = 64
URL_MAX_CHARS = 2048
SECRET_MAX_CHARS = 8192
QUERY_MAX_CHARS = 400
TOOL_NAME_MAX_CHARS = 128
HASH_MAX_CHARS = 64  # a SHA-256 in hex
AUDIT_DEFAULT, AUDIT_MAX = 200, 1000
HOLD_OFF = "off"  # the route's word for releasing a hold
NoneType = type(None)


def _text(body: dict, key: str, cap: int) -> str:
    value = body[key]
    if not isinstance(value, str) or not value.strip() or len(value) > cap:
        raise bad_request(f"field {key!r} must be 1 to {cap} characters")
    return value


def _auth(value: Any) -> dict | None:
    """`{"header", "value"}` or null. Which header names are allowed is the toolbox's rule (bad_header)."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"header", "value"}:
        raise bad_request("auth must be null or an object with header and value")
    header, secret = value["header"], value["value"]
    if not isinstance(header, str) or not isinstance(secret, str) or not header or not secret:
        raise bad_request("auth.header and auth.value must be non-empty strings")
    if len(header) > NAME_MAX_CHARS or len(secret) > SECRET_MAX_CHARS:
        raise bad_request("auth.header or auth.value is too long")
    return {"header": header, "value": secret}


def routes(core: Core) -> list[Route]:
    toolbox, settings = core.toolbox, core.settings

    def slug_of(request: Request) -> str:
        slug = request.path_params["slug"]
        if not SLUG_RE.match(slug):
            raise not_found()
        return slug

    async def model_ids() -> set[str]:
        models = (await core.engine.catalogue()).get("models") or []
        return {m.get("id") for m in models if isinstance(m, dict)}

    # --- settings ------------------------------------------------------------------------------------
    async def get_settings(request: Request) -> Response:
        require_admin(request)
        return json_response(settings.describe())

    async def put_settings(request: Request) -> Response:
        ident = require_admin(request)
        body = await read_body(request)
        values = settings.check(body)
        if "defaults.model" in values and values["defaults.model"] not in await model_ids():
            raise HarnessError("bad_setting", "defaults.model: not a model id of the index")
        await settings.put(values, ident.user_id)
        return json_response(settings.describe())

    # --- MCP servers ---------------------------------------------------------------------------------
    async def list_servers(request: Request) -> Response:
        require_admin(request)
        return json_response({"servers": await toolbox.servers()})

    async def add_server(request: Request) -> Response:
        ident = require_admin(request)
        body = fields(await read_body(request), {"name": str, "url": str, "auth": (dict, NoneType)},
                      required=("name", "url"))  # fmt: skip
        spec = {"name": _text(body, "name", NAME_MAX_CHARS).strip(), "url": _text(body, "url", URL_MAX_CHARS).strip(),
                "auth": _auth(body.get("auth"))}  # fmt: skip
        return json_response(await toolbox.add_server(spec, ident.user_id), 201)

    async def patch_server(request: Request) -> Response:
        ident = require_admin(request)
        slug = slug_of(request)
        body = fields(await read_body(request), {"name": str, "enabled": bool, "auth": (dict, NoneType)})
        if not body:
            raise bad_request("nothing to change")
        patch: dict[str, Any] = {}
        if "name" in body:
            patch["name"] = _text(body, "name", NAME_MAX_CHARS).strip()
        if "enabled" in body:
            patch["enabled"] = body["enabled"]
        if "auth" in body:
            patch["auth"] = _auth(body["auth"])
        return json_response(await toolbox.update_server(slug, patch, ident.user_id))

    async def delete_server(request: Request) -> Response:
        ident = require_admin(request)
        await toolbox.remove_server(slug_of(request), ident.user_id)
        return Response(status_code=204)

    async def refresh_server(request: Request) -> Response:
        ident = require_admin(request)
        slug = slug_of(request)
        fields(await read_body(request), {})
        return json_response(await toolbox.refresh_server(slug, ident.user_id))

    async def patch_tool(request: Request) -> Response:
        ident = require_admin(request)
        slug, tool = slug_of(request), request.path_params["tool"]
        if not tool or len(tool) > TOOL_NAME_MAX_CHARS or not tool.isprintable() or "/" in tool:
            raise not_found()
        body = fields(await read_body(request), {"enabled": bool, "policy": str, "hash": str})
        if not set(body) - {"hash"}:
            raise bad_request("nothing to change")
        if len(body.get("hash", "")) > HASH_MAX_CHARS:
            raise bad_request("hash is not a definition hash")
        if "policy" in body and body["policy"] not in ("auto", "ask"):
            raise bad_request("policy must be auto or ask")
        return json_response(await toolbox.set_tool(slug, tool, dict(body), ident.user_id))

    # --- web search ----------------------------------------------------------------------------------
    async def put_search_secret(request: Request) -> Response:
        ident = require_admin(request)
        body = fields(await read_body(request), {"provider": str, "key": str}, required=("provider", "key"))
        provider = _text(body, "provider", NAME_MAX_CHARS)
        if not SLUG_RE.match(provider):
            raise bad_request("provider is not a provider name")
        result = toolbox.set_search_secret(provider, _text(body, "key", SECRET_MAX_CHARS).strip(), ident.user_id)
        return json_response({"provider": result.get("provider", provider), "has_secret": bool(result.get("has_secret", True))})

    async def test_search(request: Request) -> Response:
        require_admin(request)
        body = fields(await read_body(request), {"query": str}, required=("query",))
        result = await toolbox.test_search(_text(body, "query", QUERY_MAX_CHARS))
        return json_response({
            "ok": bool(result.get("ok")), "provider": result.get("provider"),
            "results": list(result.get("results") or [])[:3], "error": result.get("error"),
        })  # fmt: skip

    # --- read-only views -----------------------------------------------------------------------------
    async def model_index(request: Request) -> Response:
        require_admin(request)
        view = core.engine.model_index()
        return json_response({"index": view.get("index"), "problems": list(view.get("problems") or [])})

    # --- routing (9.10) ------------------------------------------------------------------------------
    def engine_method(name: str):
        method = getattr(core.engine, name, None)
        if method is None:  # an engine of version 1: it has no breaker and no holds
            raise not_found()
        return method

    async def routing(request: Request) -> Response:
        require_admin(request)
        view = engine_method("routing")
        await core.turns.follow_holds()  # what is stored never shows a hold the engine has released
        return json_response(view())

    async def hold_model(request: Request) -> Response:
        ident = require_admin(request)
        body = fields(await read_body(request), {"model": str, "hold": str}, required=("model", "hold"))
        model, hold = body["model"], body["hold"]
        if not MODEL_ID_RE.match(model):
            raise bad_request("model is not a model id")
        if hold != HOLD_OFF and hold not in HOLD_KINDS:
            raise bad_request("hold must be down, probe or off")
        hold_in_engine = engine_method("hold_model")
        async with settings.holds_lock:  # not between the server's look at the engine and its own write
            # the engine refuses a model the index does not list (400 bad_request) before anything is stored
            result = hold_in_engine(model, None if hold == HOLD_OFF else hold)
            # the engine never writes a setting: the holds are stored here, so that a restart keeps them
            await settings.put_holds(result.get("holds") or {}, ident.user_id)
        await core.store.a.audit(ident.user_id, "routing.hold", {"model": model, "kind": hold}, core.clock())
        return json_response(result.get("model"))

    async def audit(request: Request) -> Response:
        require_admin(request)
        count = query_int(request, "limit", AUDIT_DEFAULT, 1, AUDIT_MAX)
        return json_response({"entries": await core.store.a.list_audit(count)})

    def route(path: str, fn, methods: list[str]) -> Route:
        return Route("/api/v1/admin" + path, handler(core, fn), methods=methods)

    return [
        route("/settings", get_settings, ["GET"]),
        route("/settings", put_settings, ["PUT"]),
        route("/mcp/servers", list_servers, ["GET"]),
        route("/mcp/servers", add_server, ["POST"]),
        route("/mcp/servers/{slug}", patch_server, ["PATCH"]),
        route("/mcp/servers/{slug}", delete_server, ["DELETE"]),
        route("/mcp/servers/{slug}/refresh", refresh_server, ["POST"]),
        route("/mcp/servers/{slug}/tools/{tool}", patch_tool, ["PATCH"]),
        route("/search/secret", put_search_secret, ["PUT"]),
        route("/search/test", test_search, ["POST"]),
        route("/model-index", model_index, ["GET"]),
        route("/routing", routing, ["GET"]),
        route("/routing/hold", hold_model, ["POST"]),
        route("/audit", audit, ["GET"]),
    ]
