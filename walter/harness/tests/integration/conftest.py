"""The whole prototype in one process (ARCHITECTURE.md, section 17, last row): the real app, engine and
toolbox, the real `spark_mcp` servers, and the demo's fake gateway and fake upstreams, joined by ASGI
transports instead of sockets. `demo/scenario.py` runs against it once per test session; the tests then
look at what it reported.

Nothing here opens a socket, and no test waits for wall-clock time: the app's clock is the real one plus an
offset that the scenario's `wait` and the engine's `sleep` move forward.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib.util
import json
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

HARNESS = Path(__file__).resolve().parents[2]
DEMO = HARNESS / "demo"
HOSTS = {"gateway": "127.0.0.1:47400", "upstreams": "127.0.0.1:47401", "app": "127.0.0.1:47500",
         "mcp-traces": "127.0.0.1:47510", "mcp-telemetry": "127.0.0.1:47511"}  # fmt: skip
CHAT_PATH = "/v1/chat/completions"
EDGE_SECRET = secrets.token_hex(32)  # made per session: no secret-shaped constant in the tree
MCP_TOKEN = secrets.token_hex(24)


def load_demo(name: str):
    """A file of demo/ as a module (the demo is a directory of scripts, not a package)."""
    key = f"harness_demo_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, DEMO / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


class Clock:
    """The real time plus an offset: waiting is done by moving the offset."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset

    async def wait(self, seconds: float) -> None:
        self.offset += max(0.0, seconds)
        await asyncio.sleep(0)


class _Body(httpx.AsyncByteStream):
    def __init__(self, queue: asyncio.Queue, gone: asyncio.Event, task: asyncio.Task):
        self.queue, self.gone, self.task = queue, gone, task

    async def __aiter__(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise httpx.ReadError("the app failed while streaming") from item
            yield item

    async def aclose(self) -> None:
        self.gone.set()  # the app sees http.disconnect, as it would when a client goes away
        if not self.task.done():
            await asyncio.wait({self.task}, timeout=2.0)
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class Asgi(httpx.AsyncBaseTransport):
    """An ASGI transport that streams. `httpx.ASGITransport` hands a response over only when the app has
    finished, which would turn every event stream and every model stream into one late block."""

    def __init__(self, app):
        self.app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = b"".join([part async for part in request.stream])
        # the fake gateway's `drop` switch is made on the wire, below the app: here this transport is the wire
        dropping = getattr(getattr(self.app, "state", None), "dropping", None)
        if dropping is not None and request.method == "POST" and request.url.path == CHAT_PATH and dropping():
            raise httpx.RemoteProtocolError("the server disconnected without sending a response", request=request)
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": request.method,
            "headers": [(k.lower(), v) for k, v in request.headers.raw], "scheme": request.url.scheme,
            "path": request.url.path, "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query, "server": (request.url.host, request.url.port),
            "client": ("127.0.0.1", 50000), "root_path": "",
        }  # fmt: skip
        queue: asyncio.Queue = asyncio.Queue()
        started: asyncio.Future = asyncio.get_running_loop().create_future()
        gone = asyncio.Event()
        delivered = False

        async def receive() -> dict:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start" and not started.done():
                started.set_result((message["status"], message.get("headers", [])))
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    await queue.put(message["body"])
                if not message.get("more_body", False):
                    await queue.put(None)

        async def run() -> None:
            try:
                await self.app(scope, receive, send)
            except Exception as exc:  # noqa: BLE001 - handed to whoever reads the response
                if not started.done():
                    started.set_exception(exc)
                else:
                    await queue.put(exc)
            finally:
                if not started.done():
                    started.set_exception(httpx.ReadError("the app sent no response"))
                await queue.put(None)

        task = asyncio.create_task(run())
        try:
            status, headers = await started
        except asyncio.CancelledError:  # the client gave up before any answer: the app sees a disconnect
            gone.set()
            task.cancel()
            raise
        return httpx.Response(status, headers=headers, stream=_Body(queue, gone, task), request=request)


class Router(httpx.AsyncBaseTransport):
    """What the network is in this process: host:port -> app. A host in `down` refuses connections."""

    def __init__(self) -> None:
        self.routes: dict[str, Asgi] = {}
        self.down: set[str] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        target = self.routes.get(host)
        if target is None or host in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        return await target.handle_async_request(request)


class World:
    """The demo in one process: the fakes, the real MCP servers and the real app on one in-process network.

    `async with World(tmp) as world:` starts everything; `world.demo` is the scenario's `Demo` over it.
    `restart_app()` closes the app and builds it again on the same state directory, as a restart of the
    demo's app process does. Nothing opens a socket; `world.clock.wait` is every wait."""

    def __init__(self, tmp: Path, *, seed_v1: bool = True, external_token: bool = False):
        self.tmp = tmp
        self.clock, self.router = Clock(), Router()
        self.seed_v1, self.external_token = seed_v1, external_token
        self.app = None
        self.restarts = 0
        self._app_lifespan = None
        self._stack = contextlib.AsyncExitStack()

    # --- the parts ---------------------------------------------------------------------------------------
    def client(self, name: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.router, base_url=f"http://{HOSTS[name]}", timeout=30.0, trust_env=False)

    def _config(self):
        import web_harness.config

        run_secrets, upstream = self.run_secrets, self.upstream
        return web_harness.config.load({
            "BIND": HOSTS["app"], "STATE_DIR": str(self.tmp / "state"), "SECRETS_DIR": str(self.tmp / "secrets"),
            "LITELLM_URL": f"http://{HOSTS['gateway']}/v1", "LITELLM_KEY_FILE": str(run_secrets / "litellm-key"),
            "FALLBACK_MODEL": "coder", "EDGE_AUTH_FILE": str(run_secrets / "edge-auth"),
            "MODEL_INDEX_FILE": str(self.index_file), "ADMIN_GROUP": "harness-admins",
            "DEV_IDENTITY": "demo:admin", "HARNESS_ENGINE": "native",
            "MCP_TRACES_URL": f"http://{HOSTS['mcp-traces']}/mcp", "MCP_TRACES_TOKEN_FILE": str(run_secrets / "mcp-traces.token"),
            "MCP_TELEMETRY_URL": f"http://{HOSTS['mcp-telemetry']}/mcp",
            "MCP_TELEMETRY_TOKEN_FILE": str(run_secrets / "mcp-telemetry.token"),
            "EXTERNAL_MCP": f"sectel={upstream}/sectel/mcp", "EXTERNAL_TOKEN_DIR": str(run_secrets),
            "EGRESS_PRIVATE_ALLOW": HOSTS["upstreams"], "METRICS_TOKEN_FILE": str(self.metrics_token_file),
        })  # fmt: skip

    async def start_app(self) -> None:
        import web_harness.engine
        import web_harness.main
        import web_harness.tools

        # create_app builds the real toolbox and the real engine itself; the two builders only get the
        # in-process network (and, the engine, a sleep that moves the clock) on the way.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(web_harness.tools, "build_toolbox",
                          functools.partial(web_harness.tools.build_toolbox, transport=self.router))  # fmt: skip
            patch.setattr(web_harness.engine, "build_engine",
                          functools.partial(web_harness.engine.build_engine, transport=self.router, sleep=self.clock.wait))  # fmt: skip
            self.app = web_harness.main.create_app(self._config(), clock=self.clock)
        self._app_lifespan = self.app.router.lifespan_context(self.app)
        await self._app_lifespan.__aenter__()
        self.router.routes[HOSTS["app"]] = Asgi(self.app)

    async def stop_app(self) -> None:
        if self._app_lifespan is not None:
            lifespan, self._app_lifespan = self._app_lifespan, None
            self.router.routes.pop(HOSTS["app"], None)
            await lifespan.__aexit__(None, None, None)

    async def restart_app(self) -> None:
        await self.stop_app()
        self.restarts += 1
        await self.start_app()

    async def stop_telemetry(self) -> None:
        self.router.down.add(HOSTS["mcp-telemetry"])

    async def start_telemetry(self) -> None:
        self.router.down.discard(HOSTS["mcp-telemetry"])

    @property
    def core(self):
        return self.app.state.core

    # --- start and stop ----------------------------------------------------------------------------------
    async def __aenter__(self) -> "World":
        self.scenario = load_demo("scenario")
        self.fake_gateway, self.fake_upstreams = load_demo("fake_gateway"), load_demo("fake_upstreams")
        import spark_mcp.telemetry
        import spark_mcp.traces

        tmp = self.tmp
        self.run_secrets = run_secrets = tmp / "run-secrets"
        for directory, mode in ((tmp / "state", 0o750), (tmp / "secrets", 0o700), (run_secrets, 0o700)):
            directory.mkdir(mode=mode)
        (run_secrets / "edge-auth").write_text(EDGE_SECRET + "\n", encoding="utf-8")
        (run_secrets / "litellm-key").write_text(self.fake_gateway.DEMO_KEY + "\n", encoding="utf-8")
        for name in ("mcp-traces", "mcp-telemetry"):
            (run_secrets / f"{name}.token").write_text(MCP_TOKEN + "\n", encoding="utf-8")
        self.metrics_token_file = run_secrets / "metrics.token"  # written by the step that reads /metrics
        self.external_token_file = run_secrets / "mcp-ext-sectel.token"  # absent: the connection is unconfigured
        if self.external_token:
            self.external_token_file.write_text(self.fake_upstreams.SECTEL_TOKEN + "\n", encoding="utf-8")
        self.upstream = upstream = f"http://{HOSTS['upstreams']}"
        # the demo's model index: the checked-in one with the demo's first-byte bound for coder-fast
        self.index_file = self.fake_gateway.write_demo_index(HARNESS / "model-index.toml", tmp / "model-index.toml")
        if self.seed_v1:
            load_demo("prepare").seed_v1(tmp / "state")  # the app's first start is a migration (A3.16)

        self.gateway_app = self.fake_gateway.create_app(self.index_file, clock=self.clock, sleep=self.clock.wait)
        apps = {
            "gateway": self.gateway_app,
            "upstreams": self.fake_upstreams.create_app(),
            "mcp-traces": spark_mcp.traces.create_app({
                "BIND": HOSTS["mcp-traces"], "CONSOLE_URL": f"{upstream}/console", "HARNESS_KEY_ALIAS": "web-harness",
                "TOKEN_FILE": str(run_secrets / "mcp-traces.token")}, transport=self.router),
            "mcp-telemetry": spark_mcp.telemetry.create_app({
                "BIND": HOSTS["mcp-telemetry"], "TELEMETRY_URL": f"{upstream}/telemetry", "PROM_URL": f"{upstream}/prom",
                "TOKEN_FILE": str(run_secrets / "mcp-telemetry.token")}, transport=self.router),
        }  # fmt: skip
        for name, target in apps.items():
            self.router.routes[HOSTS[name]] = Asgi(target)
            await self._stack.enter_async_context(target.router.lifespan_context(target))
        await self.start_app()
        self._stack.push_async_callback(self.stop_app)
        self.edge = await self._stack.enter_async_context(self.client("app"))
        self.gateway = await self._stack.enter_async_context(self.client("gateway"))
        services = {name: await self._stack.enter_async_context(self.client(name)) for name in ("mcp-traces", "mcp-telemetry")}
        self.demo = self.scenario.Demo(
            edge=self.edge, secret=EDGE_SECRET, upstream_url=upstream, gateway=self.gateway, services=services,
            secrets_dir=tmp / "secrets", stop_telemetry=self.stop_telemetry, start_telemetry=self.start_telemetry,
            wait=self.clock.wait, restart_app=self.restart_app, metrics_token_file=self.metrics_token_file,
            external_token_file=self.external_token_file,
        )  # fmt: skip
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()


async def _run(tmp: Path) -> dict:
    async with World(tmp) as world:
        built = {"engine": type(world.core.engine).__name__, "toolbox": type(world.core.toolbox).__name__}
        demo = world.demo
        began = time.monotonic()
        results = await world.scenario.run_steps(demo)
        seconds = time.monotonic() - began
        requests = list(world.gateway_app.state.requests)
        restarts, moved = world.restarts, world.clock.offset
    captures = {key[len("capture_"):]: {"events": value[0], "turn": value[1], **(value[2] if len(value) > 2 else {})}
                for key, value in demo.memo.items() if key.startswith("capture_")}  # fmt: skip
    return {"results": {r["n"]: r for r in results}, "captures": captures, "built": built, "seconds": seconds,
            "clock_moved": moved, "gateway_requests": requests, "tmp": tmp, "restarts": restarts}  # fmt: skip


@pytest.fixture(scope="session")
def demo_run(tmp_path_factory):
    """The scenario, run once: {"results": {n: {...}}, "captures": {...}, "built", "gateway_requests", ...}."""
    return asyncio.run(_run(tmp_path_factory.mktemp("harness")))


@pytest.fixture(scope="session")
def demo_world():
    """The class `World`: `async with demo_world(tmp_path) as world:` is a fresh demo in this process, for a
    test that needs its own (`world.demo` is the scenario's Demo, `world.core` the app's core)."""
    return World


@pytest.fixture(scope="session")
def demo_module():
    return load_demo


@pytest.fixture(scope="session")
def asgi_transport():
    return Asgi


COMPARE_MJS = """
import { readFileSync } from "node:fs";
import { reduce } from "./js/reduce.js";

const { events, turn } = JSON.parse(readFileSync(process.argv[2], "utf8"));
const built = events.reduce((t, e) => reduce(t, e), null);
// times, and the state of an attachment, which is filled when a stored turn is read: outside the equality (7.4)
const SKIP = new Set(["started", "ended"]);
const ATTACHMENT = /^turn\\.user\\.attachments\\[\\d+\\]$/;
const diffs = [];
function compare(a, b, path) {
  if (diffs.length > 20) return;
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) diffs.push(`${path}: ${a.length} items from the stream, ${b.length} stored`);
    for (let i = 0; i < Math.min(a.length, b.length); i++) compare(a[i], b[i], `${path}[${i}]`);
  } else if (a && b && typeof a === "object" && typeof b === "object" && !Array.isArray(a) && !Array.isArray(b)) {
    for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) {
      if (path === "turn" && SKIP.has(k)) continue;
      if (k === "state" && ATTACHMENT.test(path)) continue;
      if (!(k in a)) diffs.push(`${path}.${k}: only stored`);
      else if (!(k in b)) diffs.push(`${path}.${k}: only from the stream`);
      else compare(a[k], b[k], `${path}.${k}`);
    }
  } else if (a !== b) {
    diffs.push(`${path}: ${JSON.stringify(a)} from the stream, ${JSON.stringify(b)} stored`);
  }
}
compare(built, turn, "turn");
if (diffs.length) { console.log(diffs.join("\\n")); process.exit(1); }
console.log(`equal: ${events.length} events, ${built.runs.length} runs, ${built.swarms.length} swarms, ` +
            `${built.user.attachments.length} attachments`);
"""

GRAPH_MJS = """
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { newGraph, reduceGraph } from "./js/graph.js";

// the graph the map draws while a turn runs, and the one it draws for the stored turn from its journal
const { events, trace } = JSON.parse(readFileSync(process.argv[2], "utf8"));
const final = (list) => list.reduce((g, e) => reduceGraph(g, e), newGraph());
const live = final(events), stored = final(trace);
try {
  assert.deepEqual(stored.order, live.order, "the order of the nodes");
  assert.deepEqual(stored.nodes, live.nodes, "the nodes, with their states");
  assert.deepEqual(stored.edges, live.edges, "the edges");
  assert.deepEqual(stored.swarms, live.swarms, "the swarms");
} catch (error) {
  console.log(String(error.message).slice(0, 3000));
  process.exit(1);
}
const states = live.order.map((id) => live.nodes[id].state);
console.log(JSON.stringify({ nodes: live.order.length, edges: live.edges.length, kinds: live.edges.map((e) => e.kind),
                             swarms: Object.keys(live.swarms).length, states }));
"""


@pytest.fixture(scope="session")
def node_compare(tmp_path_factory):
    """compare(script, name, data) -> (exit status, output): one of the two node scripts over a captured turn,
    against a copy of the page's scripts. None when there is no `node`.

    `reducer`: `reduce.js` over the turn's wire events against the Turn that `GET /conversations/{cid}`
    returned for it. `graph`: `graph.js` over the live stream against `graph.js` over `GET .../trace`."""
    node = shutil.which("node")
    if node is None:
        return None
    work = tmp_path_factory.mktemp("node")
    shutil.copytree(HARNESS / "web" / "app" / "static" / "js", work / "js")
    (work / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
    (work / "reducer.mjs").write_text(COMPARE_MJS, encoding="utf-8")
    (work / "graph.mjs").write_text(GRAPH_MJS, encoding="utf-8")

    def compare(script: str, name: str, data: dict) -> tuple[int, str]:
        file = work / f"{script}-{name}.json"
        file.write_text(json.dumps(data), encoding="utf-8")
        done = subprocess.run([node, str(work / f"{script}.mjs"), str(file)], capture_output=True, text=True, timeout=60)
        return done.returncode, (done.stdout + done.stderr).strip()

    return compare


@pytest.fixture(scope="session")
def reducer_diff(node_compare):
    """compare(name, capture) -> (exit status, output), or None without `node`: the reducer comparison."""
    if node_compare is None:
        return None
    return lambda name, capture: node_compare("reducer", name, capture)
