"""The agent engine of the web harness (ARCHITECTURE.md, section 9): `build_engine` and `NativeEngine`.

The engine has no database access. It emits events (section 8), the core persists and fans them out.

This file is how a turn starts: `check_turn` in its fixed order, the root run's model selection and its
fallback (9.10), the attachments (9.12), the swarm turn with its forced first step (9.11), and what the
catalogue and the admin's routing view say about models, tasks and teams. How a run runs is `loop.py`.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from .. import contracts
from ..contracts import EngineRefusal, HarnessError, new_id
from . import attach, orchestrator, prompts
from .gateway import Gateway
from .health import ModelHealth
from .loop import Deps, Run, Turn, _money, fix_tools, message_event, model_roles, run_loop, tool_definition, visible_files
from .model_index import Model, ModelIndex, ModelIndexError, check_swarm, load as load_model_index, local_root_only, reads_outside, tools_group
from .pricing import Pricing
from .scheduler import Scheduler
from .selection import root_chain, select, select_or_wait

log = logging.getLogger("web_harness.engine")

CONTEXT_MARGIN_TOKENS = 4_000  # 9.3: the estimate's allowance for the context block and message framing
MODES = contracts.TURN_MODES
ANOTHER_MODEL = "Choose another model for this conversation."  # the way out of a refusal for the model's health
TOOL_MODES = ("orchestrator", "swarm")  # a root run that works through engine tools: its model needs "tools"
V2_REQUEST_KEYS = ("trace_id", "swarm", "teams", "attachments", "files")  # 16.3: what version 2 added to a request
TRIAL_WHYS = ("breaker_open", "half_open_busy")  # an open breaker refuses nothing: the run waits for the trial
QUEUE_KEYS = ("in_flight", "queued", "oldest_wait_ms", "runs")
NO_TEAMS = "this deployment runs no teams"

__all__ = ["NativeEngine", "build_engine", "ModelIndexError"]


class NativeEngine:
    """The `Engine` of section 16.3: a native loop against the gateway.

    `tool_builders`: each `builder(deps) -> {name: EngineTool}` (16.3: `swarm.build`, `filetools.build`).
    `delegate` is the engine's own and is always there.
    """

    def __init__(self, *, gateway: Gateway, index: ModelIndex, toolbox: Any, settings: Any, fallback_model: str,
                 user_salt: str, clock: Callable[[], float] = time.time, limits: dict | None = None,
                 files: Any = None, nonce: Callable[[], str] | None = None,
                 tool_builders: "list[Callable[[Deps], dict]] | tuple" = ()):  # fmt: skip
        values = {name: contracts.limit(name) for name in contracts.LIMITS}
        values.update(limits or {})
        self.index = index
        self.gateway = gateway
        self.pricing = Pricing(gateway, clock=clock)
        self.toolbox = toolbox
        self.settings = settings
        self.clock = clock
        self.deps = Deps(gateway=gateway, pricing=self.pricing, index=index, toolbox=toolbox, settings=settings,
                         clock=clock, limits=values, fallback_model=fallback_model, user_salt=user_salt,
                         version=contracts.VERSION, files=files)  # fmt: skip
        if nonce is not None:
            self.deps.nonce = nonce
        self._delegate = orchestrator.build(self.deps)
        tools: dict[str, Any] = dict(self._delegate)
        for builder in tool_builders or ():
            tools.update(builder(self.deps))
        self.deps.tools = tools

    # --- settings ---------------------------------------------------------------------------------------
    def _setting(self, key: str, default: Any) -> Any:
        try:
            value = self.settings.get(key)
        except Exception:  # noqa: BLE001 - the view promises a valid value; a broken one must not stop a turn
            return default
        return default if value is None else value

    def _limit_setting(self, key: str) -> float:
        name = contracts.SETTING_LIMITS[key]
        default, hard_max = self.deps.limits[name], contracts.LIMITS[name][1]
        value = self._setting(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            value = default
        return min(value, hard_max) if hard_max is not None else value

    def _allow_local(self) -> bool:
        return self._setting("orchestrator.allow_local", False) is True

    def _allow_local_root(self) -> bool:
        return self._setting("swarm.allow_local_root", True) is not False

    # --- the parts the engine reads ----------------------------------------------------------------------
    @property
    def health(self) -> Any:
        return getattr(self.gateway, "health", None)

    @property
    def scheduler(self) -> Any:
        return getattr(self.gateway, "scheduler", None)

    def _tools(self) -> dict:
        """The engine tools of the process. `delegate` is the engine's own: it is there whatever set the
        builders (or a test) left in `deps.tools`."""
        tools = self.deps.tools
        if any(name not in tools for name in self._delegate):
            tools = self.deps.tools = {**self._delegate, **tools}
        return tools

    def _log_reader_warning(self) -> list[str]:
        """What an admin reads when only the log reader may read the logs and there is no log reader (9.14)."""
        on = self._setting("logs.reader_only", False) is True
        return [f"nobody can read the logs: {self.deps.log_reader_problem}"] if on and self.deps.log_reader_problem else []

    def _swarm_tool(self) -> Any:
        return self._tools().get("swarm")

    def _roles(self, model: Model) -> list[str]:
        """The roles of the index, with `orchestrator` on a local model decided by the setting alone."""
        return model_roles(self.deps, model)

    def _unavailable(self, model: Model) -> str | None:
        """`not_on_key`, `no_price` or None. Before the gateway was asked for the first time nothing is known
        about the key, and nothing is held against a model."""
        return self.pricing.unavailable(model) if self.pricing.attempted else None

    def _usable(self, model_id: str) -> str | None:
        health = self.health
        return health.usable(model_id) if health is not None else None

    def _snapshot(self, model_id: str) -> dict:
        health = self.health
        if health is None:
            return {"state": "up", "failures": 0, "retry_in_s": None, "last_error": None, "hold": None,
                    "held_until": None, "transitions": {"up": 0, "down": 0, "probing": 0}}  # fmt: skip
        return health.snapshot(model_id)

    def _availability(self, model: Model, snapshot: dict) -> tuple[bool, str | None]:
        """7.3: `not_on_key`, `no_price`, or `down` while an admin's hold is on the model or its breaker's
        open time has not passed. Once it has, the model is available again and its state says `probing`."""
        reason = self._unavailable(model)
        if reason is None and snapshot.get("state") == "down":
            reason = "down"
        return reason is None, reason

    def _worker_selection(self, task, taint=()) -> dict:
        """The selection a worker of this task would get right now (the dry run of 7.2 and 7.3)."""
        scheduler = self.scheduler
        return select_or_wait(list(task.models), index=self.index, role="worker", roles=self._roles, taint=taint,
                              needs=task.needs, unavailable=self._unavailable, usable=self._usable,
                              frontier_block=self.toolbox.frontier_block, spread=bool(task.spread),
                              load=scheduler.load if scheduler is not None else None,
                              outside=reads_outside(task))  # fmt: skip

    # --- the catalogue -----------------------------------------------------------------------------------
    async def catalogue(self) -> dict:
        await self.pricing.refresh()
        models = []
        for model in self.index.models.values():
            snapshot = self._snapshot(model.id)
            available, reason = self._availability(model, snapshot)
            price = self.pricing.price(model.id) if model.frontier else None
            models.append({
                "id": model.id, "label": model.label, "route": model.route, "provider": model.profile,
                "roles": self._roles(model), "available": available, "reason": reason,
                "price": {"input_per_mtok": round(price["input"] * 1e6, 6),
                          "output_per_mtok": round(price["output"] * 1e6, 6)} if price else None,
                "capabilities": sorted(model.capabilities), "slots": int(model.slots),
                "trusted_input_only": bool(model.trusted_input_only),
                "health": {"state": snapshot["state"], "retry_in_s": snapshot["retry_in_s"], "hold": snapshot["hold"]},
            })  # fmt: skip
        tasks = [{"type": t.type, "model": t.model, "description": t.description, "models": list(t.models),
                  "effective": self._worker_selection(t).get("chosen"), "needs": sorted(t.needs),
                  "spread": bool(t.spread), "tools_group": tools_group(t),
                  "local_root_only": local_root_only(t, self.toolbox.frontier_block)}
                 for t in self.index.tasks.values()]  # fmt: skip
        return {
            "models": models,
            "orchestrator": {"default": self.index.orchestrator_default, "allow_local": self._allow_local(),
                             "swarm_local_root": self._allow_local_root()},
            "tasks": tasks,
            "swarms": self._index_teams(),
            "budget": await self.pricing.budget(),
        }

    def _index_teams(self) -> list[dict]:
        """The catalogue entries of the index teams (7.3), as the swarm tool describes them; none without it."""
        tool = self._swarm_tool()
        if tool is None:
            return []
        try:
            entries = tool.describe()
        except Exception as exc:  # noqa: BLE001 - the catalogue is still served; it lists no team
            log.error("the swarm tool could not describe the index teams (%s)", exc.__class__.__name__)
            return []
        return [dict(entry) for entry in entries or [] if isinstance(entry, dict)]

    def model_index(self) -> dict:
        problems = []
        if self.pricing.attempted and not self.pricing.loaded:
            problems.append("the gateway's model list could not be read: frontier models are unavailable")
        for model in self.index.models.values():
            reason = self.pricing.unavailable(model) if self.pricing.loaded else None
            if reason == "not_on_key":
                problems.append(f"{model.id}: the gateway key does not hold this model")
            elif reason == "no_price":
                problems.append(f"{model.id}: the gateway states no price for this frontier model")
        return {"index": self.index.data, "problems": problems}

    # --- routing: the admin's view, holds, teams (9.10, 9.11) -----------------------------------------------
    def _routing_model(self, model: Model, queues: dict) -> dict:
        snapshot = self._snapshot(model.id)
        available, reason = self._availability(model, snapshot)
        queue = queues.get(model.id) or {}
        return {"id": model.id, "route": model.route, "capabilities": sorted(model.capabilities),
                "slots": int(model.slots), "intermittent": bool(model.intermittent),
                "available": available, "reason": reason,
                "health": {key: snapshot.get(key) for key in ("state", "failures", "retry_in_s", "last_error",
                                                              "hold", "held_until", "transitions")},
                "queue": {key: int(queue.get(key) or 0) for key in QUEUE_KEYS}}  # fmt: skip

    def routing(self) -> dict:
        """The object of GET /api/v1/admin/routing (7.2). No I/O: it reads the breaker, the scheduler and
        the last price read as they stand."""
        scheduler, health = self.scheduler, self.health
        view = scheduler.snapshot() if scheduler is not None else {}
        queues = view.get("models") or {}
        gateway = view.get("gateway") or {}
        tasks = []
        for task in self.index.tasks.values():
            record = self._worker_selection(task)
            tasks.append({"type": task.type, "needs": sorted(task.needs), "spread": bool(task.spread),
                          "models": list(task.models), "effective": record.get("chosen"), "selection": record})  # fmt: skip
        return {
            "index": {"version": int(self.index.version),
                      "warnings": [*self.index.warnings, *self.pricing.unlisted(self.index), *self._log_reader_warning()]},
            "models": [self._routing_model(model, queues) for model in self.index.models.values()],
            "tasks": tasks,
            "gateway": {"in_flight": int(gateway.get("in_flight") or 0),
                        "limit": int(gateway.get("limit") or self.deps.limits["GATEWAY_PARALLEL"]),
                        "prices_age_s": self.pricing.age_s(),
                        "unreachable": bool(getattr(health, "unreachable", False))},
        }  # fmt: skip

    def hold_model(self, model_id: str, kind: str | None) -> dict:
        """Set ("down" | "probe") or release (None) an admin's hold. Returns the model's entry of `routing()`
        and the holds the core stores in the setting routing.holds; the engine writes no setting."""
        model = self.index.models.get(model_id) if isinstance(model_id, str) else None
        if model is None:
            raise HarnessError("bad_request", "the model index lists no such model")
        if kind is not None and kind not in contracts.HOLD_KINDS:
            raise HarnessError("bad_request", "hold must be down or probe")
        health = self.health
        if health is None:
            raise HarnessError("bad_request", "this engine has no circuit breaker to hold a model with")
        try:
            health.hold(model_id, kind)
        except ValueError:
            raise HarnessError("bad_request", "the model index lists no such model") from None
        log.info("model %s: hold %s", model_id, kind or "released")
        scheduler = self.scheduler
        queues = (scheduler.snapshot().get("models") or {}) if scheduler is not None else {}
        return {"model": self._routing_model(model, queues), "holds": health.holds()}

    def describe_team(self, spec: dict) -> dict:
        """The catalogue entry of 7.3 for a user's team (`origin: "user"`), or HarnessError bad_team with the
        first problem the swarm validator of section 10 finds. No I/O."""
        if not isinstance(spec, dict):
            raise HarnessError("bad_team", "a team must be an object")
        name = spec.get("name")
        stored = name[len(contracts.USER_TEAM_PREFIX):] if isinstance(name, str) and name.startswith(
            contracts.USER_TEAM_PREFIX) else name  # fmt: skip
        _, problems = check_swarm(self.index, stored, {key: value for key, value in spec.items() if key != "name"})
        if problems:
            raise HarnessError("bad_team", problems[0])
        tool = self._swarm_tool()
        if tool is None:
            raise HarnessError("bad_team", NO_TEAMS)
        entry = tool.describe(dict(spec))
        if not isinstance(entry, dict):
            raise HarnessError("bad_team", NO_TEAMS)
        return {**entry, "name": name, "origin": "user"}

    # --- the root run's model (9.10) -----------------------------------------------------------------------
    def _root_role(self, mode: str, model: Model) -> str:
        """What a root run of this mode needs of its model. A swarm turn needs an orchestrator, or a local
        model with the role `single` while swarm.allow_local_root is on: a scripted swarm needs no planning."""
        if mode == "single":
            return "single"
        if mode == "swarm" and not model.frontier and self._allow_local_root():
            return "single"
        return "orchestrator"

    def _root_chain(self, mode: str, model: Model) -> list[str]:
        """Where a root run of this mode on this model may go: the model, then its `fallback` list (10). An
        orchestrator or swarm root works through its tools, so a fallback without the capability `tools` is
        no candidate for it; the conversation's own model was checked for that before (`_check_model`)."""
        chain = root_chain(self.index, model.id)
        if mode not in TOOL_MODES:
            return chain
        return [model_id for model_id in chain if model_id == model.id
                or "tools" in getattr(self.index.models.get(model_id), "capabilities", ())]  # fmt: skip

    def _root_selection(self, mode: str, model: Model) -> dict:
        """The selection of a root run on the conversation's model. Its one job is health: the taint was
        judged against the conversation's own model before (`_check_taint`) and is no argument here, so a
        root selection never has the reason `fallback_taint` and privacy is never decided by a fallback. A
        model whose breaker is open and that has nowhere else to go is chosen all the same: an open breaker
        refuses nothing, the run waits for the trial (`run.waiting` `retry`)."""
        common = dict(index=self.index, role=self._root_role(mode, model), roles=self._roles, taint=(),
                      unavailable=self._unavailable, frontier_block=self.toolbox.frontier_block, user_choice=True)  # fmt: skip
        record = select(self._root_chain(mode, model), usable=self._usable, **common)
        if record.get("chosen") is None:
            first = next((c for c in record["candidates"] if c["model"] == model.id), {})
            if first.get("why") in TRIAL_WHYS:
                record = select([model.id], usable=lambda model_id: None, **common)
        return record

    # --- refusing a turn ---------------------------------------------------------------------------------
    @staticmethod
    def _classes(values) -> set[str]:
        return {c for c in values or [] if c in contracts.DATA_CLASSES}

    @staticmethod
    def _attachments(request: dict) -> list[dict]:
        found = request.get("attachments")
        return [f for f in found if isinstance(f, dict) and isinstance(f.get("name"), str)] if isinstance(found, list) else []

    def _start_taint(self, request: dict) -> tuple[set[str], set[str]]:
        """(the conversation's taint, that joined with the classes of every attachment of the turn)."""
        own = self._classes(request.get("taint"))
        return own, own | {c for f in self._attachments(request) for c in self._classes(f.get("classes"))}

    def _check_model(self, mode: str, model_id: Any) -> Model:
        """The checks of version 1 on the conversation's own model. A fallback never stands in for a model
        the user may not use in this mode."""
        model = self.index.models.get(model_id) if isinstance(model_id, str) else None
        if model is None:
            raise EngineRefusal("model_unavailable", "this model is not in the model index")
        reason = self._unavailable(model)
        if reason == "not_on_key":
            raise EngineRefusal("model_unavailable", f"the gateway key does not hold {model.label}")
        if reason == "no_price":
            raise EngineRefusal("model_unavailable", f"no price is known for {model.label}, so its cost could not be capped")
        roles = self._roles(model)
        if self._root_role(mode, model) not in roles:
            if mode == "orchestrator" and not model.frontier and "single" in model.roles:
                raise EngineRefusal("model_unavailable", "a local model may not orchestrate (orchestrator.allow_local is off)")
            if mode == "swarm":
                raise EngineRefusal("model_unavailable", f"{model.label} cannot run a team: that takes an orchestrator "
                                                         "model, or a local model while swarm.allow_local_root is on")  # fmt: skip
            raise EngineRefusal("model_unavailable", f"{model.label} cannot run in {mode} mode")
        if mode in TOOL_MODES and "tools" not in model.capabilities:
            raise EngineRefusal("model_unavailable", f"{model.label} cannot call tools, which {mode} mode needs")
        return model

    def _check_taint(self, request: dict, model: Model) -> None:
        """The conversation's taint joined with the classes of all attachments, against the conversation's
        own model: 409, and never a reason to pick another model."""
        own, start = self._start_taint(request)
        if model.trusted_input_only and contracts.outside(start):
            if contracts.outside(own):
                raise EngineRefusal("taint_blocks_model", f"this conversation holds text from outside (web pages, files or logs), "
                                                          f"which {model.label} may not read. {ANOTHER_MODEL}")  # fmt: skip
            name = next((f["name"] for f in self._attachments(request) if contracts.outside(f.get("classes"))), "an attached file")
            raise EngineRefusal("taint_blocks_model", f"{prompts._plain(name, prompts.FILE_NAME_CHARS)} is text from outside, "
                                                      f"which {model.label} may not read. {ANOTHER_MODEL}")  # fmt: skip
        if not model.frontier:
            return
        blocked = self.toolbox.frontier_block(sorted(own))
        if blocked:
            raise EngineRefusal("taint_blocks_model", f"this conversation holds {blocked} data, which may not "
                                                      "go to a frontier model")  # fmt: skip
        blocked = self.toolbox.frontier_block(sorted(start))
        if blocked:
            name = next((f["name"] for f in self._attachments(request) if blocked in (f.get("classes") or [])), "an attached file")
            words = prompts.CLASS_WORDS.get(blocked, blocked)
            raise EngineRefusal("taint_blocks_model", f"{prompts._plain(name, prompts.FILE_NAME_CHARS)} is marked "
                                                      f"{words} and {model.label} is a frontier model")  # fmt: skip

    def _check_swarm(self, request: dict, model: Model) -> None:
        text = str(request.get("text") or "")
        most = int(self.deps.limits["DELEGATE_GOAL_CHARS"])
        if len(text) > most:
            raise EngineRefusal("swarm_unavailable", f"a team's goal may be at most {most:,} characters; this text "
                                                     f"has {len(text):,}")  # fmt: skip
        tool = self._swarm_tool()
        if tool is None:
            raise EngineRefusal("swarm_unavailable", NO_TEAMS)
        message = tool.refusal(request, model)
        if message:
            raise EngineRefusal("swarm_unavailable", str(message))

    def check_turn(self, request: dict) -> None:
        """Raises EngineRefusal: model_unavailable, taint_blocks_model, swarm_unavailable, context_full.

        The order is fixed (9.10): the conversation's own model for this mode; then the taint, attachments
        included, against that same model; then what a swarm turn asks for; only then the selection, whose
        one job is health; last the context estimate, for the model the root run starts on."""
        mode, swarm = request.get("mode"), request.get("swarm")
        if mode not in MODES:
            raise EngineRefusal("model_unavailable", f"unknown mode {mode!r}")
        if (mode == "swarm") != isinstance(swarm, dict):
            raise EngineRefusal("swarm_unavailable", "a swarm turn names a team or a pattern, and only a swarm turn does")
        model = self._check_model(mode, request.get("model"))
        self._check_taint(request, model)
        if mode == "swarm":
            self._check_swarm(request, model)
        record = self._root_selection(mode, model)
        if record.get("chosen") is None:
            first = next((c for c in record["candidates"] if c["model"] == model.id), {})
            if first.get("why") == "held":
                raise EngineRefusal("model_unavailable", f"{model.id} is switched off by an admin. {ANOTHER_MODEL}")
            raise EngineRefusal("model_unavailable", f"{model.label} is not available right now. {ANOTHER_MODEL}")
        chosen = self.index.models[record["chosen"]]
        history = request.get("history") or []
        chars = len(prompts.system_prompt("orchestrator" if mode in TOOL_MODES else "single"))
        chars += len(str(request.get("text") or "")) + attach.inline_chars(request, chosen, limits=self.deps.limits)
        chars += sum(len(str(m.get("content") or "")) for m in history if isinstance(m, dict))
        estimate = math.ceil(chars / 3) + CONTEXT_MARGIN_TOKENS
        if estimate > chosen.context_tokens - chosen.max_tokens:
            raise EngineRefusal("context_full", "this conversation no longer fits the model's context; start a "
                                                "new one or pick a model with a larger context")  # fmt: skip

    # --- a turn ------------------------------------------------------------------------------------------
    def _team_listing(self, turn: Turn, root: Run) -> list[dict]:
        """The teams of this turn's `swarm` tool for the orchestrator's context block: name, pattern, roles.
        The names are the `team` enum the tool offers in this turn, so the block lists what can be called."""
        tool = root.engine_tools.get("swarm")
        if tool is None:
            return []
        parameters = tool_definition(tool, turn)["function"].get("parameters") or {}
        names = ((parameters.get("properties") or {}).get("team") or {}).get("enum") or []
        out = []
        for name in names:
            team = self.index.swarms.get(name)
            if team is not None:
                out.append({"name": name, "pattern": team.pattern, "roles": [m.role for m in team.members]})
                continue
            own = turn.teams.get(name)
            if isinstance(own, dict):
                roles = [m.get("role") for m in own.get("members") or [] if isinstance(m, dict) and isinstance(m.get("role"), str)]
                out.append({"name": name, "pattern": str(own.get("pattern") or ""), "roles": roles})
        return out

    async def run_turn(self, request: dict, emit: Callable[[dict], Awaitable[None]], control: Any) -> dict:
        deps = self.deps
        self._tools()
        await self.pricing.refresh()
        mode = request.get("mode")
        model_id = str(request.get("model") or "")
        text = str(request.get("text") or "")
        steps = int(self._limit_setting("limits.steps"))
        ceiling = request.get("cost_ceiling_usd")
        if isinstance(ceiling, bool) or not isinstance(ceiling, (int, float)):
            ceiling = self._limit_setting("limits.turn_cost_usd")
        turn = Turn(deps, request, emit, control, max_steps=steps,
                    max_delegations=int(self._limit_setting("limits.delegations")),
                    max_worker_steps=int(self._limit_setting("limits.worker_steps")),
                    max_tool_calls=int(self._limit_setting("limits.tool_calls")), cost_ceiling=float(ceiling))  # fmt: skip
        own_taint, taint = self._start_taint(request)

        started = {"type": "turn.started", "mode": mode, "model": model_id,
                   "limits": {"steps": steps, "turn_cost_usd": float(ceiling), "turn_wall_s": turn.wall_s}}  # fmt: skip
        if any(key in request for key in V2_REQUEST_KEYS):
            # A request of version 2 (16.3) gets the optional keys of 8.3; one without them, the event as
            # version 1 wrote it.
            started["limits"].update(
                worker_steps=turn.max_worker_steps, delegations=turn.max_delegations, tool_calls=turn.max_tool_calls,
                workers_parallel=turn.workers_parallel, swarm_rounds=int(self._limit_setting("limits.swarm_rounds")),
                turn_tokens=int(deps.limits["LIMIT_TURN_TOKENS"]))  # fmt: skip
            started.update(trace_id=turn.trace_id or None, taint=sorted(taint),
                           swarm=request.get("swarm") if isinstance(request.get("swarm"), dict) else None)  # fmt: skip
        await emit(started)

        model = self.index.models.get(model_id)
        # A model the index does not list is never called: the placeholder below only carries the run to
        # its failed end, through the same path as every other failure.
        placeholder = Model(id=model_id, label=model_id, profile="", route="local", roles=(), context_tokens=0,
                            max_tokens=0, parallel_tool_calls="omit")  # fmt: skip
        record: dict = {}
        first = model
        if model is not None and mode in MODES:
            record = self._root_selection(mode, model)
            if record.get("chosen"):
                first = self.index.models[record["chosen"]]
        root = Run(id=new_id("run"), role="root", model=first or placeholder, max_steps=steps, started=turn.started,
                   deadline=turn.deadline, interactive=True,
                   # fixed from the conversation's model, not from the model the run lands on (9.10)
                   frontier_bound=bool(model and model.frontier),
                   trusted_root=bool(model and model.trusted_input_only),
                   selectors=None, taint=set(taint), known_urls=set(turn.user_urls),
                   chain=self._root_chain(mode, model) if model is not None else [], selection=record,
                   select_role=self._root_role(mode, model) if model is not None and mode in MODES else None,
                   start_taint=frozenset(taint))  # fmt: skip
        begun = {"type": "run.started", "run_id": root.id, "parent_run_id": None, "role": "root",
                 "model": root.model.id, "task_type": None, "goal": None, "delegate_call_id": None}  # fmt: skip
        if record:
            begun.update(selection=record, max_steps=steps, taint=sorted(taint), swarm_id=None, member=None,
                         round=None, after=[])  # fmt: skip
        await emit(begun)
        await emit(message_event(root.id, new_id("message"), role="user", text=text, replay=True))

        history = [{"role": m["role"], "content": str(m.get("content") or "")}
                   for m in (request.get("history") or [])
                   if isinstance(m, dict) and m.get("role") in ("user", "assistant")]  # fmt: skip
        forced: list[dict] = []  # the step-1 tool call of a swarm turn, written by the engine (9.11)

        async def prepare() -> None:
            blocks = ""
            if turn.attachments:
                # The classes are in the root's taint already, so the tool list below is computed on the real
                # starting taint. The stored user message is what the user typed: the blocks go to the model only.
                blocks, attached = await attach.inline(turn, first)
                await emit({"type": "files.attached", "run_id": root.id, "files": attached})
                if taint != own_taint:
                    await emit({"type": "taint.changed", "taint": sorted(taint)})
                heads = [prompts._plain(f["name"], prompts.FILE_NAME_CHARS) for f in attached if f["inline"] == attach.HEAD]
                if heads:
                    await emit({"type": "notice", "level": "info", "code": "upload_head_only", "run_id": root.id,
                                "message": "only the beginning of " + ", ".join(heads) + " is in the prompt; the "
                                           "rest is read with file_read or file_search"})  # fmt: skip
            self.check_turn(request)  # again, now that the key's models and prices are known
            if record.get("chosen") and record["chosen"] != record["requested"]:
                why = next((c.get("why") for c in record["candidates"] if c["model"] == record["requested"]), None)
                await emit({"type": "notice", "level": "warn", "code": "model_down", "run_id": root.id,
                            "message": f"{record['requested']} {orchestrator.WHY_WORDS.get(why, 'is not available')}; "
                                       f"this turn runs on {record['chosen']}"})  # fmt: skip
            worker_tools: dict[str, list[str]] | None = None  # orchestrator: what its workers would get,
            from_workers: list[dict] = []  # and what is withheld from them; both only for its context block
            teams: list[dict] = []
            if mode in TOOL_MODES:
                # An orchestrator or swarm root works through the engine's tools alone: no toolbox tools.
                _, withheld = await fix_tools(turn, root, toolbox=False)
                preview = getattr(root.engine_tools.get("delegate"), "preview", None)
                worker_tools, from_workers = await preview(turn, root) if preview is not None else ({}, [])
                teams = self._team_listing(turn, root)
            else:
                _, withheld = await fix_tools(turn, root)
            if any(w["reason"] == "server_down" for w in withheld):
                await emit({"type": "notice", "level": "warn", "code": "server_down", "run_id": None,
                            "message": "a tool server is not reachable; its tools are missing in this turn"})  # fmt: skip
            # The files the run may be told of; a local-only one may only be counted (loop.visible_files).
            shown, hidden = ([], 0)
            if any(name in root.engine_tools for name in ("file_read", "file_list", "delegate", "swarm")):
                shown, hidden = visible_files(turn, root)
            block = prompts.context_block(now=turn.started, withheld=withheld or from_workers,
                                          worker_tools=worker_tools, files=shown, hidden=hidden, teams=teams,
                                          hidden_as=prompts.hidden_as(root.trusted_input_only))  # fmt: skip
            content = prompts.user_message(text, block) + ("\n\n" + blocks if blocks else "")
            root.head = [{"role": "system", "content": prompts.system_prompt("orchestrator" if mode in TOOL_MODES else "single")},
                         *history, {"role": "user", "content": content}]  # fmt: skip
            if mode == "swarm":
                tool = root.engine_tools.get("swarm")
                if tool is None:  # check_turn saw the tool; this root's model or settings do not get it
                    raise EngineRefusal("swarm_unavailable", NO_TEAMS)
                call = tool.forced_call(request)
                forced.append({"id": str(call.get("id") or "forced_1"), "name": "swarm",
                               "arguments": str(call.get("arguments") or "{}")})  # fmt: skip

        await run_loop(turn, root, prepare, forced)

        result = {"status": root.status, "reason": root.reason, "usage": dict(turn.usage),
                  "cost_usd": _money(turn.cost), "cost_known": turn.ledger.known, "fallback": turn.fallback,
                  "taint": sorted(root.taint)}  # fmt: skip
        await emit({"type": "turn.completed", **result,
                    "duration_ms": max(0, int((deps.clock() - turn.started) * 1000))})  # fmt: skip
        log.info("turn %s ended: %s (%d steps)", turn.turn_id, root.status, root.steps)
        return result

    async def aclose(self) -> None:
        await self.gateway.aclose()


def _apply_holds(health: ModelHealth, holds: Any) -> None:
    """The admin's holds as the setting routing.holds keeps them: {model: {"kind", "until"}}. A hold whose
    time has passed is dropped by the breaker; one for a model the index no longer lists is left out."""
    if not isinstance(holds, dict):
        return
    for model_id, hold in holds.items():
        if not isinstance(model_id, str) or not isinstance(hold, dict) or hold.get("kind") not in contracts.HOLD_KINDS:
            continue
        until = hold.get("until")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            until = None
        try:
            health.hold(model_id, hold["kind"], until)
        except ValueError:
            log.warning("a stored hold names a model the index does not list; it is not applied")


def build_engine(*, litellm_url: str, litellm_key: str, fallback_model: str, model_index_file: Path,
                 user_salt: str, toolbox: Any, settings: Any,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 rng: Callable[[], float] = random.random,
                 files: Any = None, log_source_dir: Path | None = None,
                 nonce: Callable[[], str] = lambda: secrets.token_hex(4),
                 tool_builders: "list[Callable[[Deps], dict]] | None" = None) -> NativeEngine:  # fmt: skip
    """The engine the core runs (section 16.3). An invalid model index stops the app with its problems.

    `files`: the `Files` port, or None (the file tools are not offered). `tool_builders` None: the swarm tool
    and the file tools, imported here; a test passes [] or stand-ins. The admin's holds of the setting
    routing.holds are applied to the breaker before the engine is returned. `log_source_dir`: the log source of
    the log reader (9.14), or None."""
    try:
        index = load_model_index(Path(model_index_file))
    except ModelIndexError as exc:
        raise SystemExit("model index " + str(model_index_file) + " is invalid:\n  - " + "\n  - ".join(exc.problems)) from None
    if tool_builders is None:
        from . import filetools, logreader, swarm

        tool_builders = [swarm.build, filetools.build, lambda deps: logreader.build(deps, log_source_dir)]
    scheduler = Scheduler(index, total=int(contracts.limit("GATEWAY_PARALLEL")), clock=clock)
    health = ModelHealth(index, clock, sleep=sleep)
    gateway = Gateway(litellm_url, litellm_key, scheduler=scheduler, health=health, transport=transport, clock=clock,
                      sleep=sleep, rng=rng, per_min=contracts.limit("GATEWAY_CALLS_PER_MIN"),
                      retries=int(contracts.limit("GATEWAY_RETRIES")),
                      retries_failover=int(contracts.limit("GATEWAY_RETRIES_FAILOVER")))  # fmt: skip
    engine = NativeEngine(gateway=gateway, index=index, toolbox=toolbox, settings=settings,
                          fallback_model=fallback_model, user_salt=user_salt, clock=clock, files=files, nonce=nonce,
                          tool_builders=tool_builders)  # fmt: skip
    try:
        holds = settings.get("routing.holds")
    except Exception:  # noqa: BLE001 - a broken settings view must not stop the app; no hold is applied
        holds = None
    _apply_holds(health, holds)
    return engine
