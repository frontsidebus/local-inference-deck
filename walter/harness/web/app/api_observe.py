"""The routes of the instrumentation (sections 7.8 and 9.13): `/metrics`, `/readyz` and the trace of a turn.

`/metrics` and `/readyz` are outside the two checks of section 5 (the Guard exempts exactly these two
paths) and have their own: a bearer token, the content of METRICS_TOKEN_FILE, compared in constant time.
It is not the edge secret, and a request that presents the edge secret is refused like any wrong token,
also when the token file holds the edge secret: such a deployment gets 401 and a line in the log.
Without the file, or with one shorter than 32 characters, both routes answer 404. The trace route is an
ordinary route of a user: it returns the journal of a turn of that user and 404 for anybody else's.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from . import config as config_module
from .api import error_response, handler, identity_of, json_response, path_id
from .contracts import MODEL_STATES, SERVER_STATES, HarnessError
from .metrics import CONTENT_TYPE

log = logging.getLogger("web_harness.observe")

BEARER = "bearer "
READY_STORE_TIMEOUT_S = 2.0  # the timed SELECT 1
READY_SERVERS_TIMEOUT_S = 3.0
PRICES_STALE_S = 1_800.0  # the app reads them every ten minutes: older means the gateway does not answer /model/info
READY_SERVER_KINDS = ("builtin", "external")
NOT_AUTHORISED = "not authorised"


def same_secret(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def gateway_state(view: dict) -> str:
    """`ok`, `unknown` or `error` from `Engine.routing()["gateway"]` (7.8); no request is made."""
    gateway = view.get("gateway") if isinstance(view, dict) else None
    if not isinstance(gateway, dict):
        return "unknown"
    if gateway.get("unreachable"):
        return "error"
    age = gateway.get("prices_age_s")
    if age is None:
        return "unknown"
    if isinstance(age, bool) or not isinstance(age, (int, float)) or age > PRICES_STALE_S:
        return "error"
    return "ok"


def routes(core) -> list[Route]:
    edge_secret = getattr(core, "edge_secret", None)
    edge_secret = edge_secret if isinstance(edge_secret, str) and edge_secret else None
    said = {"same": False}  # the log line about a token file that holds the edge secret, once per change

    def token_is_edge_secret(token: str) -> bool:
        same = edge_secret is not None and same_secret(token, edge_secret)
        if same and not said["same"]:
            log.error("METRICS_TOKEN_FILE holds the edge secret: /metrics and /readyz answer 401 until it holds a token of its own")
        said["same"] = same
        return same

    at_start = config_module.read_metrics_token(core.config)
    if at_start is None:
        log.info("METRICS_TOKEN_FILE is not set or holds fewer than 32 characters: /metrics and /readyz answer 404")
    else:
        token_is_edge_secret(at_start)

    def refusal(request: Request) -> Response | None:
        """None when the request carries the scrape token. The file is read when asked: it can change."""
        token = config_module.read_metrics_token(core.config)
        if token is None:
            return error_response("not_found", "not found")
        header = request.headers.get("authorization", "")
        presented = header[len(BEARER):].strip() if header[: len(BEARER)].lower() == BEARER else ""
        # the edge secret is never the scrape token (7.8): whoever holds it could name any user to the app
        if token_is_edge_secret(token) or not presented or not same_secret(presented, token):
            return error_response("no_edge_auth", NOT_AUTHORISED, 401, {"WWW-Authenticate": "Bearer"})
        return None

    def routing() -> dict:
        method = getattr(core.engine, "routing", None)
        if method is None:
            return {}
        try:
            view = method()
        except Exception as exc:  # noqa: BLE001 - readiness and scrapes never fail on the routing view
            log.error("the engine's routing view raised %s", type(exc).__name__)
            return {}
        return view if isinstance(view, dict) else {}

    async def metrics(request: Request) -> Response:
        refused = refusal(request)
        if refused is not None:
            return refused
        try:
            text = core.metrics.render()
        except Exception as exc:  # noqa: BLE001 - a fixed answer, never a traceback
            log.error("rendering the metrics raised %s", type(exc).__name__)
            return error_response("internal", "something went wrong")
        return Response(text, media_type=None, headers={"Content-Type": CONTENT_TYPE})

    async def store_state() -> str:
        try:
            rows = await asyncio.wait_for(core.store.a.rows("SELECT 1"), timeout=READY_STORE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - a timeout, a closed or a broken database: all "error"
            log.error("readiness: the store check raised %s", type(exc).__name__)
            return "error"
        return "ok" if rows and rows[0][0] == 1 else "error"

    def key_state() -> str:
        if core.config.engine == "dev":
            return "present"  # the development engine calls no gateway and needs no key
        return "present" if config_module.read_token(core.config.litellm_key_file) else "missing"

    async def server_states() -> dict[str, str]:
        try:
            listed = await asyncio.wait_for(core.toolbox.status(), timeout=READY_SERVERS_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - readiness never fails on the toolbox
            log.error("readiness: the toolbox status raised %s", type(exc).__name__)
            return {}
        out: dict[str, str] = {}
        for server in listed or []:
            if not isinstance(server, dict) or server.get("kind") not in READY_SERVER_KINDS:
                continue
            slug, state = server.get("slug"), server.get("state")
            if isinstance(slug, str):
                out[slug] = state if state in SERVER_STATES else "down"
        return out

    async def readyz(request: Request) -> Response:
        refused = refusal(request)
        if refused is not None:
            return refused
        view = routing()
        models: dict[str, str] = {}
        for model in view.get("models") or []:
            if not isinstance(model, dict) or not isinstance(model.get("id"), str):
                continue
            health: Any = model.get("health") if isinstance(model.get("health"), dict) else {}
            state = health.get("state")
            models[model["id"]] = state if state in MODEL_STATES else "down"
        body = {
            "store": await store_state(), "gateway": gateway_state(view), "key": key_state(),
            "models": models, "servers": await server_states(),
        }  # fmt: skip
        ready = body["store"] == "ok" and body["key"] == "present"
        return json_response(body, 200 if ready else 503)

    async def trace(request: Request) -> Response:
        ident = identity_of(request)
        tid = path_id(request, "tid", "turn")
        journal = core.journal
        found = await journal.trace(ident.user_id, tid) if journal is not None else None
        if found is None:
            raise HarnessError("not_found", "not found")
        return json_response(found)

    return [
        Route("/metrics", metrics, methods=["GET"]),
        Route("/readyz", readyz, methods=["GET"]),
        Route("/api/v1/turns/{tid}/trace", handler(core, trace), methods=["GET"]),
    ]
