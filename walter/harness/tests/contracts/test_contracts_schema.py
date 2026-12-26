"""The schema files of the contracts step (sections 6.2 and 6.3): schema.sql equals 001_v1.sql plus 002_v2.sql."""

import sqlite3
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "web" / "app"
SCHEMA = APP / "schema.sql"
V1 = APP / "migrations" / "001_v1.sql"
V2 = APP / "migrations" / "002_v2.sql"

V2_COLUMNS = {
    "turns": ["trace_id", "swarm", "user_text", "notes"],
    "runs": ["selection", "timing", "swarm_id", "member", "round", "after", "max_steps", "taint"],
    "messages": ["timing"],
    "tool_calls": ["rule", "timing", "artifact"],
}
V1_TABLES = {"users", "conversations", "turns", "runs", "messages", "tool_calls", "settings", "audit"}
V2_TABLES = {"swarms", "files", "file_versions", "turn_files", "teams", "turn_events"}


def _db(*scripts: Path) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    for script in scripts:
        # the way the store runs a script (6.3): one transaction around its statements
        db.executescript("BEGIN IMMEDIATE;\n" + script.read_text(encoding="utf-8") + "\nCOMMIT;")
    return db


def _tables(db) -> dict[str, list[tuple]]:
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: db.execute(f"PRAGMA table_info({name})").fetchall() for name in names}


def _indexes(db) -> dict[str, list[tuple]]:
    """Per table: every index (the automatic ones of PRIMARY KEY and UNIQUE too) with its columns and its filter."""
    out = {}
    for table in _tables(db):
        rows = []
        for _, name, unique, origin, partial in db.execute(f"PRAGMA index_list({table})").fetchall():
            columns = [(r[2], r[3]) for r in db.execute(f"PRAGMA index_xinfo({name})") if r[5]]  # (name, desc), key columns
            where = db.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
            auto = name.startswith("sqlite_autoindex_")
            rows.append((None if auto else name, unique, origin, partial, columns, None if auto else " ".join(where.split())))
        out[table] = sorted(rows, key=repr)
    return out


def _foreign_keys(db) -> dict[str, list[tuple]]:
    return {t: sorted(r[2:5] for r in db.execute(f"PRAGMA foreign_key_list({t})")) for t in _tables(db)}


def test_schema_equals_v1_plus_migration():
    new, migrated = _db(SCHEMA), _db(V1, V2)
    assert _tables(new) == _tables(migrated)  # PRAGMA table_info of every table: names, order, types, NOT NULL, defaults, keys
    assert _indexes(new) == _indexes(migrated)  # the index list
    assert _foreign_keys(new) == _foreign_keys(migrated)
    assert set(_tables(new)) - {"sqlite_sequence"} == V1_TABLES | V2_TABLES
    # the CHECK constraints are not in table_info: the old tables keep theirs word for word
    def checks(db, table):
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        return sorted(" ".join(part.split(")")[0].split()) for part in sql.split("CHECK (")[1:])

    for table in V1_TABLES | V2_TABLES:
        assert checks(new, table) == checks(migrated, table), table
    assert checks(new, "conversations") == ["mode IN ('single','orchestrator'"]  # a conversation is never mode swarm


def test_migration_adds_nullable_columns_at_the_end_and_six_tables():
    old, new = _tables(_db(V1)), _tables(_db(SCHEMA))
    assert set(old) - {"sqlite_sequence"} == V1_TABLES
    for table in V1_TABLES:
        added = new[table][len(old[table]) :]
        assert new[table][: len(old[table])] == old[table], table  # nothing of version 1 changed or moved
        assert [column[1] for column in added] == V2_COLUMNS.get(table, []), table
        for _, name, kind, notnull, default, pk in added:
            # nullable, no default: every row of version 1 stays valid and reads NULL
            assert (notnull, default, pk) == (0, None, 0) and kind in ("TEXT", "INTEGER"), (table, name)
    integers = {(t, c[1]) for t in V1_TABLES for c in new[t][len(old[t]) :] if c[2] == "INTEGER"}
    assert integers == {("runs", "round"), ("runs", "max_steps")}

    index_names = lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}  # noqa: E731
    assert index_names(_db(V1)) == {"conversations_user", "turns_user_started", "messages_conv"}
    assert index_names(_db(SCHEMA)) - index_names(_db(V1)) == {"swarms_turn", "files_name", "files_user", "turn_events_ts"}


def test_schema_scripts_hold_statements_only():
    """The store opens the transaction and writes the version (6.3); a script that did either would break both."""
    for path in (SCHEMA, V1, V2):
        text = path.read_text(encoding="utf-8")
        code = "\n".join(line.split("--")[0] for line in text.splitlines()).upper()
        for word in ("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA", "DROP ", "DELETE ", "INSERT ", "UPDATE ", "ATTACH", "VACUUM"):
            assert word not in code, (path.name, word)
        assert text.endswith("\n") and "\t" not in text
    code = "\n".join(line.split("--")[0] for line in V2.read_text(encoding="utf-8").splitlines())
    kinds = [" ".join(s.split()[:2]) for s in code.split(";") if s.strip()]
    assert set(kinds) == {"ALTER TABLE", "CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE"}
    assert kinds.count("ALTER TABLE") == sum(map(len, V2_COLUMNS.values())) == 16 and kinds.count("CREATE TABLE") == 6
    # every ALTER comes before the first CREATE, so a cut-short script fails or is incomplete in one known way
    assert kinds[:16] == ["ALTER TABLE"] * 16


def test_migration_is_one_transaction_with_the_version():
    """What 6.3 relies on: DDL and PRAGMA user_version roll back together, so a failed step leaves version 1."""
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.executescript("BEGIN IMMEDIATE;\n" + V1.read_text(encoding="utf-8") + "\nPRAGMA user_version = 1;\nCOMMIT;")
    before = _tables(db)
    script = V2.read_text(encoding="utf-8")
    cut = script[: script.index("CREATE TABLE files")] + "CREATE TABLE swarms (id TEXT);\n"  # fails after 16 ALTERs
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        db.executescript("BEGIN IMMEDIATE;\n" + cut + "PRAGMA user_version = 2;\nCOMMIT;")
    db.execute("ROLLBACK")
    assert db.execute("PRAGMA user_version").fetchone()[0] == 1 and _tables(db) == before
    # the next start runs the script again from the beginning: no "duplicate column name"
    db.executescript("BEGIN IMMEDIATE;\n" + script + "\nPRAGMA user_version = 2;\nCOMMIT;")
    assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert _tables(db) == _tables(_db(SCHEMA))
    with pytest.raises(sqlite3.OperationalError, match="duplicate column name"):
        db.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")  # which is why it runs once, by the version
    db.execute("ROLLBACK")


def test_version_1_rows_survive_the_migration():
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(V1.read_text(encoding="utf-8"))
    db.execute("INSERT INTO conversations (id, user_id, mode, model, created, updated) VALUES ('c_1', 'alice', 'single', 'coder', 1, 1)")
    db.execute("INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started) "
               "VALUES ('t_1', 'c_1', 'alice', 'x', 'single', 'coder', 'completed', 1)")  # fmt: skip
    db.execute("INSERT INTO runs (id, turn_id, user_id, role, model_requested, status, started) "
               "VALUES ('r_1', 't_1', 'alice', 'root', 'coder', 'completed', 1)")  # fmt: skip
    db.execute("INSERT INTO messages (id, conversation_id, turn_id, run_id, user_id, seq, role, created) "
               "VALUES ('m_1', 'c_1', 't_1', 'r_1', 'alice', 1, 'user', 1)")  # fmt: skip
    db.execute("INSERT INTO tool_calls (id, conversation_id, turn_id, run_id, user_id, seq, call_id, name, arguments, "
               "decision, status, started) VALUES ('k_1', 'c_1', 't_1', 'r_1', 'alice', 2, 'call', 'web_fetch', '{}', "
               "'run', 'ok', 1)")  # fmt: skip
    db.executescript("BEGIN IMMEDIATE;\n" + V2.read_text(encoding="utf-8") + "\nCOMMIT;")
    db.row_factory = sqlite3.Row
    for table, columns in V2_COLUMNS.items():
        row = db.execute(f"SELECT * FROM {table}").fetchone()
        assert row is not None and [row[c] for c in columns] == [None] * len(columns), table  # nothing is backfilled
    assert db.execute("SELECT status, client_id FROM turns").fetchone()[:] == ("completed", "x")
    with pytest.raises(sqlite3.IntegrityError):  # UNIQUE (conversation_id, client_id) is still there
        db.execute("INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started) "
                   "VALUES ('t_2', 'c_1', 'alice', 'x', 'single', 'coder', 'running', 2)")  # fmt: skip
    # a turn may be a swarm turn; a conversation may not
    db.execute("INSERT INTO turns (id, conversation_id, user_id, client_id, mode, model, status, started, trace_id, swarm) "
               "VALUES ('t_3', 'c_1', 'alice', 'y', 'swarm', 'coder', 'running', 3, 'c0ffee00c0ffee00c0ffee00c0ffee00', "
               "'{\"team\": \"review-panel\"}')")  # fmt: skip
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE conversations SET mode = 'swarm'")


def test_version_2_tables_take_the_rows_of_section_6_2(contracts):
    c = contracts
    db = _db(SCHEMA)
    db.execute("INSERT INTO conversations (id, user_id, mode, model, created, updated) VALUES ('c_1', 'alice', 'single', 'coder', 1, 1)")
    db.execute("INSERT INTO turns (id, conversation_id, user_id, mode, model, status, started) VALUES ('t_1', 'c_1', 'alice', 'swarm', 'coder', 'running', 1)")
    db.execute("INSERT INTO swarms (id, turn_id, user_id, run_id, tool_call_id, name, pattern, spec, status, started) "
               "VALUES ('s_1', 't_1', 'alice', 'r_1', 'k_1', 'review-panel', 'panel', '{}', 'running', 1)")  # fmt: skip
    assert db.execute("SELECT rounds, runs, usage, verdict, ended FROM swarms").fetchone() == (0, 0, "{}", None, None)

    def add_file(file_id, name, origin="upload", kind="markdown", state="live"):
        db.execute("INSERT INTO files (id, conversation_id, user_id, origin, name, kind, state, created, updated) "
                   "VALUES (?, 'c_1', 'alice', ?, ?, ?, ?, 1, 1)", (file_id, origin, name, kind, state))  # fmt: skip

    for kind in c.FILE_KINDS:  # the CHECK lists are the constants
        add_file(f"f_{kind}", f"a.{kind}", kind=kind)
    for origin in c.FILE_ORIGINS:
        add_file(f"f_{origin}", f"b.{origin}", origin=origin)
    assert db.execute("SELECT classes, version FROM files LIMIT 1").fetchone() == ("[]", 1)
    for bad in ({"kind": "binary"}, {"origin": "model"}, {"state": "pruned"}):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            add_file("f_bad", "bad.md", **bad)
    # one live file per name and conversation; a deleted one keeps its row and frees the name
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        add_file("f_again", "a.markdown")
    db.execute("UPDATE files SET state = 'deleted', deleted = 2 WHERE id = 'f_markdown'")
    add_file("f_again", "a.markdown")
    add_file("f_gone", "a.markdown", state="deleted")

    db.execute("INSERT INTO file_versions (file_id, version, user_id, bytes, chars, lines, sha256, created) "
               "VALUES ('f_again', 1, 'alice', 3, 3, 1, 'abc', 1)")  # fmt: skip
    assert db.execute("SELECT classes, meta, content, origin, turn_id FROM file_versions").fetchone() == ("[]", "{}", None, None, None)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO file_versions (file_id, version, user_id, bytes, chars, lines, sha256, created) "
                   "VALUES ('f_again', 1, 'alice', 3, 3, 1, 'abc', 1)")  # fmt: skip
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO file_versions (file_id, version, user_id, bytes, chars, lines, sha256, created) "
                   "VALUES ('f_nowhere', 1, 'alice', 3, 3, 1, 'abc', 1)")  # fmt: skip

    db.execute("INSERT INTO turn_files (turn_id, file_id, version, inline, info) VALUES ('t_1', 'f_again', 1, 'full', '{}')")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO turn_files (turn_id, file_id, version, inline, info) VALUES ('t_1', 'f_again', 1, 'head', '{}')")

    # a team's key is the user and its name: never shared between users
    for user in ("alice", "bob"):
        db.execute("INSERT INTO teams (user_id, name, spec, created, updated) VALUES (?, 'night-shift', '{}', 1, 1)", (user,))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO teams (user_id, name, spec, created, updated) VALUES ('bob', 'night-shift', '{}', 2, 2)")
    assert db.execute("SELECT description FROM teams WHERE user_id = 'bob'").fetchone() == ("",)

    # the journal: one row per turn and seq, and no reference that would keep it from going with its conversation
    db.execute("INSERT INTO turn_events (turn_id, seq, ts, user_id, conversation_id, type, body) VALUES ('t_1', 1, 1.5, 'alice', 'c_1', 'turn.started', '{}')")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO turn_events (turn_id, seq, ts, user_id, conversation_id, type, body) VALUES ('t_1', 1, 2.5, 'alice', 'c_1', 'notice', '{}')")
    assert _foreign_keys(db)["turn_events"] == []
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
