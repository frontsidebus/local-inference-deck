"""Schema versions (section 6.3): a new file, a version 1 file with data, a migration that fails or is
interrupted, and a file from a later build."""

import json
import sqlite3
from pathlib import Path

import pytest

from web_harness import contracts
from web_harness import store as store_module
from web_harness.devengine import load_transcript
from web_harness.store import Store

APP = Path(store_module.__file__).parent
V1_SCHEMA = APP / "migrations" / "001_v1.sql"
V2_SCRIPT = APP / "migrations" / "002_v2.sql"
V2_TABLES = {"swarms", "files", "file_versions", "turn_files", "teams", "turn_events"}
NOW = 1_700_000_000.0


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def columns(db, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def tables(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def v1_database(state_dir: Path) -> sqlite3.Connection:
    state_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(state_dir / "harness.db", isolation_level=None)
    db.executescript("BEGIN;\n" + V1_SCHEMA.read_text(encoding="utf-8") + "\nCOMMIT;")
    db.execute("PRAGMA user_version=1")
    return db


def store_v1_turn(db, user: str, mode: str, tid: str, cid: str) -> list[dict]:
    """Write one golden transcript the way the version 1 store did: its effects, with its columns. Returns
    the wire events the turn had."""
    events = load_transcript(mode)
    first = events[0]
    db.execute(
        "INSERT INTO conversations (id, user_id, title, mode, model, created, updated) VALUES (?, ?, 'Old chat', ?, ?, ?, ?)",
        (cid, user, mode, first["model"], NOW, NOW),
    )
    db.execute(
        "INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started) "
        "VALUES (?, ?, ?, 'old', ?, ?, 'running', ?)",
        (tid, cid, user, mode, first["model"], NOW),
    )
    seq = 0
    for e in events:
        kind = e["type"]
        if kind == "run.started":
            db.execute(
                "INSERT INTO runs (id, turn_id, user_id, parent_run_id, role, task_type, goal, delegate_call_id, "
                "model_requested, status, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
                (e["run_id"], tid, user, e["parent_run_id"], e["role"], e["task_type"], e["goal"],
                 e["delegate_call_id"], e["model"], NOW),
            )  # fmt: skip
        elif kind == "message.completed":
            seq += 1
            db.execute(
                "INSERT INTO messages (id, conversation_id, turn_id, run_id, user_id, seq, role, model, fallback_from, "
                "text, reasoning, replay, synthetic, finish_reason, usage, cost_usd, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (e["message_id"], cid, tid, e["run_id"], user, seq, e["role"], e["model"], e["fallback_from"], e["text"],
                 e["reasoning"], int(e["replay"]), int(e["synthetic"]), e["finish_reason"], dump(e["usage"]),
                 e["cost_usd"], NOW),
            )  # fmt: skip
        elif kind == "tool.started":
            seq += 1
            db.execute(
                "INSERT INTO tool_calls (id, conversation_id, turn_id, run_id, user_id, seq, call_id, name, server, "
                "arguments, decision, status, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)",
                (e["tool_call_id"], cid, tid, e["run_id"], user, seq, e["call_id"], e["name"], e["server"],
                 e["arguments"], e["decision"], NOW),
            )  # fmt: skip
        elif kind == "approval.resolved":
            db.execute("UPDATE tool_calls SET approval = ? WHERE id = ?",
                       (dump({"decision": e["decision"], "by": e["by"]}), e["tool_call_id"]))  # fmt: skip
        elif kind == "tool.completed":
            db.execute(
                "UPDATE tool_calls SET status = ?, result = ?, result_chars = ?, truncated = ?, data_class = ?, "
                "error = ?, child_run_id = ?, duration_ms = ?, ended = ? WHERE id = ?",
                (e["status"], e["private"]["result"], e["result_chars"], int(e["truncated"]), e["data_class"],
                 dump(e["error"]) if e["error"] is not None else None, e["child_run_id"], e["duration_ms"], NOW,
                 e["tool_call_id"]),
            )  # fmt: skip
        elif kind == "run.completed":
            db.execute(
                "UPDATE runs SET status = ?, reason = ?, steps = ?, usage = ?, cost_usd = ?, model_answered = ?, "
                "fallback = ?, ended = ? WHERE id = ?",
                (e["status"], e["reason"], e["steps"], dump(e["usage"]), e["cost_usd"], e["model_answered"],
                 int(e["fallback"]), NOW, e["run_id"]),
            )  # fmt: skip
        elif kind == "turn.completed":
            db.execute(
                "UPDATE turns SET status = ?, reason = ?, usage = ?, cost_usd = ?, cost_known = ?, fallback = ?, "
                "ended = ? WHERE id = ?",
                (e["status"], e["reason"], dump(e["usage"]), e["cost_usd"], int(e["cost_known"]), int(e["fallback"]),
                 NOW, tid),
            )  # fmt: skip
            db.execute("UPDATE conversations SET taint = ?, next_seq = ? WHERE id = ?", (dump(sorted(e["taint"])), seq + 1, cid))
    return [contracts.to_wire(e, seq=n, ts=NOW, turn_id=tid) for n, e in enumerate(events, start=1)]


def test_a_new_database_is_version_2_in_one_step(tmp_path):
    store = Store(tmp_path / "state")
    assert store.schema_version() == store_module.SCHEMA_VERSION == 2
    assert store_module.MIGRATIONS == {1: "migrations/002_v2.sql"}
    assert V2_TABLES <= tables(store._db) and "trace_id" in columns(store._db, "turns")
    assert store._db.execute("PRAGMA secure_delete").fetchone()[0] == 1  # emptied content is overwritten (6.3)
    assert store._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    store.close()
    again = Store(tmp_path / "state")  # version 2: nothing to do
    assert again.schema_version() == 2
    again.close()


def test_a_version_1_database_migrates_and_returns_the_same_turns(harness, tmp_path, reduce, strip_times):
    """6.3: both version 1 transcripts, stored by version 1, open under version 2 as the Turn objects they
    were, with every new field null (or [] for swarms and attachments). Nothing is backfilled."""
    db = v1_database(tmp_path / "state")
    wire = {
        "single": store_v1_turn(db, "alice", "single", "t_00000000000000a1", "c_00000000000000a1"),
        "orchestrator": store_v1_turn(db, "alice", "orchestrator", "t_00000000000000a2", "c_00000000000000a2"),
    }
    assert "trace_id" not in columns(db, "turns") and not V2_TABLES & tables(db)
    db.close()

    h = harness()
    assert h.core.store.schema_version() == 2
    assert V2_TABLES <= tables(h.core.store._db)
    for mode, cid in (("single", "c_00000000000000a1"), ("orchestrator", "c_00000000000000a2")):
        body = h.get(f"/api/v1/conversations/{cid}").json()
        assert body["conversation"]["title"] == "Old chat" and body["active_turn"] is None
        (turn,) = body["turns"]
        assert strip_times(turn) == reduce(wire[mode])  # the same Turn as before
        assert turn["status"] == "completed" and turn["mode"] == mode
        assert turn["trace_id"] is None and turn["swarm"] is None and turn["swarms"] == []
        assert turn["user"]["attachments"] == []
        for run in turn["runs"]:
            for key in ("selection", "timing", "swarm_id", "member", "round", "after", "max_steps"):
                assert run[key] is None, key
            for item in run["items"]:
                assert item["timing"] is None
                if item["kind"] == "tool":
                    assert item["rule"] is None and item["artifact"] is None
    assert h.get("/api/v1/turns/t_00000000000000a1").json()["trace_id"] is None
    # and the old conversation goes on: a new turn in it is a version 2 turn
    tid, _ = h.run_turn("c_00000000000000a1", "and now?")
    turns = h.get("/api/v1/conversations/c_00000000000000a1").json()["turns"]
    assert [t["id"] for t in turns] == ["t_00000000000000a1", tid] and contracts.TRACE_ID_RE.match(turns[1]["trace_id"])


def test_a_failing_script_leaves_version_1(tmp_path, monkeypatch):
    """A failure rolls the whole step back and stops the app with the SQLite message."""
    db = v1_database(tmp_path / "state")
    db.close()
    broken = tmp_path / "broken.sql"
    broken.write_text(V2_SCRIPT.read_text(encoding="utf-8") + "\nALTER TABLE no_such_table ADD COLUMN x TEXT;\n", encoding="utf-8")
    monkeypatch.setattr(store_module, "MIGRATIONS", {1: str(broken)})
    with pytest.raises(SystemExit) as stopped:
        Store(tmp_path / "state")
    assert "no such table: no_such_table" in str(stopped.value) and "broken.sql" in str(stopped.value)
    raw = sqlite3.connect(tmp_path / "state" / "harness.db")
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    assert "trace_id" not in columns(raw, "turns") and "rule" not in columns(raw, "tool_calls")  # version 1 columns
    assert not V2_TABLES & tables(raw)
    raw.close()
    monkeypatch.undo()
    store = Store(tmp_path / "state")  # the next start runs the real script from the beginning
    assert store.schema_version() == 2 and V2_TABLES <= tables(store._db)
    store.close()


def test_migration_interrupted_before_the_version_is_written_starts_cleanly(tmp_path):
    """A process that dies inside the step, after the columns and tables and before the version: the
    transaction never committed, so the file is version 1 with version 1 columns and the next start
    migrates it, with no `duplicate column name`."""
    db = v1_database(tmp_path / "state")
    store_v1_turn(db, "alice", "single", "t_00000000000000a1", "c_00000000000000a1")
    script = V2_SCRIPT.read_text(encoding="utf-8")
    cut = script[: script.rindex("CREATE INDEX")]  # the script cut short: its last statement is missing
    db.executescript("BEGIN IMMEDIATE;\n" + cut)
    assert db.in_transaction and "trace_id" in columns(db, "turns")  # the step was under way
    db.close()  # the process dies: no version written, no COMMIT

    store = Store(tmp_path / "state")
    assert store.schema_version() == 2
    assert "trace_id" in columns(store._db, "turns") and V2_TABLES <= tables(store._db)
    assert len(store.conversation_turns("alice", "c_00000000000000a1")) == 1
    store.close()


def test_a_script_cut_short_by_a_bad_statement_can_be_run_again(tmp_path, monkeypatch):
    db = v1_database(tmp_path / "state")
    db.close()
    script = V2_SCRIPT.read_text(encoding="utf-8")
    cut = tmp_path / "cut.sql"
    cut.write_text(script[: script.rindex("CREATE INDEX")] + "\nCREATE INDEX turn_events_ts ON", encoding="utf-8")
    monkeypatch.setattr(store_module, "MIGRATIONS", {1: str(cut)})
    with pytest.raises(SystemExit):
        Store(tmp_path / "state")
    monkeypatch.undo()
    store = Store(tmp_path / "state")
    assert store.schema_version() == 2 and V2_TABLES <= tables(store._db)
    store.close()


def test_a_version_3_file_stops_the_app(harness, tmp_path):
    (tmp_path / "state").mkdir()
    db = sqlite3.connect(tmp_path / "state" / "harness.db")
    db.execute("CREATE TABLE from_the_future (id TEXT)")
    db.execute("PRAGMA user_version=3")
    db.commit()
    db.close()
    with pytest.raises(SystemExit) as stopped:
        harness()
    assert str(stopped.value) == "harness.db has schema version 3; this build reads up to 2"
    raw = sqlite3.connect(tmp_path / "state" / "harness.db")
    assert tables(raw) == {"from_the_future"} and raw.execute("PRAGMA user_version").fetchone()[0] == 3  # untouched
    raw.close()


class NeverOpen:
    def is_set(self) -> bool:
        return False

    def set(self) -> None:
        return None


def test_a_restart_marks_a_running_swarm_interrupted(harness):
    h = harness()
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_when = lambda index, event: event["type"] == "swarm.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "review this", swarm={"team": "review-panel"}).json()["turn_id"]
    h.wait_for(lambda: sum(e["type"] == "run.completed" for e in h.events(tid)) == 3)
    h.engine.gate = NeverOpen()  # closing the harness must not let the turn go on
    h.close()  # the process stops while the swarm is open
    h2 = harness(path=h.tmp_path)
    (swarm,) = h2.core.store.rows("SELECT status, ended FROM swarms WHERE turn_id = ?", (tid,))
    assert swarm["status"] == "interrupted" and swarm["ended"] is not None
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert turn["status"] == "interrupted" and turn["swarms"][0]["status"] == "interrupted"
    assert [r["status"] for r in turn["runs"]] == ["interrupted", "completed", "completed", "completed"]
