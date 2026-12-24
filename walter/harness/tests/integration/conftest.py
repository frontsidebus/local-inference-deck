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
        status, headers = await started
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


async def _run(tmp: Path) -> dict:
    scenario = load_demo("scenario")
    fake_gateway, fake_upstreams = load_demo("fake_gateway"), load_demo("fake_upstreams")
    import spark_mcp.telemetry
    import spark_mcp.traces
    import web_harness.config
    import web_harness.engine
    import web_harness.main
    import web_harness.tools

    run_secrets = tmp / "run-secrets"
    for directory, mode in ((tmp / "state", 0o750), (tmp / "secrets", 0o700), (run_secrets, 0o700)):
        directory.mkdir(mode=mode)
    (run_secrets / "edge-auth").write_text(EDGE_SECRET + "\n", encoding="utf-8")
    (run_secrets / "litellm-key").write_text(fake_gateway.DEMO_KEY + "\n", encoding="utf-8")
    for name in ("mcp-traces", "mcp-telemetry"):
        (run_secrets / f"{name}.token").write_text(MCP_TOKEN + "\n", encoding="utf-8")
    upstream = f"http://{HOSTS['upstreams']}"

    clock, router = Clock(), Router()
    gateway_app = fake_gateway.create_app(HARNESS / "model-index.toml")
    apps = {
        "gateway": gateway_app,
        "upstreams": fake_upstreams.create_app(),
        "mcp-traces": spark_mcp.traces.create_app({
            "BIND": HOSTS["mcp-traces"], "CONSOLE_URL": f"{upstream}/console", "HARNESS_KEY_ALIAS": "web-harness",
            "TOKEN_FILE": str(run_secrets / "mcp-traces.token")}, transport=router),
        "mcp-telemetry": spark_mcp.telemetry.create_app({
            "BIND": HOSTS["mcp-telemetry"], "TELEMETRY_URL": f"{upstream}/telemetry", "PROM_URL": f"{upstream}/prom",
            "TOKEN_FILE": str(run_secrets / "mcp-telemetry.token")}, transport=router),
    }  # fmt: skip
    config = web_harness.config.load({
        "BIND": HOSTS["app"], "STATE_DIR": str(tmp / "state"), "SECRETS_DIR": str(tmp / "secrets"),
        "LITELLM_URL": f"http://{HOSTS['gateway']}/v1", "LITELLM_KEY_FILE": str(run_secrets / "litellm-key"),
        "FALLBACK_MODEL": "coder", "EDGE_AUTH_FILE": str(run_secrets / "edge-auth"),
        "MODEL_INDEX_FILE": str(HARNESS / "model-index.toml"), "ADMIN_GROUP": "harness-admins",
        "DEV_IDENTITY": "demo:admin", "HARNESS_ENGINE": "native",
        "MCP_TRACES_URL": f"http://{HOSTS['mcp-traces']}/mcp", "MCP_TRACES_TOKEN_FILE": str(run_secrets / "mcp-traces.token"),
        "MCP_TELEMETRY_URL": f"http://{HOSTS['mcp-telemetry']}/mcp",
        "MCP_TELEMETRY_TOKEN_FILE": str(run_secrets / "mcp-telemetry.token"),
        "EXTERNAL_MCP": "sectel=https://sectel.example.net/mcp", "EXTERNAL_TOKEN_DIR": str(run_secrets),
        "EGRESS_PRIVATE_ALLOW": HOSTS["upstreams"],
    })  # fmt: skip

    # create_app builds the real toolbox and the real engine itself; the two builders only get the
    # in-process network (and, the engine, a sleep that moves the clock) on the way.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_harness.tools, "build_toolbox",
                      functools.partial(web_harness.tools.build_toolbox, transport=router))  # fmt: skip
        patch.setattr(web_harness.engine, "build_engine",
                      functools.partial(web_harness.engine.build_engine, transport=router, sleep=clock.wait))  # fmt: skip
        app = web_harness.main.create_app(config, clock=clock)
    apps["app"] = app
    for name, target in apps.items():
        router.routes[HOSTS[name]] = Asgi(target)
    core = app.state.core
    built = {"engine": type(core.engine).__name__, "toolbox": type(core.toolbox).__name__}

    def client(name: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=router, base_url=f"http://{HOSTS[name]}", timeout=30.0, trust_env=False)

    async def stop_telemetry() -> None:
        router.down.add(HOSTS["mcp-telemetry"])

    async def start_telemetry() -> None:
        router.down.discard(HOSTS["mcp-telemetry"])

    async with contextlib.AsyncExitStack() as stack:
        for target in apps.values():
            await stack.enter_async_context(target.router.lifespan_context(target))
        edge = await stack.enter_async_context(client("app"))
        gateway = await stack.enter_async_context(client("gateway"))
        services = {name: await stack.enter_async_context(client(name)) for name in ("mcp-traces", "mcp-telemetry")}
        demo = scenario.Demo(
            edge=edge, secret=EDGE_SECRET, upstream_url=upstream, gateway=gateway, services=services,
            secrets_dir=tmp / "secrets", stop_telemetry=stop_telemetry, start_telemetry=start_telemetry,
            wait=clock.wait,
        )  # fmt: skip
        began = time.monotonic()
        results = await scenario.run_steps(demo)
        seconds = time.monotonic() - began
        requests = list(gateway_app.state.requests)
    captures = {key[len("capture_"):]: {"events": value[0], "turn": value[1]}
                for key, value in demo.memo.items() if key.startswith("capture_")}  # fmt: skip
    return {"results": {r["n"]: r for r in results}, "captures": captures, "built": built, "seconds": seconds,
            "clock_moved": clock.offset, "gateway_requests": requests, "tmp": tmp}  # fmt: skip


@pytest.fixture(scope="session")
def demo_run(tmp_path_factory):
    """The scenario, run once: {"results": {n: {...}}, "captures": {...}, "built", "gateway_requests", ...}."""
    return asyncio.run(_run(tmp_path_factory.mktemp("harness")))


@pytest.fixture(scope="session")
def demo_module():
    return load_demo


@pytest.fixture(scope="session")
def asgi_transport():
    return Asgi


COMPARE_MJS = """
import { readFileSync } from "node:fs";
import { reduce } from "./reduce.js";

const { events, turn } = JSON.parse(readFileSync(process.argv[2], "utf8"));
const built = events.reduce((t, e) => reduce(t, e), null);
const SKIP = new Set(["started", "ended"]);  // times: the store's and the stream's differ by design
const diffs = [];
function compare(a, b, path) {
  if (diffs.length > 20) return;
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) diffs.push(`${path}: ${a.length} items from the stream, ${b.length} stored`);
    for (let i = 0; i < Math.min(a.length, b.length); i++) compare(a[i], b[i], `${path}[${i}]`);
  } else if (a && b && typeof a === "object" && typeof b === "object" && !Array.isArray(a) && !Array.isArray(b)) {
    for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) {
      if (path === "turn" && SKIP.has(k)) continue;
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
console.log(`equal: ${events.length} events, ${built.runs.length} runs`);
"""


@pytest.fixture(scope="session")
def reducer_diff(tmp_path_factory):
    """compare(capture) -> (exit status, output): `reduce.js` over a turn's captured wire events against the
    Turn that `GET /conversations/{cid}` returned for it. None when there is no `node`."""
    node = shutil.which("node")
    if node is None:
        return None
    work = tmp_path_factory.mktemp("reducer")
    shutil.copy(HARNESS / "web" / "app" / "static" / "js" / "reduce.js", work / "reduce.js")
    (work / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
    (work / "compare.mjs").write_text(COMPARE_MJS, encoding="utf-8")

    def compare(name: str, capture: dict) -> tuple[int, str]:
        data = work / f"{name}.json"
        data.write_text(json.dumps(capture), encoding="utf-8")
        done = subprocess.run([node, str(work / "compare.mjs"), str(data)], capture_output=True, text=True, timeout=60)
        return done.returncode, (done.stdout + done.stderr).strip()

    return compare
