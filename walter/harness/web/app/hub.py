"""The event hub (section 8): one stream per turn, in memory, with the durable events persisted first.

The engine emits events without `seq`, `ts` and `turn_id`. The hub checks them, persists what section 8.1
calls the durable effect, adds the envelope, strips the private payload and fans the wire form out to every
subscriber. A turn's events stay in memory until EVENTS_KEEP_S after it ended. After the store write and
the append, every observer (the metrics registry) gets the wire event; an observer can never fail a turn.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Callable, Sequence

from .contracts import USAGE_KEYS, check_event, limit, storable, to_wire

log = logging.getLogger("web_harness.hub")


def zero_usage() -> dict[str, int]:
    return {k: 0 for k in USAGE_KEYS}


def add_usage(total: dict[str, int], usage: Any) -> None:
    if isinstance(usage, dict):
        for k in USAGE_KEYS:
            value = usage.get(k)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total[k] += int(value)


class TurnState:
    """One turn's events and what the core must know to close it if the engine cannot."""

    def __init__(self, turn_id: str, conversation_id: str, user_id: str, taint: list[str], started: float,
                 mode: str = "single", trace_id: str | None = None):  # fmt: skip
        self.turn_id, self.conversation_id, self.user_id = turn_id, conversation_id, user_id
        self.started = started
        self.mode = mode  # the turn's mode: single | orchestrator | swarm
        self.trace_id = trace_id  # made by the core when the turn starts (9.13)
        self.events: list[dict] = []  # wire form; events[i]["seq"] == i + 1
        self.done = False
        self.ended_at: float | None = None
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.approvals: dict[str, dict] = {}
        # bookkeeping for a forced close
        self.taint: list[str] = sorted(taint)
        self.root_run: str | None = None
        self.open_runs: list[str] = []
        self.run_steps: dict[str, int] = {}
        self.run_answered: dict[str, str | None] = {}  # who answered last; None again after a failover
        self.run_fallback: set[str] = set()  # the runs the budget breaker answered
        self.run_usage: dict[str, dict[str, int]] = {}
        self.run_cost: dict[str, float] = {}
        self.open_tools: dict[str, str] = {}  # tool_call_id -> run_id
        self.run_roles: dict[str, str] = {}  # run_id -> root | worker
        self.open_swarms: dict[str, dict] = {}  # swarm_id -> {"run_id", "started", "round", "runs": [run_id]}
        self.has_user = False
        self.closed = False  # an assistant message with replay = true was emitted
        self.cost_known = True

    def track(self, e: dict) -> None:
        kind = e["type"]
        if kind == "run.started":
            self.open_runs.append(e["run_id"])
            self.run_steps[e["run_id"]] = 0
            self.run_usage[e["run_id"]] = zero_usage()
            self.run_cost[e["run_id"]] = 0.0
            self.run_roles[e["run_id"]] = "root" if e["role"] == "root" else "worker"
            if e["role"] == "root" and self.root_run is None:
                self.root_run = e["run_id"]
            swarm = self.open_swarms.get(e.get("swarm_id") or "")
            if swarm is not None:
                swarm["runs"].append(e["run_id"])
        elif kind == "step.started":
            self.run_steps[e["run_id"]] = int(e["step"] or 0)
        elif kind == "model.info":
            self.run_answered[e["run_id"]] = e["answered"]
            if e["fallback"]:
                self.run_fallback.add(e["run_id"])
        elif kind == "model.failover":
            self.run_answered[e["run_id"]] = None
        elif kind == "message.completed":
            if e["role"] == "user":
                self.has_user = True
            else:
                if e["replay"]:
                    self.closed = True
                if not e["synthetic"]:
                    add_usage(self.run_usage.setdefault(e["run_id"], zero_usage()), e["usage"])
                    if e["cost_usd"] is None:
                        self.cost_known = False
                    else:
                        self.run_cost[e["run_id"]] = self.run_cost.get(e["run_id"], 0.0) + float(e["cost_usd"])
        elif kind == "tool.started":
            self.open_tools[e["tool_call_id"]] = e["run_id"]
        elif kind == "tool.completed":
            self.open_tools.pop(e["tool_call_id"], None)
        elif kind == "taint.changed":
            self.taint = sorted(set(self.taint) | set(e["taint"]))
        elif kind == "artifact.written":
            self.taint = sorted(set(self.taint) | set(e["classes"] or ()))
        elif kind == "swarm.started":
            self.open_swarms[e["swarm_id"]] = {"run_id": e["run_id"], "started": None, "round": 0, "runs": []}
        elif kind == "swarm.progress":
            swarm = self.open_swarms.get(e["swarm_id"])
            if swarm is not None and isinstance(e["round"], int):
                swarm["round"] = max(swarm["round"], e["round"])
        elif kind == "swarm.completed":
            self.open_swarms.pop(e["swarm_id"], None)
        elif kind == "run.completed":
            if e["run_id"] in self.open_runs:
                self.open_runs.remove(e["run_id"])
        elif kind == "turn.completed":
            self.taint = sorted(set(self.taint) | set(e["taint"]))


class Hub:
    def __init__(self, store, clock: Callable[[], float],
                 observers: Sequence[Callable[[dict, TurnState], None]] = ()):  # fmt: skip
        self._store = store
        self._clock = clock
        self._observers = list(observers)
        self._turns: dict[str, TurnState] = {}
        self.subscribers = 0  # open event streams, for the gauge sse_clients
        self.closed = False
        self.heartbeat_s: float = limit("HEARTBEAT_S")
        self.keep_s: float = limit("EVENTS_KEEP_S")

    def open(self, turn_id: str, conversation_id: str, user_id: str, taint: list[str],
             mode: str = "single", trace_id: str | None = None) -> TurnState:  # fmt: skip
        self.prune()
        state = TurnState(turn_id, conversation_id, user_id, taint, self._clock(), mode, trace_id)
        self._turns[turn_id] = state
        return state

    def get(self, turn_id: str) -> TurnState | None:
        self.prune()
        return self._turns.get(turn_id)

    def states(self) -> list[TurnState]:
        """Every turn still held in memory, running or ended."""
        return list(self._turns.values())

    def prune(self) -> None:
        now = self._clock()
        gone = [tid for tid, s in self._turns.items() if s.done and s.ended_at is not None and now - s.ended_at > self.keep_s]
        for tid in gone:
            del self._turns[tid]

    def forget(self, conversation_id: str) -> int:
        """Drop the held events of the conversation's ended turns: their streams answer 410 from here on,
        as after EVENTS_KEEP_S. Called when stored text of the conversation is removed (a file is deleted,
        6.2), which the wire events in memory would still replay; no turn of the conversation runs then.
        Returns the number of turns dropped."""
        gone = [tid for tid, s in self._turns.items() if s.conversation_id == conversation_id and s.done]
        for tid in gone:
            state = self._turns.pop(tid)
            state.events = []  # a stream that is open on it ends with what it has sent
            state.changed.set()
        return len(gone)

    def close(self) -> None:
        """Shutdown: end every open stream."""
        self.closed = True
        for state in self._turns.values():
            state.changed.set()

    async def emit(self, state: TurnState, event: dict) -> dict:
        """Persist, number and publish one event. Raises ValueError for an event outside the contract.

        The store's write and the record in memory are one step for a cancellation too: the thread that
        writes the row cannot be cancelled, so a caller that is cancelled meanwhile gets its CancelledError
        only when memory knows the event as well. Otherwise whoever closes the turn next (the forced close)
        would act on a state that lacks a stored event, and could write a second closing message.
        """
        check_event(event)
        event = storable(event)  # what a model or a tool wrote can always be stored, journaled and streamed
        if event["type"] == "turn.started" and state.trace_id and not event.get("trace_id"):
            # The trace id is the core's: it is stored with the turn, so the stream says it as well, also
            # for an engine that does not send the optional key. A reload and a stream stay equal (7.4).
            event = {**event, "trace_id": state.trace_id}
        step = asyncio.ensure_future(self._emit(state, event))
        try:
            return await asyncio.shield(step)
        except asyncio.CancelledError:
            while not step.done():
                try:
                    await asyncio.wait({step})
                except asyncio.CancelledError:
                    continue
            if not step.cancelled():
                step.exception()  # retrieved: the cancellation is what the caller hears of
            raise

    async def _emit(self, state: TurnState, event: dict) -> dict:
        async with state.lock:
            if state.done:
                raise ValueError("an event after turn.completed")
            ts = self._clock()
            seq = len(state.events) + 1  # what the event is about to get: the journal stores it (9.13)
            await self._store.a.apply_event(
                event, seq=seq, turn_id=state.turn_id, conversation_id=state.conversation_id,
                user_id=state.user_id, ts=ts,
            )  # fmt: skip
            wire = to_wire(event, seq=seq, ts=ts, turn_id=state.turn_id)
            state.track(event)
            if event["type"] == "swarm.started":
                state.open_swarms[event["swarm_id"]]["started"] = ts
            state.events.append(wire)
            if event["type"] == "turn.completed":
                state.done, state.ended_at = True, ts
            waiters, state.changed = state.changed, asyncio.Event()
            waiters.set()
            for observer in self._observers:
                try:
                    observer(wire, state)
                except Exception as exc:  # noqa: BLE001 - an observer never fails a turn
                    log.error("an event observer raised %s", type(exc).__name__)
            return wire

    async def subscribe(self, state: TurnState, after: int) -> AsyncIterator[dict | None]:
        """Every event with seq > after, then the live ones, until turn.completed. None is a heartbeat."""
        index = max(0, after)
        self.subscribers += 1
        try:
            while True:
                while index < len(state.events):
                    event = state.events[index]
                    index += 1
                    yield event
                if state.done or self.closed:
                    return
                waiter = state.changed
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=self.heartbeat_s)
                except asyncio.TimeoutError:
                    yield None
        finally:
            self.subscribers -= 1


def sse_frame(event: dict | None) -> bytes:
    if event is None:
        return b": hb\n\n"
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {data}\n\n".encode("utf-8")
