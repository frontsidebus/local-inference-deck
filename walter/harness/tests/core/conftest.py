"""Fixtures of the core's tests: the app over a temp state directory, with a scripted engine, a fake
toolbox and an injected clock. Nothing here touches a network."""

import asyncio
import copy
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
    ("GET", "/api/v1/teams"),
    ("PUT", "/api/v1/teams/night-review"),
    ("DELETE", "/api/v1/teams/night-review"),
    ("GET", "/api/v1/admin/routing"),
    ("POST", "/api/v1/admin/routing/hold"),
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
            self.crash_when = None  # (index, event) -> bool: raise before that event
            self.hold_when = None  # (index, event) -> bool: hold before that event while the gate is closed
            self.refuse = None
            self.checked: list[dict] = []
            self.requests: list[dict] = []
            self.bad_teams: dict[str, str] = {}  # team name on the wire -> the validator's first problem
            self.described: list[dict] = []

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

        def describe_team(self, spec: dict) -> dict:
            from web_harness.contracts import HarnessError

            self.described.append(spec)
            if spec.get("name") in self.bad_teams:
                raise HarnessError("bad_team", self.bad_teams[spec["name"]])
            return super().describe_team(spec)

        async def _pause(self, index, event, control) -> None:
            if self.crash_at == event["type"] or (self.crash_when is not None and self.crash_when(index, event)):
                raise RuntimeError("scripted crash")
            if self.hold_when is not None:
                held = self.hold_when(index, event)
            else:
                held = self.hold_at is None or self.hold_at == event["type"]
            if held:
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


class FakeFiles:
    """A file store for the core's tests, over the store's hooks (16.3): it knows the files a test adds,
    resolves a turn's attachments, and writes `turn_files` from `files.attached` in the event's transaction."""

    port = None

    def __init__(self, store, turns=None):
        self.store, self.turns = store, turns
        self.infos: dict[str, tuple[str, str, dict]] = {}  # file id -> (user, conversation, FileInfo)
        self.locked: list[bool] = []  # was the start lock held at each resolve
        store.on_event("files.attached", self._attached)

    def add(self, user_id: str, cid: str, name: str, classes=("external",), *, now: float = T0) -> dict:
        from web_harness.contracts import new_id

        info = {"file_id": new_id("file"), "name": name, "origin": "upload", "kind": "markdown", "version": 1,
                "chars": 1840, "lines": 52, "classes": sorted(classes)}  # fmt: skip
        with self.store.tx() as db:
            db.execute(
                "INSERT INTO files (id, conversation_id, user_id, origin, name, kind, classes, version, state, created, "
                "updated) VALUES (?, ?, ?, 'upload', ?, 'markdown', ?, 1, 'live', ?, ?)",
                (info["file_id"], cid, user_id, name, json.dumps(info["classes"]), now, now),
            )
        self.infos[info["file_id"]] = (user_id, cid, info)
        return info

    def delete(self, file_id: str) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE files SET state = 'deleted' WHERE id = ?", (file_id,))
        del self.infos[file_id]

    async def resolve(self, user_id: str, cid: str, file_ids: list[str]) -> list[dict]:
        from web_harness.contracts import HarnessError

        self.locked.append(bool(self.turns is not None and self.turns.start_lock.locked()))
        out = []
        for file_id in file_ids:
            held = self.infos.get(file_id)
            if held is None or held[:2] != (user_id, cid):
                raise HarnessError("not_found", "not found")
            out.append(dict(held[2]))
        return out

    async def manifest(self, user_id: str, cid: str) -> list[dict]:
        return [dict(info) for user, conversation, info in self.infos.values() if (user, conversation) == (user_id, cid)]

    async def turn_attachments(self, user_id: str, cid: str) -> dict[str, list[dict]]:
        rows = self.store.rows(
            "SELECT tf.turn_id, tf.info, f.state FROM turn_files tf JOIN files f ON f.id = tf.file_id "
            "JOIN turns t ON t.id = tf.turn_id WHERE t.conversation_id = ? AND t.user_id = ? ORDER BY tf.rowid",
            (cid, user_id),
        )
        out: dict[str, list[dict]] = {}
        for row in rows:
            out.setdefault(row["turn_id"], []).append({**json.loads(row["info"]), "state": row["state"]})
        return out

    def _attached(self, db, event, *, seq, turn_id, cid, user_id, ts) -> None:
        for entry in event["files"]:
            db.execute(
                "INSERT INTO turn_files (turn_id, file_id, version, inline, info) VALUES (?, ?, ?, ?, ?)",
                (turn_id, entry["file_id"], entry["version"], entry["inline"], json.dumps(entry)),
            )


def reduce_turn(events: list[dict]) -> dict:
    """The Turn object a client builds from the wire events: the reference for the equality of 7.4. An
    optional key of version 2 that an event lacks is null (8.3)."""
    turn: dict = {"runs": [], "user": None, "swarms": [], "trace_id": None, "swarm": None, "notices": [], "hits": []}
    runs: dict[str, dict] = {}
    tools: dict[str, dict] = {}
    swarms: dict[str, dict] = {}
    for e in events:
        kind = e["type"]
        if kind == "turn.started":
            turn.update(id=e["turn_id"], mode=e["mode"], model=e["model"], trace_id=e.get("trace_id"), swarm=e.get("swarm"))
        elif kind == "run.started":
            run = {"id": e["run_id"], "parent_run_id": e["parent_run_id"], "role": e["role"],
                   "task_type": e["task_type"], "goal": e["goal"], "delegate_call_id": e["delegate_call_id"],
                   "model_requested": e["model"], "model_answered": None, "fallback": False, "status": "running",
                   "reason": None, "steps": 0, "usage": {}, "cost_usd": None, "items": [],
                   "selection": e.get("selection"), "timing": None, "swarm_id": e.get("swarm_id"),
                   "member": e.get("member"), "round": e.get("round"), "after": e.get("after"),
                   "max_steps": e.get("max_steps")}  # fmt: skip
            runs[e["run_id"]] = run
            turn["runs"].append(run)
        elif kind == "model.failover":
            runs[e["run_id"]].update(model_requested=e["to"], selection=e["selection"])
        elif kind == "message.completed":
            if e["role"] == "user":
                turn["user"] = {"id": e["message_id"], "text": e["text"], "attachments": []}
            else:
                runs[e["run_id"]]["items"].append({
                    "kind": "message", "id": e["message_id"], "text": e["text"], "reasoning": e["reasoning"],
                    "model": e["model"], "fallback_from": e["fallback_from"], "synthetic": e["synthetic"],
                    "finish_reason": e["finish_reason"], "usage": e["usage"], "cost_usd": e["cost_usd"],
                    "timing": e.get("timing"),
                })  # fmt: skip
        elif kind == "notice":
            turn["notices"].append({k: e[k] for k in ("level", "code", "message", "run_id")})
        elif kind == "limit.hit":
            turn["hits"].append({k: e[k] for k in ("scope", "run_id", "limit", "value", "max")})
        elif kind == "files.attached":
            turn["user"]["attachments"] = [dict(f) for f in e["files"]]
        elif kind == "tool.started":
            tool = {"kind": "tool", "id": e["tool_call_id"], "call_id": e["call_id"], "name": e["name"],
                    "server": e["server"], "arguments": e["arguments"], "decision": e["decision"], "status": "running",
                    "preview": "", "result_chars": 0, "truncated": False, "data_class": None, "error": None,
                    "approval": None, "child_run_id": None, "duration_ms": 0,
                    "rule": e.get("rule"), "timing": None, "artifact": None}  # fmt: skip
            tools[e["tool_call_id"]] = tool
            runs[e["run_id"]]["items"].append(tool)
        elif kind == "approval.resolved":
            tools[e["tool_call_id"]]["approval"] = {"decision": e["decision"], "by": e["by"]}
        elif kind == "tool.completed":
            tools[e["tool_call_id"]].update({k: e[k] for k in ("status", "preview", "result_chars", "truncated",
                                                               "data_class", "error", "child_run_id", "duration_ms")})  # fmt: skip
            tools[e["tool_call_id"]]["timing"] = e.get("timing")
            if e.get("artifact") is not None:  # a call closed for the engine names none: what was written stays
                tools[e["tool_call_id"]]["artifact"] = {k: e["artifact"].get(k) for k in ("file_id", "name", "version")}
        elif kind == "artifact.written":
            tools[e["tool_call_id"]]["artifact"] = {k: e[k] for k in ("file_id", "name", "version")}
        elif kind == "swarm.started":
            swarm = {"id": e["swarm_id"], "run_id": e["run_id"], "tool_call_id": e["tool_call_id"], "name": e["name"],
                     "pattern": e["pattern"], "members": e["members"], "rounds_max": e["rounds_max"],
                     "runs_max": e["runs_max"], "status": "running", "stop_reason": None, "rounds": 0, "runs": 0,
                     "verdict": None, "tally": None, "usage": {}, "cost_usd": None}  # fmt: skip
            swarms[e["swarm_id"]] = swarm
            turn["swarms"].append(swarm)
        elif kind == "swarm.completed":
            swarms[e["swarm_id"]].update({k: e[k] for k in ("status", "stop_reason", "rounds", "runs", "verdict",
                                                            "tally", "usage", "cost_usd")})  # fmt: skip
        elif kind == "run.completed":
            runs[e["run_id"]].update({k: e[k] for k in ("status", "reason", "steps", "usage", "cost_usd",
                                                        "model_answered", "fallback")})  # fmt: skip
            runs[e["run_id"]]["timing"] = e.get("timing")
        elif kind == "turn.completed":
            turn.update({k: e[k] for k in ("status", "reason", "usage", "cost_usd", "cost_known", "fallback")})
    return turn


def without_times(turn: dict) -> dict:
    """A Turn without what is outside the equality of 7.4: the times, and the state of an attachment."""
    out = copy.deepcopy(turn)
    out.pop("started", None), out.pop("ended", None)
    for entry in (out.get("user") or {}).get("attachments") or []:
        entry.pop("state", None)
    return out


class Harness:
    """One app, entered as a TestClient, so its background tasks live across requests.

    The file store, the metrics registry and the journal belong to other modules: the core is tested with
    its stand-ins for them (16.3), whether or not those modules exist, unless a test asks for `modules`."""

    def __init__(self, tmp_path, *, env=None, engine=None, toolbox=None, clock=None, fakes=True, modules=False):
        from web_harness import api
        from web_harness import config as config_module
        from web_harness.main import create_app

        optional_module = api.optional_module
        if not modules:
            api.optional_module = lambda name: None
        try:
            self._build(tmp_path, env, engine, toolbox, clock, fakes, config_module, create_app)
        finally:
            api.optional_module = optional_module

    def _build(self, tmp_path, env, engine, toolbox, clock, fakes, config_module, create_app) -> None:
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
            self.engine._clock = self.clock  # the app's clock, as an engine the app builds gets it
            self.toolbox = toolbox or make_toolbox_class()()
            self.app = create_app(self.config, engine=self.engine, toolbox=self.toolbox, clock=self.clock)
        else:
            self.app = create_app(self.config, clock=self.clock)
            self.engine, self.toolbox = self.app.state.core.engine, self.app.state.core.toolbox
        self.core = self.app.state.core
        self.client = TestClient(self.app, raise_server_exceptions=False, follow_redirects=False)
        self.client.__enter__()

    def close(self) -> None:
        # The shutdown ends a held turn by itself. Opening the gate first would let the engine play on until then.
        try:
            self.client.__exit__(None, None, None)
        finally:
            gate = getattr(self.engine, "gate", None)
            if gate is not None:
                gate.set()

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

    def start(self, cid: str, text="What does the handbook say?", user="alice", client_id=None, **more):
        client_id = client_id or f"client-{time.monotonic_ns()}"
        return self.post(f"/api/v1/conversations/{cid}/turns", {"text": text, "client_id": client_id, **more}, user)

    def fake_files(self) -> FakeFiles:
        """Put a file store in the stand-in's place, for the tests of what the core does with one."""
        files = FakeFiles(self.core.store, self.core.turns)
        self.core.files = self.core.turns.files = files
        return files

    def run_swarm(self, cid: str, text="Review the attached design note.", user="alice", swarm=None,
                  **more) -> tuple[str, list[dict]]:  # fmt: skip
        """Start a swarm turn (the third transcript: it asks for no approval) and see it through."""
        r = self.start(cid, text, user, swarm=swarm or {"team": "review-panel"}, **more)
        assert r.status_code == 202, r.text
        return r.json()["turn_id"], self.wait_done(r.json()["turn_id"])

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
def reduce():
    return reduce_turn


@pytest.fixture
def strip_times():
    return without_times


@pytest.fixture
def clock_class():
    return Clock


@pytest.fixture
def scripted_engine():
    return make_engine_class()


@pytest.fixture
def fake_toolbox():
    return make_toolbox_class()
