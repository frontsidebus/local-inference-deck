"""Fixtures of the core's tests: the app over a temp state directory, with a scripted engine, a fake
toolbox and an injected clock. Nothing here touches a network."""

import asyncio
import json
import string
import threading
import time

import pytest
from starlette.testclient import TestClient

EDGE_SECRET = "test-edge-secret-" + string.digits + string.ascii_lowercase[:10]  # a made-up value, 37 characters
T0 = 1_800_000_000.0

# every route of section 7 but /healthz: (method, path template)
ROUTES = [
    ("GET", "/"),
    ("GET", "/static/js/main.js"),
    ("GET", "/api/v1/me"),
    ("GET", "/api/v1/catalogue"),
    ("GET", "/api/v1/conversations"),
    ("POST", "/api/v1/conversations"),
    ("GET", "/api/v1/conversations/{cid}"),
    ("PATCH", "/api/v1/conversations/{cid}"),
    ("DELETE", "/api/v1/conversations/{cid}"),
    ("POST", "/api/v1/conversations/{cid}/turns"),
    ("GET", "/api/v1/turns/{tid}"),
    ("GET", "/api/v1/turns/{tid}/events"),
    ("POST", "/api/v1/turns/{tid}/stop"),
    ("POST", "/api/v1/turns/{tid}/approvals/{aid}"),
    ("GET", "/api/v1/tool-calls/{kid}"),
    ("GET", "/api/v1/admin/settings"),
    ("PUT", "/api/v1/admin/settings"),
    ("GET", "/api/v1/admin/mcp/servers"),
    ("POST", "/api/v1/admin/mcp/servers"),
    ("PATCH", "/api/v1/admin/mcp/servers/docs"),
    ("DELETE", "/api/v1/admin/mcp/servers/docs"),
    ("POST", "/api/v1/admin/mcp/servers/docs/refresh"),
    ("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search"),
    ("PUT", "/api/v1/admin/search/secret"),
    ("POST", "/api/v1/admin/search/test"),
    ("GET", "/api/v1/admin/model-index"),
    ("GET", "/api/v1/admin/audit"),
]
IDS = {"cid": "c_00000000000000aa", "tid": "t_00000000000000aa", "aid": "a_00000000000000aa", "kid": "k_00000000000000aa"}


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_engine_class():
    from web_harness.devengine import DevEngine

    class ScriptedEngine(DevEngine):
        """Replays the golden transcripts. A test can hold a turn at an event, make it raise, make
        check_turn refuse, and read the requests the core built."""

        def __init__(self):
            super().__init__(0.0)
            self.gate = threading.Event()
            self.gate.set()
            self.hold_at: str | None = None  # an event type; None holds before every event
            self.crash_at: str | None = None
            self.refuse = None
            self.checked: list[dict] = []
            self.requests: list[dict] = []

        def set_cost(self, cost_usd: float) -> None:
            for events in self._transcripts.values():
                events[-1]["cost_usd"] = cost_usd

        def check_turn(self, request: dict) -> None:
            self.checked.append(request)
            if self.refuse is not None:
                raise self.refuse

        async def run_turn(self, request, emit, control):
            self.requests.append(request)
            return await super().run_turn(request, emit, control)

        async def _pause(self, index, event, control) -> None:
            if self.crash_at == event["type"]:
                raise RuntimeError("scripted crash")
            if self.hold_at is None or self.hold_at == event["type"]:
                while not self.gate.is_set() and not control.cancelled.is_set():
                    await asyncio.sleep(0.005)
            await asyncio.sleep(0)

    return ScriptedEngine


def make_toolbox_class():
    from web_harness.contracts import ToolAdminError
    from web_harness.devengine import DevToolbox

    class FakeToolbox(DevToolbox):
        """Knows one onboarded server, `docs`, and records what the admin routes pass to it."""

        def __init__(self):
            self.calls: list[tuple] = []
            self.server = {
                "slug": "docs", "name": "Docs search", "kind": "onboarded", "url": "https://mcp.example.com/mcp",
                "auth_header": "Authorization", "has_secret": True, "enabled": True, "state": "ok", "detail": None,
                "era": "modern", "data_class": "external", "last_checked": 0.0, "tools": [],
            }  # fmt: skip

        def known_server(self, slug: str) -> bool:
            return slug == "docs"

        def web_status(self) -> dict:
            return {"provider": "searxng", "fetch": True}

        async def status(self) -> list[dict]:
            return [
                {"slug": "telemetry", "name": "Telemetry", "kind": "builtin", "state": "ok", "tools": 3,
                 "detail": "last checked at https://internal.example.com/mcp", "url": "https://internal.example.com/mcp"},
                {"slug": "docs", "name": "Docs search", "kind": "onboarded", "state": "ok", "tools": 1, "detail": None,
                 "url": "https://mcp.example.com/mcp"},
                {"slug": "old", "name": "Old", "kind": "onboarded", "state": "disabled", "tools": 0, "detail": None},
            ]  # fmt: skip

        async def servers(self) -> list[dict]:
            return [dict(self.server)]

        async def add_server(self, spec: dict, actor: str) -> dict:
            self.calls.append(("add_server", spec, actor))
            if spec["url"].startswith("https://private."):
                raise ToolAdminError("url_not_allowed", "the address is not public")
            if spec.get("auth") and spec["auth"]["header"] == "Cookie":
                raise ToolAdminError("bad_header", "this header may not be used")
            return dict(self.server)

        async def update_server(self, slug: str, patch: dict, actor: str) -> dict:
            self.calls.append(("update_server", slug, patch, actor))
            return dict(self.server)

        async def remove_server(self, slug: str, actor: str) -> None:
            self.calls.append(("remove_server", slug, actor))
            if slug != "docs":
                raise ToolAdminError("builtin_server", "a built-in server cannot be removed")

        async def refresh_server(self, slug: str, actor: str) -> dict:
            self.calls.append(("refresh_server", slug, actor))
            return dict(self.server)

        async def set_tool(self, slug: str, tool: str, patch: dict, actor: str) -> dict:
            self.calls.append(("set_tool", slug, tool, patch, actor))
            if patch.get("enabled") and tool == "one-too-many":
                raise ToolAdminError("too_many_tools", "at most 30 tools of one server may be enabled")
            return {"name": tool, "exposed_as": f"{slug}__{tool}", "enabled": bool(patch.get("enabled")),
                    "policy": patch.get("policy", "ask"), "status": "ok"}  # fmt: skip

        def set_search_secret(self, provider: str, key: str, actor: str) -> dict:
            self.calls.append(("set_search_secret", provider, key, actor))
            return {"provider": provider, "has_secret": True, "key": key}  # a careless toolbox: the route must not pass it on

        async def test_search(self, query: str) -> dict:
            self.calls.append(("test_search", query))
            hits = [{"title": f"hit {i}", "url": f"https://www.example.com/{i}", "snippet": "", "published": None,
                     "source": "searxng"} for i in range(5)]  # fmt: skip
            return {"ok": True, "provider": "searxng", "results": hits, "error": None}

    return FakeToolbox


class Harness:
    """One app, entered as a TestClient, so its background tasks live across requests."""

    def __init__(self, tmp_path, *, env=None, engine=None, toolbox=None, clock=None, fakes=True):
        from web_harness import config as config_module
        from web_harness.main import create_app

        self.tmp_path = tmp_path
        edge = tmp_path / "edge-auth"
        if not edge.exists():
            edge.write_text(EDGE_SECRET + "\n", encoding="utf-8")
        self.env = {
            "BIND": "127.0.0.1:3500", "STATE_DIR": str(tmp_path / "state"), "SECRETS_DIR": str(tmp_path / "secrets"),
            "EDGE_AUTH_FILE": str(edge), "HARNESS_ENGINE": "dev", "DEV_DELAY_S": "0",
            "ADMIN_GROUP": "harness-admins", "ADMIN_USERS": "root-admin",
        }  # fmt: skip
        self.env.update(env or {})
        self.config = config_module.load(self.env)
        self.clock = clock or Clock()
        if fakes:
            self.engine = engine or make_engine_class()()
            self.toolbox = toolbox or make_toolbox_class()()
            self.app = create_app(self.config, engine=self.engine, toolbox=self.toolbox, clock=self.clock)
        else:
            self.app = create_app(self.config, clock=self.clock)
            self.engine, self.toolbox = self.app.state.core.engine, self.app.state.core.toolbox
        self.core = self.app.state.core
        self.client = TestClient(self.app, raise_server_exceptions=False, follow_redirects=False)
        self.client.__enter__()

    def close(self) -> None:
        gate = getattr(self.engine, "gate", None)
        if gate is not None:
            gate.set()
        self.client.__exit__(None, None, None)

    # --- requests ------------------------------------------------------------------------------------
    @staticmethod
    def headers(user="alice", *, groups=None, email=None, secret=EDGE_SECRET, **extra) -> dict:
        out = {}
        if secret is not None:
            out["X-Harness-Edge-Auth"] = secret
        if user is not None:
            out["X-Forwarded-User"] = user
        if groups is not None:
            out["X-Forwarded-Groups"] = groups
        if email is not None:
            out["X-Forwarded-Email"] = email
        out.update(extra)
        return out

    def request(self, method: str, path: str, user="alice", *, body=None, headers=None, **identity):
        h = self.headers(user, **identity)
        kwargs = {}
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            h["Content-Type"] = "application/json"
            kwargs["content"] = json.dumps({} if body is None else body, ensure_ascii=False).encode("utf-8")
        h.update(headers or {})
        return self.client.request(method, path, headers=h, **kwargs)

    def get(self, path, user="alice", **kw):
        return self.request("GET", path, user, **kw)

    def post(self, path, body=None, user="alice", **kw):
        return self.request("POST", path, user, body=body, **kw)

    def admin(self, method: str, path: str, body=None, **kw):
        return self.request(method, path, "root-admin", body=body, **kw)

    # --- on the app's own event loop -------------------------------------------------------------------
    def on_loop(self, make):
        """Run `await make()` on the event loop the app and its turns run on. Inside it, requests are
        `asgi` calls: the test client would wait for that same loop."""
        return self.client.portal.call(make)

    async def asgi(self, method: str, path: str, body=None, user="alice", *, hold=None, asked=None):
        """One request as a bare ASGI call: (status, parsed JSON or None). With `hold` (an asyncio.Event)
        the headers arrive at once and the body only when the event is set; `asked` is set when the app
        asks for the body, which is after its route has looked up what the path names."""
        headers = [(k.lower().encode(), v.encode()) for k, v in self.headers(user).items()]
        raw = b""
        if method != "GET":
            headers.append((b"content-type", b"application/json"))
            raw = json.dumps({} if body is None else body).encode("utf-8")
            headers.append((b"content-length", str(len(raw)).encode()))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": headers,
            "server": ("testserver", 80), "client": ("127.0.0.1", 50000),
        }  # fmt: skip
        delivered, out = False, {"status": None, "body": b""}

        async def receive():
            nonlocal delivered
            if delivered:
                await asyncio.Event().wait()
            if asked is not None:
                asked.set()
            if hold is not None:
                await hold.wait()
            delivered = True
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        await self.app(scope, receive, send)
        return out["status"], (json.loads(out["body"]) if out["body"] else None)

    async def ended(self, tid: str, timeout: float = 5.0) -> None:
        """Inside `on_loop`: wait until a turn has ended and left the set of running turns."""
        deadline = time.monotonic() + timeout
        while self.core.turns.is_running(tid):
            assert time.monotonic() < deadline, "timed out waiting for the turn"
            await asyncio.sleep(0.005)

    # --- shortcuts -----------------------------------------------------------------------------------
    def conversation(self, user="alice", mode="single", model="coder", **fields) -> str:
        r = self.post("/api/v1/conversations", {"mode": mode, "model": model, **fields}, user)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def start(self, cid: str, text="What does the handbook say?", user="alice", client_id=None):
        client_id = client_id or f"client-{time.monotonic_ns()}"
        return self.post(f"/api/v1/conversations/{cid}/turns", {"text": text, "client_id": client_id}, user)

    def events(self, tid: str) -> list[dict]:
        state = self.core.hub._turns.get(tid)
        return list(state.events) if state else []

    def wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.005)
        raise AssertionError("timed out waiting")

    def wait_event(self, tid: str, kind: str) -> dict:
        return self.wait_for(lambda: next((e for e in self.events(tid) if e["type"] == kind), None))

    def wait_done(self, tid: str) -> list[dict]:
        self.wait_event(tid, "turn.completed")
        self.wait_for(lambda: not self.core.turns.is_running(tid))
        return self.events(tid)

    def run_turn(self, cid: str, text="What does the handbook say?", user="alice", decision="allow") -> tuple[str, list[dict]]:
        """Start a turn and see it through; a single-mode turn asks for one approval."""
        r = self.start(cid, text, user)
        assert r.status_code == 202, r.text
        tid = r.json()["turn_id"]
        if self.core.store.get_conversation(user, cid)["mode"] == "single":
            asked = self.wait_event(tid, "approval.requested")
            a = self.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": decision}, user)
            assert a.status_code == 200, a.text
        return tid, self.wait_done(tid)


def parse_sse(text: str) -> tuple[list[dict], int]:
    """(events, number of heartbeat comments) of an event-stream body; checks the framing of section 8."""
    events, heartbeats = [], 0
    for block in text.split("\n\n"):
        if not block:
            continue
        if block == ": hb":
            heartbeats += 1
            continue
        lines = block.split("\n")
        assert len(lines) == 3, block
        assert lines[0].startswith("id: ") and lines[1].startswith("event: ") and lines[2].startswith("data: ")
        data = json.loads(lines[2][len("data: "):])
        assert str(data["seq"]) == lines[0][4:] and data["type"] == lines[1][7:]
        events.append(data)
    return events, heartbeats


@pytest.fixture
def harness(tmp_path):
    made: list[Harness] = []

    def make(**kwargs) -> Harness:
        h = Harness(kwargs.pop("path", tmp_path), **kwargs)
        made.append(h)
        return h

    yield make
    for h in made:
        try:
            h.close()
        except Exception:  # noqa: BLE001 - a harness a test already closed
            pass


@pytest.fixture
def h(harness) -> Harness:
    return harness()


@pytest.fixture
def routes() -> list[tuple[str, str]]:
    return [(method, path.format(**IDS)) for method, path in ROUTES]


@pytest.fixture
def sse():
    return parse_sse


@pytest.fixture
def edge_secret() -> str:
    return EDGE_SECRET


@pytest.fixture
def clock_class():
    return Clock


@pytest.fixture
def scripted_engine():
    return make_engine_class()


@pytest.fixture
def fake_toolbox():
    return make_toolbox_class()
