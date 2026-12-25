"""The agent engine of the web harness (ARCHITECTURE.md, section 9): `build_engine` and `NativeEngine`.

The engine has no database access. It emits events (section 8), the core persists and fans them out.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from .. import contracts
from ..contracts import EngineRefusal, new_id
from . import prompts
from .gateway import Gateway
from .loop import Deps, Run, Turn, _money, message_event, run_loop, tools_payload
from .model_index import Model, ModelIndex, ModelIndexError, load as load_model_index
from .orchestrator import Delegate
from .pricing import Pricing

log = logging.getLogger("web_harness.engine")

CONTEXT_MARGIN_TOKENS = 4_000  # 9.3: the estimate's allowance for the context block and message framing
MODES = ("single", "orchestrator")

__all__ = ["NativeEngine", "build_engine", "ModelIndexError"]


class NativeEngine:
    """The `Engine` of section 16.3: a native loop against the gateway."""

    def __init__(self, *, gateway: Gateway, index: ModelIndex, toolbox: Any, settings: Any, fallback_model: str,
                 user_salt: str, clock: Callable[[], float] = time.time, limits: dict | None = None):  # fmt: skip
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
                         version=contracts.VERSION)  # fmt: skip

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

    # --- the catalogue -----------------------------------------------------------------------------------
    def _roles(self, model: Model) -> list[str]:
        """The roles of the index, with `orchestrator` on a local model decided by the setting alone."""
        roles = [r for r in model.roles if r != "orchestrator" or model.frontier]
        if not model.frontier and self._allow_local() and "single" in model.roles:
            roles.append("orchestrator")
        return [r for r in ("single", "orchestrator", "worker") if r in roles]

    async def catalogue(self) -> dict:
        await self.pricing.refresh()
        models = []
        for model in self.index.models.values():
            reason = self.pricing.unavailable(model)
            price = self.pricing.price(model.id) if model.frontier else None
            models.append({
                "id": model.id, "label": model.label, "route": model.route, "provider": model.profile,
                "roles": self._roles(model), "available": reason is None, "reason": reason,
                "price": {"input_per_mtok": round(price["input"] * 1e6, 6),
                          "output_per_mtok": round(price["output"] * 1e6, 6)} if price else None})  # fmt: skip
        return {
            "models": models,
            "orchestrator": {"default": self.index.orchestrator_default, "allow_local": self._allow_local()},
            "tasks": [{"type": t.type, "model": t.model, "description": t.description}
                      for t in self.index.tasks.values()],
            "budget": await self.pricing.budget(),
        }  # fmt: skip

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

    # --- refusing a turn ---------------------------------------------------------------------------------
    def check_turn(self, request: dict) -> None:
        """Raises EngineRefusal: model_unavailable, taint_blocks_model, context_full."""
        mode, model_id = request.get("mode"), request.get("model")
        if mode not in MODES:
            raise EngineRefusal("model_unavailable", f"unknown mode {mode!r}")
        model = self.index.models.get(model_id) if isinstance(model_id, str) else None
        if model is None:
            raise EngineRefusal("model_unavailable", "this model is not in the model index")
        if mode not in self._roles(model):
            if mode == "orchestrator" and not model.frontier and "single" in model.roles:
                raise EngineRefusal("model_unavailable", "a local model may not orchestrate (orchestrator.allow_local is off)")
            raise EngineRefusal("model_unavailable", f"{model.label} cannot run in {mode} mode")
        # Before the gateway was asked for the first time nothing is known about the key: run_turn asks and
        # checks again, and ends the turn as failed when the model may not be called.
        reason = self.pricing.unavailable(model) if self.pricing.attempted else None
        if reason == "not_on_key":
            raise EngineRefusal("model_unavailable", f"the gateway key does not hold {model.label}")
        if reason == "no_price":
            raise EngineRefusal("model_unavailable", f"no price is known for {model.label}, so its cost could not be capped")
        if model.frontier:
            blocked = self.toolbox.frontier_block(sorted(request.get("taint") or []))
            if blocked:
                raise EngineRefusal("taint_blocks_model", f"this conversation holds {blocked} data, which may not "
                                                          "go to a frontier model")  # fmt: skip
        history = request.get("history") or []
        chars = len(prompts.system_prompt(mode)) + len(str(request.get("text") or ""))
        chars += sum(len(str(m.get("content") or "")) for m in history if isinstance(m, dict))
        estimate = math.ceil(chars / 3) + CONTEXT_MARGIN_TOKENS
        if estimate > model.context_tokens - model.max_tokens:
            raise EngineRefusal("context_full", "this conversation no longer fits the model's context; start a "
                                                "new one or pick a model with a larger context")  # fmt: skip

    # --- a turn ------------------------------------------------------------------------------------------
    async def run_turn(self, request: dict, emit: Callable[[dict], Awaitable[None]], control: Any) -> dict:
        deps = self.deps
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
        taint = {c for c in (request.get("taint") or []) if c in contracts.DATA_CLASSES}

        await emit({"type": "turn.started", "mode": mode, "model": model_id,
                    "limits": {"steps": steps, "turn_cost_usd": float(ceiling), "turn_wall_s": turn.wall_s}})  # fmt: skip
        model = self.index.models.get(model_id)
        # A model the index does not list is never called: the placeholder below only carries the run to
        # its failed end, through the same path as every other failure.
        placeholder = Model(id=model_id, label=model_id, profile="", route="local", roles=(), context_tokens=0,
                            max_tokens=0, parallel_tool_calls="omit")  # fmt: skip
        root = Run(id=new_id("run"), role="root", model=model or placeholder, max_steps=steps, started=turn.started,
                   deadline=turn.deadline, interactive=True, frontier_bound=bool(model and model.frontier),
                   selectors=None, taint=taint, known_urls=set(turn.user_urls))  # fmt: skip
        await emit({"type": "run.started", "run_id": root.id, "parent_run_id": None, "role": "root",
                    "model": model_id, "task_type": None, "goal": None, "delegate_call_id": None})  # fmt: skip
        await emit(message_event(root.id, new_id("message"), role="user", text=text, replay=True))

        history = [{"role": m["role"], "content": str(m.get("content") or "")}
                   for m in (request.get("history") or [])
                   if isinstance(m, dict) and m.get("role") in ("user", "assistant")]  # fmt: skip

        async def prepare() -> None:
            self.check_turn(request)  # again, now that the key's models and prices are known
            worker_tools: dict[str, list[str]] | None = None  # orchestrator: what its workers would get,
            from_workers: list[dict] = []  # and what is withheld from them; both only for its context block
            if mode == "orchestrator":
                delegate = Delegate(deps)
                root.engine_tools = {"delegate": delegate}
                root.tools_payload = tools_payload([delegate.spec])
                offered, withheld = ["delegate"], []
                worker_tools, from_workers = await delegate.preview(turn, root)
            else:
                specs, withheld = await deps.toolbox.list_tools(turn.ctx(root))
                specs = [s for s in specs if s["name"] != "delegate"]  # reserved for the engine
                root.specs = {s["name"]: s for s in specs}
                root.tools_payload = tools_payload(specs)
                offered = [s["name"] for s in specs]
            withheld = [{"name": w["name"], "reason": w["reason"]} for w in withheld]
            await emit({"type": "run.tools", "run_id": root.id, "offered": offered, "withheld": withheld})
            if any(w["reason"] == "server_down" for w in withheld):
                await emit({"type": "notice", "level": "warn", "code": "server_down", "run_id": None,
                            "message": "a tool server is not reachable; its tools are missing in this turn"})  # fmt: skip
            block = prompts.context_block(now=turn.started, withheld=withheld or from_workers,
                                          worker_tools=worker_tools)  # fmt: skip
            root.head = [{"role": "system", "content": prompts.system_prompt(mode)}, *history,
                         {"role": "user", "content": prompts.user_message(text, block)}]  # fmt: skip

        await run_loop(turn, root, prepare)

        result = {"status": root.status, "reason": root.reason, "usage": dict(turn.usage),
                  "cost_usd": _money(turn.cost), "cost_known": turn.ledger.known, "fallback": turn.fallback,
                  "taint": sorted(root.taint)}  # fmt: skip
        await emit({"type": "turn.completed", **result,
                    "duration_ms": max(0, int((deps.clock() - turn.started) * 1000))})  # fmt: skip
        log.info("turn %s ended: %s (%d steps)", turn.turn_id, root.status, root.steps)
        return result

    async def aclose(self) -> None:
        await self.gateway.aclose()


def build_engine(*, litellm_url: str, litellm_key: str, fallback_model: str, model_index_file: Path,
                 user_salt: str, toolbox: Any, settings: Any,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 rng: Callable[[], float] = random.random) -> NativeEngine:  # fmt: skip
    """The engine the core runs (section 16.3). An invalid model index stops the app with its problems."""
    try:
        index = load_model_index(Path(model_index_file))
    except ModelIndexError as exc:
        raise SystemExit("model index " + str(model_index_file) + " is invalid:\n  - " + "\n  - ".join(exc.problems)) from None
    gateway = Gateway(litellm_url, litellm_key, transport=transport, clock=clock, sleep=sleep, rng=rng,
                      parallel=int(contracts.limit("GATEWAY_PARALLEL")),
                      per_min=contracts.limit("GATEWAY_CALLS_PER_MIN"),
                      retries=int(contracts.limit("GATEWAY_RETRIES")))  # fmt: skip
    return NativeEngine(gateway=gateway, index=index, toolbox=toolbox, settings=settings,
                        fallback_model=fallback_model, user_salt=user_salt, clock=clock)  # fmt: skip
