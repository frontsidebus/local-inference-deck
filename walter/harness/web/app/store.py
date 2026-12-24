"""The SQLite store (section 6.2): one connection, one lock, called from async code through a thread.

Every method is synchronous and takes the lock itself. `store.a.<method>(...)` is the same call run with
`asyncio.to_thread`. Every query on a user's rows filters on `user_id`.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .contracts import USAGE_KEYS, closing_message, limit, new_id

SCHEMA_FILE = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 1
DB_NAME = "harness.db"
SALT_NAME = "user-salt"
DEFAULT_TITLE = "New chat"
TITLE_CHARS = 60
DEFAULT_OPTIONS = {"web": True, "servers": []}
RESTART_REASON = "interrupted by a restart"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _load(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def usage_of(value: Any) -> dict[str, int]:
    data = value if isinstance(value, dict) else _load(value, {}) or {}
    return {k: int(data.get(k) or 0) for k in USAGE_KEYS}


def title_from(text: str) -> str:
    return " ".join(text.split())[:TITLE_CHARS].strip()


def read_user_salt(state_dir: Path) -> str:
    """The salt of the gateway pseudonym: 32 random bytes as hex, created once, mode 0600."""
    path = state_dir / SALT_NAME
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        salt = path.read_text(encoding="utf-8").strip()
        if len(salt) < 32:
            raise SystemExit(f"{path} is too short; remove it to create a new salt") from None
        return salt
    salt = secrets.token_hex(32)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(salt + "\n")
    return salt


class _Async:
    def __init__(self, store: "Store"):
        self._store = store

    def __getattr__(self, name: str):
        method = getattr(self._store, name)

        def call(*args: Any, **kwargs: Any):
            return asyncio.to_thread(method, *args, **kwargs)

        return call


class Store:
    def __init__(self, state_dir: Path):
        state_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        self.path = state_dir / DB_NAME
        self._lock = threading.RLock()
        old_mask = os.umask(0o077)
        try:
            self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        finally:
            os.umask(old_mask)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA synchronous=NORMAL")
        if self._db.execute("PRAGMA user_version").fetchone()[0] == 0:
            self._db.executescript("BEGIN;\n" + SCHEMA_FILE.read_text(encoding="utf-8") + "\nCOMMIT;")
            self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.a = _Async(self)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # --- start-up ------------------------------------------------------------------------------------
    def recover(self, now: float) -> int:
        """Close what a previous process left running (section 6.2). Returns the number of turns."""
        with self._tx() as db:
            turns = db.execute("SELECT id, conversation_id, user_id FROM turns WHERE status = 'running'").fetchall()
            for turn in turns:
                tid = turn["id"]
                # What the turn spent before the process stopped is in its messages: every finished model
                # call wrote one. The turn and its open runs get those sums, so the daily cap counts them.
                # The cost is marked as not fully known: the call that was open when it stopped is in none.
                spent: dict[str, tuple[dict[str, int], float]] = {}
                for row in db.execute(
                    "SELECT run_id, usage, cost_usd FROM messages "
                    "WHERE turn_id = ? AND role = 'assistant' AND synthetic = 0",
                    (tid,),
                ):
                    usage, cost = spent.get(row["run_id"]) or (usage_of({}), 0.0)
                    for key, value in usage_of(row["usage"]).items():
                        usage[key] += value
                    spent[row["run_id"]] = (usage, cost + float(row["cost_usd"] or 0.0))
                total = usage_of({})
                for usage, _ in spent.values():
                    for key, value in usage.items():
                        total[key] += value
                db.execute(
                    "UPDATE turns SET status = 'interrupted', reason = ?, ended = ?, usage = ?, cost_usd = ?, "
                    "cost_known = 0 WHERE id = ?",
                    (RESTART_REASON, now, _dump(total), sum(cost for _, cost in spent.values()), tid),
                )
                open_runs = db.execute("SELECT id FROM runs WHERE turn_id = ? AND status = 'running'", (tid,)).fetchall()
                for run in open_runs:
                    usage, cost = spent.get(run["id"]) or (usage_of({}), 0.0)
                    db.execute(
                        "UPDATE runs SET status = 'interrupted', reason = ?, ended = ?, usage = ?, cost_usd = ? "
                        "WHERE id = ?",
                        (RESTART_REASON, now, _dump(usage), cost, run["id"]),
                    )
                db.execute(
                    "UPDATE tool_calls SET status = 'cancelled', ended = ? WHERE turn_id = ? AND status = 'running'",
                    (now, tid),
                )
                user = db.execute(
                    "SELECT run_id FROM messages WHERE turn_id = ? AND role = 'user' ORDER BY seq LIMIT 1", (tid,)
                ).fetchone()
                closed = db.execute(
                    "SELECT 1 FROM messages WHERE turn_id = ? AND role = 'assistant' AND replay = 1 LIMIT 1", (tid,)
                ).fetchone()
                if user is None or closed is not None:
                    continue
                root = db.execute(
                    "SELECT id FROM runs WHERE turn_id = ? AND role = 'root' ORDER BY started, rowid LIMIT 1", (tid,)
                ).fetchone()
                self._insert_message(
                    db,
                    conversation_id=turn["conversation_id"], turn_id=tid, user_id=turn["user_id"],
                    run_id=root["id"] if root else user["run_id"], message_id=new_id("message"),
                    role="assistant", text=closing_message(RESTART_REASON)["content"], reasoning="",
                    model=None, fallback_from=None, replay=True, synthetic=True, finish_reason=None,
                    usage=usage_of({}), cost_usd=None, ts=now,
                )  # fmt: skip
                db.execute("UPDATE conversations SET updated = ? WHERE id = ?", (now, turn["conversation_id"]))
            return len(turns)

    # --- users ---------------------------------------------------------------------------------------
    def upsert_user(self, user_id: str, email: str | None, display: str, now: float) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO users (user_id, email, display, first_seen, last_seen) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET email = excluded.email, display = excluded.display, "
                "last_seen = excluded.last_seen",
                (user_id, email, display, now, now),
            )

    def get_user(self, user_id: str) -> dict | None:
        row = self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return dict(row) if row else None

    # --- conversations -------------------------------------------------------------------------------
    @staticmethod
    def _conversation(row: sqlite3.Row) -> dict:
        options = _load(row["options"], {}) or {}
        return {
            "id": row["id"], "title": row["title"], "mode": row["mode"], "model": row["model"],
            "options": {"web": bool(options.get("web", True)), "servers": list(options.get("servers") or [])},
            "taint": sorted(_load(row["taint"], []) or []),
            "created": row["created"], "updated": row["updated"],
        }  # fmt: skip

    def create_conversation(self, user_id: str, *, mode: str, model: str, title: str | None, options: dict, now: float) -> dict:
        cid = new_id("conversation")
        with self._tx() as db:
            db.execute(
                "INSERT INTO conversations (id, user_id, title, mode, model, options, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, user_id, title or DEFAULT_TITLE, mode, model, _dump(options), now, now),
            )
        return self.get_conversation(user_id, cid)  # type: ignore[return-value]

    def get_conversation(self, user_id: str, cid: str) -> dict | None:
        row = self._one(
            "SELECT * FROM conversations WHERE id = ? AND user_id = ? AND deleted IS NULL", (cid, user_id)
        )
        return self._conversation(row) if row else None

    def list_conversations(self, user_id: str, limit_: int, before: float | None) -> tuple[list[dict], bool]:
        sql = "SELECT id, title, mode, model, updated FROM conversations WHERE user_id = ? AND deleted IS NULL"
        args: list[Any] = [user_id]
        if before is not None:
            sql += " AND updated < ?"
            args.append(before)
        rows = self._all(sql + " ORDER BY updated DESC, rowid DESC LIMIT ?", (*args, limit_ + 1))
        return [dict(r) for r in rows[:limit_]], len(rows) > limit_

    def update_conversation(self, user_id: str, cid: str, fields: dict, now: float) -> dict | None:
        allowed = {"title", "mode", "model", "options"}
        sets, args = ["updated = ?"], [now]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(key)
            sets.append(f"{key} = ?")
            args.append(_dump(value) if key == "options" else value)
        with self._tx() as db:
            db.execute(
                f"UPDATE conversations SET {', '.join(sets)} WHERE id = ? AND user_id = ? AND deleted IS NULL",
                (*args, cid, user_id),
            )
        return self.get_conversation(user_id, cid)

    def delete_conversation(self, user_id: str, cid: str, now: float) -> bool:
        with self._tx() as db:
            cur = db.execute(
                "UPDATE conversations SET deleted = ?, updated = ? WHERE id = ? AND user_id = ? AND deleted IS NULL",
                (now, now, cid, user_id),
            )
            return cur.rowcount > 0

    def history(self, cid: str) -> list[dict]:
        """The history of the next turn: the replayed messages, as text."""
        rows = self._all(
            "SELECT role, text FROM messages WHERE conversation_id = ? AND replay = 1 ORDER BY seq", (cid,)
        )
        return [{"role": r["role"], "content": r["text"]} for r in rows]

    # --- turns ---------------------------------------------------------------------------------------
    @staticmethod
    def _turn(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"], "conversation_id": row["conversation_id"], "status": row["status"],
            "reason": row["reason"], "usage": usage_of(row["usage"]), "cost_usd": row["cost_usd"],
            "cost_known": bool(row["cost_known"]), "fallback": bool(row["fallback"]),
            "started": row["started"], "ended": row["ended"],
        }  # fmt: skip

    def find_turn(self, user_id: str, cid: str, client_id: str) -> dict | None:
        row = self._one(
            "SELECT * FROM turns WHERE conversation_id = ? AND client_id = ? AND user_id = ?",
            (cid, client_id, user_id),
        )
        return self._turn(row) if row else None

    def insert_turn(self, *, turn_id: str, cid: str, user_id: str, client_id: str, mode: str, model: str,
                    text: str, now: float) -> None:  # fmt: skip
        with self._tx() as db:
            first = db.execute("SELECT 1 FROM turns WHERE conversation_id = ? LIMIT 1", (cid,)).fetchone() is None
            db.execute(
                "INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started) "
                "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                (turn_id, cid, user_id, client_id, mode, model, now),
            )
            title = title_from(text)
            if first and title:
                db.execute(
                    "UPDATE conversations SET title = ? WHERE id = ? AND title = ?", (title, cid, DEFAULT_TITLE)
                )
            db.execute("UPDATE conversations SET updated = ? WHERE id = ?", (now, cid))

    def get_turn(self, user_id: str, tid: str) -> dict | None:
        """A turn of this user in a conversation that was not deleted."""
        row = self._one(
            "SELECT t.* FROM turns t JOIN conversations c ON c.id = t.conversation_id "
            "WHERE t.id = ? AND t.user_id = ? AND c.user_id = ? AND c.deleted IS NULL",
            (tid, user_id, user_id),
        )
        return self._turn(row) if row else None

    def turns_started_since(self, user_id: str, since: float) -> int:
        row = self._one("SELECT COUNT(*) FROM turns WHERE user_id = ? AND started > ?", (user_id, since))
        return int(row[0]) if row else 0

    def cost_since(self, user_id: str, since: float) -> float:
        row = self._one(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM turns WHERE user_id = ? AND started > ?", (user_id, since)
        )
        return float(row[0]) if row else 0.0

    def conversation_turns(self, user_id: str, cid: str, active: str | None = None) -> list[dict]:
        """The Turn objects of section 7.4, oldest first. The active turn has no user message and no runs."""
        with self._lock:
            turns = self._db.execute(
                "SELECT * FROM turns WHERE conversation_id = ? AND user_id = ? ORDER BY started, rowid",
                (cid, user_id),
            ).fetchall()
            runs = self._db.execute(
                "SELECT r.* FROM runs r JOIN turns t ON t.id = r.turn_id "
                "WHERE t.conversation_id = ? AND r.user_id = ? ORDER BY r.started, r.rowid",
                (cid, user_id),
            ).fetchall()
            messages = self._db.execute(
                "SELECT * FROM messages WHERE conversation_id = ? AND user_id = ? ORDER BY seq", (cid, user_id)
            ).fetchall()
            tools = self._db.execute(
                "SELECT * FROM tool_calls WHERE conversation_id = ? AND user_id = ? ORDER BY seq", (cid, user_id)
            ).fetchall()
        items: dict[str, list[tuple[int, dict]]] = {}
        users: dict[str, dict] = {}
        for m in messages:
            if m["role"] == "user":
                users.setdefault(m["turn_id"], {"id": m["id"], "text": m["text"]})
                continue
            items.setdefault(m["run_id"], []).append((m["seq"], {
                "kind": "message", "id": m["id"], "text": m["text"], "reasoning": m["reasoning"],
                "model": m["model"], "fallback_from": m["fallback_from"], "synthetic": bool(m["synthetic"]),
                "finish_reason": m["finish_reason"], "usage": usage_of(m["usage"]), "cost_usd": m["cost_usd"],
            }))  # fmt: skip
        for k in tools:
            items.setdefault(k["run_id"], []).append((k["seq"], self._tool_item(k, full=False)))
        by_turn: dict[str, list[dict]] = {}
        for r in runs:
            by_turn.setdefault(r["turn_id"], []).append({
                "id": r["id"], "parent_run_id": r["parent_run_id"], "role": r["role"],
                "task_type": r["task_type"], "goal": r["goal"], "delegate_call_id": r["delegate_call_id"],
                "model_requested": r["model_requested"], "model_answered": r["model_answered"],
                "fallback": bool(r["fallback"]), "status": r["status"], "reason": r["reason"],
                "steps": r["steps"], "usage": usage_of(r["usage"]), "cost_usd": r["cost_usd"],
                "items": [item for _seq, item in sorted(items.get(r["id"], []), key=lambda pair: pair[0])],
            })  # fmt: skip
        out = []
        for t in turns:
            live = t["id"] == active
            out.append({
                "id": t["id"], "status": "running" if live else t["status"], "reason": t["reason"],
                "mode": t["mode"], "model": t["model"], "usage": usage_of(t["usage"]),
                "cost_usd": t["cost_usd"], "cost_known": bool(t["cost_known"]), "fallback": bool(t["fallback"]),
                "started": t["started"], "ended": t["ended"],
                "user": None if live else users.get(t["id"]),
                "runs": [] if live else by_turn.get(t["id"], []),
            })  # fmt: skip
        return out

    @staticmethod
    def _tool_item(k: sqlite3.Row, *, full: bool) -> dict:
        result = k["result"] or ""
        item = {
            "kind": "tool", "id": k["id"], "call_id": k["call_id"], "name": k["name"], "server": k["server"],
            "arguments": k["arguments"], "decision": k["decision"], "status": k["status"],
            "preview": result[: int(limit("TOOL_PREVIEW_CHARS"))],
            "result_chars": k["result_chars"] or 0, "truncated": bool(k["truncated"]),
            "data_class": k["data_class"], "error": _load(k["error"]), "approval": _load(k["approval"]),
            "child_run_id": k["child_run_id"], "duration_ms": k["duration_ms"] or 0,
        }  # fmt: skip
        if full:
            del item["preview"]
            item["result"] = result
        return item

    def get_tool_call(self, user_id: str, kid: str) -> dict | None:
        row = self._one(
            "SELECT k.* FROM tool_calls k JOIN conversations c ON c.id = k.conversation_id "
            "WHERE k.id = ? AND k.user_id = ? AND c.user_id = ? AND c.deleted IS NULL",
            (kid, user_id, user_id),
        )
        return self._tool_item(row, full=True) if row else None

    # --- durable effects of events (section 8.1) -----------------------------------------------------
    @staticmethod
    def _next_seq(db: sqlite3.Connection, cid: str) -> int:
        row = db.execute("SELECT next_seq FROM conversations WHERE id = ?", (cid,)).fetchone()
        if row is None:
            raise KeyError(cid)
        db.execute("UPDATE conversations SET next_seq = next_seq + 1 WHERE id = ?", (cid,))
        return int(row[0])

    def _insert_message(self, db: sqlite3.Connection, *, conversation_id: str, turn_id: str, user_id: str,
                        run_id: str, message_id: str, role: str, text: str, reasoning: str, model: str | None,
                        fallback_from: str | None, replay: bool, synthetic: bool, finish_reason: str | None,
                        usage: dict, cost_usd: float | None, ts: float) -> None:  # fmt: skip
        seq = self._next_seq(db, conversation_id)
        db.execute(
            "INSERT INTO messages (id, conversation_id, turn_id, run_id, user_id, seq, role, model, fallback_from, "
            "text, reasoning, replay, synthetic, finish_reason, usage, cost_usd, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, conversation_id, turn_id, run_id, user_id, seq, role, model, fallback_from, text,
             reasoning, int(replay), int(synthetic), finish_reason, _dump(usage_of(usage)), cost_usd, ts),
        )  # fmt: skip

    def apply_event(self, event: dict, *, turn_id: str, conversation_id: str, user_id: str, ts: float) -> None:
        """Persist what the event's "durable effect" column says. Deltas and the rest have none."""
        kind = event["type"]
        handler = getattr(self, "_on_" + kind.replace(".", "_"), None)
        if handler is None:
            return
        with self._tx() as db:
            handler(db, event, turn_id=turn_id, cid=conversation_id, user_id=user_id, ts=ts)

    def _on_run_started(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "INSERT INTO runs (id, turn_id, user_id, parent_run_id, role, task_type, goal, delegate_call_id, "
            "model_requested, status, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
            (e["run_id"], turn_id, user_id, e["parent_run_id"], e["role"], e["task_type"], e["goal"],
             e["delegate_call_id"], e["model"], ts),
        )  # fmt: skip

    def _on_message_completed(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        self._insert_message(
            db, conversation_id=cid, turn_id=turn_id, user_id=user_id, run_id=e["run_id"],
            message_id=e["message_id"], role=e["role"], text=e["text"] or "", reasoning=e["reasoning"] or "",
            model=e["model"], fallback_from=e["fallback_from"], replay=bool(e["replay"]),
            synthetic=bool(e["synthetic"]), finish_reason=e["finish_reason"], usage=e["usage"] or {},
            cost_usd=e["cost_usd"], ts=ts,
        )  # fmt: skip

    def _on_tool_started(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        seq = self._next_seq(db, cid)
        db.execute(
            "INSERT INTO tool_calls (id, conversation_id, turn_id, run_id, user_id, seq, call_id, name, server, "
            "arguments, decision, status, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
            (e["tool_call_id"], cid, turn_id, e["run_id"], user_id, seq, e["call_id"], e["name"], e["server"],
             (e["arguments"] or "")[: int(limit("TOOL_ARGS_CHARS"))], e["decision"], ts),
        )  # fmt: skip

    def _on_approval_resolved(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE tool_calls SET approval = ? WHERE id = ? AND turn_id = ?",
            (_dump({"decision": e["decision"], "by": e["by"]}), e["tool_call_id"], turn_id),
        )

    def _on_tool_completed(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        private = e.get("private") or {}
        result = private.get("result")
        if not isinstance(result, str):
            result = e["preview"] or ""
        db.execute(
            "UPDATE tool_calls SET status = ?, result = ?, result_chars = ?, truncated = ?, data_class = ?, "
            "error = ?, child_run_id = ?, duration_ms = ?, ended = ? WHERE id = ? AND turn_id = ?",
            (e["status"], result, e["result_chars"], int(bool(e["truncated"])), e["data_class"],
             _dump(e["error"]) if e["error"] is not None else None, e["child_run_id"], e["duration_ms"], ts,
             e["tool_call_id"], turn_id),
        )  # fmt: skip

    @staticmethod
    def _grown_taint(db, cid: str, taint) -> str:
        """The conversation's stored taint joined with an event's. The taint only grows (11.2): whatever
        set a run started from, a write can add a class and never drops one."""
        row = db.execute("SELECT taint FROM conversations WHERE id = ?", (cid,)).fetchone()
        stored = _load(row["taint"], []) if row else []
        classes = {c for c in (stored if isinstance(stored, list) else []) if isinstance(c, str)}
        return _dump(sorted(classes | set(taint)))

    def _on_taint_changed(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        db.execute("UPDATE conversations SET taint = ? WHERE id = ?", (self._grown_taint(db, cid, e["taint"]), cid))

    def _on_run_completed(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE runs SET status = ?, reason = ?, steps = ?, usage = ?, cost_usd = ?, model_answered = ?, "
            "fallback = ?, ended = ? WHERE id = ? AND turn_id = ?",
            (e["status"], e["reason"], e["steps"], _dump(usage_of(e["usage"])), e["cost_usd"],
             e["model_answered"], int(bool(e["fallback"])), ts, e["run_id"], turn_id),
        )  # fmt: skip

    def _on_turn_completed(self, db, e, *, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE turns SET status = ?, reason = ?, usage = ?, cost_usd = ?, cost_known = ?, fallback = ?, "
            "ended = ? WHERE id = ?",
            (e["status"], e["reason"], _dump(usage_of(e["usage"])), e["cost_usd"], int(bool(e["cost_known"])),
             int(bool(e["fallback"])), ts, turn_id),
        )  # fmt: skip
        db.execute(
            "UPDATE conversations SET updated = ?, taint = ? WHERE id = ?",
            (ts, self._grown_taint(db, cid, e["taint"]), cid),
        )

    # --- settings and audit --------------------------------------------------------------------------
    def load_settings(self) -> dict[str, Any]:
        out = {}
        for row in self._all("SELECT key, value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except ValueError:
                continue
        return out

    def put_settings(self, changes: dict[str, tuple[Any, Any]], actor: str, now: float) -> None:
        """changes: key -> (old, new). Each change is one audit row, in the same transaction."""
        with self._tx() as db:
            for key, (old, new) in changes.items():
                db.execute(
                    "INSERT INTO settings (key, value, updated_by, updated) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, "
                    "updated = excluded.updated",
                    (key, _dump(new), actor, now),
                )
                db.execute(
                    "INSERT INTO audit (ts, actor, action, detail) VALUES (?, ?, 'settings.set', ?)",
                    (now, actor, _dump({"key": key, "old": old, "new": new})),
                )

    def audit(self, actor: str, action: str, detail: dict, now: float) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO audit (ts, actor, action, detail) VALUES (?, ?, ?, ?)",
                (now, str(actor)[:96], str(action)[:96], _dump(detail)),
            )

    def list_audit(self, limit_: int) -> list[dict]:
        rows = self._all("SELECT ts, actor, action, detail FROM audit ORDER BY id DESC LIMIT ?", (limit_,))
        return [
            {"ts": r["ts"], "actor": r["actor"], "action": r["action"], "detail": _load(r["detail"], {})} for r in rows
        ]
