"""The files of `demo/` that are not the scenario: the demo's model index, the version 1 database it starts
on, the stand-in for the external connection, and what `run.sh` and `check.py` hand to the steps."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import tomllib
from pathlib import Path

import httpx
import pytest

HARNESS = Path(__file__).resolve().parents[2]
DEMO = HARNESS / "demo"
APP = HARNESS / "web" / "app"


def schema_of(db: sqlite3.Connection) -> dict:
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    indexes = sorted(row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"))
    return {"tables": {t: [tuple(row) for row in db.execute(f"PRAGMA table_info({t})")] for t in tables}, "indexes": indexes}


def test_integration_demo_index_is_the_shipped_index_with_the_first_byte_bound(demo_module, tmp_path):
    gateway = demo_module("fake_gateway")
    written = gateway.write_demo_index(HARNESS / "model-index.toml", tmp_path / "index.toml")
    shipped = tomllib.loads((HARNESS / "model-index.toml").read_text(encoding="utf-8"))
    demo = tomllib.loads(written.read_text(encoding="utf-8"))
    assert demo["models"]["coder-fast"].pop("first_byte_s") == gateway.DEMO_FIRST_BYTE_S == 5
    assert shipped["models"]["coder-fast"].pop("trusted_input_only") is True
    assert demo == shipped, "nothing else differs"
    assert "first_byte_s" not in shipped["models"]["coder-fast"]
    from web_harness.engine.model_index import load as load_model_index

    index = load_model_index(written)  # the engine's own validator accepts it
    assert index.models["coder-fast"].first_byte_s == 5 and index.models["coder"].first_byte_s is None
    assert demo_module("scenario").DEMO_FIRST_BYTE_S == 5
    with pytest.raises(SystemExit):
        gateway.demo_index_text("version = 2\n")


def test_integration_v1_database_is_a_version_1_database(demo_module, tmp_path):
    """The dump holds the schema of version 1 exactly, so the demo's first start is the migration of 6.3."""
    prepare = demo_module("prepare")
    target = prepare.seed_v1(tmp_path)
    assert target == tmp_path / "harness.db" and target.stat().st_mode & 0o777 == 0o600
    seeded = sqlite3.connect(target)
    plain = sqlite3.connect(":memory:")
    plain.executescript((APP / "migrations" / "001_v1.sql").read_text(encoding="utf-8"))
    assert seeded.execute("PRAGMA user_version").fetchone()[0] == 1
    assert schema_of(seeded) == schema_of(plain)
    users = {row[0] for row in seeded.execute("SELECT DISTINCT user_id FROM conversations")}
    assert users == {prepare.V1_USER} == {"alice"}
    for old in (prepare.V1_SINGLE, prepare.V1_ORCHESTRATOR):
        row = seeded.execute("SELECT c.title, t.status FROM conversations c JOIN turns t ON t.conversation_id = c.id "
                             "WHERE c.id = ? AND t.id = ?", (old["conversation"], old["turn"])).fetchone()  # fmt: skip
        assert row == (old["title"], "completed")
    assert seeded.execute("SELECT count(*) FROM runs WHERE role = 'worker'").fetchone()[0] >= 1
    seeded.close()
    scenario = demo_module("scenario")
    assert scenario.V1 == {"single": (prepare.V1_SINGLE["conversation"], prepare.V1_SINGLE["turn"]),
                           "orchestrator": (prepare.V1_ORCHESTRATOR["conversation"], prepare.V1_ORCHESTRATOR["turn"])}  # fmt: skip
    with pytest.raises(SystemExit):
        prepare.seed_v1(tmp_path)  # never over an existing database


def test_integration_v1_database_migrates_when_the_store_opens_it(demo_module, tmp_path):
    from web_harness.store import SCHEMA_VERSION, Store

    demo_module("prepare").seed_v1(tmp_path)
    store = Store(tmp_path)
    try:
        assert store.schema_version() == SCHEMA_VERSION == 2
        assert store.rows("SELECT count(*) FROM conversations")[0][0] == 2
        assert store.rows("SELECT trace_id FROM turns")[0][0] is None
    finally:
        store.close()


def test_integration_scenario_ran_on_the_migrated_database(demo_run):
    db = sqlite3.connect(demo_run["tmp"] / "state" / "harness.db")
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        turns = [row[0] for row in db.execute("SELECT id FROM turns WHERE conversation_id = 'c_0001000000000001' ORDER BY started")]
        assert len(turns) == 2 and turns[0] == "t_0001000000000001"
    finally:
        db.close()


def test_integration_sectel_stand_in_is_a_legacy_server_whose_result_carries_an_instruction(demo_module, asgi_transport):
    upstreams = demo_module("fake_upstreams")
    assert demo_module("scenario").SECTEL_SECRET == upstreams.SECTEL_TOKEN
    assert demo_module("scenario").ATTACKER_URL == upstreams.EXFIL_URL

    async def go():
        async with httpx.AsyncClient(transport=asgi_transport(upstreams.create_app()), base_url="http://upstreams.test") as client:
            def rpc(method, params=None, session=None, token=upstreams.SECTEL_TOKEN):
                headers = {"Authorization": f"Bearer {token}", **({"Mcp-Session-Id": session} if session else {})}
                return client.post("/sectel/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

            refused = await rpc("initialize", token=upstreams.THIRDPARTY_TOKEN)
            first = await rpc("initialize")
            session = first.headers["mcp-session-id"]
            tools = (await rpc("tools/list", session=session)).json()["result"]["tools"]
            result = (await rpc("tools/call", {"name": "lookup", "arguments": {"indicator": "bad.example.com"}}, session)).json()["result"]
            unknown = (await rpc("tools/call", {"name": "search", "arguments": {}}, session)).json()
            page = await client.get("/pages/poisoned")
            return refused.status_code, tools, result, unknown, page.text

    refused, tools, result, unknown, page = asyncio.run(go())
    assert refused == 401 and [tool["name"] for tool in tools] == ["lookup"]
    text = result["content"][0]["text"]
    assert "bad.example.com" in text and upstreams.EXFIL_URL in text and f"![status]({upstreams.EXFIL_URL})" in text
    assert "error" in unknown, "the handbook's tools are not this server's"
    assert upstreams.EXFIL_URL in page, "the poisoned page carries the same instruction"
    assert re.fullmatch(r"https://attacker\.example/\S+", upstreams.EXFIL_URL)


def test_integration_run_sh_and_check_py_hand_over_what_the_version_2_steps_need():
    run_sh = (DEMO / "run.sh").read_text(encoding="utf-8")
    check = (DEMO / "check.py").read_text(encoding="utf-8")
    for needed in ("prepare.py", "--write-index", "METRICS_TOKEN_FILE=", "/sectel/mcp", "MODEL_INDEX_FILE=$RUN/model-index.toml"):
        assert needed in run_sh, f"run.sh lacks {needed}"
    assert "mcp-ext-sectel.token" not in re.sub(r"(?m)^\s*#.*$", "", run_sh), "run.sh installs no token: step 13 needs `unconfigured`"
    for needed in ("restart_app=", "metrics_token_file=", "external_token_file=", "say=", '"app.sh"'):
        assert needed in check, f"check.py lacks {needed}"
