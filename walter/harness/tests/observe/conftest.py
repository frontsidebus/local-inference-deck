"""Fixtures of the instrumentation's tests: the three golden transcripts, a transcript with a marker in
every field a user, a model or a tool could have written, a parser of the text exposition, and the app
over a temp state directory with a scripted engine and an injected clock. Nothing here touches a network.

The app is built with the three modules under test (`metrics`, `journal`, `api_observe`) and with the
core's stand-in for every other module of the same wave, so these tests do not depend on a file that is
still being written.
"""

import copy
import json
import re
import string
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

EDGE_SECRET = "observe-edge-secret-" + string.digits + string.ascii_lowercase[:10]  # an example value, made up: 40 characters
METRICS_TOKEN = "observe-scrape-token-" + string.ascii_lowercase + string.digits  # an example value, made up: 57 characters
T0 = 1_800_000_000.0
OWN_MODULES = ("metrics", "journal", "api_observe")
FIXTURES = Path(__file__).resolve().parents[2] / "web" / "app" / "fixtures"
TRANSCRIPTS = ("turn-single", "turn-orchestrator", "turn-swarm")
INVENTED_TOOL = "zz_canary_invented_tool"  # passes TOOL_NAME_RE: a name only the allow-list of offered names stops

_COMMENT = re.compile(r"^# (HELP|TYPE) (harness_[a-z0-9_]+) (.+)$")
_SAMPLE = re.compile(r"^(harness_[a-z0-9_]+)(?:\{(.*)\})? (-?[0-9.e+-]+|\+Inf|NaN)$")
_LABEL = re.compile(r'([a-z_]+)="((?:[^"\\]|\\.)*)"(?:,|$)')


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def transcript(name: str) -> list[dict]:
    lines = (FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def fresh(events: list[dict]) -> list[dict]:
    """The events with every fixture id replaced by a new one, consistently."""
    from web_harness.contracts import ID_PREFIX, ID_RE, new_id

    kinds = {prefix: kind for kind, prefix in ID_PREFIX.items()}
    ids: dict[str, str] = {}

    def walk(value):
        if isinstance(value, str) and ID_RE.match(value):
            if value not in ids:
                ids[value] = new_id(kinds[value[0]])
            return ids[value]
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    return [walk(e) for e in events]


def marked(events: list[dict]) -> tuple[list[dict], list[str]]:
    """A copy of a transcript with a distinct marker in every text a user, a model or a tool could have
    written, and the markers. The stream stays valid: only values change, and one tool call fails."""
    events = copy.deepcopy(events)
    markers: list[str] = []

    def marker(what: str) -> str:
        markers.append(f"CANARY{len(markers):03d}{what}")
        return markers[-1]

    failed = False
    for e in events:
        kind = e["type"]
        for key in ("text", "reasoning", "goal", "message", "preview", "arguments", "reason"):
            if isinstance(e.get(key), str) and not (key == "reason" and kind == "model.failover"):  # an enumeration
                e[key] = marker(key)
        if kind == "turn.started":
            e["swarm"] = {"pattern": "map", "roles": ["review"], "items": [marker("item"), marker("item")]}
        elif kind == "message.completed":
            for call in e["tool_calls"]:
                if call["name"] not in ("swarm", "delegate"):
                    call["name"] = INVENTED_TOOL
        elif kind == "tool.started" and e["name"] not in ("swarm", "delegate"):
            e["name"] = INVENTED_TOOL
        elif kind == "approval.requested":
            e["name"] = INVENTED_TOOL
        elif kind == "tool.completed":
            e["private"] = {"result": marker("result")}
            if not failed and e.get("child_run_id") is None and not e.get("artifact"):
                failed = True
                e["status"], e["error"] = "error", {"code": "internal", "message": marker("error")}
            if isinstance(e.get("artifact"), dict):
                e["artifact"]["name"] = marker("artifact") + ".md"
        elif kind == "files.attached":
            for entry in e["files"]:
                entry["name"] = marker("upload") + ".md"
        elif kind == "artifact.written":
            e["name"] = marker("refused") + ".md"
            e["meta"] = {**e["meta"], "title": marker("title")}
            e["private"] = {**e["private"], "content": marker("content")}
        elif kind == "notice":
            e["code"] = "model_down"
    markers.append(INVENTED_TOOL)
    return events, markers


def parse_exposition(text: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """(sample name, sorted labels) -> value. Every line must be a HELP line, a TYPE line or a sample of
    a metric that was declared before it."""
    assert text.endswith("\n")
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    types: dict[str, str] = {}
    for line in text[:-1].split("\n"):
        comment = _COMMENT.match(line)
        if comment:
            if comment.group(1) == "TYPE":
                assert comment.group(3) in ("counter", "gauge", "histogram"), line
                types[comment.group(2)] = comment.group(3)
            continue
        sample = _SAMPLE.match(line)
        assert sample, f"not a line of the text exposition: {line!r}"
        name, inner, value = sample.groups()
        base = name
        for suffix in ("_bucket", "_sum", "_count"):
            if name.endswith(suffix) and types.get(name[: -len(suffix)]) == "histogram":
                base = name[: -len(suffix)]
        assert base in types, f"a sample before its TYPE line: {line!r}"
        labels = []
        rest = inner or ""
        while rest:
            pair = _LABEL.match(rest)
            assert pair, line
            labels.append((pair.group(1), pair.group(2)))
            rest = rest[pair.end():]
        key = (name, tuple(sorted(labels)))
        assert key not in samples, f"a series twice: {line!r}"
        samples[key] = float(value)
    return samples


def make_engine_class():
    from web_harness.devengine import DevEngine

    class ScriptEngine(DevEngine):
        """Emits the next queued script as it is; without one it replays the golden transcripts."""

        def __init__(self):
            super().__init__(0.0)
            self.scripts: list[list[dict]] = []
            self.view: dict | None = None  # what routing() returns, when a test sets it

        def routing(self) -> dict:
            return self.view if self.view is not None else super().routing()

        async def run_turn(self, request, emit, control):
            if not self.scripts:
                return await super().run_turn(request, emit, control)
            events = self.scripts.pop(0)
            for event in events:
                await emit(event)
            last = events[-1]
            return {k: last[k] for k in ("status", "reason", "usage", "cost_usd", "cost_known", "fallback", "taint")}

    return ScriptEngine


class Harness:
    """One app, entered as a TestClient so that its turns run on a loop that outlives a request."""

    def __init__(self, tmp_path, *, token: "str | None" = METRICS_TOKEN, env=None, clock=None):
        from web_harness import api
        from web_harness import config as config_module
        from web_harness.devengine import DevToolbox
        from web_harness.main import create_app

        self.tmp_path = tmp_path
        edge = tmp_path / "edge-auth"
        edge.write_text(EDGE_SECRET + "\n", encoding="utf-8")
        self.env = {
            "BIND": "127.0.0.1:3500", "STATE_DIR": str(tmp_path / "state"), "SECRETS_DIR": str(tmp_path / "secrets"),
            "EDGE_AUTH_FILE": str(edge), "HARNESS_ENGINE": "dev", "DEV_DELAY_S": "0",
            "ADMIN_GROUP": "harness-admins", "ADMIN_USERS": "root-admin",
        }  # fmt: skip
        self.token_file = tmp_path / "metrics-token"
        if token is not None:
            self.token_file.write_text(token + "\n", encoding="utf-8")
            self.env["METRICS_TOKEN_FILE"] = str(self.token_file)
        self.env.update(env or {})
        self.config = config_module.load(self.env)
        self.clock = clock or Clock()
        self.engine = make_engine_class()()
        self.engine._clock = self.clock
        self.toolbox = DevToolbox()
        optional_module = api.optional_module
        api.optional_module = lambda name: optional_module(name) if name in OWN_MODULES else None
        try:
            self.app = create_app(self.config, engine=self.engine, toolbox=self.toolbox, clock=self.clock)
        finally:
            api.optional_module = optional_module
        self.core = self.app.state.core
        self.client = TestClient(self.app, raise_server_exceptions=False, follow_redirects=False)
        self.client.__enter__()

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    # --- requests ------------------------------------------------------------------------------------
    def request(self, method: str, path: str, user="alice", *, body=None, headers=None):
        h = {"X-Harness-Edge-Auth": EDGE_SECRET, "X-Forwarded-User": user}
        kwargs = {}
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            h["Content-Type"] = "application/json"
            kwargs["content"] = json.dumps({} if body is None else body, ensure_ascii=False).encode("utf-8")
        h.update(headers or {})
        return self.client.request(method, path, headers=h, **kwargs)

    def get(self, path: str, user="alice"):
        return self.request("GET", path, user)

    def scrape(self, path: str = "/metrics", token: "str | None" = METRICS_TOKEN, **headers):
        """A request as Prometheus makes it: no edge secret, no user, only the bearer token."""
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.get(path, headers=headers)

    def conversation(self, user="alice", mode="single", model="coder") -> str:
        r = self.request("POST", "/api/v1/conversations", user, body={"mode": mode, "model": model})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.005)
        raise AssertionError("timed out waiting")

    def events(self, tid: str) -> list[dict]:
        state = self.core.hub._turns.get(tid)
        return list(state.events) if state else []

    def run(self, cid: str, script: list[dict], user="alice", text="What does the handbook say?", **more) -> tuple[str, list[dict]]:
        """Start a turn that emits `script` and see it through: (turn id, the wire events)."""
        self.engine.scripts.append(script)
        body = {"text": text, "client_id": f"client-{time.monotonic_ns()}", **more}
        r = self.request("POST", f"/api/v1/conversations/{cid}/turns", user, body=body)
        assert r.status_code == 202, r.text
        tid = r.json()["turn_id"]
        self.wait_for(lambda: any(e["type"] == "turn.completed" for e in self.events(tid)))
        self.wait_for(lambda: not self.core.turns.is_running(tid))
        return tid, self.events(tid)

    def journal_rows(self, tid: "str | None" = None) -> list[dict]:
        sql = "SELECT turn_id, seq, ts, user_id, conversation_id, type, body FROM turn_events"
        rows = self.core.store.rows(sql + (" WHERE turn_id = ? ORDER BY seq" if tid else " ORDER BY turn_id, seq"),
                                    (tid,) if tid else ())  # fmt: skip
        return [dict(row) for row in rows]


class Kit:
    """What the tests of this directory share (a test file imports no sibling: 16.2)."""

    EDGE_SECRET = EDGE_SECRET
    METRICS_TOKEN = METRICS_TOKEN
    TRANSCRIPTS = TRANSCRIPTS
    INVENTED_TOOL = INVENTED_TOOL
    T0 = T0
    Clock = Clock
    transcript = staticmethod(transcript)
    fresh = staticmethod(fresh)
    marked = staticmethod(marked)
    parse = staticmethod(parse_exposition)

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self._made: list[Harness] = []

    def script(self, name: str) -> list[dict]:
        """A golden transcript with fresh ids, ready to be emitted by a turn. The trace id is left to the
        core, which makes one per turn and puts it on `turn.started` (9.13)."""
        events = fresh(transcript(name))
        events[0].pop("trace_id", None)
        return events

    def marked_script(self, name: str) -> tuple[list[dict], list[str]]:
        events, markers = marked(transcript(name))
        events = fresh(events)
        events[0].pop("trace_id", None)
        return events, markers

    def harness(self, **kwargs) -> Harness:
        path = self.tmp_path / f"app{len(self._made)}"
        path.mkdir()
        made = Harness(path, **kwargs)
        self._made.append(made)
        return made

    def close(self) -> None:
        for made in self._made:
            try:
                made.close()
            except Exception:  # noqa: BLE001 - a harness a test already closed
                pass


@pytest.fixture
def kit(tmp_path):
    made = Kit(tmp_path)
    yield made
    made.close()
