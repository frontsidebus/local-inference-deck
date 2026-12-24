"""The turn runner (decisions D10, D11): a turn is a background task of the server, not of a request.

It decides whether a turn may start (one per conversation and per user, three per process, six starts a
minute, the daily cost cap, the engine's own refusals), runs the engine against the hub, implements the
TurnControl the engine sees (stop and approvals), and closes a turn itself when the engine could not.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from .contracts import HarnessError, closing_message, limit, new_id
from .hub import Hub, TurnState, add_usage, zero_usage
from .identity import Identity

log = logging.getLogger("web_harness.turns")

DAY_S = 86_400.0
MINUTE_S = 60.0
STOP_GRACE_S = 5.0
STOP_REASON = "stopped by the user"
FAILED_REASON = "internal error"


class Control:
    """The TurnControl of section 16.3."""

    def __init__(self, manager: "TurnManager", state: TurnState):
        self.cancelled = asyncio.Event()
        self._manager = manager
        self._state = state

    async def request_approval(self, *, run_id: str, tool_call_id: str, name: str, server: str | None,
                               arguments: str, reason: str) -> dict:  # fmt: skip
        manager, state = self._manager, self._state
        timeout = manager.approval_timeout_s
        approval_id = new_id("approval")
        answer: asyncio.Future = asyncio.get_running_loop().create_future()
        record = {"status": "pending", "future": answer}
        state.approvals[approval_id] = record
        await manager.hub.emit(state, {
            "type": "approval.requested", "approval_id": approval_id, "run_id": run_id,
            "tool_call_id": tool_call_id, "name": name, "server": server, "arguments": arguments,
            "reason": reason, "expires": manager.clock() + timeout,
        })  # fmt: skip
        stopped = asyncio.ensure_future(self.cancelled.wait())
        try:
            await asyncio.wait({answer, stopped}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            record["status"] = "expired"
            raise
        finally:
            stopped.cancel()
        if answer.done():
            decision, by = answer.result()
            record["status"] = "resolved"
        elif self.cancelled.is_set():
            decision, by = "deny", state.user_id  # the user's stop answers the question
            record["status"] = "resolved"
        else:
            decision, by = "deny", "timeout"
            record["status"] = "expired"
        await manager.hub.emit(state, {
            "type": "approval.resolved", "approval_id": approval_id, "run_id": run_id,
            "tool_call_id": tool_call_id, "decision": decision, "by": by,
        })  # fmt: skip
        return {"decision": decision, "by": by}


class Running:
    def __init__(self, state: TurnState, control: Control):
        self.state, self.control = state, control
        self.task: asyncio.Task | None = None


class TurnManager:
    def __init__(self, *, store, hub: Hub, engine, settings, clock: Callable[[], float]):
        self.store, self.hub, self.engine, self.settings, self.clock = store, hub, engine, settings, clock
        self.approval_timeout_s: float = limit("APPROVAL_TIMEOUT_S")
        self.stop_grace_s: float = STOP_GRACE_S
        self._running: dict[str, Running] = {}
        self._start_lock = asyncio.Lock()
        self._closing = False

    # --- what runs -----------------------------------------------------------------------------------
    def active_turn(self, conversation_id: str) -> str | None:
        for tid, running in self._running.items():
            if running.state.conversation_id == conversation_id:
                return tid
        return None

    def running_conversations(self) -> set[str]:
        return {r.state.conversation_id for r in self._running.values()}

    def is_running(self, turn_id: str) -> bool:
        return turn_id in self._running

    # --- cost ----------------------------------------------------------------------------------------
    async def spent_today(self, user_id: str) -> float:
        return await self.store.a.cost_since(user_id, self.clock() - DAY_S)

    def build_request(self, ident: Identity, conversation: dict, *, turn_id: str | None, text: str,
                      history: list[dict], spent: float) -> dict:  # fmt: skip
        cap = float(self.settings.get("limits.user_daily_cost_usd"))
        ceiling = min(float(self.settings.get("limits.turn_cost_usd")), cap - spent)
        return {
            "turn_id": turn_id, "conversation_id": conversation.get("id"), "user_id": ident.user_id,
            "is_admin": ident.is_admin,
            "mode": conversation["mode"], "model": conversation["model"],
            "history": history, "text": text,
            "taint": list(conversation.get("taint") or []),
            "options": {"web": bool(conversation["options"]["web"]), "servers": list(conversation["options"]["servers"])},
            "cost_ceiling_usd": max(0.0, round(ceiling, 6)),
        }  # fmt: skip

    # --- start ---------------------------------------------------------------------------------------
    @property
    def start_lock(self) -> asyncio.Lock:
        """Held while a turn starts. A route that changes what a turn starts from (the mode, model or
        options of a conversation) holds it around its own check and write, so that neither side acts on
        a row the other is about to change."""
        return self._start_lock

    async def start(self, ident: Identity, cid: str, text: str, client_id: str) -> str:
        """Start a turn, or return the turn this client_id already started. Raises HarnessError.

        The conversation is read here, under the lock: its mode, model, options and taint are those of
        this moment, not of the moment the route looked it up (the request body arrives after that, and a
        turn may have ended or a PATCH landed in between).
        """
        async with self._start_lock:
            conversation = await self.store.a.get_conversation(ident.user_id, cid)
            if conversation is None:
                raise HarnessError("not_found", "not found")
            earlier = await self.store.a.find_turn(ident.user_id, cid, client_id)
            if earlier is not None:
                return earlier["id"]
            if self._closing:
                raise HarnessError("too_many_turns", "the server is shutting down")
            if self.active_turn(cid) is not None:
                raise HarnessError("turn_running", "this conversation already has a running turn")
            mine = sum(1 for r in self._running.values() if r.state.user_id == ident.user_id)
            if mine >= limit("TURNS_PER_USER"):
                raise HarnessError("too_many_turns", "you already have a running turn in another conversation")
            if len(self._running) >= limit("TURNS_PER_PROCESS"):
                raise HarnessError("too_many_turns", "the server is busy; try again in a moment")
            now = self.clock()
            if await self.store.a.turns_started_since(ident.user_id, now - MINUTE_S) >= limit("TURNS_PER_USER_PER_MIN"):
                raise HarnessError("turn_rate", "too many turns in a minute; wait a little")
            spent = await self.spent_today(ident.user_id)
            if spent >= float(self.settings.get("limits.user_daily_cost_usd")):
                raise HarnessError("daily_cost_cap", "your estimated spend of the last 24 hours reached the daily cap")
            turn_id = new_id("turn")
            history = await self.store.a.history(cid)
            request = self.build_request(ident, conversation, turn_id=turn_id, text=text, history=history, spent=spent)
            self.engine.check_turn(request)  # EngineRefusal
            await self.store.a.insert_turn(
                turn_id=turn_id, cid=cid, user_id=ident.user_id, client_id=client_id,
                mode=conversation["mode"], model=conversation["model"], text=text, now=now,
            )  # fmt: skip
            state = self.hub.open(turn_id, cid, ident.user_id, request["taint"])
            running = Running(state, Control(self, state))
            self._running[turn_id] = running
            running.task = asyncio.create_task(self._run(running, request), name=f"turn-{turn_id}")
            log.info("turn started turn=%s mode=%s", turn_id, conversation["mode"])
            return turn_id

    async def _run(self, running: Running, request: dict) -> None:
        state = running.state

        async def emit(event: dict) -> None:
            await self.hub.emit(state, event)
            if event.get("type") == "turn.completed":
                self._running.pop(state.turn_id, None)

        try:
            await self.engine.run_turn(request, emit, running.control)
            if not state.done:
                log.error("turn %s: the engine returned without turn.completed", state.turn_id)
                await self._force_close(state, "failed", FAILED_REASON)
        except asyncio.CancelledError:
            if self._closing:
                raise  # left running in the database: the next start marks it interrupted
            await self._force_close(state, "cancelled", STOP_REASON)
        except Exception as exc:  # noqa: BLE001 - the engine must not take the server down
            log.error("turn %s: the engine raised %s", state.turn_id, type(exc).__name__)
            await self._force_close(state, "failed", FAILED_REASON)
        finally:
            self._running.pop(state.turn_id, None)
            log.info("turn ended turn=%s", state.turn_id)

    async def _force_close(self, state: TurnState, status: str, reason: str) -> None:
        """End a turn the engine left open, in the order of section 8.2."""
        if state.done:
            return
        events: list[dict] = []
        for tool_call_id, run_id in list(state.open_tools.items()):
            events.append({
                "type": "tool.completed", "run_id": run_id, "tool_call_id": tool_call_id, "status": "cancelled",
                "preview": "", "result_chars": 0, "truncated": False, "data_class": None, "duration_ms": 0,
                "error": None, "child_run_id": None, "private": {"result": ""},
            })  # fmt: skip
        if state.root_run and state.has_user and not state.closed:
            events.append({
                "type": "message.completed", "run_id": state.root_run, "message_id": new_id("message"),
                "role": "assistant", "text": closing_message(reason)["content"], "reasoning": "", "tool_calls": [],
                "finish_reason": None, "usage": zero_usage(), "cost_usd": None, "model": None,
                "fallback_from": None, "synthetic": True, "replay": True,
            })  # fmt: skip
        total, cost = zero_usage(), 0.0
        for usage in state.run_usage.values():
            add_usage(total, usage)
        for value in state.run_cost.values():
            cost += value
        for run_id in reversed(list(state.open_runs)):
            events.append({
                "type": "run.completed", "run_id": run_id, "status": status, "reason": reason,
                "steps": state.run_steps.get(run_id, 0), "usage": dict(state.run_usage.get(run_id) or zero_usage()),
                "cost_usd": state.run_cost.get(run_id, 0.0), "model_answered": None, "fallback": False,
            })  # fmt: skip
        events.append({
            "type": "turn.completed", "status": status, "reason": reason, "usage": total, "cost_usd": cost,
            "cost_known": state.cost_known, "fallback": False,
            "duration_ms": max(0, int((self.clock() - state.started) * 1000)), "taint": list(state.taint),
        })  # fmt: skip
        for event in events:
            try:
                await self.hub.emit(state, event)
            except Exception as exc:  # noqa: BLE001 - keep closing; the last event matters most
                log.error("turn %s: closing event %s failed: %s", state.turn_id, event["type"], type(exc).__name__)
        if not state.done:  # the store refused even turn.completed: end the stream in memory
            state.done, state.ended_at = True, self.clock()
            state.changed.set()
        self._running.pop(state.turn_id, None)

    # --- stop and approvals --------------------------------------------------------------------------
    def stop(self, turn_id: str) -> bool:
        """Ask a running turn to stop. False when it is not running (which is not an error)."""
        running = self._running.get(turn_id)
        if running is None:
            return False
        running.control.cancelled.set()
        return True

    async def stop_and_wait(self, turn_id: str) -> None:
        """Stop a turn and wait until it has ended; after the grace period the task is cancelled."""
        running = self._running.get(turn_id)
        if running is None or running.task is None:
            return
        running.control.cancelled.set()
        done, _ = await asyncio.wait({running.task}, timeout=self.stop_grace_s)
        if not done:
            running.task.cancel()
            await asyncio.wait({running.task}, timeout=self.stop_grace_s)

    def answer(self, turn_id: str, approval_id: str, decision: str, user_id: str) -> None:
        state = self.hub.get(turn_id)
        record: dict[str, Any] | None = state.approvals.get(approval_id) if state else None
        if record is None:
            raise HarnessError("not_found", "not found")
        if record["status"] == "expired":
            raise HarnessError("expired", "the approval timed out")
        if record["status"] != "pending" or record["future"].done():
            raise HarnessError("already_resolved", "the approval was already answered")
        record["status"] = "resolved"
        record["future"].set_result((decision, user_id))

    async def shutdown(self) -> None:
        """Process shutdown: cancel the tasks. Their turns stay `running` until the next start."""
        self._closing = True
        tasks = [r.task for r in self._running.values() if r.task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=self.stop_grace_s)
        self._running.clear()
