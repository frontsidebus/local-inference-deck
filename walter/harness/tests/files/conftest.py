"""Fixtures of the file store's tests: the real app (core, file store, file routes) over a temp state
directory, with a scripted engine, the core's empty toolbox and an injected clock. Nothing here touches a
network. The modules that other builders own (metrics, journal) are left out, so these tests say what the
file store does and nothing else."""

import asyncio
import json
import logging
import string
import threading
import time

import pytest
from starlette.testclient import TestClient

EDGE_SECRET = "test-edge-secret-" + string.digits + string.ascii_lowercase[:10]  # a made-up value
T0 = 1_800_000_000.0
FILE_MODULES = ("files", "api_files")
SENSITIVE = ("confidential", "private", "hostile")


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Script:
    """One turn as a test writes it: the events of section 8 in a legal order, with the ids made here."""

    def __init__(self, engine, request: dict, emit, control):
        from web_harness.contracts import new_id

        self.engine, self.request, self.emit, self.control = engine, request, emit, control
        self.new_id = new_id
        self.root = new_id("run")
        self.taint: set[str] = set(request.get("taint") or [])
        self.run_taint: dict[str, set[str]] = {}
        self.manifest = {f["name"]: dict(f) for f in request.get("files") or []}
        self.model = request["model"]
        self.answered = False
        self.open_runs: list[str] = []

    async def begin(self) -> None:
        request = self.request
        for info in request.get("attachments") or []:
            self.taint |= set(info["classes"])
        await self.emit({"type": "turn.started", "mode": request["mode"], "model": self.model, "limits": {},
                         "taint": sorted(self.taint)})  # fmt: skip
        await self.run(self.root, role="root")
        await self.emit(self.message(self.root, "user", request["text"], replay=True))
        if request.get("attachments"):
            await self.emit({"type": "files.attached", "run_id": self.root, "files": [
                {"file_id": f["file_id"], "name": f["name"], "version": f["version"], "chars": f["chars"],
                 "lines": f["lines"], "classes": list(f["classes"]), "inline": "full"}
                for f in request["attachments"]]})  # fmt: skip

    async def run(self, run_id: str, *, role: str = "worker", task_type: str | None = None, taint=None) -> str:
        self.run_taint[run_id] = set(self.taint if taint is None else taint)
        self.open_runs.append(run_id)
        await self.emit({"type": "run.started", "run_id": run_id, "parent_run_id": None if role == "root" else self.root,
                         "role": role, "model": self.model, "task_type": task_type, "goal": None,
                         "delegate_call_id": None, "taint": sorted(self.run_taint[run_id])})  # fmt: skip
        return run_id

    async def worker(self, task_type: str = "logs", taint=()) -> str:
        return await self.run(self.new_id("run"), task_type=task_type, taint=taint)

    def message(self, run_id: str, role: str, text: str, *, replay: bool = False) -> dict:
        return {"type": "message.completed", "run_id": run_id, "message_id": self.new_id("message"), "role": role,
                "text": text, "reasoning": "", "tool_calls": [], "finish_reason": None if role == "user" else "stop",
                "usage": {}, "cost_usd": None if role == "user" else 0.0,
                "model": None if role == "user" else self.model, "fallback_from": None, "synthetic": False,
                "replay": replay}  # fmt: skip

    async def say(self, text: str, run_id: str | None = None, *, replay: bool = False) -> str:
        event = self.message(run_id or self.root, "assistant", text, replay=replay)
        self.answered = self.answered or replay
        await self.emit(event)
        return event["message_id"]

    async def tool(self, name: str, arguments: dict, result: str, data_class: str | None = None,
                   run_id: str | None = None) -> str:  # fmt: skip
        """A tool call that ran: its result's class joins the run's taint, as the engine does it."""
        run_id = run_id or self.root
        kid = self.new_id("tool_call")
        await self.emit({"type": "tool.started", "run_id": run_id, "tool_call_id": kid, "call_id": "call_" + kid[-4:],
                         "name": name, "server": None, "arguments": json.dumps(arguments), "decision": "run"})  # fmt: skip
        if data_class:
            self.run_taint[run_id].add(data_class)
        await self.emit({"type": "tool.completed", "run_id": run_id, "tool_call_id": kid, "status": "ok",
                         "preview": result[:2000], "result_chars": len(result), "truncated": False,
                         "data_class": data_class, "duration_ms": 1, "error": None, "child_run_id": None,
                         "private": {"result": result}})  # fmt: skip
        return kid

    async def write(self, name: str, content: str, *, classes=None, run_id: str | None = None, origin=None,
                    title: str | None = None, known_urls=(), file_id: str | None = None,
                    version: int | None = None) -> dict:  # fmt: skip
        """An `artifact_write` call as the engine performs it: the text through `contracts.artifact_text`,
        the version numbered from the turn's manifest, the classes the writing run's taint joined with the
        file's (unless a test says otherwise)."""
        import hashlib

        from web_harness import contracts

        run_id = run_id or self.root
        held = self.manifest.get(name)
        stamped = sorted(self.run_taint[run_id] | set(held["classes"] if held else ())) if classes is None else list(classes)
        text, meta = contracts.artifact_text(content, kind=contracts.file_kind(name, contracts.ARTIFACT_EXTENSIONS) or "text",
                                             classes=stamped, known_urls=known_urls)  # fmt: skip
        if title:
            meta["title"] = title
        info = {"file_id": file_id or (held["file_id"] if held else self.new_id("file")), "name": name,
                "version": version or (held["version"] + 1 if held else 1)}  # fmt: skip
        kid = self.new_id("tool_call")
        await self.emit({"type": "tool.started", "run_id": run_id, "tool_call_id": kid, "call_id": "call_" + kid[-4:],
                         "name": "artifact_write", "server": None, "decision": "run",
                         "arguments": contracts.display_arguments("artifact_write", json.dumps({"name": name, "content": content}))})  # fmt: skip
        raw = text.encode("utf-8")
        await self.emit({
            "type": "artifact.written", "run_id": run_id, "tool_call_id": kid, **info,
            "kind": contracts.file_kind(name) or "text", "bytes": len(raw), "chars": len(text),
            "lines": text.count("\n") + (0 if text.endswith("\n") or not text else 1),
            "sha256": hashlib.sha256(raw).hexdigest(), "classes": stamped, "created": held is None, "meta": meta,
            "private": {"content": text, "origin": origin or {
                "model": self.model, "role": "root" if run_id == self.root else "worker",
                "task_type": None if run_id == self.root else "logs", "tools": []}},
        })  # fmt: skip
        self.manifest[name] = {**(held or {"origin": "artifact"}), **info, "classes": stamped}
        line = f"wrote {name} v{info['version']}: {len(text):,} chars"
        await self.emit({"type": "tool.completed", "run_id": run_id, "tool_call_id": kid, "status": "ok", "preview": line,
                         "result_chars": len(line), "truncated": False, "data_class": "internal", "duration_ms": 1,
                         "error": None, "child_run_id": None, "private": {"result": line}, "artifact": info})  # fmt: skip
        return info

    async def end_run(self, run_id: str) -> None:
        self.open_runs.remove(run_id)
        self.taint |= self.run_taint[run_id]
        await self.emit({"type": "run.completed", "run_id": run_id, "status": "completed", "reason": None, "steps": 1,
                         "usage": {}, "cost_usd": 0.0, "model_answered": self.model, "fallback": False,
                         "taint": sorted(self.run_taint[run_id])})  # fmt: skip

    async def hold(self) -> None:
        """Wait here until the test opens the gate (or the turn is stopped)."""
        self.engine.reached.set()
        while not self.engine.gate.is_set() and not self.control.cancelled.is_set():
            await asyncio.sleep(0.005)

    async def end(self) -> None:
        if not self.answered:
            await self.say("Done.", replay=True)
        for run_id in [r for r in reversed(self.open_runs) if r != self.root]:
            await self.end_run(run_id)
        await self.end_run(self.root)
        await self.emit({"type": "turn.completed", "status": "completed", "reason": None, "usage": {}, "cost_usd": 0.0,
                         "cost_known": True, "fallback": False, "duration_ms": 0, "taint": sorted(self.taint)})  # fmt: skip


def make_engine_class():
    from web_harness.contracts import EngineRefusal
    from web_harness.devengine import DevEngine

    class ScriptEngine(DevEngine):
        """An Engine (16.3) that runs the script a test gives it. `check_turn` applies the one rule of the
        real engine that the file store feeds: a sensitive class may not start a turn on a frontier model."""

        def __init__(self):
            super().__init__(0.0)
            self.script = None  # async (Script) -> None; None: the turn just answers
            self.gate = threading.Event()
            self.reached = threading.Event()
            self.requests: list[dict] = []

        def check_turn(self, request: dict) -> None:
            classes = set(request.get("taint") or [])
            for info in request.get("attachments") or []:
                classes |= set(info["classes"])
            blocked = sorted(classes & set(SENSITIVE))
            if blocked and str(request.get("model", "")).startswith("frontier/"):
                raise EngineRefusal("taint_blocks_model", f"the turn holds {blocked[0]} data and the model is a frontier model")

        async def run_turn(self, request, emit, control):
            self.requests.append(request)
            turn = Script(self, request, emit, control)
            await turn.begin()
            if self.script is not None:
                await self.script(turn)
            await turn.end()
            return {"status": "completed", "reason": None, "usage": {}, "cost_usd": 0.0, "cost_known": True,
                    "fallback": False, "taint": sorted(turn.taint)}  # fmt: skip

    return ScriptEngine


class Harness:
    """One app, entered as a TestClient, so its turns live across requests."""

    def __init__(self, tmp_path, *, clock=None, modules=FILE_MODULES, engine=None):
        from web_harness import api
        from web_harness import config as config_module
        from web_harness.devengine import DevToolbox
        from web_harness.main import create_app

        self.tmp_path = tmp_path
        edge = tmp_path / "edge-auth"
        if not edge.exists():
            edge.write_text(EDGE_SECRET + "\n", encoding="utf-8")
        self.state_dir = tmp_path / "state"
        env = {
            "BIND": "127.0.0.1:3500", "STATE_DIR": str(self.state_dir), "SECRETS_DIR": str(tmp_path / "secrets"),
            "EDGE_AUTH_FILE": str(edge), "HARNESS_ENGINE": "dev", "DEV_DELAY_S": "0",
            "ADMIN_GROUP": "harness-admins", "ADMIN_USERS": "root-admin",
        }  # fmt: skip
        self.clock = clock or Clock()
        self.engine = engine or make_engine_class()()
        self.engine._clock = self.clock
        optional_module = api.optional_module
        # only the file store's own modules: the others of this wave may be absent or half written
        api.optional_module = lambda name: optional_module(name) if name in modules else None
        try:
            self.app = create_app(config_module.load(env), engine=self.engine, toolbox=DevToolbox(), clock=self.clock)
        finally:
            api.optional_module = optional_module
        self.core = self.app.state.core
        self.files = self.core.files
        self.store = self.core.store
        self.client = TestClient(self.app, raise_server_exceptions=False, follow_redirects=False)
        self.client.__enter__()

    def close(self) -> None:
        gate = getattr(self.engine, "gate", None)
        if gate is not None:
            gate.set()
        self.client.__exit__(None, None, None)

    # --- requests ------------------------------------------------------------------------------------
    @staticmethod
    def headers(user="alice", **extra) -> dict:
        out = {"X-Harness-Edge-Auth": EDGE_SECRET}
        if user is not None:
            out["X-Forwarded-User"] = user
        out.update(extra)
        return out

    def request(self, method: str, path: str, user="alice", *, body=None, headers=None, content=None):
        h = self.headers(user)
        kwargs = {}
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            h["Content-Type"] = "application/json"
            kwargs["content"] = json.dumps({} if body is None else body, ensure_ascii=False).encode("utf-8")
        if content is not None:
            kwargs["content"] = content
        h.update(headers or {})
        return self.client.request(method, path, headers=h, **kwargs)

    def get(self, path, user="alice", **kw):
        return self.request("GET", path, user, **kw)

    def post(self, path, body=None, user="alice", **kw):
        return self.request("POST", path, user, body=body, **kw)

    def on_loop(self, make):
        """Run `await make()` on the event loop the app and its turns run on."""
        return self.client.portal.call(make)

    async def asgi(self, method: str, path: str, *, headers: dict, chunks: list[bytes]) -> dict:
        """One request as a bare ASGI call, the body delivered chunk by chunk: the status, the parsed JSON
        and how many chunks the app asked for before it answered."""
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "server": ("testserver", 80), "client": ("127.0.0.1", 50000),
        }  # fmt: skip
        out = {"status": None, "body": b"", "pulled": 0}
        pending = list(chunks)

        async def receive():
            if not pending:
                await asyncio.Event().wait()
            out["pulled"] += 1
            chunk = pending.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

        async def send(message):
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        await self.app(scope, receive, send)
        out["json"] = json.loads(out["body"]) if out["body"] else None
        return out

    # --- shortcuts -----------------------------------------------------------------------------------
    def conversation(self, user="alice", model="coder", mode="single") -> str:
        r = self.post("/api/v1/conversations", {"mode": mode, "model": model}, user)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def upload(self, cid: str, name="notes.md", text="one\ntwo\n", user="alice", **more):
        return self.post(f"/api/v1/conversations/{cid}/files", {"name": name, "text": text, **more}, user)

    def uploaded(self, cid: str, name="notes.md", text="one\ntwo\n", user="alice", **more) -> dict:
        r = self.upload(cid, name, text, user, **more)
        assert r.status_code == 201, r.text
        return r.json()

    def start(self, cid: str, text="Please look at this.", user="alice", **more):
        body = {"text": text, "client_id": f"client-{time.monotonic_ns()}", **more}
        return self.post(f"/api/v1/conversations/{cid}/turns", body, user)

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

    def wait_done(self, tid: str) -> list[dict]:
        self.wait_for(lambda: any(e["type"] == "turn.completed" for e in self.events(tid)))
        self.wait_for(lambda: not self.core.turns.is_running(tid))
        return self.events(tid)

    def turn(self, cid: str, script=None, text="Please look at this.", user="alice", **more) -> tuple[str, list[dict]]:
        """Run one turn with this script to its end: (turn id, its wire events)."""
        self.engine.script = script
        self.engine.gate.set()
        r = self.start(cid, text, user, **more)
        assert r.status_code == 202, r.text
        return r.json()["turn_id"], self.wait_done(r.json()["turn_id"])

    def held_turn(self, cid: str, script, text="Please look at this.", user="alice", **more) -> str:
        """Start a turn whose script calls `turn.hold()`, and return when it waits there."""
        self.engine.script = script
        self.engine.gate.clear()
        self.engine.reached.clear()
        r = self.start(cid, text, user, **more)
        assert r.status_code == 202, r.text
        assert self.engine.reached.wait(5.0), "the turn never reached its hold"
        return r.json()["turn_id"]

    def release(self, tid: str) -> list[dict]:
        self.engine.gate.set()
        return self.wait_done(tid)

    def file(self, fid: str, user="alice", **params) -> dict:
        r = self.client.get(f"/api/v1/files/{fid}", headers=self.headers(user), params=params)
        assert r.status_code == 200, r.text
        return r.json()

    def content(self, fid: str, user="alice", **params):
        return self.client.get(f"/api/v1/files/{fid}/content", headers=self.headers(user), params=params)

    def listing(self, cid: str, user="alice") -> dict:
        r = self.get(f"/api/v1/conversations/{cid}/files", user)
        assert r.status_code == 200, r.text
        return r.json()

    def rows(self, sql: str, args: tuple = ()) -> list:
        return self.store.rows(sql, args)

    def port(self, method: str, *args, **kwargs):
        """One call of the `Files` port (16.3), as the engine makes it."""
        return asyncio.run(getattr(self.files.port, method)(*args, **kwargs))


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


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
def edge_secret() -> str:
    return EDGE_SECRET


@pytest.fixture
def logs():
    """Every record of the app's loggers while the test runs, as formatted lines."""
    handler = Records()
    logger = logging.getLogger("web_harness")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler.lines
    logger.removeHandler(handler)
    logger.setLevel(level)
