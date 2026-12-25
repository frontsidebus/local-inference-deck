"""Orchestrator mode (ARCHITECTURE.md, section 9.5): the engine tool `delegate` and the worker runs.

The root run of an orchestrator turn has one tool, `delegate`. Each call starts a worker run on the model
the model index names for its task type. Depth is 1: a worker has no `delegate`.
"""

from __future__ import annotations

from typing import Any

from .. import contracts
from ..contracts import new_id
from . import prompts
from .loop import GOAL_EVENT_CHARS, Outcome, Planned, Run, Turn, _slot, run_loop, tools_payload
from .model_index import Model


def pick_worker_model(deps: Any, task) -> tuple[Model | None, bool]:
    """(the model for a task type, whether it is not the first choice). The task's model; when the key does
    not hold it or it has no price, its fallback; then worker_default. None when none of them may be called."""
    index = deps.index
    candidates = [task.model, task.fallback, index.worker_default]
    for position, model_id in enumerate(candidates):
        model = index.models.get(model_id) if model_id else None
        if model is not None and deps.pricing.unavailable(model) is None:
            return model, model.id != task.model and position > 0
    return None, True


class Delegate:
    """The engine tool. `decide` runs for every call of a batch, in order, before the batch starts."""

    def __init__(self, deps: Any):
        self.deps = deps
        self.spec = prompts.delegate_spec(deps.index.tasks)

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
            model, _ = pick_worker_model(self.deps, task)
            bound = bool(model and model.frontier) or root.model.frontier
            key = (tuple(task.tools), bound)
            if key not in seen:
                ctx = {**turn.ctx(root), "run_id": "", "role": "worker", "interactive": False,
                       "frontier_bound": bound, "selectors": list(task.tools)}  # fmt: skip
                offered, held = await self.deps.toolbox.list_tools(ctx)
                seen[key] = (list(dict.fromkeys(s.get("server") or s["name"] for s in offered if s["name"] != "delegate")),
                             held)  # fmt: skip
            sources[name], held = seen[key]
            for w in held:
                withheld.setdefault(w["name"], {"name": w["name"], "reason": w["reason"]})
        return sources, list(withheld.values())

    async def decide(self, turn: Turn, run: Run, planned: Planned) -> dict:
        limits = self.deps.limits
        args = planned.args or {}
        task_type, goal, context = args.get("task_type"), args.get("goal"), args.get("context", "")
        problem = None
        if not isinstance(task_type, str) or task_type not in self.deps.index.tasks:
            problem = "task_type must be one of " + ", ".join(self.deps.index.tasks)
        elif not isinstance(goal, str) or not goal.strip():
            problem = "goal is required"
        elif len(goal) > limits["DELEGATE_GOAL_CHARS"]:
            problem = f"goal has {len(goal)} characters, the limit is {int(limits['DELEGATE_GOAL_CHARS'])}"
        elif context is None:
            context = ""
        elif not isinstance(context, str):
            problem = "context must be a string"
        elif len(context) > limits["DELEGATE_CONTEXT_CHARS"]:
            problem = f"context has {len(context)} characters, the limit is {int(limits['DELEGATE_CONTEXT_CHARS'])}"
        if problem:
            return {"action": "deny", "reason": f"invalid arguments: {problem}", "rule": "invalid_arguments",
                    "status": "error"}  # fmt: skip
        task = self.deps.index.tasks[task_type]
        model, fell_back = pick_worker_model(self.deps, task)
        if model is None:
            return {"action": "deny", "reason": f"error: no model is available for {task_type}",
                    "rule": "model_unavailable", "status": "error"}  # fmt: skip
        if model.frontier:
            blocked = self.deps.toolbox.frontier_block(sorted(run.taint))
            if blocked:
                return {"action": "deny", "rule": "frontier",
                        "reason": f"this conversation holds {blocked} data, which may not go to a frontier model, "
                                  f"and {task_type} runs on one"}  # fmt: skip
        if turn.delegations >= turn.max_delegations:
            if not turn.delegation_limit_noted:
                turn.delegation_limit_noted = True
                turn.deferred.append({"type": "limit.hit", "scope": "turn", "run_id": run.id,
                                      "limit": "delegations", "value": turn.delegations,
                                      "max": turn.max_delegations})  # fmt: skip
            return {"action": "deny", "reason": "delegation limit reached", "rule": "limit"}
        turn.delegations += 1
        # The worker starts with the parent's taint at the moment of the call, not the conversation's.
        planned.plan = {"task": task, "goal": goal, "context": context, "model": model, "fell_back": fell_back,
                        "taint": set(run.taint)}  # fmt: skip
        return {"action": "run", "reason": "", "rule": "none"}

    async def execute(self, turn: Turn, parent: Run, planned: Planned) -> Outcome:
        deps = self.deps
        plan = planned.plan
        task, model = plan["task"], plan["model"]
        async with _slot(turn.control, turn.workers):  # at most WORKERS_PARALLEL at once; the others wait
            now = deps.clock()
            worker = Run(
                id=new_id("run"), role="worker", model=model, max_steps=turn.max_worker_steps,
                started=now, deadline=min(turn.deadline, now + deps.limits["LIMIT_WORKER_WALL_S"]),
                interactive=False, frontier_bound=model.frontier or parent.model.frontier,
                selectors=list(task.tools), taint=set(plan["taint"]), known_urls=set(turn.user_urls),
                parent=parent, task_type=task.type, goal=plan["goal"], delegate_call_id=planned.tool_call_id,
                head=[{"role": "system", "content": prompts.worker_system(task.prompt, turn.max_worker_steps)},
                      {"role": "user", "content": prompts.worker_user_message(plan["goal"], plan["context"])}])  # fmt: skip
            await turn.emit({"type": "run.started", "run_id": worker.id, "parent_run_id": parent.id,
                             "role": "worker", "model": model.id, "task_type": task.type,
                             "goal": plan["goal"][:GOAL_EVENT_CHARS], "delegate_call_id": planned.tool_call_id})  # fmt: skip
            if plan["fell_back"]:
                await turn.emit({"type": "notice", "level": "warn", "code": "worker_model_fallback",
                                 "message": f"{task.model} is not available; {task.type} runs on {model.id}",
                                 "run_id": worker.id})  # fmt: skip

            async def prepare() -> None:
                offered, withheld = ([], [])
                if worker.selectors:  # a task without selectors has no tools: nothing to ask the toolbox for
                    offered, withheld = await deps.toolbox.list_tools(turn.ctx(worker))
                offered = [s for s in offered if s["name"] != "delegate"]  # depth is 1
                worker.specs = {s["name"]: s for s in offered}
                worker.tools_payload = tools_payload(offered)
                withheld = [{"name": w["name"], "reason": w["reason"]} for w in withheld]
                await turn.emit({"type": "run.tools", "run_id": worker.id, "offered": [s["name"] for s in offered],
                                 "withheld": withheld})  # fmt: skip
                # The worker learns the date and what it was not given, as a root run does: without it a
                # worker looks for a withheld source in the tools it has.
                block = prompts.context_block(now=turn.started, withheld=withheld)
                worker.head[1] = {"role": "user",
                                  "content": prompts.worker_user_message(plan["goal"], plan["context"], block)}  # fmt: skip

            await run_loop(turn, worker, prepare)

        limit = int(deps.limits["WORKER_RESULT_CHARS"])
        text = worker.final_text if worker.status == "completed" else worker.last_text
        truncated = len(text) > limit
        text = text[:limit]
        if worker.status != "completed":
            text += ("\n" if text else "") + f"[worker ended early: {worker.reason}]"
        report = (f"{text}\n[worker: model={worker.answered or model.id} steps={worker.steps} "
                  f"tools={','.join(worker.tools_used) or 'none'} status={worker.status}]")  # fmt: skip
        status, error = "ok", None
        if worker.status == "failed":  # still a result for the orchestrator, not an exception
            status, error = "error", {"code": "worker_failed", "message": worker.reason or "the worker failed"}
        elif worker.status == "cancelled":
            status = "cancelled"
        return Outcome(status=status, result=report, content=prompts.tool_content("delegate", None, report),
                       data_class=contracts.worst_class(worker.taint), truncated=truncated, error=error,
                       child_run_id=worker.id, taint=frozenset(worker.taint), stopped=worker.status == "cancelled")  # fmt: skip
