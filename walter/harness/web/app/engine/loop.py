"""The agent loop of one run (ARCHITECTURE.md, sections 9.3, 9.4, 9.6, 9.7).

A run is a root run (single mode, or the orchestrator) or a worker. All of them use `run_loop`: stream one
gateway call, decide and run the tool calls of the answer, repeat. The orchestrator adds the engine tool
`delegate` (orchestrator.py); everything else comes from the toolbox.

Stopping is cooperative: the three places a run waits (a gateway stream, a tool call, an approval) are raced
against `control.cancelled`, and a `Stopped` unwinds through the run, which closes itself in order.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .. import contracts
from ..contracts import new_id
from . import prompts
from .assemble import Assembler, add_usage, carries_thinking, normalise_usage, parse_arguments, strip_thinking, zero_usage
from .gateway import GatewayBadRequest, GatewayError, WallExceeded
from .ledger import Ledger, estimate_tokens, request_chars, worst_case
from .model_index import Model

log = logging.getLogger("web_harness.engine")

REASON_STOPPED = "stopped by the user"
REASON_INTERNAL = "internal error"
LIMIT_WORDS = {
    "steps": "the step limit was reached",
    "wall": "the time limit was reached",
    "tokens": "the token limit was reached",
    "cost": "the cost limit was reached",
    "tool_calls": "the tool-call limit was reached",
    "delegations": "the delegation limit was reached",
}
GOAL_EVENT_CHARS = 500


APPROVAL_STOP_GRACE_S = 2.0  # how long a stopped turn waits for the control to close an open approval


class Stopped(Exception):
    """The stop button: `control.cancelled` was set while the run was waiting."""


class LimitHit(Exception):
    def __init__(self, limit: str, scope: str, value: float, maximum: float):
        super().__init__(limit)
        self.limit, self.scope, self.value, self.maximum = limit, scope, value, maximum


@dataclass
class Deps:
    """What every turn of the process shares."""

    gateway: Any
    pricing: Any
    index: Any
    toolbox: Any
    settings: Any
    clock: Callable[[], float]
    limits: dict
    fallback_model: str
    user_salt: str
    version: str


@dataclass
class Outcome:
    """How one tool call ended."""

    status: str  # contracts.TOOL_STATUSES
    result: str  # what is stored and previewed
    content: str  # what the model gets as the tool message
    data_class: str | None = None
    truncated: bool = False
    error: dict | None = None
    child_run_id: str | None = None
    urls: tuple = ()
    taint: frozenset = frozenset()
    stopped: bool = False
    duration_ms: int | None = None


@dataclass
class Planned:
    """One tool call of a batch, decided before the batch runs."""

    call: dict
    tool_call_id: str
    name: str
    server: str | None
    arg_text: str
    args: dict | None
    action: str  # run | ask | deny
    reason: str = ""
    rule: str = "none"
    denied_status: str = "denied"  # "error" for arguments that were not usable
    handler: Any = None  # an engine tool
    plan: Any = None  # what the engine tool decided


@dataclass
class Run:
    id: str
    role: str  # root | worker
    model: Model
    max_steps: int
    started: float
    deadline: float
    interactive: bool
    frontier_bound: bool
    selectors: list | None
    taint: set
    known_urls: set
    parent: "Run | None" = None
    task_type: str | None = None
    goal: str | None = None
    delegate_call_id: str | None = None
    head: list = field(default_factory=list)  # the system prompt, earlier turns, the user message
    entries: list = field(default_factory=list)  # this run's assistant and tool messages, from memory
    specs: dict = field(default_factory=dict)  # name -> ToolSpec of the toolbox
    engine_tools: dict = field(default_factory=dict)  # name -> handler (delegate)
    tool_limit_told: bool = False  # the turn's tool-call limit line was written into this run
    tools_payload: list = field(default_factory=list)  # fixed when the run starts
    steps: int = 0
    usage: dict = field(default_factory=zero_usage)
    cost: float = 0.0
    answered: str | None = None
    fallback: bool = False
    status: str = "running"
    reason: str | None = None
    final_text: str = ""
    last_text: str = ""
    tools_used: list = field(default_factory=list)
    strip_thinking: bool = False
    noticed: set = field(default_factory=set)
    tool_slots: Any = None  # TOOL_PARALLEL, set when the run starts


class Turn:
    """The state all runs of one turn share."""

    def __init__(self, deps: Deps, request: dict, emit: Callable[[dict], Awaitable[None]], control: Any,
                 *, max_steps: int, max_delegations: int, max_worker_steps: int, max_tool_calls: int,
                 cost_ceiling: float):  # fmt: skip
        self.deps = deps
        self.request = request
        self.emit = emit
        self.control = control
        self.turn_id = str(request.get("turn_id") or "")
        self.started = deps.clock()
        self.wall_s = float(deps.limits["LIMIT_TURN_WALL_S"])
        self.deadline = self.started + self.wall_s
        self.max_steps = max_steps
        self.max_delegations = max_delegations
        self.max_worker_steps = max_worker_steps
        self.max_tool_calls = max_tool_calls
        self.tool_limit_noted = False
        self.ledger = Ledger(cost_ceiling)
        self.usage = zero_usage()
        self.cost = 0.0
        self.fallback = False
        self.tool_calls = 0
        self.delegations = 0
        self.delegation_limit_noted = False
        self.deferred: list[dict] = []  # events a tool decision wants emitted once the batch is announced
        self.workers = asyncio.Semaphore(int(deps.limits["WORKERS_PARALLEL"]))
        self.user_urls = contracts.extract_urls(str(request.get("text") or ""))
        digest = hashlib.sha256((deps.user_salt + str(request.get("user_id") or "")).encode("utf-8")).hexdigest()
        self.pseudonym = "wh-" + digest[:12]
        options = request.get("options") if isinstance(request.get("options"), dict) else {}
        self.options = {"web": bool(options.get("web")), "servers": list(options.get("servers") or [])}

    @property
    def tokens(self) -> int:
        return self.usage["prompt_tokens"] + self.usage["completion_tokens"]

    def ctx(self, run: Run) -> dict:
        """The toolbox context of a run, with its taint and known URLs as they are now."""
        return {
            "user_id": self.request.get("user_id"), "is_admin": bool(self.request.get("is_admin")),
            "conversation_id": self.request.get("conversation_id"), "turn_id": self.turn_id,
            "run_id": run.id, "role": run.role, "interactive": run.interactive,
            "frontier_bound": run.frontier_bound, "taint": sorted(run.taint),
            "selectors": list(run.selectors) if run.selectors is not None else None,
            "options": {"web": self.options["web"], "servers": list(self.options["servers"])},
            "known_urls": sorted(run.known_urls),
        }  # fmt: skip


# --- waiting, with the stop button ---------------------------------------------------------------------
async def until_stop(control: Any, awaitable: Awaitable) -> Any:
    """The awaitable's result, or Stopped (and the awaitable cancelled) when the turn is stopped first."""
    task = asyncio.ensure_future(awaitable)
    waiter = asyncio.ensure_future(control.cancelled.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        waiter.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)
        raise
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    if task.done():
        return task.result()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise Stopped()


async def _approval(control: Any, **question) -> Any:
    """The control's answer to an approval, or Stopped when the turn was stopped meanwhile.

    A stop does not cancel the question: the control answers it itself (deny, by the user) and emits the
    approval.resolved that pairs with its approval.requested (8.2). Only a control that still has not
    returned APPROVAL_STOP_GRACE_S after the stop is cancelled.
    """
    task = asyncio.ensure_future(control.request_approval(**question))
    waiter = asyncio.ensure_future(control.cancelled.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            await asyncio.wait({task}, timeout=APPROVAL_STOP_GRACE_S)
        if not task.done():
            raise Stopped()
        answer = task.result()
    finally:
        task.cancel()  # no effect on one that is done
        waiter.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)
    if control.cancelled.is_set():
        raise Stopped()  # also over an allow that arrived at the same moment
    return answer


async def _race(control: Any, source):
    """The items of an async generator, or Stopped when the turn is stopped while waiting for the next."""
    waiter = asyncio.ensure_future(control.cancelled.wait())
    pending = None
    try:
        while True:
            pending = asyncio.ensure_future(source.__anext__())
            await asyncio.wait({pending, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if waiter.done():  # stop wins, also over an item that arrived at the same moment
                raise Stopped()
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield item
    finally:
        waiter.cancel()
        if pending is not None:
            pending.cancel()  # no effect on one that is done; gather below also collects its exception
        await asyncio.gather(waiter, *([pending] if pending is not None else []), return_exceptions=True)
        await source.aclose()


@contextlib.asynccontextmanager
async def _slot(control: Any, semaphore: asyncio.Semaphore):
    await until_stop(control, semaphore.acquire())
    try:
        yield
    finally:
        semaphore.release()


# --- messages -------------------------------------------------------------------------------------------
def build_messages(run: Run, strip_all: bool = False) -> list[dict]:
    """The request's messages (9.3): the head, then this run's messages from memory. An assistant message
    keeps its thinking fields only when the model that produced it is the one expected to answer now."""
    expected = run.answered or run.model.id
    out = list(run.head)
    for entry in run.entries:
        if entry["kind"] == "assistant" and (strip_all or entry["answered"] != expected):
            out.append(strip_thinking(entry["message"]))
        else:
            out.append(entry["message"])
    return out


def request_body(turn: Turn, run: Run, messages: list[dict]) -> dict:
    model = run.model
    body: dict = {"model": model.id, "messages": messages, "stream": True,
                  "stream_options": {"include_usage": True}, "max_tokens": model.max_tokens,
                  "user": turn.pseudonym}  # fmt: skip
    if run.tools_payload:
        body["tools"] = run.tools_payload
        if model.parallel_tool_calls != "omit":
            body["parallel_tool_calls"] = model.parallel_tool_calls == "true"
    return body


def tools_payload(specs: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": s["name"], "description": s.get("description") or "",
                                              "parameters": s.get("parameters") or {"type": "object", "properties": {}}}}
            for s in specs]  # fmt: skip


def message_event(run_id: str, message_id: str, *, role: str, text: str, reasoning: str = "", tool_calls=(),
                  finish_reason=None, usage=None, cost_usd=None, model=None, fallback_from=None,
                  synthetic: bool = False, replay: bool = False) -> dict:  # fmt: skip
    return {"type": "message.completed", "run_id": run_id, "message_id": message_id, "role": role, "text": text,
            "reasoning": reasoning, "tool_calls": list(tool_calls), "finish_reason": finish_reason,
            "usage": usage or zero_usage(), "cost_usd": cost_usd, "model": model, "fallback_from": fallback_from,
            "synthetic": synthetic, "replay": replay}  # fmt: skip


def _money(value: float) -> float:
    return round(value, 8)


# --- one gateway call -----------------------------------------------------------------------------------
RETRY_NOTICES = {
    True: ("rate_limited", "the gateway is rate limiting; the call is being retried after a wait"),
    False: ("gateway_retry", "the gateway answered with an error or could not be reached; the call is being "
                             "retried after a wait"),
}  # fmt: skip


async def _notice(turn: Turn, run: Run, code: str, message: str, level: str = "warn") -> None:
    await turn.emit({"type": "notice", "level": level, "code": code, "message": message, "run_id": run.id})


async def _consume(turn: Turn, run: Run, body: dict, message_id: str, asm: Assembler, state: dict) -> None:
    deps = turn.deps
    agent = f"spark-web-harness/{deps.version} (turn={turn.turn_id}; run={run.id}; role={run.role})"
    source = deps.gateway.stream(body, user_agent=agent, deadline=run.deadline)
    async with contextlib.aclosing(_race(turn.control, source)) as events:
        async for kind, data in events:
            if kind == "chunk":
                for what, text in asm.feed(data):
                    await turn.emit({"type": "reasoning.delta" if what == "reasoning" else "text.delta",
                                     "run_id": run.id, "message_id": message_id, "text": text})  # fmt: skip
            elif kind == "headers":
                fallback = bool(data.get("fallback"))
                state["answered"] = deps.fallback_model if fallback else run.model.id
                state["fallback"] = fallback
                run.answered = state["answered"]
                await turn.emit({"type": "model.info", "run_id": run.id, "message_id": message_id,
                                 "requested": run.model.id, "answered": state["answered"], "fallback": fallback})  # fmt: skip
                if fallback:
                    run.fallback = turn.fallback = True
                    if "frontier_fallback" not in run.noticed:
                        run.noticed.add("frontier_fallback")
                        await _notice(turn, run, "frontier_fallback",
                                      f"the budget breaker answered with local {deps.fallback_model}")  # fmt: skip
            elif kind == "retry":
                # A 429 is the gateway's rate limit; a 5xx or a connection error is a failure. Each says so
                # once per run, in its own words.
                code, message = RETRY_NOTICES[data.get("status") == 429]
                if code not in run.noticed:
                    run.noticed.add(code)
                    await _notice(turn, run, code, message, "info")


async def model_call(turn: Turn, run: Run) -> Assembler:
    """Stream one gateway call of the run: model.info, the deltas, message.completed. Accounts its usage and
    cost in every ending. A call that ends early leaves its partial text as a message with replay false."""
    deps = turn.deps
    model = run.model
    message_id = new_id("message")
    asm = Assembler()
    state: dict = {"answered": None, "fallback": False}
    messages = build_messages(run, run.strip_thinking)
    body = request_body(turn, run, messages)
    prompt_estimate = estimate_tokens(request_chars(body))

    price = deps.pricing.price(model.id) if model.frontier else None
    worst = 0.0
    if model.frontier:
        if price is None:  # checked before the run starts; a price that vanished mid-turn ends the run
            raise GatewayError(f"no price is known for {model.id}")
        worst = worst_case(body, price)
        if not await turn.ledger.reserve(worst):
            raise LimitHit("cost", "turn", _money(turn.ledger.would_be(worst)), turn.ledger.ceiling)

    async def account() -> tuple[dict, float | None]:
        usage, stated = normalise_usage(asm.usage)
        known = True
        if state["answered"] is None:
            actual = cost = 0.0  # no call was answered
        elif not model.frontier or state["fallback"]:
            actual = cost = 0.0
        elif stated is not None:
            actual = cost = stated
        elif asm.usage is not None:
            actual = cost = deps.pricing.cost(model.id, usage) or 0.0
        else:  # answered, but the stream ended before its usage: estimate, and say that it is one
            actual = prompt_estimate * price["input"] + estimate_tokens(asm.output_chars) * price["output"]
            cost, known = None, False
        if model.frontier:
            await turn.ledger.settle(worst, actual, known=known)
        add_usage(run.usage, usage)
        add_usage(turn.usage, usage)
        run.cost += actual
        turn.cost += actual
        return usage, (_money(cost) if cost is not None else None)

    def completed(usage: dict, cost: float | None, *, calls: list, replay: bool, finish) -> dict:
        fallback_from = model.id if state["fallback"] else None
        return message_event(run.id, message_id, role="assistant", text=asm.text, reasoning=asm.reasoning,
                             tool_calls=[{"id": c["id"], "name": c["function"]["name"]} for c in calls],
                             finish_reason=finish, usage=usage, cost_usd=cost, model=state["answered"],
                             fallback_from=fallback_from, replay=replay)  # fmt: skip

    try:
        try:
            await _consume(turn, run, body, message_id, asm, state)
        except GatewayBadRequest:
            if run.strip_thinking or not carries_thinking(messages):
                raise
            # The provider refused fields that only the model which wrote them accepts: once more without.
            run.strip_thinking = True
            await _notice(turn, run, "thinking_dropped",
                          "the model did not accept earlier reasoning; the call was repeated without it", "info")  # fmt: skip
            body = request_body(turn, run, build_messages(run, True))
            await _consume(turn, run, body, message_id, asm, state)
    except BaseException as exc:
        usage, cost = await account()
        run.last_text = asm.text or run.last_text
        if not isinstance(exc, asyncio.CancelledError) and (asm.text or asm.reasoning):
            await turn.emit(completed(usage, cost, calls=[], replay=False, finish=None))
        if isinstance(exc, WallExceeded):
            worker_first = run.role == "worker" and run.deadline < turn.deadline
            limit = deps.limits["LIMIT_WORKER_WALL_S"] if worker_first else turn.wall_s
            raise LimitHit("wall", "run" if worker_first else "turn", limit, limit) from None
        raise

    usage, cost = await account()
    calls = asm.tool_calls()
    run.last_text = asm.text or run.last_text
    await turn.emit(completed(usage, cost, calls=calls, replay=run.role == "root" and not calls,
                              finish=asm.finish_reason))  # fmt: skip
    return asm


# --- tool calls -----------------------------------------------------------------------------------------
def _denied(reason: str, rule: str = "denied", status: str = "denied") -> Outcome:
    text = f"denied: {reason}" if status == "denied" else reason
    return Outcome(status=status, result=text, content=text, error={"code": rule, "message": reason})


async def _plan(turn: Turn, run: Run, call: dict, ctx: dict, deny_all: str | None) -> Planned:
    limits = turn.deps.limits
    name = call["function"]["name"]
    arg_text = call["function"]["arguments"]
    spec = run.specs.get(name)
    planned = Planned(call=call, tool_call_id=new_id("tool_call"), name=name,
                      server=spec.get("server") if spec else None, arg_text=arg_text, args=None, action="deny")  # fmt: skip
    if deny_all is not None:
        planned.reason, planned.rule = deny_all, "limit"
        return planned
    if turn.tool_calls >= turn.max_tool_calls:
        planned.reason, planned.rule = "tool-call limit reached", "limit"
        turn.tool_calls += 1
        return planned
    turn.tool_calls += 1
    args, problem = parse_arguments(arg_text, int(limits["TOOL_ARGS_CHARS"]))
    if problem is not None:
        planned.reason, planned.rule, planned.denied_status = f"invalid arguments: {problem}", "invalid_arguments", "error"
        return planned
    planned.args = args
    handler = run.engine_tools.get(name)
    if handler is None and spec is None:
        # Rule 1 of 11.2, held here as well: what this run was not given is never passed on.
        planned.reason, planned.rule = "this tool was not offered to this run", "not_offered"
        return planned
    try:
        if handler is not None:
            planned.handler = handler
            decision = await handler.decide(turn, run, planned)
        else:
            decision = turn.deps.toolbox.decide(ctx, name, args)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a broken policy check must never let a call through
        log.error("tool decision failed (%s)", exc.__class__.__name__)
        planned.reason, planned.rule, planned.denied_status = "the policy check failed", "internal", "error"
        return planned
    action = decision.get("action")
    planned.reason = str(decision.get("reason") or "")
    planned.rule = str(decision.get("rule") or "none")
    planned.denied_status = decision.get("status") or "denied"
    if action == "ask" and not run.interactive:
        # A worker has nobody to ask. The toolbox says so itself (rule 9); this is the second lock.
        action, planned.rule = "deny", "needs_approval"
        planned.reason = "this call needs an approval, and a worker has nobody to ask"
    planned.action = action if action in ("run", "ask") else "deny"
    if planned.action == "deny" and not planned.reason:
        planned.reason = "not allowed"
    return planned


async def _execute(turn: Turn, run: Run, planned: Planned, ctx: dict) -> Outcome:
    deps = turn.deps
    control = turn.control
    began = deps.clock()
    try:
        if planned.action == "deny":
            outcome = _denied(planned.reason, planned.rule, planned.denied_status)
        else:
            outcome = None
            async with _slot(control, run.tool_slots):
                if planned.action == "ask":
                    answer = await _approval(
                        control, run_id=run.id, tool_call_id=planned.tool_call_id, name=planned.name,
                        server=planned.server, arguments=planned.arg_text, reason=planned.reason)  # fmt: skip
                    if not isinstance(answer, dict) or answer.get("decision") != "allow":
                        timed_out = isinstance(answer, dict) and answer.get("by") == "timeout"
                        outcome = _denied("nobody approved the call in time" if timed_out
                                          else "the user did not approve the call", "approval")  # fmt: skip
                if outcome is None:
                    if planned.name not in run.tools_used:
                        run.tools_used.append(planned.name)
                    if planned.handler is not None:
                        outcome = await planned.handler.execute(turn, run, planned)
                    else:
                        outcome = await _toolbox_call(turn, planned, ctx, run.specs.get(planned.name))
    except Stopped:
        text = "cancelled: the turn was stopped"
        outcome = Outcome(status="cancelled", result=text, content=text, stopped=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - every call id gets its tool message
        log.error("tool call failed (%s)", exc.__class__.__name__)
        outcome = _denied("error: the tool call failed inside the harness", "internal", "error")
    if outcome.duration_ms is None:
        outcome.duration_ms = max(0, int((deps.clock() - began) * 1000))
    preview_chars = int(deps.limits["TOOL_PREVIEW_CHARS"])
    await turn.emit({"type": "tool.completed", "run_id": run.id, "tool_call_id": planned.tool_call_id,
                     "status": outcome.status, "preview": outcome.result[:preview_chars],
                     "result_chars": len(outcome.result), "truncated": outcome.truncated,
                     "data_class": outcome.data_class, "duration_ms": outcome.duration_ms, "error": outcome.error,
                     "child_run_id": outcome.child_run_id,
                     contracts.PRIVATE_KEY: {"result": outcome.result}})  # fmt: skip
    return outcome


async def _toolbox_call(turn: Turn, planned: Planned, ctx: dict, spec: dict | None) -> Outcome:
    timeout = float(turn.deps.limits["TOOL_TIMEOUT_S"])
    try:
        result = await until_stop(turn.control, asyncio.wait_for(
            turn.deps.toolbox.call(ctx, planned.name, planned.args), timeout))  # fmt: skip
    except asyncio.TimeoutError:
        text = f"error: the tool did not answer within {timeout:g} s"
        return Outcome(status="timeout", result=text, content=text, error={"code": "timeout", "message": text})
    ok = bool(result.get("ok"))
    error = result.get("error") if isinstance(result.get("error"), dict) else None
    text = str(result.get("text") or "")
    if not text and not ok:
        text = "error: " + str((error or {}).get("message") or "the tool failed")
    if not ok and error is None:
        error = {"code": "tool_error", "message": "the tool failed"}
    data_class = result.get("data_class")
    if data_class not in contracts.DATA_CLASSES:  # a result that does not say: the class the tool was listed with
        data_class = (spec or {}).get("data_class")
        data_class = data_class if data_class in contracts.DATA_CLASSES else None
    # The taint grows by what a call returned. A failed call returned data only when somebody else wrote its
    # text (an external or onboarded server's error has the tool's class); a line of our own (class internal:
    # a refusal, a time-out, a built-in server's error) holds none, and adds nothing.
    entered = ok or (bool(result.get("text")) and data_class != contracts.INTERNAL)
    urls = tuple(u for u in map(contracts.norm_url, result.get("urls") or []) if u) if ok else ()
    duration = result.get("duration_ms")
    return Outcome(status="ok" if ok else "error", result=text,
                   content=prompts.tool_content(planned.name, planned.server, text),
                   data_class=data_class, truncated=bool(result.get("truncated")), error=None if ok else error,
                   urls=urls, taint=frozenset({data_class}) if data_class and entered else frozenset(),
                   duration_ms=int(duration) if isinstance(duration, (int, float)) else None)  # fmt: skip


async def tool_batch(turn: Turn, run: Run, calls: list[dict], deny_all: str | None = None) -> None:
    """Decide every call against the run's state from before the batch, announce them all, run them in
    parallel, then append one tool message per call in the order of the calls."""
    limits = turn.deps.limits
    ctx = turn.ctx(run)
    planned = [await _plan(turn, run, call, ctx, deny_all) for call in calls]
    for p in planned:
        await turn.emit({"type": "tool.started", "run_id": run.id, "tool_call_id": p.tool_call_id,
                         "call_id": p.call["id"], "name": p.name, "server": p.server,
                         "arguments": p.arg_text[: int(limits["TOOL_ARGS_CHARS"])], "decision": p.action})  # fmt: skip
    deferred, turn.deferred = turn.deferred, []
    for event in deferred:  # what a decision had to say (limit.hit delegations), after every tool.started
        await turn.emit(event)
    outcomes = await asyncio.gather(*(_execute(turn, run, p, ctx) for p in planned))
    before = set(run.taint)
    for p, outcome in zip(planned, outcomes):
        run.entries.append({"kind": "tool", "message": {"role": "tool", "tool_call_id": p.call["id"],
                                                         "content": outcome.content}})  # fmt: skip
        run.taint |= outcome.taint
        run.known_urls |= set(outcome.urls)
    if run.role == "root" and run.taint != before:
        await turn.emit({"type": "taint.changed", "taint": sorted(run.taint)})
    if any(outcome.stopped for outcome in outcomes):
        raise Stopped()
    if deny_all is None and turn.tool_calls >= turn.max_tool_calls and planned:
        # The turn goes on: every run that reaches the limit is told once and gets one more step to answer
        # from what it has. A turn that ended here had paid for its work and said nothing.
        run.tool_limit_told = True
        if not turn.tool_limit_noted and turn.tool_calls > turn.max_tool_calls:  # a call was denied
            turn.tool_limit_noted = True
            await turn.emit({"type": "limit.hit", "scope": "turn", "run_id": run.id, "limit": "tool_calls",
                             "value": turn.tool_calls, "max": turn.max_tool_calls})  # fmt: skip
        message = run.entries[-1]["message"]
        run.entries[-1]["message"] = {**message, "content": message["content"] + "\n" + prompts.TOOL_LIMIT_LINE}


# --- the loop -------------------------------------------------------------------------------------------
def check_limits(turn: Turn, run: Run) -> None:
    """Before every model call (which is also: after every tool batch)."""
    limits = turn.deps.limits
    if turn.control.cancelled.is_set():
        raise Stopped()
    now = turn.deps.clock()
    if run.role == "worker" and now - run.started >= limits["LIMIT_WORKER_WALL_S"]:
        raise LimitHit("wall", "run", round(now - run.started, 3), limits["LIMIT_WORKER_WALL_S"])
    if now - turn.started >= turn.wall_s:
        raise LimitHit("wall", "turn", round(now - turn.started, 3), turn.wall_s)
    if turn.tokens >= limits["LIMIT_TURN_TOKENS"]:
        raise LimitHit("tokens", "turn", turn.tokens, limits["LIMIT_TURN_TOKENS"])


async def _steps(turn: Turn, run: Run) -> None:
    for step in range(1, run.max_steps + 1):
        check_limits(turn, run)
        last = step == run.max_steps
        # One step before the last a model is told so: one that plans its last tool calls answers at the last
        # step instead of asking for more and ending without a report.
        line = prompts.STEP_LIMIT_LINE if last else prompts.STEP_WARNING_LINE if step == run.max_steps - 1 else ""
        if line and run.entries and run.entries[-1]["kind"] == "tool":
            message = run.entries[-1]["message"]
            run.entries[-1]["message"] = {**message, "content": message["content"] + "\n" + line}
        run.steps = step
        await turn.emit({"type": "step.started", "run_id": run.id, "step": step})
        asm = await model_call(turn, run)
        calls = asm.tool_calls()
        if not calls:  # decided by the accumulated calls, not by finish_reason
            run.final_text = asm.text
            return
        run.entries.append({"kind": "assistant", "message": asm.raw(), "answered": run.answered})
        # A run that was told of the turn's tool-call limit and asks for tools again ends, as at the step limit.
        over = run.tool_limit_told
        deny = "the step limit is reached; answer from what you have" if last else "tool-call limit reached" if over else None
        await tool_batch(turn, run, calls, deny)
        if last:
            raise LimitHit("steps", "run", step, run.max_steps)
        if over:
            raise LimitHit("tool_calls", "turn", turn.tool_calls, turn.max_tool_calls)


async def run_loop(turn: Turn, run: Run, prepare: Callable[[], Awaitable[None]]) -> None:
    """Run `run` to its end. `prepare` fixes its tool list and emits run.tools. Never raises for a failure of
    the run: it sets run.status and run.reason, writes the closing message of a root run that ended without
    an answer, and always emits run.completed. Only a cancellation of the task itself passes through."""
    run.tool_slots = asyncio.Semaphore(int(turn.deps.limits["TOOL_PARALLEL"]))
    try:
        await prepare()
        await _steps(turn, run)
        run.status = "completed"
    except Stopped:
        run.status, run.reason = "cancelled", REASON_STOPPED
    except LimitHit as hit:
        run.status, run.reason = "limit", LIMIT_WORDS[hit.limit]
        await turn.emit({"type": "limit.hit", "scope": hit.scope, "run_id": run.id, "limit": hit.limit,
                         "value": hit.value, "max": hit.maximum})  # fmt: skip
    except GatewayError as exc:
        log.warning("run failed: gateway (%s)", exc.status)
        run.status, run.reason = "failed", f"gateway error: {exc.message}"
    except contracts.EngineRefusal as exc:
        run.status, run.reason = "failed", exc.message
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - run_turn never raises for a failure of the turn
        log.error("run failed: %s", exc.__class__.__name__)
        run.status, run.reason = "failed", REASON_INTERNAL
    if run.role == "root" and run.status != "completed":
        text = contracts.closing_message(run.reason or REASON_INTERNAL)["content"]
        run.final_text = text
        await turn.emit(message_event(run.id, new_id("message"), role="assistant", text=text, synthetic=True,
                                      replay=True))  # fmt: skip
    await turn.emit({"type": "run.completed", "run_id": run.id, "status": run.status, "reason": run.reason,
                     "steps": run.steps, "usage": dict(run.usage), "cost_usd": _money(run.cost),
                     "model_answered": run.answered, "fallback": run.fallback})  # fmt: skip
