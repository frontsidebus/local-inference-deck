"""Test support of the engine: a scripted fake gateway (httpx.MockTransport producing SSE chunks), a fake
toolbox, a fake TurnControl and an injected clock. Everything is reached through the fixture `kit`."""

import asyncio
import atexit
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

HARNESS = Path(__file__).resolve().parents[2]
SHIPPED_INDEX = HARNESS / "model-index.toml"
TRUSTED_LINE = "trusted_input_only = true"
# Most tests here are about scheduling, health and teams on two local models that may do the same work. They get the
# shipped index without `trusted_input_only`; test_engine_trusted.py is about that rule and uses the file as it is.
INDEX_FILE = Path(tempfile.mkdtemp(prefix="harness-index-")) / "model-index.toml"
INDEX_FILE.write_text("".join(line for line in SHIPPED_INDEX.read_text(encoding="utf-8").splitlines(keepends=True)
                              if not line.startswith(TRUSTED_LINE)), encoding="utf-8")  # fmt: skip
atexit.register(shutil.rmtree, INDEX_FILE.parent, ignore_errors=True)
FIXTURES = HARNESS / "web" / "app" / "fixtures"
GATEWAY_URL = "http://gateway.example.com:4000/v1"
GATEWAY_KEY = "test-gateway-key"
FABLE = "frontier/claude-fable-5-2"
T0 = 1_797_976_800.0  # 2026-12-23 UTC


class Clock:
    """An injected time source whose `sleep` advances it."""

    def __init__(self, start: float = T0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class _VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose time is virtual: where a real one would sleep until its next timer, it is there."""

    def __init__(self):
        super().__init__()
        self._virtual = 1000.0
        select = self._selector.select

        def jump(timeout=None):
            assert timeout is not None, "nothing is left that could wake this loop"
            self._virtual += max(0.0, timeout)
            return select(0)

        self._selector.select = jump

    def time(self):
        return self._virtual


class VirtualClock:
    """The time of the loop that `run_virtual` runs: an injected clock for tests in which several waits, each
    with its own end, pass side by side. `asyncio.sleep` in a script then takes its time."""

    def __call__(self) -> float:
        return asyncio.get_running_loop().time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def run_virtual(coroutine):
    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        return runner.run(coroutine)


# --- replies of the fake gateway ----------------------------------------------------------------------
def usage_obj(prompt=10, completion=5, cached=0, reasoning=0, cost=None):
    out = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
           "prompt_tokens_details": {"cached_tokens": cached},
           "completion_tokens_details": {"reasoning_tokens": reasoning}}  # fmt: skip
    if cost is not None:
        out["cost"] = cost
    return out


def delta_chunk(delta, finish=None, model="echo"):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}  # fmt: skip


def usage_chunk(usage):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [], "usage": usage}


def split(text, size):
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def chunks_for(text="", reasoning="", calls=(), finish=None, usage=None, piece=12, arg_piece=7):
    """The chunk sequence of an ordinary answer: reasoning, then text, then tool calls with fragmented
    arguments. `calls`: (id, name, argument text)."""
    out = [delta_chunk({"role": "assistant", "content": ""})]
    out += [delta_chunk({"reasoning_content": part}) for part in (split(reasoning, piece) if reasoning else [])]
    out += [delta_chunk({"content": part}) for part in (split(text, piece) if text else [])]
    for index, (call_id, name, arguments) in enumerate(calls):
        out.append(delta_chunk({"tool_calls": [{"index": index, "id": call_id, "type": "function",
                                                "function": {"name": name, "arguments": ""}}]}))  # fmt: skip
        out += [delta_chunk({"tool_calls": [{"index": index, "function": {"arguments": part}}]})
                for part in split(arguments, arg_piece)]  # fmt: skip
    out.append(delta_chunk({}, finish=finish or ("tool_calls" if calls else "stop")))
    if usage is not False:
        out.append(usage_chunk(usage or usage_obj()))
    return out


class Reply:
    """One scripted answer of the gateway."""

    def __init__(self, status=200, chunks=None, headers=None, done=True, gate=None, break_after=None, raises=None,
                 hang=None, silent=False):  # fmt: skip
        self.status, self.chunks, self.headers = status, chunks or [], dict(headers or {})
        self.done, self.gate, self.break_after, self.raises = done, gate, break_after, raises
        self.silent = silent  # the response headers, then no chunk until the client's idle time-out
        self.hang = hang  # an asyncio.Event: no response header before it is set (a model that says nothing)


def say(text="", **kw):
    """A 200 with an ordinary answer. Keywords of chunks_for, plus headers / done / gate / break_after."""
    reply_kw = {k: kw.pop(k) for k in ("headers", "done", "gate", "break_after") if k in kw}
    return Reply(chunks=chunks_for(text, **kw), **reply_kw)


def fail(status, headers=None):
    return Reply(status=status, headers=headers)


class _Stream(httpx.AsyncByteStream):
    """The body of a scripted answer. Counts itself as active on the gateway until the client closes it."""

    def __init__(self, reply: Reply, gateway):
        self.reply, self.gateway, self.open = reply, gateway, False

    async def __aiter__(self):
        reply = self.reply
        self.open = True
        self.gateway.active += 1
        self.gateway.peak = max(self.gateway.peak, self.gateway.active)
        if reply.silent:
            raise httpx.ReadTimeout("no chunk within the idle time-out")
        for number, chunk in enumerate(reply.chunks):
            if reply.break_after is not None and number == reply.break_after:
                raise httpx.ReadError("the connection broke")
            if reply.gate is not None and number == reply.gate[0]:
                await reply.gate[1].wait()
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            await asyncio.sleep(0)
        if reply.done:
            yield b"data: [DONE]\n\n"

    async def aclose(self):
        if self.open:
            self.open = False
            self.gateway.active -= 1


PRICES = {FABLE: (8e-6, 40e-6, 2e-7), "frontier/claude-opus-5-6": (8e-6, 40e-6, 2e-7),
          "frontier/claude-haiku-5-5": (1e-6, 5e-6, 1e-7), "frontier/gpt-6.3-astra": (5e-6, 20e-6, 5e-7),
          "frontier/gpt-6-luna": (1e-6, 4e-6, 1e-7), "frontier/gemini-4-carbon": (4e-6, 16e-6, 4e-7),
          "frontier/gemini-helium": (1.5e-6, 7.5e-6, 7.5e-8)}  # fmt: skip


def model_info(names=None, prices=None):
    prices = PRICES if prices is None else prices
    names = list(names) if names is not None else ["coder", "coder-fast", *PRICES]
    rows = []
    for name in names:
        info = {"mode": "chat"}
        if name in prices:
            info.update(input_cost_per_token=prices[name][0], output_cost_per_token=prices[name][1],
                        cache_read_input_token_cost=prices[name][2])  # fmt: skip
        rows.append({"model_name": name, "litellm_params": {"model": "provider/" + name}, "model_info": info})
    return {"data": rows}


class FakeGateway:
    """`script`: a list of Reply taken in order, a dict model -> list of Reply, or a callable(body, request).
    Records every chat request in `calls` as {"body", "headers"}."""

    def __init__(self, script=None, *, info=None, key_info=None, info_status=200, key_status=200):
        self.script = script if script is not None else []
        self.info = model_info() if info is None else info
        self.key_info = key_info if key_info is not None else {
            "key": "hashed", "info": {"spend": 1.23, "key_alias": "web-harness",
                                      "metadata": {"frontier_budget_usd": 25.0}}}  # fmt: skip
        self.info_status, self.key_status = info_status, key_status
        self.calls: list[dict] = []
        self.info_calls: list[str] = []
        self.active = self.peak = 0
        self.transport = httpx.MockTransport(self._handle)

    def bodies(self, model=None):
        return [c["body"] for c in self.calls if model is None or c["body"]["model"] == model]

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {GATEWAY_KEY}"
        path = request.url.path
        if request.method == "GET":
            self.info_calls.append(path)
            if path == "/v1/model/info":
                return httpx.Response(self.info_status, json=self.info)
            if path == "/key/info":
                return httpx.Response(self.key_status, json=self.key_info)
            return httpx.Response(404, json={})
        assert request.method == "POST" and path == "/v1/chat/completions"
        body = json.loads(request.content)
        self.calls.append({"body": body, "headers": dict(request.headers)})
        script = self.script
        if callable(script):
            reply = script(body, request)
            if asyncio.iscoroutine(reply):  # a script that takes its time (run_virtual)
                reply = await reply
        elif isinstance(script, dict):
            reply = script[body["model"]].pop(0)
        else:
            reply = script.pop(0)
        if reply.hang is not None:
            await reply.hang.wait()
        if reply.raises is not None:
            raise reply.raises
        if reply.status != 200:
            return httpx.Response(reply.status, headers=reply.headers, json={"error": {"message": "scripted"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream", **reply.headers},
                              stream=_Stream(reply, self))  # fmt: skip


# --- the toolbox ----------------------------------------------------------------------------------------
def spec(name, server=None, kind="builtin", data_class="internal", open_world=False, policy="auto", parameters=None):
    return {"name": name, "description": f"The tool {name}.",
            "parameters": parameters or {"type": "object", "properties": {"query": {"type": "string"}}},
            "server": server, "kind": kind, "data_class": data_class, "open_world": open_world, "policy": policy}  # fmt: skip


def result(text="ok", data_class="internal", ok=True, urls=(), truncated=False, error=None, duration_ms=5):
    return {"ok": ok, "text": text, "data_class": data_class, "truncated": truncated, "chars": len(text),
            "duration_ms": duration_ms, "error": error, "urls": list(urls)}  # fmt: skip


class FakeToolbox:
    """`tools`: name -> (ToolSpec, result | callable(ctx, args) -> result | awaitable). `decisions`: name ->
    decision dict or callable(ctx, args). `by_selector`: selector -> [names], for worker runs."""

    def __init__(self, tools=None, *, withheld=(), decisions=None, by_selector=None, blocked=("private", "hostile")):
        self.tools = dict(tools or {})
        self.withheld = withheld if callable(withheld) else list(withheld)
        self.decisions = dict(decisions or {})
        self.by_selector = by_selector
        self.blocked = blocked
        self.list_ctx: list[dict] = []  # of runs
        self.preview_ctx: list[dict] = []  # of the orchestrator's preview of its workers (no run id)
        self.decide_ctx: list[tuple] = []
        self.call_ctx: list[tuple] = []
        self.active = self.peak = 0

    async def list_tools(self, ctx):
        (self.list_ctx if ctx["run_id"] else self.preview_ctx).append(json.loads(json.dumps(ctx)))
        names = list(self.tools)
        if ctx["selectors"] is not None and self.by_selector is not None:
            names = [n for s in ctx["selectors"] for n in self.by_selector.get(s, [])]
        withheld = self.withheld(ctx) if callable(self.withheld) else self.withheld
        return [self.tools[n][0] for n in names], list(withheld)

    def decide(self, ctx, name, arguments):
        self.decide_ctx.append((json.loads(json.dumps(ctx)), name, arguments))
        if name not in self.tools:
            return {"action": "deny", "reason": "this tool was not offered to the run", "rule": "not_offered"}
        decision = self.decisions.get(name, {"action": "run", "reason": "", "rule": "none"})
        return decision(ctx, arguments) if callable(decision) else decision

    async def call(self, ctx, name, arguments):
        self.call_ctx.append((json.loads(json.dumps(ctx)), name, arguments))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            behaviour = self.tools[name][1]
            if callable(behaviour):
                behaviour = behaviour(ctx, arguments)
                if asyncio.iscoroutine(behaviour):
                    behaviour = await behaviour
            await asyncio.sleep(0)
            return behaviour
        finally:
            self.active -= 1

    def frontier_block(self, taint):
        return next((c for c in self.blocked if c in taint), None)


class Settings:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key):
        return self.values.get(key)


class Control:
    """A TurnControl that emits the two approval events through the turn's own emit."""

    def __init__(self, answers=(), clock=None):
        self.cancelled = asyncio.Event()
        self.answers = list(answers)  # each: "allow" | "deny" | "timeout" | "stop" | "wait"
        self.requests: list[dict] = []
        self.emit = None
        self.clock = clock or (lambda: T0)

    async def request_approval(self, *, run_id, tool_call_id, name, server, arguments, reason):
        self.requests.append({"run_id": run_id, "tool_call_id": tool_call_id, "name": name, "server": server,
                              "arguments": arguments, "reason": reason})  # fmt: skip
        approval_id = "a_" + f"{len(self.requests):016x}"
        await self.emit({"type": "approval.requested", "approval_id": approval_id, "run_id": run_id,
                         "tool_call_id": tool_call_id, "name": name, "server": server, "arguments": arguments,
                         "reason": reason, "expires": self.clock() + 120})  # fmt: skip
        answer = self.answers.pop(0) if self.answers else "allow"
        if answer == "wait":  # a control that never returns
            await asyncio.Event().wait()
        if answer == "stop":  # the core's control: a stop answers the question (deny, by the user)
            await self.cancelled.wait()
        decision = "allow" if answer == "allow" else "deny"
        by = "timeout" if answer == "timeout" else "alice"
        await self.emit({"type": "approval.resolved", "approval_id": approval_id, "run_id": run_id,
                         "tool_call_id": tool_call_id, "decision": decision, "by": by})  # fmt: skip
        return {"decision": decision, "by": by}


def request(text="Hello", mode="single", model="coder", **over):
    base = {"turn_id": "t_00000000000000aa", "conversation_id": "c_00000000000000aa", "user_id": "alice",
            "is_admin": False, "mode": mode, "model": model, "history": [], "text": text,
            "taint": [], "options": {"web": True, "servers": []}, "cost_ceiling_usd": 1.0}  # fmt: skip
    base.update(over)
    return base


class Harness:
    """An engine on a fake gateway, and what a test wants to look at afterwards.

    `routing=True` gives the gateway client a scheduler and a circuit breaker that know the model index
    (slots per model, intermittent models, the first-byte bound), as `build_engine` of version 2 does;
    without it the client makes its own, which hold the process limit alone and never open (the defaults
    of 9.10). Either way they are `h.scheduler` and `h.health`. `tools` (name -> EngineTool, or a
    callable(deps) returning that), `files` and `nonce` go into the engine's `deps`, whatever its
    constructor takes."""

    def __init__(self, script=None, *, toolbox=None, settings=None, limits=None, gateway=None, clock=None,
                 rng=None, index_file=INDEX_FILE, answers=(), on_event=None, fallback_model="coder",
                 routing=False, tools=None, files=None, nonce=None):  # fmt: skip
        from web_harness import contracts
        from web_harness.engine import NativeEngine
        from web_harness.engine.gateway import Gateway
        from web_harness.engine.health import ModelHealth
        from web_harness.engine.model_index import load
        from web_harness.engine.scheduler import Scheduler

        self.contracts = contracts
        self.clock = clock or Clock()
        self.gateway = gateway or FakeGateway(script)
        self.toolbox = toolbox or FakeToolbox()
        self.settings = Settings(settings)
        values = {name: contracts.limit(name) for name in contracts.LIMITS}
        values.update(limits or {})
        self.index = load(index_file)
        parts = {}
        if routing:
            parts = {"scheduler": Scheduler(self.index, total=int(values["GATEWAY_PARALLEL"]), clock=self.clock),
                     "health": ModelHealth(self.index, self.clock, sleep=self.clock.sleep)}  # fmt: skip
        self.client = Gateway(GATEWAY_URL, GATEWAY_KEY, transport=self.gateway.transport, clock=self.clock,
                              sleep=self.clock.sleep, rng=rng or (lambda: 0.5),
                              parallel=int(values["GATEWAY_PARALLEL"]), per_min=values["GATEWAY_CALLS_PER_MIN"],
                              retries=int(values["GATEWAY_RETRIES"]),
                              retries_failover=int(values["GATEWAY_RETRIES_FAILOVER"]), **parts)  # fmt: skip
        self.scheduler, self.health = self.client.scheduler, self.client.health
        self.engine = NativeEngine(gateway=self.client, index=self.index, toolbox=self.toolbox,
                                   settings=self.settings, fallback_model=fallback_model, user_salt="pepper",
                                   clock=self.clock, limits=limits)  # fmt: skip
        self.deps = self.engine.deps
        if files is not None:
            self.deps.files = files
        if nonce is not None:
            self.deps.nonce = nonce if callable(nonce) else (lambda: nonce)
        if tools is not None:
            self.deps.tools = dict(tools(self.deps) if callable(tools) else tools)
        self.answers = answers
        self.on_event = on_event
        self.events: list[dict] = []
        self.control = None
        self.result = None

    async def emit(self, event):
        """Every event an engine emits passes the strict check: no key outside its type's lists (8.3)."""
        self.contracts.check_event_strict(event)
        assert "seq" not in event and "ts" not in event and "turn_id" not in event
        self.events.append(event)
        if self.on_event is not None:
            outcome = self.on_event(event, self)
            if asyncio.iscoroutine(outcome):
                await outcome

    async def turn(self, req=None, **over):
        """Run one turn inside a running loop. Every event is checked against the contract."""
        req = req or request(**over)
        self.control = Control(self.answers, self.clock)
        first = len(self.events)
        self.control.emit = self.emit
        self.result = await self.engine.run_turn(req, self.emit, self.control)
        return self.events[first:]

    # --- the run loop without the engine's own start of a turn (what engine-root builds on) -----------------
    def new_turn(self, req=None, **over):
        """A `loop.Turn` on this harness's deps, emit and a fresh control. Inside a running loop."""
        from web_harness.engine.loop import Turn

        req = req or request(**over)
        self.control = Control(self.answers, self.clock)
        self.control.emit = self.emit
        limits = self.deps.limits
        return Turn(self.deps, req, self.emit, self.control, max_steps=int(limits["LIMIT_STEPS"]),
                    max_delegations=int(limits["LIMIT_DELEGATIONS"]),
                    max_worker_steps=int(limits["LIMIT_WORKER_STEPS"]),
                    max_tool_calls=int(limits["LIMIT_TOOL_CALLS"]),
                    cost_ceiling=float(req.get("cost_ceiling_usd", 1.0)))  # fmt: skip

    def new_root(self, turn, model=None, **over):
        """A root run on `model` (default: the request's), not yet started."""
        from web_harness.engine.loop import Run

        chosen = self.index.models[model or turn.request["model"]]
        fields = dict(id=self.contracts.new_id("run"), role="root", model=chosen, max_steps=turn.max_steps,
                      started=turn.started, deadline=turn.deadline, interactive=True,
                      frontier_bound=chosen.frontier, selectors=None,
                      taint=set(turn.request.get("taint") or []), known_urls=set(turn.user_urls))  # fmt: skip
        fields.update(over)
        return Run(**fields)

    async def root_loop(self, turn, root, *, forced_calls=None, toolbox=True, system="You are a test."):
        """`run_loop` for a root run whose tool list is fixed by `loop.fix_tools`. Emits run.started first."""
        from web_harness.engine import loop

        await self.emit({"type": "run.started", "run_id": root.id, "parent_run_id": None, "role": "root",
                         "model": root.model.id, "task_type": None, "goal": None, "delegate_call_id": None})  # fmt: skip

        async def prepare():
            await loop.fix_tools(turn, root, toolbox=toolbox)
            root.head = [{"role": "system", "content": system},
                         {"role": "user", "content": str(turn.request.get("text") or "")}]  # fmt: skip

        await loop.run_loop(turn, root, prepare, forced_calls)
        return root

    def run(self, req=None, **over):
        async def go():
            try:
                return await self.turn(req, **over)
            finally:
                await self.engine.aclose()

        return asyncio.run(go())

    # --- looking at the stream ---------------------------------------------------------------------------
    def of(self, kind, **match):
        return [e for e in self.events if e["type"] == kind and all(e.get(k) == v for k, v in match.items())]

    def one(self, kind, **match):
        found = self.of(kind, **match)
        assert len(found) == 1, f"{kind} {match}: {len(found)} events"
        return found[0]

    def types(self):
        return [e["type"] for e in self.events]

    def shape(self):
        return self.contracts.shape(self.events)


def well_formed(events, contracts):
    """The invariants of section 8.2 that hold for every stream, however the turn ended."""
    assert events[0]["type"] == "turn.started" and events[-1]["type"] == "turn.completed"
    assert [e["type"] for e in events].count("turn.completed") == 1
    started = [e["run_id"] for e in events if e["type"] == "run.started"]
    completed = [e["run_id"] for e in events if e["type"] == "run.completed"]
    assert sorted(started) == sorted(completed) and len(set(started)) == len(started)
    opened = [e["tool_call_id"] for e in events if e["type"] == "tool.started"]
    closed = [e["tool_call_id"] for e in events if e["type"] == "tool.completed"]
    assert sorted(opened) == sorted(closed) and len(set(opened)) == len(opened)
    replayed = [e for e in events if e["type"] == "message.completed" and e["replay"]]
    assert [e["role"] for e in replayed] == ["user", "assistant"]
    for event in events:
        contracts.check_event_strict(event)
        for key in ("run_id", "message_id", "tool_call_id", "child_run_id"):
            if event.get(key) is not None:
                assert contracts.ID_RE.match(event[key]), (key, event[key])
        if "usage" in event:
            assert tuple(event["usage"]) == contracts.USAGE_KEYS
    for message in (e for e in events if e["type"] == "message.completed" and e["tool_calls"]):
        names = [c["id"] for c in message["tool_calls"]]
        after = events[events.index(message) + 1 : events.index(message) + 1 + len(names)]
        assert [e["type"] for e in after] == ["tool.started"] * len(names)
        assert [e["call_id"] for e in after] == names


def golden(name):
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()]


def v1(event, contracts):
    """The event as version 1 wrote it: without the optional keys of 8.3. The two version 1 transcripts
    carry none, so a version 2 stream is compared with them through this."""
    optional = contracts.EVENT_OPTIONAL.get(event["type"], ())
    return {k: v for k, v in event.items() if k not in optional}


class Tool:
    """A stand-in engine tool (loop.EngineTool). `decide` and `execute` are callables(turn, run, planned)
    or fixed values; `offer` a callable(turn, run) or a bool."""

    def __init__(self, name, *, offer=True, decide=None, execute=None, parameters=None):
        self.spec = {"name": name, "description": f"The engine tool {name}.",
                     "parameters": parameters or {"type": "object", "properties": {}}}  # fmt: skip
        self.offer, self._decide, self._execute = offer, decide, execute
        self.decided: list = []
        self.executed: list = []

    def offered(self, turn, run):
        return self.offer(turn, run) if callable(self.offer) else bool(self.offer)

    async def decide(self, turn, run, planned):
        self.decided.append((run.id, planned.args))
        answer = self._decide(turn, run, planned) if callable(self._decide) else self._decide
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer or {"action": "run", "reason": "", "rule": "none"}

    async def execute(self, turn, run, planned):
        from web_harness.engine.loop import Outcome

        self.executed.append((run.id, planned.args))
        answer = self._execute(turn, run, planned) if callable(self._execute) else self._execute
        if asyncio.iscoroutine(answer):
            answer = await answer
        if isinstance(answer, Outcome):
            return answer
        text = "done" if answer is None else str(answer)
        return Outcome(status="ok", result=text, content=text, data_class="internal")


@pytest.fixture
def kit():
    return SimpleNamespace(
        Clock=Clock, VirtualClock=VirtualClock, run_virtual=run_virtual, FakeGateway=FakeGateway, FakeToolbox=FakeToolbox, Settings=Settings, Control=Control,
        Harness=Harness, Reply=Reply, say=say, fail=fail, chunks_for=chunks_for, delta_chunk=delta_chunk,
        usage_chunk=usage_chunk, usage_obj=usage_obj, spec=spec, result=result, request=request,
        model_info=model_info, well_formed=well_formed, golden=golden, v1=v1, Tool=Tool, PRICES=PRICES,
        FABLE=FABLE, T0=T0,
        INDEX_FILE=INDEX_FILE, HARNESS=HARNESS, GATEWAY_URL=GATEWAY_URL, GATEWAY_KEY=GATEWAY_KEY)  # fmt: skip
