"""The turn journal (section 9.13, table `turn_events`): every event of a turn except the two delta
types, without its text.

The journal does not open the database. It registers one effect for every non-delta event, which runs in
the transaction of the event's durable effect and stores the seq and ts the hub gave the event and the
body `contracts.journal_body(event, offered)`: the keys the allow-list names for the type, reduced. So
the journal holds ids, enumerations, numbers, model ids and the names of offered tools, and no prompt,
no argument, no result and no name a model chose. `offered` is what this module remembers of each run's
`run.tools`. A second effect deletes a conversation's rows in the transaction that deletes it.

At most JOURNAL_EVENTS_PER_TURN rows are kept per turn; beyond that only the closing events are written.
The trace says `complete: false` when an event was left out, and not when the only rows beyond the cap
are the turn's own closing events: the closing rows written after a left-out event carry the mark
ROWS_DROPPED_KEY in their stored body, which the trace takes off again. Rows older than
`retention.journal_days` are deleted by `prune`; a turn that lost its first rows, or all of them, that way
is not complete either.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Callable

from .contracts import DELTA_TYPES, journal_body, limit

log = logging.getLogger("web_harness.journal")

ANY_EVENT = "*"
DAY_S = 86_400.0
ALWAYS_WRITTEN = ("run.completed", "swarm.completed", "turn.completed")  # also beyond the row cap
TURNS_TRACKED_MAX = 64  # turns whose offered tool names are remembered
DROPPED_METRIC = "journal_rows_dropped_total"
ROWS_DROPPED_KEY = "_rows_dropped"  # in the stored body of a closing row: an event before it was left out; never on the wire
RETENTION_SETTING = "retention.journal_days"


class Journal:
    def __init__(self, store, *, settings, clock: Callable[[], float], metrics=None):
        self._store = store
        self._settings = settings
        self._clock = clock
        self._metrics = metrics
        self.cap = int(limit("JOURNAL_EVENTS_PER_TURN"))
        self._lock = threading.Lock()
        self._offered: dict[str, dict[str, frozenset[str]]] = {}  # turn_id -> run_id -> the names of its run.tools
        self._dropped: dict[str, None] = {}  # the turns in flight of which an event was left out, oldest first
        store.on_event(ANY_EVENT, self._write)
        store.on_delete_conversation(self._delete_conversation)

    # --- the effects (inside the store's transaction) ------------------------------------------------
    def _remember(self, event: dict, turn_id: str) -> frozenset[str]:
        """The offered tool names of the event's run; `run.tools` sets them, `turn.completed` forgets the turn."""
        kind = event.get("type")
        run_id = event.get("run_id") if isinstance(event.get("run_id"), str) else ""
        with self._lock:
            if kind == "turn.completed":
                self._offered.pop(turn_id, None)
                return frozenset()
            runs = self._offered.get(turn_id)
            if kind == "run.tools":
                if runs is None:
                    while len(self._offered) >= TURNS_TRACKED_MAX:
                        del self._offered[next(iter(self._offered))]
                    runs = self._offered[turn_id] = {}
                names = event.get("offered")
                runs[run_id] = frozenset(n for n in names if isinstance(n, str)) if isinstance(names, list) else frozenset()
            return (runs or {}).get(run_id, frozenset())

    def _write(self, db, event: dict, *, seq: int, turn_id: str, cid: str, user_id: str, ts: float) -> None:
        kind = event.get("type")
        if not isinstance(kind, str) or kind in DELTA_TYPES:
            return
        offered = self._remember(event, turn_id)
        if kind not in ALWAYS_WRITTEN:
            held = db.execute("SELECT COUNT(*) FROM turn_events WHERE turn_id = ?", (turn_id,)).fetchone()[0]
            if held >= self.cap:
                with self._lock:
                    while turn_id not in self._dropped and len(self._dropped) >= TURNS_TRACKED_MAX:
                        del self._dropped[next(iter(self._dropped))]
                    self._dropped[turn_id] = None
                if self._metrics is not None:
                    self._metrics.inc(DROPPED_METRIC)
                return
        with self._lock:
            marked = turn_id in self._dropped
            if kind == "turn.completed":
                self._dropped.pop(turn_id, None)
        try:
            body = journal_body(event, offered)
        except Exception as exc:  # noqa: BLE001 - an event the reducer cannot read is journalled without a body
            log.error("reducing an event of type %s for the journal raised %s", kind, type(exc).__name__)
            body = {}
        if marked:
            body = {**body, ROWS_DROPPED_KEY: True}
        db.execute(
            "INSERT INTO turn_events (turn_id, seq, ts, user_id, conversation_id, type, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (turn_id, int(seq), float(ts), user_id, cid, kind, json.dumps(body, ensure_ascii=False, separators=(",", ":"))),
        )

    @staticmethod
    def _delete_conversation(db, conversation_id: str, now: float) -> None:
        db.execute("DELETE FROM turn_events WHERE conversation_id = ?", (conversation_id,))

    # --- reading -------------------------------------------------------------------------------------
    def _trace(self, user_id: str, turn_id: str) -> dict | None:
        with self._store.tx() as db:
            turn = db.execute(
                "SELECT t.id, t.trace_id, t.status FROM turns t JOIN conversations c ON c.id = t.conversation_id "
                "WHERE t.id = ? AND t.user_id = ? AND c.user_id = ? AND c.deleted IS NULL",
                (turn_id, user_id, user_id),
            ).fetchone()
            if turn is None:
                return None
            rows = db.execute(
                "SELECT seq, ts, type, body FROM turn_events WHERE turn_id = ? AND user_id = ? ORDER BY seq",
                (turn_id, user_id),
            ).fetchall()
            goals = {
                row["id"]: row["goal"]
                for row in db.execute("SELECT id, goal FROM runs WHERE turn_id = ? AND user_id = ?", (turn_id, user_id))
            }
        events: list[dict] = []
        dropped = False
        for row in rows:
            try:
                body = json.loads(row["body"])
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            dropped = bool(body.pop(ROWS_DROPPED_KEY, False)) or dropped
            event: dict[str, Any] = {**body, "seq": row["seq"], "ts": row["ts"], "turn_id": turn_id, "type": row["type"]}
            if row["type"] == "run.started":
                # for the owner's convenience: the goal is the owner's own text, kept in `runs`, not in the journal
                event["goal"] = goals.get(body.get("run_id"))
            events.append(event)
        # Rows up to the cap are written in order and beyond it only the closing events, which carry the
        # mark when an event before them was left out. A turn that reached the cap and never closed (a
        # restart) has no row that could carry it, and is not called complete.
        closed = bool(rows) and rows[-1]["type"] == "turn.completed"
        # Retention deletes row by row, so a turn that straddles the cut-off keeps only its tail: a journal
        # whose first row is not the turn's first event (seq 1, which is never a delta: `turn.started`, or
        # the `turn.completed` of a turn the core closed before the engine said anything) lacks its head.
        headless = bool(rows) and rows[0]["seq"] != 1
        # And one that retention emptied lacks everything: a turn of version 2 (it has a trace id) that
        # ended had rows. A turn of version 1 never had a journal, and a running turn may not have one yet.
        emptied = not rows and turn["trace_id"] is not None and turn["status"] != "running"
        complete = not dropped and not headless and not emptied and (len(rows) < self.cap or closed)
        return {"turn_id": turn_id, "trace_id": turn["trace_id"], "complete": complete, "events": events}

    async def trace(self, user_id: str, turn_id: str) -> dict | None:
        """The body of `GET /api/v1/turns/{tid}/trace`: the journal of the turn in wire form, with `goal`
        back on each `run.started`. None when the turn is not this user's (or its conversation is deleted)."""
        return await asyncio.to_thread(self._trace, user_id, turn_id)

    # --- retention -----------------------------------------------------------------------------------
    def _prune(self) -> int:
        default = limit("JOURNAL_DAYS")
        try:
            days = float(self._settings.get(RETENTION_SETTING))
        except (KeyError, TypeError, ValueError):
            days = default
        if not days >= 1:
            days = 1.0
        before = self._clock() - days * DAY_S
        with self._store.tx() as db:
            removed = db.execute("DELETE FROM turn_events WHERE ts < ?", (before,)).rowcount
        return int(removed)

    async def prune(self) -> int:
        """Delete the rows older than `retention.journal_days`. Returns how many went."""
        removed = await asyncio.to_thread(self._prune)
        if removed:
            log.info("journal: %d row(s) past retention removed", removed)
        return removed
