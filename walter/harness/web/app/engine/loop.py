"""The agent loop of one run (ARCHITECTURE.md, sections 9.3 to 9.7 and 9.10).

A run is a root run (single mode, an orchestrator, the root of a swarm turn) or a worker. All of them use
`run_loop`: stream one gateway call, decide and run the tool calls of the answer, repeat. What the engine
handles itself is an **engine tool** (`EngineTool`: `delegate`, `swarm`, the file tools); everything else
comes from the toolbox.

Stopping is cooperative: the places a run waits (a worker slot, a gateway stream, a tool call, an approval)
are raced against `control.cancelled`, and a `Stopped` unwinds through the run, which closes itself in order.

A gateway call that fails before its first chunk moves the run to another model of its chain, once per run
and never across locality (`may_fail_over`, 9.10).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from .. import contracts
from ..contracts import new_id
from . import prompts
from .assemble import Assembler, add_usage, carries_thinking, normalise_usage, parse_arguments, strip_thinking, zero_usage
from .gateway import GatewayBadRequest, GatewayError, ModelDown, WallExceeded, traceparent, user_agent
from .ledger import Ledger, estimate_tokens, request_chars, worst_case
from .model_index import Model
from .selection import select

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
RECHECK_S = 0.05  # the shortest real wait between two looks at the injected clock
FORCED_CALL_ID = "forced_{n}"  # the id of a tool call the engine wrote itself (9.11)
DOWN_WORDS = {"held": "is switched off by an admin", "breaker_open": "is not answering",
              "not_answering": "is not answering"}  # fmt: skip
TRIAL_KINDS = ("breaker_open", "half_open_busy", "held")  # a "retry" item that waits for a breaker's trial
_UNSET: Any = object()


class Stopped(Exception):
    """The stop button: `control.cancelled` was set while the run was waiting."""


class LimitHit(Exception):
    def __init__(self, limit: str, scope: str, value: float, maximum: float):
        super().__init__(limit)
        self.limit, self.scope, self.value, self.maximum = limit, scope, value, maximum


class EngineTool(Protocol):
    """A tool the engine handles itself. `spec` is the tool definition ({"name", "description",
    "parameters"}, or the wrapped OpenAI form); a tool whose definition depends on the turn (swarm: the
    user's teams) also has `spec_for(turn)`. The loop offers it to a run when `offered(turn, run)` and the
    run's model has the capability "tools"."""

    spec: dict

    def offered(self, turn: "Turn", run: "Run") -> bool: ...

    async def decide(self, turn: "Turn", run: "Run", planned: "Planned") -> dict: ...

    # {"action": "run" | "deny", "reason": str, "rule": str, "status"?: "error" | "denied"}; never "ask"

    async def execute(self, turn: "Turn", run: "Run", planned: "Planned") -> "Outcome": ...


def _nonce() -> str:
    return secrets.token_hex(4)


async def _spawn(*args, **kwargs):
    from .orchestrator import spawn_worker  # orchestrator.py imports this module

    return await spawn_worker(*args, **kwargs)


@dataclass
class Deps:
    """What every turn of the process shares. The breaker and the scheduler are `gateway.health` and
    `gateway.scheduler`."""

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
    files: Any = None  # the Files port (16.3); None: the file tools are not offered
    nonce: Callable[[], str] = _nonce  # 8 hex characters: one for a turn's files, one per swarm frame
    tools: dict = field(default_factory=dict)  # name -> EngineTool
    log_reader_problem: str = ""  # why there is no log reader (9.14); "" when there is one
    spawn: Callable[..., Awaitable[Any]] = _spawn  # orchestrator.spawn_worker; a swarm test counts spawns here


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
    duration_ms: int | None = None  # of the execution, when the tool measured it itself
    artifact: dict | None = None  # {"file_id", "name", "version"} of an artifact_write
    timing: dict | None = None  # {"queue_ms", "approval_ms", "exec_ms"}; the loop fills what is missing


@dataclass
class Planned:
    """One tool call of a batch, decided before the batch runs. `arg_text` is the full argument text as the
    model wrote it; events and the store get `contracts.display_arguments(name, arg_text)`."""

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
    step: int = 0


@dataclass
class Run:
    id: str
    role: str  # root | worker
    model: Model
    max_steps: int
    started: float  # when the run was made
    deadline: float  # the run's wall-clock end as it stands now
    interactive: bool
    frontier_bound: bool  # fixed when the run is made; a failover never clears it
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
    engine_tools: dict = field(default_factory=dict)  # name -> EngineTool offered to this run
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
    # --- version 2 (16.3); every field has a default -------------------------------------------------
    chain: list = field(default_factory=list)  # the model ids the run may move along; empty: its model alone
    selection: dict = field(default_factory=dict)  # the record of 9.10
    failovers: int = 0
    cost_cap: float | None = None  # a swarm member reserves against this lower ceiling
    token_cap: int | None = None  # and makes no call once the turn has used this many tokens
    files_scope: set | None = None  # None: a root run, every file; a worker: the names it was granted
    created: set = field(default_factory=set)  # names this run created
    wrote: dict = field(default_factory=dict)  # name -> version
    queue_ms: int = 0  # model-slot waits so far; it extends a worker's deadline (9.5)
    swarm_id: str | None = None
    member: str | None = None
    round: int | None = None
    after: tuple = ()  # the runs whose reports this run was given
    trusted_root: bool = False  # what it learns goes to a `trusted_input_only` model: the conversation's, or its parent's
    # --- what the loop keeps for itself ---------------------------------------------------------------
    needs: frozenset = frozenset()  # the capabilities its task needs (selection at a failover)
    select_role: str | None = None  # the role a failover selects with; None: by the run and the turn's mode
    start_taint: frozenset | None = None  # what the model was selected with; None: the taint as it is
    failed: list = field(default_factory=list)  # models this run moved away from
    ticket: Any = None  # a worker's admission (scheduler.WorkerTicket): moved at a failover
    granted: float | None = None  # when a worker got its slot: its wall clock starts here
    wall_s: float = 0.0  # a worker's own wall-clock allowance
    cap: float | None = None  # a worker's deadline is never later (the turn's, or the swarm's)
    slot_wait_ms: int = 0  # the wait for the worker slot
    model_ms: int = 0
    tool_ms: int = 0

    @property
    def trusted_input_only(self) -> bool:
        """May this run read no text from outside (11.2): its own model may not, or its words go to one that may not."""
        return self.trusted_root or self.model.trusted_input_only


class Turn:
    """The state all runs of one turn share."""

    def __init__(self, deps: Deps, request: dict, emit: Callable[[dict], Awaitable[None]], control: Any,
                 *, max_steps: int, max_delegations: int, max_worker_steps: int, max_tool_calls: int,
                 cost_ceiling: float, workers_parallel: int | None = None):  # fmt: skip
        self.deps = deps
        self.request = request
        self.emit = emit
        self.control = control
        self.turn_id = str(request.get("turn_id") or "")
        self.mode = str(request.get("mode") or "single")
        self.started = deps.clock()
        self.wall_s = float(deps.limits["LIMIT_TURN_WALL_S"])
        self.deadline = self.started + self.wall_s
        self.max_steps = max_steps
        self.max_delegations = max_delegations
        self.max_worker_steps = max_worker_steps
        self.max_tool_calls = max_tool_calls
        self.workers_parallel = _workers_parallel(deps, workers_parallel)
        self.tool_limit_noted = False
        self.ledger = Ledger(cost_ceiling)
        self.usage = zero_usage()
        self.cost = 0.0
        self.fallback = False
        self.tool_calls = 0
        self.delegations = 0
        self.delegation_limit_noted = False
        self.deferred: list[dict] = []  # events a tool decision wants emitted once the batch is announced
        self.spawn_lock = asyncio.Lock()  # one worker at a time is selected and counted towards its model's load
        self.user_urls = contracts.extract_urls(str(request.get("text") or ""))  # the typed text only (9.12)
        digest = hashlib.sha256((deps.user_salt + str(request.get("user_id") or "")).encode("utf-8")).hexdigest()
        self.pseudonym = "wh-" + digest[:12]
        options = request.get("options") if isinstance(request.get("options"), dict) else {}
        self.options = {"web": bool(options.get("web")), "servers": list(options.get("servers") or [])}
        # --- version 2 -----------------------------------------------------------------------------------
        trace = request.get("trace_id")
        self.trace_id = trace if isinstance(trace, str) and contracts.TRACE_ID_RE.match(trace) else ""
        self.nonce = str(deps.nonce())  # once per turn
        self.attachments: list[dict] = [dict(f) for f in request.get("attachments") or [] if isinstance(f, dict)]
        self.teams: dict[str, dict] = {t["name"]: t for t in request.get("teams") or []
                                       if isinstance(t, dict) and isinstance(t.get("name"), str)}  # fmt: skip
        self.manifest: dict[str, dict] = {f["name"]: dict(f) for f in request.get("files") or []
                                          if isinstance(f, dict) and isinstance(f.get("name"), str)}  # fmt: skip
        self.write_lock = asyncio.Lock()
        self.artifact_writes = 0
        self.file_refusal_noted = False

    @property
    def tokens(self) -> int:
        return self.usage["prompt_tokens"] + self.usage["completion_tokens"]

    def ctx(self, run: Run) -> dict:
        """The toolbox context of a run, with its taint and known URLs as they are now."""
        return {
            "user_id": self.request.get("user_id"), "is_admin": bool(self.request.get("is_admin")),
            "conversation_id": self.request.get("conversation_id"), "turn_id": self.turn_id,
            "run_id": run.id, "role": run.role, "interactive": run.interactive,
            "frontier_bound": run.frontier_bound, "trusted_input_only": run.trusted_input_only, "taint": sorted(run.taint),
            "selectors": list(run.selectors) if run.selectors is not None else None,
            "options": {"web": self.options["web"], "servers": list(self.options["servers"])},
            "known_urls": sorted(run.known_urls),
        }  # fmt: skip


def _setting(deps: Deps, key: str, default: Any) -> Any:
    try:
        value = deps.settings.get(key)
    except Exception:  # noqa: BLE001 - the view promises a valid value; a broken one must not stop a turn
        return default
    return default if value is None else value


def _workers_parallel(deps: Deps, given: int | None) -> int:
    """WORKERS_PARALLEL of a turn: what the engine passes, else the setting, else the limit; never above
    the hard maximum."""
    value = given if given is not None else _setting(deps, "limits.workers_parallel", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1:
        value = deps.limits["WORKERS_PARALLEL"]
    hard = contracts.LIMITS["WORKERS_PARALLEL"][1]
    return max(1, int(min(value, hard) if hard is not None else value))


def _ms(seconds: float) -> int:
    return max(0, int(round(seconds * 1000)))


# --- models: roles, and where a run may move (9.10) -------------------------------------------------------
DOWN_WHYS = ("held", "breaker_open", "half_open_busy")  # the `why` of a candidate that was skipped for its health


def model_roles(deps: Deps, model: Model) -> list[str]:
    """The roles of the index, with `orchestrator` on a local model decided by the setting
    orchestrator.allow_local alone. This is the `roles` argument of every `select` the engine makes."""
    roles = [r for r in model.roles if r != "orchestrator" or model.frontier]
    if not model.frontier and "single" in model.roles and _setting(deps, "orchestrator.allow_local", False) is True:
        roles.append("orchestrator")
    return [r for r in ("single", "orchestrator", "worker") if r in roles]


def selection_role(turn: Turn, run: Run) -> str:
    """What a run needs of its model: "worker", "single" or "orchestrator". A swarm turn needs an
    orchestrator, or a local model with the role `single` while swarm.allow_local_root is on (9.11)."""
    if run.select_role:
        return run.select_role
    if run.role == "worker":
        return "worker"
    if turn.mode == "single":
        return "single"
    if turn.mode == "swarm" and not run.model.frontier and _setting(turn.deps, "swarm.allow_local_root", True) is not False:
        return "single"
    return "orchestrator"


def failover_selection(turn: Turn, run: Run) -> dict | None:
    """The selection a failover of this run would make now (9.10 "Failover"), or None when the run has
    already failed over or no model of its chain is eligible. A candidate keeps the run's locality: a model
    of the same route and profile as the one that failed, and, in the run's first step, a local model for a
    run on a frontier one. A local run never gets a frontier model."""
    deps = turn.deps
    if run.failovers >= int(deps.limits["FAILOVERS_PER_RUN"]):
        return None
    index, failed = deps.index, run.model
    if failed.id not in index.models:
        return None
    chain = [failed.id]
    for model_id in run.chain:
        model = index.models.get(model_id)
        if model is None or model_id in chain or model_id in run.failed:
            continue
        same = model.route == failed.route and model.profile == failed.profile
        to_local = run.steps <= 1 and failed.frontier and not model.frontier
        if same or to_local:
            chain.append(model_id)
    if len(chain) < 2:
        return None
    health = getattr(deps.gateway, "health", None)
    # A free trial is right for a run that starts and wrong here: the run would spend its one failover on a model
    # that may still be off. `usable_for_move` never offers one of an intermittent model, whatever put this run
    # where it is; nor does a run go back to a model its own selection kept it from because it was down.
    kept_from = {c.get("model"): c.get("why") for c in (run.selection or {}).get("candidates") or ()
                 if isinstance(c, dict) and c.get("verdict") == "skipped" and c.get("why") in DOWN_WHYS}  # fmt: skip

    def usable(model_id: str) -> str | None:
        if health is None:
            return None
        why = health.usable_for_move(model_id)
        if why is None and model_id in kept_from and health.snapshot(model_id).get("state") != "up":
            return kept_from[model_id]  # still not known to answer: only a call that was answered changes that
        return why

    taint = run.start_taint if run.start_taint is not None else run.taint
    # For a `trusted_input_only` model the run as it is now counts: what it has read, and what its tools return.
    outside = contracts.outside(run.taint) or any(s.get("data_class") != contracts.INTERNAL for s in run.specs.values())
    record = select(chain, index=index, role=selection_role(turn, run), roles=lambda m: model_roles(deps, m),
                    taint=taint, needs=run.needs, unavailable=deps.pricing.unavailable, usable=usable,
                    frontier_block=deps.toolbox.frontier_block, outside=outside, exclude=[failed.id])  # fmt: skip
    return record if record.get("chosen") else None


def may_fail_over(turn: Turn, run: Run) -> str | bool:
    """9.10: the model the run would move to now, False when there is none: the run has failed over already,
    or no candidate is eligible. The gateway asks at every decision of a call."""
    record = failover_selection(turn, run)
    return record["chosen"] if record is not None else False


# --- delegations and files ---------------------------------------------------------------------------------
def reserve_delegations(turn: Turn, run: Run, n: int) -> bool:
    """Take `n` of the turn's delegations (a delegate worker is one, a swarm its `runs_max`). False: not
    enough are left; `limit.hit delegations` is deferred once per turn, to follow the batch's tool.started."""
    if turn.delegations + n > turn.max_delegations:
        if not turn.delegation_limit_noted:
            turn.delegation_limit_noted = True
            turn.deferred.append({"type": "limit.hit", "scope": "turn", "run_id": run.id, "limit": "delegations",
                                  "value": turn.delegations, "max": turn.max_delegations})  # fmt: skip
        return False
    turn.delegations += n
    return True


def release_delegations(turn: Turn, n: int) -> None:
    """Give back what a swarm reserved and did not use."""
    turn.delegations = max(0, turn.delegations - max(0, int(n)))


def words_reach_frontier(turn: Turn, run: Run) -> bool:
    """May what this run writes be sent to a frontier model: its own next request (`frontier_bound`), or the
    free-text goal of a worker or team member it may start. The second is open while the run has `delegate`
    or `swarm`, some task's chain holds a frontier model (whether or not that model is up or on the key just
    now), and the run's taint holds no class that keeps every worker off such a model."""
    if run.frontier_bound:
        return True
    index = turn.deps.index
    return (any(name in run.engine_tools for name in ("delegate", "swarm"))
            and any(index.models[m].frontier for task in index.tasks.values() for m in task.models if m in index.models)
            and not turn.deps.toolbox.frontier_block(sorted(run.taint)))  # fmt: skip


def visible_files(turn: Turn, run: Run) -> tuple[list[dict], int]:
    """(the files the run may be told of, how many are counted instead). Being told a name adds nothing to a
    taint, so a run whose words may reach a frontier model is told neither the name nor the size of a file
    whose classes `frontier_block` names, only how many there are. The context block (9.3), file_list and the
    error for an unknown grant use this one function."""
    return _files_of(turn, run, words_reach_frontier(turn, run))


def readable_files(turn: Turn, run: Run) -> tuple[list[dict], int]:
    """(the files the run may read by F2 and F4, how many F4 hides): what file_search searches. A local run
    may read a file it was not told of, for the result brings the file's classes into its taint."""
    return _files_of(turn, run, run.frontier_bound)


def _files_of(turn: Turn, run: Run, guarded: bool) -> tuple[list[dict], int]:
    """The live files in the run's scope (a worker's: the ones it was granted and the ones it created), and
    how many are left out: with `guarded` those with a class that may not go to a frontier model, and for a
    `trusted_input_only` run those with text from outside."""
    block = turn.deps.toolbox.frontier_block
    shown: list[dict] = []
    hidden = 0
    for name, info in turn.manifest.items():
        if run.files_scope is not None and name not in run.files_scope and name not in run.created:
            continue
        if run.trusted_input_only and contracts.outside(info.get("classes")):
            hidden += 1
            continue
        if guarded and block(sorted(c for c in info.get("classes") or [] if isinstance(c, str))):
            hidden += 1
            continue
        shown.append(info)
    return shown, hidden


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


async def _race(control: Any, source, expiry: Callable[[], float | None] | None = None,
                clock: Callable[[], float] | None = None, moved: asyncio.Event | None = None):  # fmt: skip
    """The items of an async generator, or Stopped when the turn is stopped while waiting for the next.
    `expiry()` is a deadline on `clock` that may move between two looks (None: none now): WallExceeded when
    it passes while waiting. Whoever moves it during a wait sets `moved`, and it is looked at again."""
    waiter = asyncio.ensure_future(control.cancelled.wait())
    mover = asyncio.ensure_future(moved.wait()) if moved is not None else None
    pending = None
    try:
        while True:
            pending = asyncio.ensure_future(source.__anext__())
            while True:
                limit = expiry() if expiry is not None else None
                timeout = None
                if limit is not None:
                    left = limit - clock()
                    if left <= 0:
                        raise _OwnWallExceeded()
                    timeout = max(RECHECK_S, left)
                await asyncio.wait({pending, waiter} | ({mover} if mover is not None else set()), timeout=timeout,
                                   return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
                if waiter.done():  # stop wins, also over an item that arrived at the same moment
                    raise Stopped()
                if pending.done():
                    break
                if mover is not None and mover.done():
                    moved.clear()
                    mover = asyncio.ensure_future(moved.wait())
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield item
    finally:
        rest = [task for task in (waiter, mover, pending) if task is not None]
        for task in rest:
            task.cancel()  # no effect on one that is done; gather below also collects its exception
        await asyncio.gather(*rest, return_exceptions=True)
        await source.aclose()


async def together(*awaitables: Awaitable) -> list:
    """`asyncio.gather` that leaves nothing behind: when one of them raises, the others are cancelled and have
    ended before the exception goes on, so none of them outlives its run, its turn or its slot."""
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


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


def strip_engine_tools(specs: list[dict]) -> list[dict]:
    """A toolbox list without any name the engine handles itself (contracts.ENGINE_TOOLS): depth 1 and the
    file rules never rest on what a server chose to call a tool."""
    return [s for s in specs if s.get("name") not in contracts.ENGINE_TOOLS]


def engine_tools_for(turn: Turn, run: Run) -> dict:
    """The engine tools this run is offered: each tool answers for itself, and a run whose model lacks the
    capability "tools" is offered none."""
    if "tools" not in getattr(run.model, "capabilities", ()):
        return {}
    offered = {}
    for name, tool in turn.deps.tools.items():
        try:
            if tool.offered(turn, run):
                offered[name] = tool
        except Exception as exc:  # noqa: BLE001 - a tool that cannot say is not offered
            log.error("engine tool offer failed (%s)", exc.__class__.__name__)
    return offered


def tool_definition(tool: Any, turn: Turn) -> dict:
    """An engine tool as the request's `tools` list holds it."""
    spec_for = getattr(tool, "spec_for", None)
    spec = spec_for(turn) if callable(spec_for) else tool.spec
    if isinstance(spec.get("function"), dict):  # already the wrapped form
        return {"type": "function", "function": spec["function"]}
    return tools_payload([spec])[0]


async def fix_tools(turn: Turn, run: Run, *, toolbox: bool = True) -> tuple[list[str], list[dict]]:
    """Fix the run's tool list (9.4) and emit run.tools: the toolbox's list without the engine's names
    (`toolbox` false: the toolbox is not asked, as for an orchestrator root or a task without selectors),
    followed by the engine tools the run is offered. Returns (offered names, withheld)."""
    specs: list[dict] = []
    withheld: list[dict] = []
    if toolbox:
        specs, withheld = await turn.deps.toolbox.list_tools(turn.ctx(run))
    specs = strip_engine_tools(specs)
    engine = engine_tools_for(turn, run)
    run.specs = {s["name"]: s for s in specs}
    run.engine_tools = engine
    run.tools_payload = tools_payload(specs) + [tool_definition(tool, turn) for tool in engine.values()]
    offered = [s["name"] for s in specs] + list(engine)
    withheld = [{"name": w["name"], "reason": w["reason"]} for w in withheld]
    await turn.emit({"type": "run.tools", "run_id": run.id, "offered": offered, "withheld": withheld})
    return offered, withheld


def message_event(run_id: str, message_id: str, *, role: str, text: str, reasoning: str = "", tool_calls=(),
                  finish_reason=None, usage=None, cost_usd=None, model=None, fallback_from=None,
                  synthetic: bool = False, replay: bool = False, timing: Any = _UNSET) -> dict:  # fmt: skip
    """`timing` (8.3) is an optional key: left out unless given; None on a message no gateway call wrote."""
    event = {"type": "message.completed", "run_id": run_id, "message_id": message_id, "role": role, "text": text,
             "reasoning": reasoning, "tool_calls": list(tool_calls), "finish_reason": finish_reason,
             "usage": usage or zero_usage(), "cost_usd": cost_usd, "model": model, "fallback_from": fallback_from,
             "synthetic": synthetic, "replay": replay}  # fmt: skip
    if timing is not _UNSET:
        event["timing"] = timing
    return event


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


class _OwnWallExceeded(WallExceeded):
    """The worker's own wall clock passed (the gateway's WallExceeded is the hard end: the turn's, or the swarm's)."""


class _OwnWall:
    """A worker's own wall clock during one gateway call (9.5). Its deadline is the grant of its slot plus
    LIMIT_WORKER_WALL_S plus the time its calls spent queued for a model slot, so the gateway is bounded by
    the hard end (the turn's deadline, or the swarm's) and this one is watched here: the queue time of the
    call at hand is known exactly when it has its slot, and until then it is not held against the run while
    the scheduler says that the call is queued."""

    def __init__(self, run: Run, clock: Callable[[], float], notice_s: float):
        self._clock, self._notice_s = clock, notice_s
        self.hard = run.cap if run.cap is not None else run.deadline
        self._base = None if run.granted is None else run.granted + run.wall_s + run.queue_ms / 1000.0
        self._allow = 0.0  # queue seconds of this call: exact once it has its slot
        self._queued_at: float | None = None
        self.moved = asyncio.Event()  # the deadline is another one, and no item of the gateway says so
        self.slot_at: float | None = None  # when the attempt at hand got its slot

    def queued(self) -> None:  # the scheduler's on_wait: the call has waited `notice_s` for its slot
        if self._queued_at is None:
            self._queued_at = self._clock() - self._notice_s

    def item(self) -> None:  # the gateway said something: the call is not in the queue (any more)
        if self._queued_at is not None:
            self._allow += max(0.0, self._clock() - self._queued_at)
            self._queued_at = None

    def slot(self, queue_ms: int) -> None:  # the gateway's on_slot: the wait is over, and this is all of it so far
        self._queued_at = None
        self._allow = max(0, queue_ms) / 1000.0
        self.slot_at = self._clock()
        self.moved.set()

    @property
    def queue_ms(self) -> int:
        return _ms(self._allow)

    def deadline(self) -> float | None:
        if self._base is None or self._queued_at is not None:
            return None
        return self._base + self._allow


def _agent(turn: Turn, run: Run) -> str:
    """The user agent of 9.1: ids, numbers and the role only (`gateway.user_agent` refuses anything else)."""
    swarm = run.swarm_id if run.swarm_id and run.swarm_id.startswith("s_") and contracts.ID_RE.match(run.swarm_id) else None
    return user_agent(turn.deps.version, turn_id=turn.turn_id, run_id=run.id, role=run.role, step=run.steps,
                      attempt=1, trace_id=turn.trace_id or None, swarm_id=swarm,
                      round=run.round if swarm and isinstance(run.round, int) else None)  # fmt: skip


async def _consume(turn: Turn, run: Run, body: dict, message_id: str, asm: Assembler, state: dict,
                   can_move: Callable[[], bool]) -> None:  # fmt: skip
    """One gateway call on the run's model: run.waiting, model.info and the deltas. `state` gets what the
    call's message needs: who answered, the queue time, the attempts and the three moments of its timing."""
    deps = turn.deps
    clock = deps.clock
    model_id = run.model.id
    wall = _OwnWall(run, clock, float(deps.limits["SLOT_NOTICE_MS"]) / 1000.0)
    headers = {"traceparent": traceparent(turn.trace_id, run.id)} if turn.trace_id else None
    state.update(answered=None, fallback=False, queue_ms=0, attempts=0, granted=None, first=None, ended=None,
                 chunks=False)  # fmt: skip

    async def on_wait(position: int) -> None:
        wall.queued()
        await turn.emit({"type": "run.waiting", "run_id": run.id, "waiting_for": "model_slot", "model": model_id,
                         "position": int(position), "wait_ms": None})  # fmt: skip

    source = deps.gateway.stream(body, model=model_id, turn_id=turn.turn_id, role=run.role, user_agent=_agent(turn, run),
                                 headers=headers, deadline=wall.hard, may_fail_over=can_move, on_wait=on_wait,
                                 on_slot=wall.slot)  # fmt: skip
    try:
        async with contextlib.aclosing(_race(turn.control, source, wall.deadline, clock, wall.moved)) as events:
            async for kind, data in events:
                if kind == "chunk":
                    state["chunks"] = True
                    deltas = asm.feed(data)
                    if state["first"] is None and asm.started:
                        state["first"] = clock()
                    for what, text in deltas:
                        await turn.emit({"type": "reasoning.delta" if what == "reasoning" else "text.delta",
                                         "run_id": run.id, "message_id": message_id, "text": text})  # fmt: skip
                elif kind == "headers":
                    queue_ms = int(data.get("queue_ms") or 0)
                    attempts = int(data.get("attempts") or 1)
                    fallback = bool(data.get("fallback"))
                    state.update(answered=deps.fallback_model if fallback else model_id, fallback=fallback,
                                 queue_ms=queue_ms, attempts=attempts, granted=wall.slot_at, first=None)  # fmt: skip
                    run.answered = state["answered"]
                    await turn.emit({"type": "model.info", "run_id": run.id, "message_id": message_id,
                                     "requested": model_id, "answered": state["answered"], "fallback": fallback,
                                     "queue_ms": queue_ms, "attempts": attempts})  # fmt: skip
                    if fallback:
                        run.fallback = turn.fallback = True
                        if "frontier_fallback" not in run.noticed:
                            run.noticed.add("frontier_fallback")
                            await _notice(turn, run, "frontier_fallback",
                                          f"the budget breaker answered with local {deps.fallback_model}")  # fmt: skip
                elif kind == "retry":
                    wall.item()
                    wait_s = float(data.get("wait_s", data.get("wait") or 0.0) or 0.0)
                    limit = wall.deadline()
                    if limit is not None and clock() + wait_s > limit:
                        raise _OwnWallExceeded()  # the wait would pass the worker's own wall clock
                    # An attempt that got its headers and then nothing has no message: its time is no model
                    # time of the attempt that follows, nor is the wait before that one and its queue.
                    state["granted"] = None
                    # an admin's hold is no outage: the wait for its next probe says so (8.3)
                    waiting_for = "hold" if data.get("kind") == "held" else "retry"
                    await turn.emit({"type": "run.waiting", "run_id": run.id, "waiting_for": waiting_for,
                                     "model": model_id, "position": int(data.get("attempt") or 0),
                                     "wait_ms": _ms(wait_s)})  # fmt: skip
                    if data.get("kind") in TRIAL_KINDS:
                        continue  # the wait for a breaker's trial: run.waiting says it, and it is no retry
                    # A 429 is the gateway's rate limit; a 5xx, a time-out or a connection error is a failure.
                    # Each says so once per run, in its own words.
                    code, message = RETRY_NOTICES[data.get("status") == 429]
                    if code not in run.noticed:
                        run.noticed.add(code)
                        await _notice(turn, run, code, message, "info")
    finally:
        state["ended"] = clock()
        # What the call waited for a slot extends a worker's deadline, however the call ended.
        wall.item()  # a call that ends in the queue has waited until now
        run.queue_ms += wall.queue_ms
        if run.granted is not None:
            hard = run.cap if run.cap is not None else turn.deadline
            run.deadline = min(hard, run.granted + run.wall_s + run.queue_ms / 1000.0)


async def _fail_over(turn: Turn, run: Run, record: dict, exc: GatewayError) -> None:
    """Move the run to the model the selection chose (9.10): the request is rebuilt from that model's
    profile by the caller. `frontier_bound`, the tool list and the taint stay as they were planned."""
    old, new = run.model, turn.deps.index.models[record["chosen"]]
    reason = "not_answering"
    if isinstance(exc, ModelDown):
        reason = "held" if exc.why == "held" else "breaker_open"
    run.failed.append(old.id)
    run.failovers += 1
    run.model = new
    run.selection = record
    run.answered = None  # earlier assistant messages lose their thinking fields: another model answers now
    if run.ticket is not None:
        run.ticket.move(new.id)  # the worker's admission moves with it, without waiting again
    log.warning("run %s: failover from %s to %s (%s)", run.id, old.id, new.id, reason)
    await turn.emit({"type": "model.failover", "run_id": run.id, "from": old.id, "to": new.id, "reason": reason,
                     "selection": record})  # fmt: skip
    if run.role == "worker":
        await _notice(turn, run, "worker_model_fallback",
                      f"{old.id} {DOWN_WORDS[reason]}; {run.task_type or 'the worker'} continues on {new.id}")  # fmt: skip
    else:
        await _notice(turn, run, "model_down", f"{old.id} {DOWN_WORDS[reason]}; this turn continues on {new.id}")


def _wall_hit(turn: Turn, run: Run, own: bool) -> LimitHit:
    """The limit a WallExceeded of this run stands for: the worker's own wall clock (`own`, or a hard end
    that is the swarm's and not the turn's), else the turn's."""
    if run.granted is not None and (own or (run.cap is not None and run.cap < turn.deadline)):
        allowed = round(max(0.0, run.deadline - run.granted), 3)
        return LimitHit("wall", "run", allowed, allowed)
    return LimitHit("wall", "turn", turn.wall_s, turn.wall_s)


async def model_call(turn: Turn, run: Run) -> Assembler:
    """Stream one gateway call of the run: model.info, the deltas, message.completed. Accounts its usage and
    cost in every ending. A call that ends early leaves its partial text as a message with replay false. A
    call that fails before its first chunk moves the run to another model when it has one (9.10)."""
    deps = turn.deps
    message_id = new_id("message")
    asm = Assembler()
    state: dict = {"answered": None, "fallback": False, "queue_ms": 0, "attempts": 0, "granted": None,
                   "first": None, "ended": None, "chunks": False}  # fmt: skip
    # `given_up`: the call `state` still describes was released for another model, and accounted there.
    cur: dict = {"model": run.model, "messages": [], "price": None, "worst": 0.0, "reserved": False,
                 "prompt_estimate": 0, "timing": None, "given_up": False}  # fmt: skip

    async def reserve() -> dict:
        """The request for the run's model as it is now, and its worst case reserved in the ledger."""
        model = run.model
        messages = build_messages(run, run.strip_thinking)
        body = request_body(turn, run, messages)
        cur.update(model=model, messages=messages, price=None, worst=0.0, reserved=False,
                   prompt_estimate=estimate_tokens(request_chars(body)))  # fmt: skip
        if model.frontier:
            price = deps.pricing.price(model.id)
            if price is None:  # checked before the run starts; a price that vanished mid-turn ends the run
                raise GatewayError(f"no price is known for {model.id}")
            worst = worst_case(body, price)
            if not await turn.ledger.reserve(worst, run.cost_cap):
                would_be = turn.ledger.would_be(worst)
                if run.cost_cap is not None and would_be <= turn.ledger.ceiling:  # only the run's own cap refused
                    raise LimitHit("cost", "run", _money(would_be), float(run.cost_cap))
                raise LimitHit("cost", "turn", _money(would_be), turn.ledger.ceiling)
            cur.update(price=price, worst=worst, reserved=True)
        return body

    async def release() -> None:
        """The call at hand is given up for another model. One that was answered (headers, then silence) may
        have been billed for its prompt: that stays in the ledger, as an estimate."""
        cur["given_up"] = True
        if not cur["reserved"]:
            return
        cur["reserved"] = False
        actual = 0.0
        if state["answered"] is not None and not state["fallback"]:
            actual = cur["prompt_estimate"] * cur["price"]["input"]
            run.cost += actual
            turn.cost += actual
        await turn.ledger.settle(cur["worst"], actual, known=actual == 0.0)

    async def account() -> tuple[dict, float | None]:
        model, price = cur["model"], cur["price"]
        usage, stated = normalise_usage(asm.usage)
        known = True
        if state["answered"] is None or cur["given_up"]:
            # No call was answered; or the one that was has been given up and booked by `release`, and the
            # next model's call never started (the ledger refused it): nothing is charged a second time.
            actual = cost = 0.0
        elif not model.frontier or state["fallback"]:
            actual = cost = 0.0
        elif stated is not None:
            actual = cost = stated
        elif asm.usage is not None:
            actual = cost = deps.pricing.cost(model.id, usage) or 0.0
        else:  # answered, but the stream ended before its usage: estimate, and say that it is one
            actual = cur["prompt_estimate"] * price["input"] + estimate_tokens(asm.output_chars) * price["output"]
            cost, known = None, False
        if cur["reserved"]:
            cur["reserved"] = False
            await turn.ledger.settle(cur["worst"], actual, known=known)
        add_usage(run.usage, usage)
        add_usage(turn.usage, usage)
        run.cost += actual
        turn.cost += actual
        times = cur["timing"] = timing(usage)
        if times is not None:
            run.model_ms += times["duration_ms"]
        return usage, (_money(cost) if cost is not None else None)

    def timing(usage: dict) -> dict | None:
        """8.3: from the moment the slot was granted. None when no call was answered."""
        if state["granted"] is None:
            return None
        ended = state["ended"] if state["ended"] is not None else deps.clock()
        duration = _ms(ended - state["granted"])
        first = state["first"] if state["first"] is not None else ended
        ttft = min(duration, _ms(first - state["granted"]))
        return {"queue_ms": state["queue_ms"], "ttft_ms": ttft, "duration_ms": duration,
                "attempts": state["attempts"],
                "completion_tps": contracts.completion_tps(usage["completion_tokens"], duration, ttft)}  # fmt: skip

    def completed(usage: dict, cost: float | None, *, calls: list, replay: bool, finish) -> dict:
        fallback_from = cur["model"].id if state["fallback"] else None
        times = cur.get("timing")
        return message_event(run.id, message_id, role="assistant", text=asm.text, reasoning=asm.reasoning,
                             tool_calls=[{"id": c["id"], "name": c["function"]["name"]} for c in calls],
                             finish_reason=finish, usage=usage, cost_usd=cost, model=state["answered"],
                             fallback_from=fallback_from, replay=replay, timing=times)  # fmt: skip

    try:
        body = await reserve()
        def can_move() -> str | bool:  # asked by the gateway whenever it decides: the answer changes during a call
            return may_fail_over(turn, run)

        while True:
            try:
                cur["given_up"] = False  # `_consume` starts `state` anew: it describes this call from here on
                try:
                    await _consume(turn, run, body, message_id, asm, state, can_move)
                except GatewayBadRequest:
                    if run.strip_thinking or not carries_thinking(cur["messages"]):
                        raise
                    # The provider refused fields that only the model which wrote them accepts: once more without.
                    run.strip_thinking = True
                    await _notice(turn, run, "thinking_dropped",
                                  "the model did not accept earlier reasoning; the call was repeated without it", "info")  # fmt: skip
                    body = request_body(turn, run, build_messages(run, True))
                    await _consume(turn, run, body, message_id, asm, state, can_move)
                break
            except GatewayError as exc:
                # Failed without any chunk, and not by a 400 (the request's fault) or a connection error (the
                # gateway's: every model is behind it): the run moves, when it still may and has where to.
                # "Without any chunk" is also the model that sent its response headers and then nothing until
                # the idle time-out (9.1); the budget breaker's answer going silent is not the model's failure.
                silent = state["answered"] is None or (exc.kind == "idle_timeout" and not state["chunks"]
                                                       and not state["fallback"])  # fmt: skip
                record = None
                if silent and not isinstance(exc, GatewayBadRequest) and exc.kind != contracts.GATEWAY_FAILURE:
                    record = failover_selection(turn, run)
                if record is None:
                    if not exc.cut_short:
                        raise
                    # Given up early for a move that is no longer there (the other model went down between
                    # the gateway's look and this one): the run has nowhere to go, so it gets what such a
                    # run gets, the full ladder and the wait for the breaker's trial (9.1). `can_move` says
                    # no from here on, and the next error is cut short only if that has changed again.
                    continue
                await release()
                await _fail_over(turn, run, record, exc)
                body = await reserve()  # from the new model's profile; the step is not counted twice
    except BaseException as exc:
        usage, cost = await account()
        run.last_text = asm.text or run.last_text
        # an answered call is reported with or without text (only tool-call arguments may have come): it was charged
        answered = state["answered"] is not None and not cur["given_up"]
        if not isinstance(exc, asyncio.CancelledError) and (asm.text or asm.reasoning or answered):
            await turn.emit(completed(usage, cost, calls=[], replay=False, finish=None))
        if isinstance(exc, WallExceeded):
            raise _wall_hit(turn, run, isinstance(exc, _OwnWallExceeded)) from None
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


def _args_cap(limits: dict, name: str) -> int:
    """`contracts.args_cap(name)` with the turn's limits: an artifact's content travels in its arguments."""
    return int(limits["ARTIFACT_ARGS_CHARS" if name == "artifact_write" else "TOOL_ARGS_CHARS"])


async def _plan(turn: Turn, run: Run, call: dict, ctx: dict, deny_all: str | None) -> Planned:
    limits = turn.deps.limits
    name = call["function"]["name"]
    arg_text = call["function"]["arguments"]
    spec = run.specs.get(name)
    planned = Planned(call=call, tool_call_id=new_id("tool_call"), name=name,
                      server=spec.get("server") if spec else None, arg_text=arg_text, args=None, action="deny",
                      step=run.steps)  # fmt: skip
    if deny_all is not None:
        planned.reason, planned.rule = deny_all, "limit"
        return planned
    if turn.tool_calls >= turn.max_tool_calls:
        planned.reason, planned.rule = "tool-call limit reached", "limit"
        turn.tool_calls += 1
        return planned
    turn.tool_calls += 1
    args, problem = parse_arguments(arg_text, _args_cap(limits, name))
    if problem is not None:
        planned.reason, planned.rule, planned.denied_status = f"invalid arguments: {problem}", "invalid_arguments", "error"
        return planned
    planned.args = args
    handler = run.engine_tools.get(name)
    if handler is None and (spec is None or name in contracts.ENGINE_TOOLS):
        # Rule 1 of 11.2, held here as well: what this run was not given is never passed on. A name of the
        # engine's own is never the toolbox's to run, whatever a server called its tool (9.5: depth 1).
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
    if action == "ask" and (not run.interactive or handler is not None):
        # A worker has nobody to ask. The toolbox says so itself (rule 9); this is the second lock. An engine
        # tool never asks.
        action, planned.rule = "deny", "needs_approval"
        planned.reason = "this call needs an approval, and a worker has nobody to ask"
    planned.action = action if action in ("run", "ask") else "deny"
    if planned.action == "deny" and not planned.reason:
        planned.reason = "not allowed"
    return planned


async def _execute(turn: Turn, run: Run, planned: Planned, ctx: dict) -> Outcome:
    deps = turn.deps
    control = turn.control
    clock = deps.clock
    began = clock()
    queue_s = approval_s = 0.0
    exec_began: float | None = None
    # A call that starts workers waits for worker admission (9.10), not for one of the run's tool slots: every
    # worker of a batch exists, with its model and its goal, before any of them has to wait.
    spawns = planned.handler is not None and planned.name in contracts.ROOT_ONLY_TOOLS
    try:
        if planned.action == "deny":
            outcome = _denied(planned.reason, planned.rule, planned.denied_status)
        else:
            outcome = None
            async with contextlib.AsyncExitStack() as stack:
                if not spawns:
                    await stack.enter_async_context(_slot(control, run.tool_slots))
                queue_s = clock() - began
                if planned.action == "ask":
                    asked = clock()
                    try:
                        answer = await _approval(
                            control, run_id=run.id, tool_call_id=planned.tool_call_id, name=planned.name,
                            server=planned.server, arguments=planned.arg_text, reason=planned.reason)  # fmt: skip
                    finally:
                        approval_s = clock() - asked
                    if not isinstance(answer, dict) or answer.get("decision") != "allow":
                        timed_out = isinstance(answer, dict) and answer.get("by") == "timeout"
                        outcome = _denied("nobody approved the call in time" if timed_out
                                          else "the user did not approve the call", "approval")  # fmt: skip
                if outcome is None:
                    if planned.name not in run.tools_used:
                        run.tools_used.append(planned.name)
                    exec_began = clock()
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
    # 8.3: the time of a call, split. `exec_ms` is what the tool measured itself when it did (a toolbox result's
    # duration), else the injected clock around the call; `duration_ms` stays the whole, their sum.
    measured = _ms(clock() - exec_began) if exec_began is not None else 0
    timing = {"queue_ms": _ms(queue_s), "approval_ms": _ms(approval_s),
              "exec_ms": measured if outcome.duration_ms is None else max(0, int(outcome.duration_ms))}  # fmt: skip
    if isinstance(outcome.timing, dict):
        timing.update({k: max(0, int(v)) for k, v in outcome.timing.items()
                       if k in timing and isinstance(v, (int, float)) and not isinstance(v, bool)})  # fmt: skip
    outcome.timing = timing
    outcome.duration_ms = timing["queue_ms"] + timing["approval_ms"] + timing["exec_ms"]
    preview_chars = int(deps.limits["TOOL_PREVIEW_CHARS"])
    await turn.emit({"type": "tool.completed", "run_id": run.id, "tool_call_id": planned.tool_call_id,
                     "status": outcome.status, "preview": outcome.result[:preview_chars],
                     "result_chars": len(outcome.result), "truncated": outcome.truncated,
                     "data_class": outcome.data_class, "duration_ms": outcome.duration_ms, "error": outcome.error,
                     "child_run_id": outcome.child_run_id, "timing": timing, "artifact": outcome.artifact,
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
                   content=prompts.tool_content(planned.name, planned.server, contracts.escape_frames(text)),
                   data_class=data_class, truncated=bool(result.get("truncated")), error=None if ok else error,
                   urls=urls, taint=frozenset({data_class}) if data_class and entered else frozenset(),
                   duration_ms=int(duration) if isinstance(duration, (int, float)) else None)  # fmt: skip


async def tool_batch(turn: Turn, run: Run, calls: list[dict], deny_all: str | None = None) -> None:
    """Decide every call against the run's state from before the batch, announce them all, run them in
    parallel, then append one tool message per call in the order of the calls."""
    began = turn.deps.clock()
    ctx = turn.ctx(run)
    planned = [await _plan(turn, run, call, ctx, deny_all) for call in calls]
    for p in planned:
        await turn.emit({"type": "tool.started", "run_id": run.id, "tool_call_id": p.tool_call_id,
                         "call_id": p.call["id"], "name": p.name, "server": p.server,
                         "arguments": contracts.display_arguments(p.name, p.arg_text), "decision": p.action,
                         "rule": p.rule if p.rule in contracts.RULES else "denied", "step": p.step})  # fmt: skip
    deferred, turn.deferred = turn.deferred, []
    for event in deferred:  # what a decision had to say (limit.hit delegations), after every tool.started
        await turn.emit(event)
    try:
        outcomes = await together(*(_execute(turn, run, p, ctx) for p in planned))
    finally:
        run.tool_ms += _ms(turn.deps.clock() - began)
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
    if run.granted is not None and now >= run.deadline and (now < turn.deadline or run.deadline < turn.deadline):
        # a worker's own wall clock: from the grant of its slot, without what its calls queued for a model
        raise LimitHit("wall", "run", round(now - run.granted, 3), round(max(0.0, run.deadline - run.granted), 3))
    if now - turn.started >= turn.wall_s:
        raise LimitHit("wall", "turn", round(now - turn.started, 3), turn.wall_s)
    if turn.tokens >= limits["LIMIT_TURN_TOKENS"]:
        raise LimitHit("tokens", "turn", turn.tokens, limits["LIMIT_TURN_TOKENS"])
    if run.token_cap is not None and turn.tokens >= run.token_cap:  # what is left is for the root's answer
        raise LimitHit("tokens", "run", turn.tokens, run.token_cap)


async def _forced_step(turn: Turn, run: Run, forced_calls: list[dict]) -> list[dict]:
    """A step the engine writes itself, with no gateway call (9.11): the assistant message that holds the
    given tool calls. It is shown, never replayed, and the batch that follows is the ordinary one."""
    calls = []
    for number, forced in enumerate(forced_calls, start=1):
        arguments = forced.get("arguments")
        calls.append({"id": str(forced.get("id") or FORCED_CALL_ID.format(n=number)), "type": "function",
                      "function": {"name": str(forced["name"]),
                                   "arguments": arguments if isinstance(arguments, str) else "{}"}})  # fmt: skip
    await turn.emit(message_event(run.id, new_id("message"), role="assistant", text="",
                                  tool_calls=[{"id": c["id"], "name": c["function"]["name"]} for c in calls],
                                  finish_reason="tool_calls", cost_usd=0.0, synthetic=True, replay=False,
                                  timing=None))  # fmt: skip
    run.entries.append({"kind": "assistant", "answered": None,
                        "message": {"role": "assistant", "content": None, "tool_calls": calls}})  # fmt: skip
    return calls


async def _steps(turn: Turn, run: Run, forced_calls: list[dict] | None = None) -> None:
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
        if step == 1 and forced_calls:
            calls = await _forced_step(turn, run, forced_calls)
        else:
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


async def run_loop(turn: Turn, run: Run, prepare: Callable[[], Awaitable[None]],
                   forced_calls: list[dict] | None = None) -> None:  # fmt: skip
    """Run `run` to its end. `prepare` fixes its tool list and emits run.tools. `forced_calls`: the tool
    calls of a step 1 that the engine writes itself, each {"id", "name", "arguments": str}. Never raises for
    a failure of the run: it sets run.status and run.reason, writes the closing message of a root run that
    ended without an answer, and always emits run.completed. Only a cancellation of the task itself passes
    through."""
    run.tool_slots = asyncio.Semaphore(int(turn.deps.limits["TOOL_PARALLEL"]))
    try:
        await prepare()
        await _steps(turn, run, forced_calls)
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
                                      replay=True, timing=None))  # fmt: skip
    timing = {"queue_ms": run.slot_wait_ms + run.queue_ms, "model_ms": run.model_ms, "tool_ms": run.tool_ms,
              "duration_ms": _ms(turn.deps.clock() - run.started)}  # fmt: skip
    await turn.emit({"type": "run.completed", "run_id": run.id, "status": run.status, "reason": run.reason,
                     "steps": run.steps, "usage": dict(run.usage), "cost_usd": _money(run.cost),
                     "model_answered": run.answered, "fallback": run.fallback, "timing": timing,
                     "taint": sorted(run.taint)})  # fmt: skip
