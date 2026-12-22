"""Traces console HTTP service.

The app does no authentication of its own. It listens on the backend's WireGuard address, where the
firewall admits only the edge; the edge serves it behind nginx `auth_request` + oauth2-proxy and sets
the identity headers from the authenticated session (never from the client), which are sanitised
here and used for display only. It is read-only with respect to Quickwit: see `quickwit.py`.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config
from .config import Settings
from .quickwit import Quickwit
from .service import Service
from .translate import Translator
from .validation import ApiError, json_object

log = logging.getLogger("console")
STATIC = Path(__file__).parent / "static"
mimetypes.add_type("font/woff2", ".woff2")  # not in the table of a minimal image
mimetypes.add_type("text/javascript", ".js")

SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}


def clean_header(v: str | None) -> str | None:
    """Display-only. The edge sets these; they are never used for authorisation."""
    if not v:
        return None
    v = re.sub(r"[^\w.@+\- ]", "", v)[:96]
    return v or None


class SecurityHeaders:
    """Adds the security headers to every response, including errors and static files."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._raw = [(k.lower().encode(), v.encode()) for k, v in SEC_HEADERS.items()]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                names = {k for k, _ in self._raw}
                message["headers"] = [h for h in message.get("headers", []) if h[0].lower() not in names] + self._raw
            await send(message)

        await self.app(scope, receive, wrapped)


class StaticNoStore(StaticFiles):
    """The page's own files hold no trace content; fonts may be kept, the rest is revalidated."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "public, max-age=604800, immutable" if path.startswith("fonts/") else "no-cache"
        return resp


def _json(data: Any, status: int = 200) -> Response:
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    # trace content must not be kept by a browser or anything between
    return Response(body, status_code=status, media_type="application/json", headers={"Cache-Control": "no-store"})


def _error(e: ApiError) -> Response:
    return _json({"error": {"code": e.code, "message": e.message, **e.detail}}, e.status)


async def _body(request: Request, limit: int = config.MAX_BODY_BYTES) -> dict[str, Any]:
    """POST endpoints only read data, but they still refuse anything a cross-site form could send."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise ApiError(415, "bad_content_type", "Content-Type must be application/json")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise ApiError(403, "cross_site", "cross-site requests are not accepted")
    length = request.headers.get("content-length", "0")
    if not length.isdigit() or int(length) > limit:
        raise ApiError(413, "too_large", "request body too large")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise ApiError(413, "too_large", "request body too large")
    return json_object(raw, limit)


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
    model_transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    settings = settings or Settings.from_env()
    qw = Quickwit(settings.quickwit_url, transport=transport)
    translator = Translator(settings.ask_url, settings.ask_model, settings.ask_key, settings.ask_problem, transport=model_transport)
    svc = Service(qw, settings, translator, clock)
    if settings.ask_problem:
        log.warning("%s", settings.ask_problem)

    def api(fn: Callable[[Request], Awaitable[Any]]) -> Callable[[Request], Awaitable[Response]]:
        async def handler(request: Request) -> Response:
            try:
                return _json(await fn(request))
            except ApiError as e:
                return _error(e)
            except Exception:
                log.exception("unhandled error in %s", request.url.path)
                return _error(ApiError(500, "internal", "internal error"))

        return handler

    async def index(request: Request) -> Response:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def me(request: Request) -> Any:
        t = translator
        return {
            "user": clean_header(request.headers.get("x-forwarded-user")),
            "email": clean_header(request.headers.get("x-forwarded-email")),
            "quickwit_ready": await qw.ready(),
            "ask": {"enabled": t.enabled, "model": t.model or None, "problem": t.problem or None},
        }

    async def search(request: Request) -> Any:
        return await svc.search(await _body(request))

    async def facets(request: Request) -> Any:
        return await svc.facets(await _body(request))

    async def doc(request: Request) -> Any:
        return await svc.doc(await _body(request))

    async def ask(request: Request) -> Any:
        return await svc.ask(await _body(request))

    async def overview(request: Request) -> Any:
        q = request.query_params
        return await svc.overview(q.get("from"), q.get("to"), q.get("console"))

    async def sessions(request: Request) -> Any:
        q = request.query_params
        return await svc.sessions(q.get("from"), q.get("to"), q.get("limit"))

    async def session(request: Request) -> Any:
        q = request.query_params
        return await svc.session(request.path_params["sid"], q.get("from"), q.get("to"), q.get("alias"))

    async def not_found(request: Request, exc: Exception) -> Response:
        return _error(ApiError(404, "not_found", "not found"))

    async def not_allowed(request: Request, exc: Exception) -> Response:
        return _error(ApiError(405, "method_not_allowed", "method not allowed"))

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await translator.aclose()
            await qw.aclose()

    app = Starlette(
        routes=[
            Route("/", index),
            Route("/healthz", healthz),
            Route("/api/v1/me", api(me)),
            Route("/api/v1/indexes", api(lambda r: svc.indexes())),
            Route("/api/v1/search", api(search), methods=["POST"]),
            Route("/api/v1/facets", api(facets), methods=["POST"]),
            Route("/api/v1/doc", api(doc), methods=["POST"]),
            Route("/api/v1/ask", api(ask), methods=["POST"]),
            Route("/api/v1/overview", api(overview)),
            Route("/api/v1/sessions", api(sessions)),
            Route("/api/v1/sessions/{sid}", api(session)),
            Mount("/static", StaticNoStore(directory=STATIC), name="static"),
        ],
        exception_handlers={404: not_found, 405: not_allowed},
        lifespan=lifespan,
    )
    app.add_middleware(SecurityHeaders)
    app.state.service = svc
    return app


def _listen(bind: str) -> socket.socket:
    """Bind host:port ourselves, with IP_FREEBIND, so the app starts before the WireGuard address is up
    (as the digest and telemetry apps do)."""
    host, _, port = bind.rpartition(":")
    host = host.strip("[]") or "127.0.0.1"
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.setsockopt(socket.SOL_IP, getattr(socket, "IP_FREEBIND", 15), 1)
    except OSError:
        pass
    s.bind((host, int(port)))
    return s


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    server = uvicorn.Server(uvicorn.Config(
        create_app(settings), log_level="warning", access_log=False, proxy_headers=False, server_header=False,
        timeout_graceful_shutdown=3,
    ))  # fmt: skip
    server.run(sockets=[_listen(settings.bind)])


if __name__ == "__main__":
    main()
