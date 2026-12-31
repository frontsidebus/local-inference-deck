"""Worker runs (ARCHITECTURE.md, sections 9.5 and 9.10): the engine tool `delegate`, and `spawn_worker`, which
`delegate` and `swarm` both start their workers with.

A worker's model is selected when it is spawned (`selection.select` over its task's chain, with the taint it
starts with). It exists, with `run.started`, before it waits for its place: a turn runs at most
WORKERS_PARALLEL workers, and at most as many on one model as that model has slots. Depth is 1: a worker has
neither `delegate` nor `swarm`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Sequence

from .. import contracts
from ..contracts import new_id
from . import prompts
from .gateway import WallExceeded
from .ledger import worst_case
from .loop import (
    GOAL_EVENT_CHARS, LimitHit, Outcome, Planned, Run, Turn, fix_tools, model_roles, release_delegations,
    reserve_delegations, run_loop, strip_engine_tools, until_stop, visible_files,
)  # fmt: skip
from .model_index import Model, reads_outside
from .selection import chain_of, select_or_wait

# Why a candidate was skipped, in words a model and a user read (the codes are contracts.SELECT_WHY).
WHY_WORDS = {
    "excluded": "already failed in this run",
    "wrong_role": "is not a worker model",
    "not_on_key": "is not on the gateway key",
    "no_price": "has no price, so its cost could not be capped",
    "missing_capability": "lacks a capability the task needs",
    "taint_blocks_frontier": "is a frontier model",
    "trusted_input_only": "may not read text from outside",
    "held": "is switched off by an admin",
    "breaker_open": "is not answering",
    "half_open_busy": "is not answering",
    "busy": "is busy",
}


@dataclass
class Skipped:
    """`spawn_worker` started nothing: no model may run the task. Nothing was emitted, no delegation used."""

    reason: str  # for a tool result or a `[member skipped: …]` line
    selection: dict  # the record of 9.10, `chosen` null


def worker_steps(turn: Turn, task) -> int:
    """A worker's step limit: limits.worker_steps, or its task's smaller `steps` (section 10)."""
    steps = getattr(task, "steps", None)
    return min(turn.max_worker_steps, int(steps)) if steps else turn.max_worker_steps


def file_classes(turn: Turn, files: Sequence[str]) -> set[str]:
    """The classes of the named files of this turn's manifest."""
    return {c for name in files for c in (turn.manifest.get(name) or {}).get("classes") or []
            if c in contracts.DATA_CLASSES}  # fmt: skip


def worker_selection(deps: Any, task, taint, load=None, under_way: bool = False) -> dict:
    """`select_or_wait` for a worker of this task that would start with this taint, as it stands now. `load`
    replaces the scheduler's count for the spread rule (the catalogue plans a whole team with it).
    `under_way`: the worker continues finished work, so it waits for a model that is not answering."""
    health = getattr(deps.gateway, "health", None)
    scheduler = getattr(deps.gateway, "scheduler", None)
    if load is None and scheduler is not None:
        load = scheduler.load
    return select_or_wait(chain_of(deps.index, task), index=deps.index, role="worker", roles=lambda m: model_roles(deps, m),
                          taint=taint, needs=task.needs, unavailable=deps.pricing.unavailable,
                          usable=health.usable if health is not None else (lambda model_id: None),
                          frontier_block=deps.toolbox.frontier_block, spread=bool(task.spread),
                          load=load, outside=reads_outside(task), under_way=under_way)  # fmt: skip


def skip_reason(deps: Any, task, record: dict, taint) -> tuple[str, str]:
    """(rule, text) for a selection that chose nothing. When the only reason is the taint, the denial of
    9.5 (rule `frontier`); otherwise the error that names every model of the chain and why it cannot run."""
    skipped = [c for c in record.get("candidates") or [] if c.get("verdict") == "skipped"]
    if skipped and all(c.get("why") == "taint_blocks_frontier" for c in skipped):
        blocked = deps.toolbox.frontier_block(sorted(taint)) or "sensitive"
        return "frontier", (f"this conversation holds {blocked} data, which may not go to a frontier model, "
                            f"and {task.type} runs on one")  # fmt: skip
    detail = "; ".join(f"{c['model']} {WHY_WORDS.get(c.get('why'), 'cannot run it')}" for c in skipped)
    return "model_unavailable", f"error: no model is available for {task.type}" + (f": {detail}" if detail else "")


def first_call_worst(turn: Turn, task, model: Model, goal: str, context: str) -> float:
    """The ledger's worst case of the first call of a worker of this task on this model: its system prompt
    and its user message at the input price, max_tokens at the output price. 0.0 for a local route (rule 6
    of 9.11)."""
    if not model.frontier:
        return 0.0
    price = turn.deps.pricing.price(model.id)
    if price is None:
        return 0.0
    block = prompts.context_block(now=turn.started, withheld=[])
    messages = [{"role": "system", "content": prompts.worker_system(task.prompt, worker_steps(turn, task))},
                {"role": "user", "content": prompts.worker_user_message(goal, context, block)}]  # fmt: skip
    return worst_case({"messages": messages, "tools": None, "max_tokens": model.max_tokens}, price)


def grant_block(turn: Turn, parent: Run, files: Sequence[str], feeds_frontier: bool = False) -> str | None:
    """The rule of 9.5: the denial text when the worker would be frontier-bound whatever model it gets (the
    calling run is, or the call feeds a frontier stage) and a granted file holds a class that may not go to
    a frontier model. None: the grant can be used. A grant that could never be used is refused before it
    taints anything."""
    if not (parent.frontier_bound or feeds_frontier):
        return None
    for name in files:
        info = turn.manifest.get(name)
        if info is None:
            continue
        blocked = turn.deps.toolbox.frontier_block(sorted(c for c in info.get("classes") or [] if isinstance(c, str)))
        if blocked:
            return f"{prompts._plain(name, prompts.FILE_NAME_CHARS)} holds {blocked} data, which may not go to a frontier model"
    return None


def outside_block(turn: Turn, parent: Run, roles: Sequence[str], files: Sequence[str]) -> str | None:
    """The denial text when a `trusted_input_only` run would get a report on text from outside (11.2): a task
    type whose tools return it, or a granted file that holds it. None: the work can be handed on."""
    if not parent.trusted_input_only:
        return None
    way = "do this in a conversation on another model"
    for role in roles:
        if reads_outside(turn.deps.index.tasks.get(role)):
            return f"{role} reads text from outside, and its report may not go to this conversation's model; {way}"
    for name in files:
        if contracts.outside((turn.manifest.get(name) or {}).get("classes")):
            return (f"{prompts._plain(name, prompts.FILE_NAME_CHARS)} holds text from outside, which may not go to this "
                    f"conversation's model; {way}")  # fmt: skip
    return None


def worker_report(run: Run, limit: int) -> tuple[str, bool]:
    """(the worker's report for its parent, whether its text was cut). The text is cut to `limit` and goes
    through `contracts.escape_frames`, so a line of it that imitates an engine-written line arrives with a
    backslash in front; the real `[worker: …]` line is the last line and the only unescaped one."""
    text = run.final_text if run.status == "completed" else run.last_text
    truncated = len(text) > limit
    text = contracts.escape_frames(text[:limit])
    if run.status != "completed":
        text += ("\n" if text else "") + f"[worker ended early: {run.reason}]"
    line = (f"[worker: model={run.answered or run.model.id} steps={run.steps} "
            f"tools={','.join(run.tools_used) or 'none'} status={run.status}")  # fmt: skip
    if run.wrote:
        line += " artifacts=" + ",".join(f"{name} v{version}" for name, version in run.wrote.items())
    return f"{text}\n{line}]", truncated


def _never_admitted(turn: Turn, run: Run) -> LimitHit:
    """The limit of a run whose wait for admission ended at its hard end: the turn's wall clock, or the
    swarm's deadline, up to which this run had its whole time and spent it in the queue."""
    if run.cap is None or run.cap >= turn.deadline:
        return LimitHit("wall", "turn", turn.wall_s, turn.wall_s)
    return LimitHit("wall", "run", round(turn.deps.clock() - run.started, 3), round(run.cap - run.started, 3))


async def spawn_worker(turn: Turn, parent: Run, *, task, goal: str, context: str, taint: set[str], call_id: str,
                       files: Sequence[str] = (), swarm_id: str | None = None, member: str | None = None,
                       round: int | None = None, after: Sequence[str] = (), feeds_frontier: bool = False,
                       deadline: float | None = None, cost_cap: float | None = None,
                       token_cap: int | None = None) -> "Run | Skipped":  # fmt: skip
    """Start one worker run and run it to its end.

    Selects the model (role "worker", `taint` joined with the classes of `files`, the task's needs and
    spread), builds the Run, emits run.started, enters worker admission (run.waiting worker_slot when it
    queues), runs `run_loop` and returns the finished Run. `Skipped` when no model may run it: nothing was
    emitted. The caller has reserved the delegation, and joins the worker's taint into its own when it
    takes the report. `deadline`: the hard end of a swarm member (never later than the turn's).
    """
    deps = turn.deps
    limits = deps.limits
    granted = [name for name in dict.fromkeys(files) if name in turn.manifest]
    start = {c for c in taint if c in contracts.DATA_CLASSES} | file_classes(turn, granted)
    hard = turn.deadline if deadline is None else min(turn.deadline, float(deadline))
    scheduler = getattr(deps.gateway, "scheduler", None)
    announced = asyncio.Event()
    ticket = enter = worker = None

    async def on_wait(position: int) -> None:
        await announced.wait()  # run.started first: a queued worker is a node with a model and a goal
        await turn.emit({"type": "run.waiting", "run_id": worker.id, "waiting_for": "worker_slot",
                         "model": worker.model.id, "position": int(position), "wait_ms": None})  # fmt: skip

    try:
        # One worker at a time is selected and counted: the next one's spread sees this one's load.
        async with turn.spawn_lock:
            # A run that is handed a report continues work that is paid for: it waits for a breaker's trial (9.1).
            record = worker_selection(deps, task, start, under_way=bool(after))
            if not record.get("chosen"):
                return Skipped(skip_reason(deps, task, record, start)[1], record)
            model = deps.index.models[record["chosen"]]
            now = deps.clock()
            steps = worker_steps(turn, task)
            worker = Run(
                id=new_id("run"), role="worker", model=model, max_steps=steps, started=now, deadline=hard,
                interactive=False,
                # fixed from the model it starts on; a failover never clears it (9.10)
                frontier_bound=bool(model.frontier or parent.frontier_bound or feeds_frontier),
                selectors=list(task.tools), taint=set(start), known_urls=set(turn.user_urls),
                parent=parent, task_type=task.type, goal=goal, delegate_call_id=call_id,
                head=[{"role": "system", "content": prompts.worker_system(task.prompt, steps)},
                      {"role": "user", "content": prompts.worker_user_message(goal, context)}],
                chain=chain_of(deps.index, task), selection=record, cost_cap=cost_cap,
                token_cap=token_cap,
                trusted_root=parent.trusted_input_only, files_scope=set(granted), swarm_id=swarm_id, member=member, round=round, after=tuple(after),
                needs=frozenset(task.needs), start_taint=frozenset(start),
                wall_s=float(limits["LIMIT_WORKER_WALL_S"]), cap=hard)  # fmt: skip
            if scheduler is not None:
                ticket = scheduler.worker(model.id, turn_id=turn.turn_id, parallel=turn.workers_parallel,
                                          deadline=hard, on_wait=on_wait)  # fmt: skip
                enter = asyncio.ensure_future(ticket.__aenter__())
                await asyncio.sleep(0)  # it counts towards its model's load from here on

        await turn.emit({"type": "run.started", "run_id": worker.id, "parent_run_id": parent.id, "role": "worker",
                         "model": model.id, "task_type": task.type, "goal": goal[:GOAL_EVENT_CHARS],
                         "delegate_call_id": call_id, "selection": record, "max_steps": steps,
                         "taint": sorted(start), "swarm_id": swarm_id, "member": member, "round": round,
                         "after": list(after)})  # fmt: skip
        first = next((c for c in record["candidates"] if c["model"] == record["requested"]), {})
        # Passed over by the rule of 11.2: that is how the index is meant to work, and no news to anybody.
        if record["chosen"] != record["requested"] and first.get("why") != "trusted_input_only":
            await turn.emit({"type": "notice", "level": "info" if record["reason"] == "spill_busy" else "warn",
                             "code": "worker_model_fallback", "run_id": worker.id,
                             "message": f"{record['requested']} {WHY_WORDS.get(first.get('why'), 'is not available')}; "
                                        f"{task.type} runs on {model.id}"})  # fmt: skip
        announced.set()

        async def prepare() -> None:
            if enter is not None:
                try:
                    await until_stop(turn.control, enter)  # at most WORKERS_PARALLEL, and the model's slots
                except WallExceeded:
                    raise _never_admitted(turn, worker) from None
                finally:
                    worker.slot_wait_ms = int(ticket.wait_ms)  # however the wait ended
                worker.ticket = ticket
            # The worker's wall clock starts when the slot is granted (9.5).
            worker.granted = deps.clock()
            worker.deadline = min(hard, worker.granted + worker.wall_s)
            # A task without selectors has no toolbox tools: nothing to ask the toolbox for.
            _, withheld = await fix_tools(turn, worker, toolbox=bool(worker.selectors))
            # The worker learns the date, what it was not given and, when it has the tools to read them, the
            # files it was granted: without it a worker looks for a withheld source in the tools it has.
            shown, hidden = visible_files(turn, worker) if "file_read" in worker.engine_tools else ([], 0)
            block = prompts.context_block(now=turn.started, withheld=withheld, files=shown, hidden=hidden,
                                          hidden_as=prompts.hidden_as(worker.trusted_input_only))
            worker.head[1] = {"role": "user", "content": prompts.worker_user_message(goal, context, block)}

        await run_loop(turn, worker, prepare)
        return worker
    finally:
        if enter is not None:
            if not enter.done():
                enter.cancel()
            entered = (await asyncio.gather(enter, return_exceptions=True))[0]
            if not isinstance(entered, BaseException):
                await ticket.__aexit__(None, None, None)  # the place is free for the next worker of the turn


class Delegate:
    """The engine tool `delegate`. `decide` runs for every call of a batch, in order, before the batch starts."""

    def __init__(self, deps: Any):
        self.deps = deps
        self.spec = prompts.delegate_spec(deps.index.tasks)

    def offered(self, turn: Turn, run: Run) -> bool:
        """The root run of an orchestrator or swarm turn (9.4), when the index has a task to delegate."""
        return run.role == "root" and turn.mode in ("orchestrator", "swarm") and bool(self.deps.index.tasks)

    async def preview(self, turn: Turn, root: Run) -> tuple[dict[str, list[str]], list[dict]]:
        """What the workers of this turn would be given, before any is started: task type -> its tool
        sources (a server slug, or the tool name of a harness tool), and what is withheld from them, each
        name once. The orchestrator reads both in its context block and the page shows the second."""
        sources: dict[str, list[str]] = {}
        withheld: dict[str, dict] = {}
        seen: dict[tuple, tuple[list[str], list[dict]]] = {}
        for name, task in self.deps.index.tasks.items():
            if not task.tools:
                continue
            chosen = worker_selection(self.deps, task, root.taint).get("chosen")
            model = self.deps.index.models.get(chosen) if chosen else None
            bound = bool(model and model.frontier) or root.frontier_bound
            trusted = bool(model and model.trusted_input_only) or root.trusted_input_only
            key = (tuple(task.tools), bound, trusted)
            if key not in seen:
                ctx = {**turn.ctx(root), "run_id": "", "role": "worker", "interactive": False,
                       "frontier_bound": bound, "trusted_input_only": trusted, "selectors": list(task.tools)}  # fmt: skip
                offered, held = await self.deps.toolbox.list_tools(ctx)
                seen[key] = (list(dict.fromkeys(s.get("server") or s["name"] for s in strip_engine_tools(offered))),
                             held)  # fmt: skip
            sources[name], held = seen[key]
            for w in held:
                withheld.setdefault(w["name"], {"name": w["name"], "reason": w["reason"]})
        return sources, list(withheld.values())

    def _files(self, turn: Turn, run: Run, value) -> tuple[list[str], str | None]:
        """(the granted names, None) or ([], what is wrong with `files`)."""
        if value is None:
            return [], None
        most = int(self.deps.limits["DELEGATE_FILES"])
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            return [], "files must be a list of file names"
        if len(value) > most:
            return [], f"files names {len(value)} files, the limit is {most}"
        names = list(dict.fromkeys(value))
        unknown = [name for name in names if name not in turn.manifest]
        if unknown:
            # The names the calling run may be told of: a local-only file is not named when a goal may reach a frontier model.
            known = [info["name"] for info in visible_files(turn, run)[0]]
            listing = ", ".join(prompts._plain(name, prompts.FILE_NAME_CHARS) for name in known[:50]) or "none"
            return [], (f"no such file: {prompts._plain(unknown[0], prompts.FILE_NAME_CHARS)}; "
                        f"the files of this conversation are: {listing}")  # fmt: skip
        return names, None

    async def decide(self, turn: Turn, run: Run, planned: Planned) -> dict:
        limits = self.deps.limits
        if run.role != "root":  # depth 1, whatever the run's tool table holds (9.5)
            return {"action": "deny", "reason": "this tool was not offered to this run", "rule": "not_offered"}
        args = planned.args or {}
        task_type, goal, context = args.get("task_type"), args.get("goal"), args.get("context", "")
        files: list[str] = []
        problem = None
        if not isinstance(task_type, str) or task_type not in self.deps.index.tasks:
            problem = "task_type must be one of " + ", ".join(self.deps.index.tasks)
        elif not isinstance(goal, str) or not goal.strip():
            problem = "goal is required"
        elif len(goal) > limits["DELEGATE_GOAL_CHARS"]:
            problem = f"goal has {len(goal)} characters, the limit is {int(limits['DELEGATE_GOAL_CHARS'])}"
        elif context is not None and not isinstance(context, str):
            problem = "context must be a string"
        elif context is not None and len(context) > limits["DELEGATE_CONTEXT_CHARS"]:
            problem = f"context has {len(context)} characters, the limit is {int(limits['DELEGATE_CONTEXT_CHARS'])}"
        else:
            files, problem = self._files(turn, run, args.get("files"))
        if problem:
            return {"action": "deny", "reason": f"invalid arguments: {problem}", "rule": "invalid_arguments",
                    "status": "error"}  # fmt: skip
        context = context or ""
        task = self.deps.index.tasks[task_type]
        # A grant that could never be used is refused before it taints anything.
        blocked = grant_block(turn, run, files)
        if blocked:
            return {"action": "deny", "reason": blocked, "rule": "frontier"}
        blocked = outside_block(turn, run, [task_type], files)
        if blocked:
            return {"action": "deny", "reason": blocked, "rule": "trusted_input"}
        # The worker starts with the parent's taint at the moment of the call, not the conversation's, joined
        # with the classes of the files it is granted. Here only: is any model of the chain usable for it.
        taint = set(run.taint)
        start = taint | file_classes(turn, files)
        record = worker_selection(self.deps, task, start)
        if not record.get("chosen"):
            rule, reason = skip_reason(self.deps, task, record, start)
            return {"action": "deny", "reason": reason, "rule": rule,
                    "status": "denied" if rule == "frontier" else "error"}  # fmt: skip
        if not reserve_delegations(turn, run, 1):
            return {"action": "deny", "reason": "delegation limit reached", "rule": "limit"}
        planned.plan = {"task": task, "goal": goal, "context": context, "taint": taint, "files": files}
        return {"action": "run", "reason": "", "rule": "none"}

    async def execute(self, turn: Turn, parent: Run, planned: Planned) -> Outcome:
        deps = self.deps
        plan = planned.plan
        task = plan["task"]
        worker = await deps.spawn(turn, parent, task=task, goal=plan["goal"], context=plan["context"],
                                  taint=plan["taint"], call_id=planned.tool_call_id, files=plan["files"])  # fmt: skip
        if isinstance(worker, Skipped):  # its model went down between the decision and the start
            release_delegations(turn, 1)
            start = set(plan["taint"]) | file_classes(turn, plan["files"])
            rule, reason = skip_reason(deps, task, worker.selection, start)
            status = "denied" if rule == "frontier" else "error"
            text = f"denied: {reason}" if status == "denied" else reason
            return Outcome(status=status, result=text, content=text, error={"code": rule, "message": reason})
        report, truncated = worker_report(worker, int(deps.limits["WORKER_RESULT_CHARS"]))
        status, error = "ok", None
        if worker.status == "failed":  # still a result for the orchestrator, not an exception
            status, error = "error", {"code": "worker_failed", "message": worker.reason or "the worker failed"}
        elif worker.status == "cancelled":
            status = "cancelled"
        return Outcome(status=status, result=report, content=prompts.tool_content("delegate", None, report),
                       data_class=contracts.worst_class(worker.taint), truncated=truncated, error=error,
                       child_run_id=worker.id, taint=frozenset(worker.taint), stopped=worker.status == "cancelled")  # fmt: skip


def build(deps: Any) -> dict[str, Delegate]:
    """{"delegate": Delegate(deps)}, in the shape of the other tool builders (16.3); {} when the index has
    no task."""
    return {"delegate": Delegate(deps)} if deps.index.tasks else {}
