"""The turn runner (decisions D10, D11): a turn is a background task of the server, not of a request.

It decides whether a turn may start (one per conversation and per user, three per process, six starts a
minute, the daily cost cap, the engine's own refusals), runs the engine against the hub, implements the
TurnControl the engine sees (stop and approvals), and closes a turn itself when the engine could not.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any, Callable

from .contracts import HarnessError, closing_message, limit, new_id
from .hub import Hub, TurnState, add_usage, zero_usage
from .identity import Identity
from .store import team_wire

log = logging.getLogger("web_harness.turns")

DAY_S = 86_400.0
MINUTE_S = 60.0
STOP_GRACE_S = 5.0
CLOSE_RETRY_S = 1.0  # a turn whose end the store refused: the first retry, then twice as long each time
CLOSE_RETRY_MAX_S = 60.0
STOP_REASON = "stopped by the user"
FAILED_REASON = "internal error"
SWARM_MODE = "swarm"  # the mode of a turn that was sent with a team; never a conversation's mode
TRACE_ID_BYTES = 16


class NoFiles:
    """The stand-in for the file store (`files.py`) while that module is absent: a conversation holds no
    file, so nothing can be attached and the manifest is empty."""

    port = None  # build_engine(files=None): the file tools are not offered

    async def resolve(self, user_id: str, cid: str, file_ids: list[str]) -> list[dict]:
        if file_ids:
            raise HarnessError("not_found", "not found")
        return []

    async def manifest(self, user_id: str, cid: str) -> list[dict]:
        return []

    async def turn_attachments(self, user_id: str, cid: str) -> dict[str, list[dict]]:
        return {}


class NoMetrics:
    """The stand-in for the metrics registry (`metrics.py`) while that module is absent: it counts nothing."""

    def inc(self, name: str, value: float = 1, **labels: str) -> None:
        return None

    def observe(self, name: str, seconds: float, **labels: str) -> None:
        return None

    def on_event(self, event: dict, state) -> None:
        return None

    def gauges(self, source) -> None:
        return None

    def render(self) -> str:
        return ""


def new_trace_id() -> str:
    """32 hex characters, random: derived from nothing, least of all from the user (9.13)."""
    return secrets.token_hex(TRACE_ID_BYTES)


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
    def __init__(self, *, store, hub: Hub, engine, settings, clock: Callable[[], float], files=None, metrics=None):
        self.store, self.hub, self.engine, self.settings, self.clock = store, hub, engine, settings, clock
        self.files = files if files is not None else NoFiles()
        self.metrics = metrics if metrics is not None else NoMetrics()
        self.approval_timeout_s: float = limit("APPROVAL_TIMEOUT_S")
        self.stop_grace_s: float = STOP_GRACE_S
        self.close_retry_s: float = CLOSE_RETRY_S
        self._running: dict[str, Running] = {}
        self._unclosed: dict[str, tuple[TurnState, str, str]] = {}  # ended in memory, open in the store
        self._closer: asyncio.Task | None = None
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
                      history: list[dict], spent: float, trace_id: str | None = None, swarm: dict | None = None,
                      teams: list[dict] | None = None, attachments: list[dict] | None = None,
                      files: list[dict] | None = None) -> dict:  # fmt: skip
        """The request of `run_turn` and `check_turn` (16.3). For a conversation's POST and PATCH the
        version 2 keys keep their defaults: no swarm, no teams, no attachments."""
        cap = float(self.settings.get("limits.user_daily_cost_usd"))
        ceiling = min(float(self.settings.get("limits.turn_cost_usd")), cap - spent)
        return {
            "turn_id": turn_id, "conversation_id": conversation.get("id"), "user_id": ident.user_id,
            "is_admin": ident.is_admin,
            "mode": SWARM_MODE if swarm is not None else conversation["mode"], "model": conversation["model"],
            "history": history, "text": text,
            "taint": list(conversation.get("taint") or []),
            "options": {"web": bool(conversation["options"]["web"]), "servers": list(conversation["options"]["servers"])},
            "cost_ceiling_usd": max(0.0, round(ceiling, 6)),
            "trace_id": trace_id, "swarm": swarm, "teams": list(teams or []),
            "attachments": list(attachments or []), "files": list(files or []),
        }  # fmt: skip

    # --- the user's own teams ------------------------------------------------------------------------
    async def user_teams(self, user_id: str) -> list[tuple[dict, dict | None]]:
        """The user's teams as (the spec the engine gets, named `my.<name>`; its catalogue entry). The
        entry is None for a team the validator no longer accepts: the index changed under it (9.11)."""
        describe = getattr(self.engine, "describe_team", None)
        out: list[tuple[dict, dict | None]] = []
        for team in await self.store.a.list_teams(user_id):
            spec = team_wire(team)
            entry: dict | None = None
            if describe is not None:
                try:
                    entry = {**describe(dict(spec)), "name": spec["name"], "origin": "user"}
                except HarnessError:
                    entry = None
            out.append((spec, entry))
        return out

    # --- holds ---------------------------------------------------------------------------------------
    async def follow_holds(self) -> None:
        """The setting `routing.holds` follows the engine (9.10): a hold that released itself with the
        first answer of its model is taken out, so that a restart does not switch the model off again.
        Called when a model has answered, when a turn ends, when an admin looks, and at shutdown."""
        routing = getattr(self.engine, "routing", None)
        release = getattr(self.settings, "release_holds", None)
        if routing is None or release is None:  # an engine of version 1 has no breaker and no holds
            return
        try:
            await release(routing)
        except Exception as exc:  # noqa: BLE001 - a turn never fails on this; the next call tries again
            log.error("following the engine's holds raised %s", type(exc).__name__)

    # --- start ---------------------------------------------------------------------------------------
    @property
    def start_lock(self) -> asyncio.Lock:
        """Held while a turn starts. A route that changes what a turn starts from (the mode, model or
        options of a conversation) holds it around its own check and write, so that neither side acts on
        a row the other is about to change."""
        return self._start_lock

    async def start(self, ident: Identity, cid: str, text: str, client_id: str, *,
                    attachments: list[str] | None = None, swarm: dict | None = None) -> str:  # fmt: skip
        """Start a turn, or return the turn this client_id already started. Raises HarnessError.

        The conversation is read here, under the lock: its mode, model, options and taint are those of
        this moment, not of the moment the route looked it up (the request body arrives after that, and a
        turn may have ended or a PATCH landed in between). The same holds for what version 2 adds: the
        attachments are resolved, the manifest and the user's teams are read and the trace id is made
        under this lock, which the file routes take as well (7.7).
        """
        try:
            turn_id, mode = await self._start(ident, cid, text, client_id, attachments or [], swarm)
        except HarnessError as exc:
            self.metrics.inc("turn_refusals_total", code=exc.code)
            raise
        if mode is not None:
            self.metrics.inc("turns_started_total", mode=mode)
        return turn_id

    async def _start(self, ident: Identity, cid: str, text: str, client_id: str, attachments: list[str],
                     swarm: dict | None) -> tuple[str, str | None]:  # fmt: skip
        """(the turn id, the mode of the turn that was started or None for an earlier turn)."""
        async with self._start_lock:
            conversation = await self.store.a.get_conversation(ident.user_id, cid)
            if conversation is None:
                raise HarnessError("not_found", "not found")
            earlier = await self.store.a.find_turn(ident.user_id, cid, client_id)
            if earlier is not None:
                return earlier["id"], None
            # ownership before anything else an id could reveal: a foreign or unknown file id is 404
            attached = await self.files.resolve(ident.user_id, cid, list(attachments))
            if self._closing:
                raise HarnessError("too_many_turns", "the server is shutting down")
            if self.active_turn(cid) is not None:
                raise HarnessError("turn_running", "this conversation already has a running turn")
            await self.settle(ident.user_id)  # before the history and the day's cost are read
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
            trace_id = new_trace_id()
            history = await self.store.a.history(cid)
            manifest = await self.files.manifest(ident.user_id, cid)
            teams = [spec for spec, entry in await self.user_teams(ident.user_id) if entry is not None]
            request = self.build_request(
                ident, conversation, turn_id=turn_id, text=text, history=history, spent=spent, trace_id=trace_id,
                swarm=swarm, teams=teams, attachments=attached, files=manifest,
            )  # fmt: skip
            self.engine.check_turn(request)  # EngineRefusal
            mode = request["mode"]
            await self.store.a.insert_turn(
                turn_id=turn_id, cid=cid, user_id=ident.user_id, client_id=client_id,
                mode=mode, model=conversation["model"], text=text, now=now, trace_id=trace_id, swarm=swarm,
            )  # fmt: skip
            state = self.hub.open(turn_id, cid, ident.user_id, request["taint"], mode, trace_id)
            running = Running(state, Control(self, state))
            self._running[turn_id] = running
            running.task = asyncio.create_task(self._run(running, request), name=f"turn-{turn_id}")
            log.info("turn started turn=%s mode=%s", turn_id, mode)
            return turn_id, mode

    async def _run(self, running: Running, request: dict) -> None:
        state = running.state

        async def emit(event: dict) -> None:
            await self.hub.emit(state, event)
            if event.get("type") == "turn.completed":
                self._running.pop(state.turn_id, None)
            elif event.get("type") == "message.completed" and event.get("model"):
                await self.follow_holds()  # a model answered: that is what releases a `probe` hold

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
            if not self._closing:  # at shutdown once, after every task (`shutdown`)
                await self.follow_holds()

    # --- turns the store could not close ----------------------------------------------------------------
    async def settle(self, user_id: str | None = None) -> None:
        """Close in the store the turns (of one user) that ended in memory while the store refused their
        closing events, so that the two agree. Raises what the store raises; the turn is then kept for
        the next try. Whoever acts on "no turn runs" calls it under the start lock: a start, a file write."""
        for turn_id, (state, status, reason) in list(self._unclosed.items()):
            if user_id is None or state.user_id == user_id:
                await self.store.a.close_turn(turn_id, status, reason, state.ended_at)
                self._unclosed.pop(turn_id, None)
                log.info("turn closed in the store at a later try turn=%s", turn_id)

    async def _keep_closing(self) -> None:
        delay = self.close_retry_s
        while self._unclosed:
            await asyncio.sleep(delay)
            delay = min(delay * 2, CLOSE_RETRY_MAX_S)
            try:
                await self.settle()
            except Exception as exc:  # noqa: BLE001 - the store still refuses: again later
                log.error("closing a turn in the store failed again: %s", type(exc).__name__)

    async def _force_close(self, state: TurnState, status: str, reason: str) -> None:
        """End a turn the engine left open, in the order of sections 8.2 and 8.3: what is open inside the
        workers first (their tool calls, then the runs), then every swarm that is still open (after the
        `run.completed` of each member it started), then the root run's tool calls, the closing message,
        the root run and the turn."""
        if state.done:
            return

        def tool_closed(tool_call_id: str, run_id: str) -> dict:
            return {
                "type": "tool.completed", "run_id": run_id, "tool_call_id": tool_call_id, "status": "cancelled",
                "preview": "", "result_chars": 0, "truncated": False, "data_class": None, "duration_ms": 0,
                "error": None, "child_run_id": None, "private": {"result": ""},
            }  # fmt: skip

        def run_closed(run_id: str) -> dict:
            return {
                "type": "run.completed", "run_id": run_id, "status": status, "reason": reason,
                "steps": state.run_steps.get(run_id, 0), "usage": dict(state.run_usage.get(run_id) or zero_usage()),
                "cost_usd": state.run_cost.get(run_id, 0.0),
                "model_answered": state.run_answered.get(run_id), "fallback": run_id in state.run_fallback,
            }  # fmt: skip

        now = self.clock()
        workers = [run_id for run_id in state.open_runs if state.run_roles.get(run_id) != "root"]
        roots = [run_id for run_id in state.open_runs if state.run_roles.get(run_id) == "root"]
        events: list[dict] = []
        events += [tool_closed(k, r) for k, r in list(state.open_tools.items()) if state.run_roles.get(r) != "root"]
        events += [run_closed(run_id) for run_id in reversed(workers)]
        for swarm_id, swarm in list(state.open_swarms.items()):
            usage, spent = zero_usage(), 0.0
            for run_id in swarm["runs"]:
                add_usage(usage, state.run_usage.get(run_id))
                spent += state.run_cost.get(run_id, 0.0)
            began = swarm["started"] if swarm["started"] is not None else now
            events.append({
                "type": "swarm.completed", "swarm_id": swarm_id, "run_id": swarm["run_id"],
                "status": status if status in ("cancelled", "failed") else "failed",
                "stop_reason": "cancelled" if status == "cancelled" else None, "rounds": swarm["round"],
                "runs": len(swarm["runs"]), "verdict": None, "tally": None, "usage": usage, "cost_usd": spent,
                "duration_ms": max(0, int((now - began) * 1000)),
            })  # fmt: skip
        events += [tool_closed(k, r) for k, r in list(state.open_tools.items()) if state.run_roles.get(r) == "root"]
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
        events += [run_closed(run_id) for run_id in reversed(roots)]
        events.append({
            "type": "turn.completed", "status": status, "reason": reason, "usage": total, "cost_usd": cost,
            "cost_known": state.cost_known, "fallback": bool(state.run_fallback),
            "duration_ms": max(0, int((now - state.started) * 1000)), "taint": list(state.taint),
        })  # fmt: skip
        refused = False
        for event in events:
            try:
                await self.hub.emit(state, event)
            except Exception as exc:  # noqa: BLE001 - keep closing; the last event matters most
                refused = True
                log.error("turn %s: closing event %s failed: %s", state.turn_id, event["type"], type(exc).__name__)
        if not state.done:  # the store refused even turn.completed: end the stream in memory
            state.done, state.ended_at = True, self.clock()
            state.changed.set()
        if refused:  # noted before the turn leaves `_running`: nobody finds it neither running nor unclosed
            self._unclosed[state.turn_id] = (state, status, reason)
            if self._closer is None or self._closer.done():
                self._closer = asyncio.create_task(self._keep_closing(), name="turn-closer")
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
        if self._closer is not None:  # what is still unclosed is marked interrupted at the next start
            self._closer.cancel()
            await asyncio.wait({self._closer})
        await self.follow_holds()  # before the store closes: what the breaker released is not kept
