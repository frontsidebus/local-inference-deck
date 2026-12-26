"""Put the demo's version 1 database where the app will open it (ARCHITECTURE.md 6.3, 15.3, step A3.16).

`harness-v1.sql` is a version 1 database as text: the schema of version 1 and two conversations of the user
`alice`. `seed_v1` builds `harness.db` from it in a state directory that has none yet, so the app's first
start is a migration, and the acceptance steps find the old conversations in the migrated file.

    python3 prepare.py --state-dir <the app's STATE_DIR>
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path

V1_DUMP = Path(__file__).resolve().parent / "harness-v1.sql"
DB_NAME = "harness.db"
# what the dump holds, for the step that looks for it
V1_USER = "alice"
V1_SINGLE = {"conversation": "c_0001000000000001", "turn": "t_0001000000000001", "title": "Version 1: log retention"}
V1_ORCHESTRATOR = {"conversation": "c_0001000000000002", "turn": "t_0001000000000002",
                   "title": "Version 1: an orchestrated turn"}  # fmt: skip


def seed_v1(state_dir: Path) -> Path:
    """Write `<state_dir>/harness.db` (mode 0600) as a version 1 database. Refuses to replace a file."""
    state_dir = Path(state_dir)
    target = state_dir / DB_NAME
    if target.exists():
        raise SystemExit(f"{target} exists already; the version 1 database is only for a fresh state directory")
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(target, isolation_level=None)
    try:
        db.executescript(V1_DUMP.read_text(encoding="utf-8"))
        version = db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()
    if version != 1:
        raise SystemExit(f"{V1_DUMP.name} did not give a version 1 database (user_version {version})")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the demo's state directory with a version 1 database.")
    parser.add_argument("--state-dir", type=Path, required=True)
    seed_v1(parser.parse_args().state_dir)


if __name__ == "__main__":
    main()
