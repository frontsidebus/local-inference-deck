"""The app factory of the web harness, the guard in front of every route, and the entry point.

`python -m web_harness.main` runs uvicorn on BIND with one worker and `proxy_headers=False`. Turn state,
the event fan-out and pending approvals live in this one process.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import time
from pathlib import Path
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import api, api_admin
from . import config as config_module
from .config import Config
from .contracts import HarnessError
from .hub import Hub
from .identity import edge_ok, identify
from .settings_schema import Settings
from .store import Store, read_user_salt
from .turns import TurnManager

log = logging.getLogger("web_harness")
access_log = logging.getLogger("web_harness.access")

STATIC_DIR = Path(__file__).with_name("static")
STATE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
OPEN_PATHS = ("/healthz",)
DEV_LOGIN_PATH = "/dev/login"
SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}
DEFAULT_CACHE = "no-store"
BUILTIN_NAMES = {"traces": "Traces", "telemetry": "Telemetry"}


class Guard:
    """In front of every route: the security headers, the edge secret, the identity, and the checks on
    state-changing requests (section 5). It also writes the access log, without query strings."""

    def __init__(self, app: ASGIApp, core: api.Core):
        self.app = app
        self.core = core
        self._raw = [(k.lower().encode(), v.encode()) for k, v in SEC_HEADERS.items()]
        self._names = {k for k, _ in self._raw}

    def _refuse(self, scope: Scope) -> Response | None:
        core, path = self.core, scope["path"]
        if path in OPEN_PATHS or (core.dev and path == DEV_LOGIN_PATH):
            return None
        headers = Headers(scope=scope)
        if not edge_ok(headers, core.edge_secret, dev=core.dev):
            return api.error_response("no_edge_auth", "not authorised")
        try:
            ident = identify(headers, core.config)
        except HarnessError as exc:
            return api.error_response(exc.code, exc.message, exc.status)
        if ident is None and path.startswith("/api/"):
            return api.error_response("no_identity", "the request names no user")
        if scope["method"] in STATE_METHODS:
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return api.error_response("bad_content_type", "Content-Type must be application/json")
            if headers.get("sec-fetch-site", "same-origin").strip().lower() not in ("same-origin", "none"):
                return api.error_response("cross_site", "cross-site requests are not accepted")
        scope[api.IDENTITY_KEY] = ident
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        status = 0

        async def wrapped(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [h for h in message.get("headers", []) if h[0].lower() not in self._names]
                if not any(h[0].lower() == b"cache-control" for h in headers):
                    headers.append((b"cache-control", DEFAULT_CACHE.encode()))
                message["headers"] = headers + self._raw
            await send(message)

        try:
            refusal = self._refuse(scope)
            if refusal is not None:
                await refusal(scope, receive, wrapped)
            else:
                await self.app(scope, receive, wrapped)
        except Exception as exc:  # noqa: BLE001 - a fixed answer, never a traceback
            log.exception("unexpected %s on %s %s", type(exc).__name__, scope["method"], scope["path"])
            if status == 0:
                await api.error_response("internal", api.INTERNAL_MESSAGE)(scope, receive, wrapped)
        finally:
            if scope["path"] not in OPEN_PATHS:
                access_log.info(
                    "%s %s %s %dms", scope["method"], scope["path"], status, int((time.monotonic() - started) * 1000)
                )


def builtin_servers(config: Config) -> list[dict]:
    """The first-party servers of the deployment, for `build_toolbox`. A server without its URL is absent;
    one without a token is listed with token "" and shows as unconfigured."""
    out: list[dict] = []
    for slug, url, token_file in (
        ("traces", config.mcp_traces_url, config.mcp_traces_token_file),
        ("telemetry", config.mcp_telemetry_url, config.mcp_telemetry_token_file),
    ):
        if url:
            out.append({"slug": slug, "name": BUILTIN_NAMES[slug], "url": url,
                        "token": config_module.read_token(token_file), "kind": "builtin"})  # fmt: skip
    for slug, url in sorted(config.external_mcp.items()):
        token = config_module.read_token(config.external_token_dir / f"mcp-ext-{slug}.token")
        out.append({"slug": f"ext-{slug}", "name": f"External: {slug}", "url": url, "token": token, "kind": "external"})
    return out


def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    headers = dict(exc.headers) if exc.headers else None
    if exc.status_code == 404:
        return api.error_response("not_found", "not found", 404, headers)
    if exc.status_code == 405:
        return api.error_response("bad_request", "method not allowed", 405, headers)
    return api.error_response("bad_request" if exc.status_code < 500 else "internal", "request refused", exc.status_code, headers)


def create_app(config: "Config | None" = None, *, engine: Any = None, toolbox: Any = None,
               clock: Callable[[], float] = time.time) -> Starlette:  # fmt: skip
    config = config or config_module.load(os.environ)
    config_module.check(config)
    edge_secret = config_module.read_edge_secret(config)
    dev = config.dev_identity is not None

    store = Store(config.state_dir)
    recovered = store.recover(clock())
    if recovered:
        log.warning("%d turn(s) of a previous process marked interrupted", recovered)
    user_salt = read_user_salt(config.state_dir)
    # with an instance of its own the deployment searches unless an admin says otherwise (11.5)
    settings = Settings(store, clock, {"search.provider": "searxng"} if config.searxng_url else None)

    def audit(actor: str, action: str, detail: dict) -> None:
        store.audit(actor, action, detail, clock())

    if toolbox is None:
        try:
            from .tools import build_toolbox
        except ImportError:
            if config.engine != "dev":
                raise
            from .devengine import DevToolbox

            log.warning("the tools package cannot be imported: running with the empty development toolbox")
            toolbox = DevToolbox()
        else:
            toolbox = build_toolbox(
                state_dir=config.state_dir, secrets_dir=config.secrets_dir, builtin=builtin_servers(config),
                egress_private_allow=config.egress_private_allow, settings=settings, audit=audit, clock=clock,
                searxng_url=config.searxng_url or "",
            )  # fmt: skip
    if engine is None:
        if config.engine == "dev":
            from .devengine import DevEngine

            engine = DevEngine(config.dev_delay_s)
        else:
            from .engine import build_engine

            key = config_module.read_token(config.litellm_key_file)
            if not key:
                log.warning("LITELLM_KEY_FILE: %s is missing or empty; model calls will fail", config.litellm_key_file)
            engine = build_engine(
                litellm_url=config.litellm_url, litellm_key=key, fallback_model=config.fallback_model,
                model_index_file=config.model_index_file, user_salt=user_salt, toolbox=toolbox, settings=settings,
                clock=clock,
            )  # fmt: skip

    hub = Hub(store, clock)
    turns = TurnManager(store=store, hub=hub, engine=engine, settings=settings, clock=clock)
    core = api.Core(
        config=config, edge_secret=edge_secret, store=store, settings=settings, hub=hub, turns=turns,
        engine=engine, toolbox=toolbox, clock=clock, static_dir=STATIC_DIR, dev=dev, user_salt=user_salt,
    )  # fmt: skip

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        try:
            yield
        finally:
            await turns.shutdown()
            hub.close()
            for part in (engine, toolbox):
                try:
                    await part.aclose()
                except Exception as exc:  # noqa: BLE001 - shutdown goes on
                    log.warning("closing %s failed: %s", type(part).__name__, type(exc).__name__)
            store.close()

    app = Starlette(
        routes=api.routes(core) + api_admin.routes(core),
        exception_handlers={HTTPException: _http_error},
        lifespan=lifespan,
    )
    app.add_middleware(Guard, core=core)
    app.state.core = core
    return app


def _listen(bind: str) -> socket.socket:
    """Bind host:port ourselves, with IP_FREEBIND, so the app starts before the WireGuard address is up
    (as the traces console does)."""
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
    import uvicorn

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = config_module.load(os.environ)
    # One worker. uvicorn's own access log would record query strings (the dev login token): the guard
    # writes the access log instead, with the path only.
    server = uvicorn.Server(uvicorn.Config(
        create_app(config), log_level="warning", access_log=False, proxy_headers=False, server_header=False,
        workers=1, timeout_graceful_shutdown=3,
    ))  # fmt: skip
    server.run(sockets=[_listen(config.bind)])


if __name__ == "__main__":
    main()
