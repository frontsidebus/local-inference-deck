"""The SQLite store (section 6.2): one connection, one lock, called from async code through a thread.

Every method is synchronous and takes the lock itself. `store.a.<method>(...)` is the same call run with
`asyncio.to_thread`. Every query on a user's rows filters on `user_id`.

Nobody else opens the database. The other files of the package (the file store, the journal) reach it
through the hooks of section 16.3: `tx()`, `rows()`, `on_event()` and `on_delete_conversation()`. The
schema version is `PRAGMA user_version`; the ladder of section 6.3 runs before anything is served.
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
from typing import Any, Callable, Iterator

from .contracts import DELTA_TYPES, USAGE_KEYS, USER_TEAM_PREFIX, HarnessError, closing_message, limit, new_id

PACKAGE_DIR = Path(__file__).parent
SCHEMA_FILE = PACKAGE_DIR / "schema.sql"
SCHEMA_VERSION = 2
MIGRATIONS = {1: "migrations/002_v2.sql"}  # from version -> the script that leads to version + 1
FILE_TOOLS = ("file_read", "file_search")  # the calls whose stored result holds file text (6.2)
ARTIFACT_KEYS = ("file_id", "name", "version")  # what a tool call keeps of the file it wrote (6.2, 7.4)
REMOVED_WITH_CONVERSATION = "[removed with the conversation]"
ANY_EVENT = "*"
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


def _json(value: Any) -> str | None:
    """A JSON column of version 2: NULL for a key the event did not carry."""
    return None if value is None else _dump(value)


def _class_list(value: Any) -> list[str] | None:
    """An event's class set as it is stored, sorted; None when the event carried none."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    return sorted({c for c in value if isinstance(c, str)})


def _classes(text: str | None) -> set[str]:
    stored = _load(text, [])
    return {c for c in (stored if isinstance(stored, list) else []) if isinstance(c, str)}


def team_wire(team: dict) -> dict:
    """A stored team as the engine gets it (16.3): named `my.<name>`, optional keys only when set."""
    out = {"name": USER_TEAM_PREFIX + team["name"], "description": team["description"], "pattern": team["pattern"],
           "members": [dict(m) for m in team["members"]]}  # fmt: skip
    for key in ("rounds", "quorum"):
        if team.get(key) is not None:
            out[key] = team[key]
    return out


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
        self._db.execute("PRAGMA secure_delete=ON")  # emptied file content is overwritten in the file (6.3)
        self._erasing = False  # the open transaction erases text (`erased`)
        self._log_dirty = True  # the write-ahead log may hold erased text: at the start, what a crash left
        self._effects: dict[str, list[Callable[..., None]]] = {}
        self._delete_effects: list[Callable[[sqlite3.Connection, str, float], None]] = []
        try:
            self._migrate()
            self._empty_log()
        except BaseException:
            self._db.close()
            raise
        self.a = _Async(self)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- schema versions (section 6.3) ---------------------------------------------------------------
    def schema_version(self) -> int:
        with self._lock:
            return int(self._db.execute("PRAGMA user_version").fetchone()[0])

    def _run_script(self, path: Path, version: int) -> None:
        """One step of the ladder: the script and the new version in one transaction. `PRAGMA
        user_version` is transactional, so a failure or a crash at any point leaves the file as it was."""
        try:
            script = path.read_text(encoding="utf-8")
        except OSError:
            raise SystemExit(f"{DB_NAME}: the schema script {path.name} cannot be read") from None
        try:
            self._db.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {int(version)};\nCOMMIT;")
        except sqlite3.Error as exc:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise SystemExit(f"{DB_NAME}: {path.name} failed: {exc}") from None

    def _migrate(self) -> None:
        found = self.schema_version()
        if found > SCHEMA_VERSION:
            raise SystemExit(f"{DB_NAME} has schema version {found}; this build reads up to {SCHEMA_VERSION}")
        if found == 0:
            self._run_script(SCHEMA_FILE, SCHEMA_VERSION)
            return
        while found < SCHEMA_VERSION:
            script = MIGRATIONS.get(found)
            if script is None:
                raise SystemExit(f"{DB_NAME} has schema version {found}; this build cannot migrate it")
            self._run_script(PACKAGE_DIR / script, found + 1)
            found += 1

    # --- the hooks of section 16.3 -------------------------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT under the store's lock; an exception rolls everything back."""
        with self._lock:
            self._erasing = False
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            self._log_dirty = self._log_dirty or self._erasing
            if self._log_dirty:
                self._empty_log()

    _tx = tx

    def erased(self) -> None:
        """Called inside `tx()` (or an effect) by whoever erases stored text: `secure_delete` overwrites the
        pages of the main file only, so after the commit the write-ahead log, which still holds the old
        ones, is emptied (6.3)."""
        self._erasing = True

    def _empty_log(self) -> None:
        """Checkpoint and truncate the write-ahead log. It never waits for another process that reads the
        database (the backup): then the log stays marked and every later transaction tries again."""
        with self._lock:
            wait_ms = int(self._db.execute("PRAGMA busy_timeout").fetchone()[0])
            self._db.execute("PRAGMA busy_timeout=0")
            try:
                busy = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                self._log_dirty = bool(busy)
            except sqlite3.Error:  # what was committed stays committed
                self._log_dirty = True
            finally:
                self._db.execute(f"PRAGMA busy_timeout={wait_ms}")

    def rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        """A read under the lock."""
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def on_event(self, kind: str, effect: Callable[..., None]) -> None:
        """Register `effect(db, event, *, seq, turn_id, cid, user_id, ts)` for an event type, or for "*"
        (every non-delta event). It runs inside the event's transaction, after the store's own effect."""
        self._effects.setdefault(kind, []).append(effect)

    def on_delete_conversation(self, effect: Callable[[sqlite3.Connection, str, float], None]) -> None:
        """Register `effect(db, conversation_id, now)`: it runs in the transaction that deletes a conversation."""
        self._delete_effects.append(effect)

    def running_turn(self, db: sqlite3.Connection, conversation_id: str) -> str | None:
        """The running turn of a conversation, for the 409 of section 7.7. Called inside `tx()`."""
        row = db.execute(
            "SELECT id FROM turns WHERE conversation_id = ? AND status = 'running' ORDER BY started LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return row["id"] if row else None

    def turn_classes(self, db: sqlite3.Connection, turn_id: str) -> list[str]:
        """The conversation's taint, the taint of every run of the turn and the data class of every tool
        call of the turn, joined ("save as file", 9.12). Rows, not memory: a hard cancel loses neither."""
        classes: set[str] = set()
        row = db.execute(
            "SELECT c.taint FROM turns t JOIN conversations c ON c.id = t.conversation_id WHERE t.id = ?", (turn_id,)
        ).fetchone()
        if row is not None:
            classes |= _classes(row["taint"])
        for run in db.execute("SELECT taint FROM runs WHERE turn_id = ?", (turn_id,)):
            classes |= _classes(run["taint"])
        for call in db.execute("SELECT DISTINCT data_class FROM tool_calls WHERE turn_id = ?", (turn_id,)):
            if isinstance(call["data_class"], str) and call["data_class"]:
                classes.add(call["data_class"])
        return sorted(classes)

    def scrub_tool_results(self, db: sqlite3.Connection, conversation_id: str, *, file_name: str | None, text: str) -> int:
        """Replace the stored result of the conversation's file tool calls by `text` (6.2): every
        `file_search` call, and every `file_read` call (with `file_name`: those that name it; a call
        whose arguments cannot be read counts as naming it). Returns the number of rows changed."""
        marks = ", ".join("?" for _ in FILE_TOOLS)
        changed = 0
        calls = db.execute(
            f"SELECT id, name, arguments FROM tool_calls WHERE conversation_id = ? AND name IN ({marks}) "
            "AND server IS NULL AND result IS NOT NULL",
            (conversation_id, *FILE_TOOLS),
        ).fetchall()
        for call in calls:
            if file_name is not None and call["name"] == "file_read":
                arguments = _load(call["arguments"])
                if isinstance(arguments, dict) and arguments.get("name") != file_name:
                    continue
            changed += db.execute("UPDATE tool_calls SET result = ? WHERE id = ?", (text, call["id"])).rowcount
        return changed

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    _all = rows

    # --- start-up ------------------------------------------------------------------------------------
    def recover(self, now: float) -> int:
        """Close what a previous process left running (section 6.2). Returns the number of turns."""
        with self._tx() as db:
            turns = db.execute("SELECT * FROM turns WHERE status = 'running'").fetchall()
            for turn in turns:
                self._close_turn(db, turn, "interrupted", RESTART_REASON, now)
            return len(turns)

    def close_turn(self, tid: str, status: str, reason: str, now: float) -> None:
        """Close a turn whose closing events the store refused, from its rows (6.2). What did get closed
        stays as it is, so calling it again changes nothing."""
        with self._tx() as db:
            turn = db.execute("SELECT * FROM turns WHERE id = ?", (tid,)).fetchone()
            if turn is not None:
                self._close_turn(db, turn, status, reason, now)

    def _close_turn(self, db: sqlite3.Connection, turn: sqlite3.Row, status: str, reason: str, now: float) -> None:
        """Close whatever is still open of one turn. The steps, the answering model and the fallback mark
        of an open run are in its row already: `step.started` and `model.info` wrote them."""
        tid, cid, user_id = turn["id"], turn["conversation_id"], turn["user_id"]
        # What the turn spent before it stopped is in its messages: every finished model call wrote one.
        # The turn and its open runs get those sums, so the daily cap counts them. The cost is marked as
        # not fully known: the call that was open when it stopped is in none.
        spent: dict[str, tuple[dict[str, int], float]] = {}
        for row in db.execute(
            "SELECT run_id, usage, cost_usd FROM messages WHERE turn_id = ? AND role = 'assistant' AND synthetic = 0",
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
            "UPDATE turns SET status = ?, reason = ?, ended = ?, usage = ?, cost_usd = ?, "
            "cost_known = 0, fallback = EXISTS (SELECT 1 FROM runs WHERE turn_id = ? AND fallback = 1) "
            "WHERE id = ? AND status = 'running'",
            (status, reason, now, _dump(total), sum(cost for _, cost in spent.values()), tid, tid),
        )
        for run in db.execute("SELECT id FROM runs WHERE turn_id = ? AND status = 'running'", (tid,)).fetchall():
            usage, cost = spent.get(run["id"]) or (usage_of({}), 0.0)
            db.execute(
                "UPDATE runs SET status = ?, reason = ?, ended = ?, usage = ?, cost_usd = ? WHERE id = ?",
                (status, reason, now, _dump(usage), cost, run["id"]),
            )
        db.execute(
            "UPDATE tool_calls SET status = 'cancelled', ended = ? WHERE turn_id = ? AND status = 'running'", (now, tid)
        )
        # A swarm, like a run: what its member runs say, which are stored beside it. The rows of the
        # members that had ended hold their own sums, those just closed the sums above.
        for swarm in db.execute("SELECT id FROM swarms WHERE turn_id = ? AND status = 'running'", (tid,)).fetchall():
            members = db.execute(
                "SELECT usage, cost_usd, round FROM runs WHERE turn_id = ? AND swarm_id = ?", (tid, swarm["id"])
            ).fetchall()
            usage, cost, rounds = usage_of({}), 0.0, 0
            for member in members:
                for key, value in usage_of(member["usage"]).items():
                    usage[key] += value
                cost += float(member["cost_usd"] or 0.0)
                rounds = max(rounds, int(member["round"] or 0))
            db.execute(
                "UPDATE swarms SET status = ?, stop_reason = ?, ended = ?, rounds = ?, runs = ?, usage = ?, "
                "cost_usd = ? WHERE id = ?",
                (status, "cancelled" if status == "cancelled" else None, now, rounds, len(members), _dump(usage), cost,
                 swarm["id"]),
            )  # fmt: skip
        root = db.execute(
            "SELECT id FROM runs WHERE turn_id = ? AND role = 'root' ORDER BY started, rowid LIMIT 1", (tid,)
        ).fetchone()
        user = db.execute(
            "SELECT run_id FROM messages WHERE turn_id = ? AND role = 'user' ORDER BY seq LIMIT 1", (tid,)
        ).fetchone()
        if user is None and turn["user_text"] is None:
            return  # a turn of version 1 that stopped before its user message
        run_id = root["id"] if root else user["run_id"] if user else new_id("run")
        if user is None:
            # Accepted, but the engine had not come to the user's message: it is stored now, in a root run
            # that is made when there is none, so that an accepted message is never lost.
            if root is None:
                db.execute(
                    "INSERT INTO runs (id, turn_id, user_id, role, model_requested, status, reason, cost_usd, started, "
                    "ended) VALUES (?, ?, ?, 'root', ?, ?, ?, 0, ?, ?)",
                    (run_id, tid, user_id, turn["model"], status, reason, turn["started"], now),
                )
            self._insert_message(
                db, conversation_id=cid, turn_id=tid, user_id=user_id, run_id=run_id, message_id=new_id("message"),
                role="user", text=turn["user_text"], reasoning="", model=None, fallback_from=None, replay=True,
                synthetic=False, finish_reason=None, usage={}, cost_usd=None, ts=turn["started"],
            )  # fmt: skip
        answered = db.execute(
            "SELECT 1 FROM messages WHERE turn_id = ? AND role = 'assistant' AND replay = 1 LIMIT 1", (tid,)
        ).fetchone()
        if answered is not None:
            return
        self._insert_message(
            db, conversation_id=cid, turn_id=tid, user_id=user_id, run_id=run_id, message_id=new_id("message"),
            role="assistant", text=closing_message(reason)["content"], reasoning="", model=None, fallback_from=None,
            replay=True, synthetic=True, finish_reason=None, usage={}, cost_usd=None, ts=now,
        )  # fmt: skip
        db.execute("UPDATE conversations SET updated = ? WHERE id = ?", (now, cid))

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
            if cur.rowcount == 0:
                return False
            # v2: in the same transaction the excerpts of its files in tool results go, the files lose their
            # content and the journal its rows (the effects of the file store and the journal)
            self.erased()
            self.scrub_tool_results(db, cid, file_name=None, text=REMOVED_WITH_CONVERSATION)
            for effect in self._delete_effects:
                effect(db, cid, now)
            return True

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
            "started": row["started"], "ended": row["ended"], "trace_id": row["trace_id"],
        }  # fmt: skip

    def find_turn(self, user_id: str, cid: str, client_id: str) -> dict | None:
        row = self._one(
            "SELECT * FROM turns WHERE conversation_id = ? AND client_id = ? AND user_id = ?",
            (cid, client_id, user_id),
        )
        return self._turn(row) if row else None

    def insert_turn(self, *, turn_id: str, cid: str, user_id: str, client_id: str, mode: str, model: str,
                    text: str, now: float, trace_id: str | None = None, swarm: dict | None = None) -> None:  # fmt: skip
        with self._tx() as db:
            first = db.execute("SELECT 1 FROM turns WHERE conversation_id = ? LIMIT 1", (cid,)).fetchone() is None
            db.execute(
                "INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started, "
                "trace_id, swarm, user_text) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?)",
                (turn_id, cid, user_id, client_id, mode, model, now, trace_id,
                 _dump(swarm) if swarm is not None else None, text),
            )  # fmt: skip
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
            swarms = self._db.execute(
                "SELECT s.* FROM swarms s JOIN turns t ON t.id = s.turn_id "
                "WHERE t.conversation_id = ? AND s.user_id = ? ORDER BY s.started, s.rowid",
                (cid, user_id),
            ).fetchall()
        items: dict[str, list[tuple[int, dict]]] = {}
        users: dict[str, dict] = {}
        for m in messages:
            if m["role"] == "user":
                users.setdefault(m["turn_id"], {"id": m["id"], "text": m["text"], "attachments": []})
                continue
            items.setdefault(m["run_id"], []).append((m["seq"], {
                "kind": "message", "id": m["id"], "text": m["text"], "reasoning": m["reasoning"],
                "model": m["model"], "fallback_from": m["fallback_from"], "synthetic": bool(m["synthetic"]),
                "finish_reason": m["finish_reason"], "usage": usage_of(m["usage"]), "cost_usd": m["cost_usd"],
                "timing": _load(m["timing"]),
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
                "selection": _load(r["selection"]), "timing": _load(r["timing"]), "swarm_id": r["swarm_id"],
                "member": r["member"], "round": r["round"], "after": _load(r["after"]), "max_steps": r["max_steps"],
                "items": [item for _seq, item in sorted(items.get(r["id"], []), key=lambda pair: pair[0])],
            })  # fmt: skip
        swarms_by_turn: dict[str, list[dict]] = {}
        for w in swarms:
            spec = _load(w["spec"], {}) or {}
            swarms_by_turn.setdefault(w["turn_id"], []).append({
                "id": w["id"], "run_id": w["run_id"], "tool_call_id": w["tool_call_id"], "name": w["name"],
                "pattern": w["pattern"], "members": spec.get("members") or [], "rounds_max": spec.get("rounds_max"),
                "runs_max": spec.get("runs_max"), "status": w["status"], "stop_reason": w["stop_reason"],
                "rounds": w["rounds"], "runs": w["runs"], "verdict": w["verdict"], "tally": _load(w["tally"]),
                "usage": usage_of(w["usage"]), "cost_usd": w["cost_usd"],
            })  # fmt: skip
        out = []
        for t in turns:
            live = t["id"] == active
            notes = _load(t["notes"], {}) or {}
            out.append({
                "id": t["id"], "status": "running" if live else t["status"], "reason": t["reason"],
                "mode": t["mode"], "model": t["model"], "usage": usage_of(t["usage"]),
                "cost_usd": t["cost_usd"], "cost_known": bool(t["cost_known"]), "fallback": bool(t["fallback"]),
                "started": t["started"], "ended": t["ended"],
                "trace_id": t["trace_id"], "swarm": _load(t["swarm"]),
                "swarms": [] if live else swarms_by_turn.get(t["id"], []),
                **{key: [] if live else notes.get(key) or [] for key in ("notices", "hits")},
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
            "rule": k["rule"], "timing": _load(k["timing"]), "artifact": _load(k["artifact"]),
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
                        usage: dict, cost_usd: float | None, ts: float, timing: dict | None = None) -> None:  # fmt: skip
        seq = self._next_seq(db, conversation_id)
        db.execute(
            "INSERT INTO messages (id, conversation_id, turn_id, run_id, user_id, seq, role, model, fallback_from, "
            "text, reasoning, replay, synthetic, finish_reason, usage, cost_usd, created, timing) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, conversation_id, turn_id, run_id, user_id, seq, role, model, fallback_from, text,
             reasoning, int(replay), int(synthetic), finish_reason, _dump(usage_of(usage)), cost_usd, ts,
             _json(timing)),
        )  # fmt: skip

    def apply_event(self, event: dict, *, seq: int, turn_id: str, conversation_id: str, user_id: str, ts: float) -> None:
        """Persist one event in one transaction: what the "durable effect" column of section 8.1 says (the
        store's own effect), then the effects registered for the type, then the "*" ones (never for a
        delta). `seq` is the number the hub is about to give the event. An effect that raises rolls the
        whole event back."""
        kind = event["type"]
        effects: list[Callable[..., None]] = []
        own = getattr(self, "_on_" + kind.replace(".", "_"), None)
        if own is not None:
            effects.append(own)
        effects.extend(self._effects.get(kind, ()))
        if kind not in DELTA_TYPES:
            effects.extend(self._effects.get(ANY_EVENT, ()))
        if not effects:
            return
        with self._tx() as db:
            for effect in effects:
                effect(db, event, seq=seq, turn_id=turn_id, cid=conversation_id, user_id=user_id, ts=ts)

    # A version 2 key of a version 1 event is optional (8.3): read with .get, a missing one is NULL.
    def _on_run_started(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "INSERT INTO runs (id, turn_id, user_id, parent_run_id, role, task_type, goal, delegate_call_id, "
            "model_requested, status, started, selection, swarm_id, member, round, after, max_steps, taint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)",
            (e["run_id"], turn_id, user_id, e["parent_run_id"], e["role"], e["task_type"], e["goal"],
             e["delegate_call_id"], e["model"], ts, _json(e.get("selection")), e.get("swarm_id"), e.get("member"),
             e.get("round"), _json(e.get("after")), e.get("max_steps"), _json(_class_list(e.get("taint")))),
        )  # fmt: skip

    # Steps and the answering model are written as they happen, so that a run which never gets its
    # `run.completed` (a restart) is stored as the stream showed it; `run.completed` has the last word.
    def _on_step_started(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute("UPDATE runs SET steps = ? WHERE id = ? AND turn_id = ?", (int(e["step"] or 0), e["run_id"], turn_id))

    def _on_model_info(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE runs SET model_answered = ?, fallback = MAX(fallback, ?) WHERE id = ? AND turn_id = ?",
            (e["answered"], int(bool(e["fallback"])), e["run_id"], turn_id),
        )

    def _on_model_failover(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        """The run moves to another model, which has not answered yet (the engine reports it the same way)."""
        db.execute(
            "UPDATE runs SET model_requested = ?, selection = ?, model_answered = NULL WHERE id = ? AND turn_id = ?",
            (e["to"], _json(e["selection"]), e["run_id"], turn_id),
        )

    def _on_message_completed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        self._insert_message(
            db, conversation_id=cid, turn_id=turn_id, user_id=user_id, run_id=e["run_id"],
            message_id=e["message_id"], role=e["role"], text=e["text"] or "", reasoning=e["reasoning"] or "",
            model=e["model"], fallback_from=e["fallback_from"], replay=bool(e["replay"]),
            synthetic=bool(e["synthetic"]), finish_reason=e["finish_reason"], usage=e["usage"] or {},
            cost_usd=e["cost_usd"], ts=ts, timing=e.get("timing"),
        )  # fmt: skip
        if e["role"] == "user":  # the message row holds the text from here on
            db.execute("UPDATE turns SET user_text = NULL WHERE id = ?", (turn_id,))

    def _on_tool_started(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        next_seq = self._next_seq(db, cid)
        db.execute(
            "INSERT INTO tool_calls (id, conversation_id, turn_id, run_id, user_id, seq, call_id, name, server, "
            "arguments, decision, status, started, rule) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
            (e["tool_call_id"], cid, turn_id, e["run_id"], user_id, next_seq, e["call_id"], e["name"], e["server"],
             (e["arguments"] or "")[: int(limit("TOOL_ARGS_CHARS"))], e["decision"], ts, e.get("rule")),
        )  # fmt: skip

    def _on_approval_resolved(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE tool_calls SET approval = ? WHERE id = ? AND turn_id = ?",
            (_dump({"decision": e["decision"], "by": e["by"]}), e["tool_call_id"], turn_id),
        )

    def _on_tool_completed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        private = e.get("private") or {}
        result = private.get("result")
        if not isinstance(result, str):
            result = e["preview"] or ""
        artifact = e.get("artifact")
        if isinstance(artifact, dict):
            artifact = {key: artifact.get(key) for key in ARTIFACT_KEYS}
        else:
            artifact = None  # the call keeps what its `artifact.written` stored, like the page's reducer
        db.execute(
            "UPDATE tool_calls SET status = ?, result = ?, result_chars = ?, truncated = ?, data_class = ?, "
            "error = ?, child_run_id = ?, duration_ms = ?, ended = ?, timing = ?, artifact = COALESCE(?, artifact) "
            "WHERE id = ? AND turn_id = ?",
            (e["status"], result, e["result_chars"], int(bool(e["truncated"])), e["data_class"],
             _dump(e["error"]) if e["error"] is not None else None, e["child_run_id"], e["duration_ms"], ts,
             _json(e.get("timing")), _json(artifact), e["tool_call_id"], turn_id),
        )  # fmt: skip

    @staticmethod
    def _grown_taint(db, cid: str, taint) -> str:
        """The conversation's stored taint joined with an event's. The taint only grows (11.2): whatever
        set a run started from, a write can add a class and never drops one."""
        row = db.execute("SELECT taint FROM conversations WHERE id = ?", (cid,)).fetchone()
        return _dump(sorted(_classes(row["taint"] if row else None) | set(_class_list(taint) or ())))

    def _on_taint_changed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute("UPDATE conversations SET taint = ? WHERE id = ?", (self._grown_taint(db, cid, e["taint"]), cid))

    def _on_artifact_written(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        """The core's half of the event (8.1): the file's classes join the conversation's taint in the
        transaction of the write, so a hard cancel right after it cannot leave the conversation less
        classed than a file it holds; and the writing call names the file from here on (`tool_calls.artifact`),
        so a turn that is closed before the call's own `tool.completed` (a forced close, a restart) is stored
        as the stream showed it. The file rows are the file store's."""
        db.execute("UPDATE conversations SET taint = ? WHERE id = ?", (self._grown_taint(db, cid, e["classes"]), cid))
        db.execute(
            "UPDATE tool_calls SET artifact = ? WHERE id = ? AND turn_id = ?",
            (_json({key: e[key] for key in ARTIFACT_KEYS}), e["tool_call_id"], turn_id),
        )

    @staticmethod
    def _note(db, turn_id: str, key: str, entry: dict) -> None:
        """Add one entry to `turns.notes`: what the page says under the turn, live and after a reload alike."""
        row = db.execute("SELECT notes FROM turns WHERE id = ?", (turn_id,)).fetchone()
        notes = _load(row["notes"] if row else None, {}) or {}
        notes.setdefault(key, []).append(entry)
        db.execute("UPDATE turns SET notes = ? WHERE id = ?", (_dump(notes), turn_id))

    def _on_notice(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        self._note(db, turn_id, "notices", {key: e.get(key) for key in ("level", "code", "message", "run_id")})

    def _on_limit_hit(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        self._note(db, turn_id, "hits", {key: e.get(key) for key in ("scope", "run_id", "limit", "value", "max")})

    def _on_run_completed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE runs SET status = ?, reason = ?, steps = ?, usage = ?, cost_usd = ?, model_answered = ?, "
            "fallback = ?, ended = ?, timing = ?, taint = COALESCE(?, taint) WHERE id = ? AND turn_id = ?",
            (e["status"], e["reason"], e["steps"], _dump(usage_of(e["usage"])), e["cost_usd"],
             e["model_answered"], int(bool(e["fallback"])), ts, _json(e.get("timing")),
             _json(_class_list(e.get("taint"))), e["run_id"], turn_id),
        )  # fmt: skip

    def _on_swarm_started(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        spec = {"members": e["members"], "rounds_max": e["rounds_max"], "runs_max": e["runs_max"]}
        db.execute(
            "INSERT INTO swarms (id, turn_id, user_id, run_id, tool_call_id, name, pattern, spec, status, started) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
            (e["swarm_id"], turn_id, user_id, e["run_id"], e["tool_call_id"], e["name"], e["pattern"], _dump(spec), ts),
        )

    def _on_swarm_completed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        db.execute(
            "UPDATE swarms SET status = ?, stop_reason = ?, rounds = ?, runs = ?, verdict = ?, tally = ?, usage = ?, "
            "cost_usd = ?, ended = ? WHERE id = ? AND turn_id = ?",
            (e["status"], e["stop_reason"], int(e["rounds"] or 0), int(e["runs"] or 0), e["verdict"],
             _json(e["tally"]), _dump(usage_of(e["usage"])), e["cost_usd"], ts, e["swarm_id"], turn_id),
        )  # fmt: skip

    def _on_turn_completed(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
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

    # --- teams (section 9.11): a user's own, never shared ------------------------------------------------
    @staticmethod
    def _team(row: sqlite3.Row) -> dict:
        spec = _load(row["spec"], {}) or {}
        return {
            "name": row["name"], "description": row["description"], "pattern": spec.get("pattern"),
            "members": spec.get("members") or [], "rounds": spec.get("rounds"), "quorum": spec.get("quorum"),
            "updated": row["updated"],
        }  # fmt: skip

    def list_teams(self, user_id: str) -> list[dict]:
        rows = self._all("SELECT * FROM teams WHERE user_id = ? ORDER BY name", (user_id,))
        return [self._team(r) for r in rows]

    def put_team(self, user_id: str, name: str, *, description: str, spec: dict, cap: int, now: float) -> dict:
        """Create or replace one team of the user. HarnessError too_many_teams for a new one beyond `cap`."""
        with self._tx() as db:
            held = db.execute("SELECT 1 FROM teams WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()
            if held is None:
                count = db.execute("SELECT COUNT(*) FROM teams WHERE user_id = ?", (user_id,)).fetchone()[0]
                if count >= cap:
                    raise HarnessError("too_many_teams", f"you already hold {cap} teams; delete one first")
            db.execute(
                "INSERT INTO teams (user_id, name, description, spec, created, updated) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id, name) DO UPDATE SET description = excluded.description, spec = excluded.spec, "
                "updated = excluded.updated",
                (user_id, name, description, _dump(spec), now, now),
            )
            row = db.execute("SELECT * FROM teams WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()
            return self._team(row)

    def delete_team(self, user_id: str, name: str) -> dict | None:
        """The team that was deleted, or None when the user holds none of that name."""
        with self._tx() as db:
            row = db.execute("SELECT * FROM teams WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM teams WHERE user_id = ? AND name = ?", (user_id, name))
            return self._team(row)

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
