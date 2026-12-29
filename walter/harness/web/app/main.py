"""The app factory of the web harness, the guard in front of every route, and the entry point.

`python -m web_harness.main` runs uvicorn on BIND with one worker and `proxy_headers=False`. Turn state,
the event fan-out and pending approvals live in this one process.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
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
from .contracts import DOWNLOAD_CSP, VERSION, HarnessError
from .hub import Hub
from .identity import edge_ok, identify
from .settings_schema import Settings
from .store import Store, read_user_salt
from .turns import NoFiles, NoMetrics, TurnManager

log = logging.getLogger("web_harness")
access_log = logging.getLogger("web_harness.access")

STATIC_DIR = Path(__file__).with_name("static")
STATE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
OPEN_PATHS = ("/healthz",)
# Outside the two checks of section 5: each has a bearer token of its own, which is not the edge secret,
# and the edge proxies neither (7.8). Nothing else is exempt.
TOKEN_PATHS = ("/metrics", "/readyz")
DEV_LOGIN_PATH = "/dev/login"
CSP_HEADER = b"content-security-policy"
JOURNAL_PRUNE_S = 86_400.0
PRICES_READ_S = 600.0  # 9.8; three missed reads in a row are what /readyz calls a gateway error (7.8)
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
        if path in OPEN_PATHS or path in TOKEN_PATHS or (core.dev and path == DEV_LOGIN_PATH):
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
            # one content-type rule for every state-changing request, uploads included (7.7): no exception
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
                sent = message.get("headers", [])
                # A route's own CSP is kept only when it is exactly the download policy, which is stricter
                # than the page's (7.7); anything else a route sets is replaced by the global one.
                download = any(h[0].lower() == CSP_HEADER and h[1] == DOWNLOAD_CSP.encode() for h in sent)
                headers = [h for h in sent if h[0].lower() not in self._names]
                if not any(h[0].lower() == b"cache-control" for h in headers):
                    headers.append((b"cache-control", DEFAULT_CACHE.encode()))
                extra = [(k, DOWNLOAD_CSP.encode() if download and k == CSP_HEADER else v) for k, v in self._raw]
                message["headers"] = headers + extra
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
            # not the health probe, and not a scrape that was answered (every few seconds, and the same)
            if scope["path"] not in OPEN_PATHS and not (scope["path"] in TOKEN_PATHS and status == 200):
                shown = scope["path"].encode("unicode_escape").decode("ascii")  # one line, whatever the path decodes to
                access_log.info("%s %s %s %dms", scope["method"], shown, status, int((time.monotonic() - started) * 1000))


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


def _optional(name: str):
    return api.optional_module(name)


def _accepts(fn: Callable, name: str) -> bool:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _routing(engine: Any) -> dict:
    """`Engine.routing()` (9.10), or an empty object for an engine that has none. No I/O."""
    method = getattr(engine, "routing", None)
    if method is None:
        return {}
    try:
        view = method()
    except Exception as exc:  # noqa: BLE001 - a scrape or a start never fails on the routing view
        log.error("the engine's routing view raised %s", type(exc).__name__)
        return {}
    return view if isinstance(view, dict) else {}


def gauge_source(hub: Hub, turns: TurnManager, engine: Any) -> Callable[[], dict[str, list[tuple[dict, float]]]]:
    """What the metrics registry reads at scrape time (9.13): the core's own gauges and those of the
    engine's routing view. Label values are model ids of the index and fixed words, nothing else."""

    def read() -> dict[str, list[tuple[dict, float]]]:
        states = hub.states()
        running = [s for s in states if not s.done]
        roles = {"root": 0, "worker": 0}
        for state in running:
            for run_id in state.open_runs:
                roles[state.run_roles.get(run_id, "worker")] += 1
        out: dict[str, list[tuple[dict, float]]] = {
            "turns_running": [({}, float(len(running)))],
            "runs_running": [({"role": role}, float(count)) for role, count in roles.items()],
            "hub_turns_in_memory": [({}, float(len(states)))],
            "sse_clients": [({}, float(hub.subscribers))],
        }
        view = _routing(engine)
        models = [m for m in view.get("models") or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]
        for name in ("model_up", "model_held", "model_slots_in_use", "model_queue_depth", "model_runs",
                     "model_breaker_transitions_total"):  # fmt: skip
            out[name] = []
        for model in models:
            label = {"model": model["id"]}
            health = model.get("health") if isinstance(model.get("health"), dict) else {}
            queue = model.get("queue") if isinstance(model.get("queue"), dict) else {}
            out["model_up"].append((label, 1.0 if health.get("state") == "up" else 0.0))
            out["model_held"].append((label, 1.0 if health.get("hold") else 0.0))
            out["model_slots_in_use"].append((label, float(queue.get("in_flight") or 0)))
            out["model_queue_depth"].append((label, float(queue.get("queued") or 0)))
            out["model_runs"].append((label, float(queue.get("runs") or 0)))
            transitions = health.get("transitions") if isinstance(health.get("transitions"), dict) else {}
            for to in ("up", "down", "probing"):
                out["model_breaker_transitions_total"].append(({**label, "to": to}, float(transitions.get(to) or 0)))
        gateway = view.get("gateway") if isinstance(view.get("gateway"), dict) else None
        if gateway is not None:
            out["gateway_in_flight"] = [({}, float(gateway.get("in_flight") or 0))]
            out["gateway_unreachable"] = [({}, 1.0 if gateway.get("unreachable") else 0.0)]
        return out

    return read


def create_app(config: "Config | None" = None, *, engine: Any = None, toolbox: Any = None,
               clock: Callable[[], float] = time.time) -> Starlette:  # fmt: skip
    """The app. Its parts are built in the order of section 16.3: the store; the file store (the engine
    needs its port); the toolbox; the engine; the metrics registry, whose label sets are the engine's
    models and task types; the journal; the hub, with the registry among its observers. The modules of
    the file store and of the instrumentation are imported here, and stood in for while they are absent."""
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

    files_module = _optional("files")
    files: Any = NoFiles()
    if files_module is not None:
        files = files_module.FileStore(store, settings=settings, clock=clock, audit=audit)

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

            engine = DevEngine(config.dev_delay_s, settings=settings, clock=clock)
        else:
            from .engine import build_engine

            key = config_module.read_token(config.litellm_key_file)
            if not key:
                log.warning("LITELLM_KEY_FILE: %s is missing or empty; model calls will fail", config.litellm_key_file)
            # `files` is an argument of the version 2 build_engine (16.3); the engine of version 1, which
            # stays in place until its own wave, does not take it.
            more = {"files": files.port} if _accepts(build_engine, "files") else {}
            if _accepts(build_engine, "log_source_dir"):
                more["log_source_dir"] = config.log_source_dir
            engine = build_engine(
                litellm_url=config.litellm_url, litellm_key=key, fallback_model=config.fallback_model,
                model_index_file=config.model_index_file, user_salt=user_salt, toolbox=toolbox, settings=settings,
                clock=clock, **more,
            )  # fmt: skip

    metrics: Any = NoMetrics()
    metrics_module = _optional("metrics")
    if metrics_module is not None:
        view = _routing(engine)
        metrics = metrics_module.Metrics(
            version=VERSION,
            models=[m["id"] for m in view.get("models") or [] if isinstance(m, dict) and isinstance(m.get("id"), str)],
            task_types=[t["type"] for t in view.get("tasks") or [] if isinstance(t, dict) and isinstance(t.get("type"), str)],
        )  # fmt: skip
    journal: Any = None
    journal_module = _optional("journal")
    if journal_module is not None:
        journal = journal_module.Journal(store, settings=settings, clock=clock, metrics=metrics)

    hub = Hub(store, clock, observers=[metrics.on_event])
    turns = TurnManager(store=store, hub=hub, engine=engine, settings=settings, clock=clock, files=files,
                        metrics=metrics)  # fmt: skip
    metrics.gauges(gauge_source(hub, turns, engine))
    core = api.Core(
        config=config, edge_secret=edge_secret, store=store, settings=settings, hub=hub, turns=turns,
        engine=engine, toolbox=toolbox, clock=clock, static_dir=STATIC_DIR, dev=dev, user_salt=user_salt,
        files=files, metrics=metrics, journal=journal,
    )  # fmt: skip

    async def prune_journal() -> None:
        """Retention (9.13): at start and once a day."""
        while True:
            try:
                await journal.prune()
            except Exception as exc:  # noqa: BLE001 - retention never takes the server down
                log.error("pruning the journal raised %s", type(exc).__name__)
            await asyncio.sleep(JOURNAL_PRUNE_S)

    async def read_prices() -> None:
        """The gateway's prices, at start and every ten minutes (9.8), whether or not anybody uses the
        app: their age says whether the gateway answers, not whether somebody asked. The catalogue is what
        reads them; the engine asks the gateway only when its own list is old enough."""
        while True:
            try:
                await engine.catalogue()
            except Exception as exc:  # noqa: BLE001 - a gateway that is away never takes the server down
                log.error("reading the prices raised %s", type(exc).__name__)
            await asyncio.sleep(PRICES_READ_S)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        chores = [asyncio.create_task(read_prices(), name="price-read")]
        if journal is not None:
            chores.append(asyncio.create_task(prune_journal(), name="journal-prune"))
        try:
            yield
        finally:
            for chore in chores:
                chore.cancel()
            await asyncio.wait(chores)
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
