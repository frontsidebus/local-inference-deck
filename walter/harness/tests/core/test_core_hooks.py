"""The store's hooks (16.3) that the file store and the journal are built on, and the hub's observers:
an effect runs in the event's transaction and rolls back with it."""

import asyncio
import json

import pytest

from web_harness import contracts
from web_harness.hub import Hub
from web_harness.store import Store

T0 = 1_800_000_000.0
RUN = "r_00000000000000b1"


def run_started(run_id: str = RUN, **more) -> dict:
    return {"type": "run.started", "run_id": run_id, "parent_run_id": None, "role": "root", "model": "coder",
            "task_type": None, "goal": None, "delegate_call_id": None, **more}  # fmt: skip


def tool_started(kid: str, name: str, arguments: dict, run_id: str = RUN) -> dict:
    return {"type": "tool.started", "run_id": run_id, "tool_call_id": kid, "call_id": "call_" + kid[-2:], "name": name,
            "server": None, "arguments": json.dumps(arguments), "decision": "run"}  # fmt: skip


def tool_completed(kid: str, result: str, data_class: str | None, run_id: str = RUN) -> dict:
    return {"type": "tool.completed", "run_id": run_id, "tool_call_id": kid, "status": "ok", "preview": result[:2000],
            "result_chars": len(result), "truncated": False, "data_class": data_class, "duration_ms": 1, "error": None,
            "child_run_id": None, "private": {"result": result}}  # fmt: skip


@pytest.fixture
def world(tmp_path):
    """A store with one conversation of alice and one running turn in it."""
    store = Store(tmp_path / "state")
    cid = store.create_conversation("alice", mode="single", model="coder", title=None,
                                    options={"web": True, "servers": []}, now=T0)["id"]  # fmt: skip
    tid = contracts.new_id("turn")
    store.insert_turn(turn_id=tid, cid=cid, user_id="alice", client_id="a", mode="single", model="coder",
                      text="hello", now=T0)  # fmt: skip
    where = {"turn_id": tid, "conversation_id": cid, "user_id": "alice", "ts": T0 + 1}
    yield store, cid, tid, where
    store.close()


def test_an_effect_runs_in_the_event_s_transaction_with_the_hub_s_seq(world):
    store, cid, tid, where = world
    seen: list[tuple] = []

    def effect(db, event, *, seq, turn_id, cid, user_id, ts):
        # the store's own effect ran first, in this same transaction: its row is visible and not yet committed
        assert db.in_transaction
        row = db.execute("SELECT status FROM runs WHERE id = ?", (event["run_id"],)).fetchone()
        seen.append((event["type"], seq, turn_id, cid, user_id, ts, row["status"]))
        db.execute("INSERT INTO audit (ts, actor, action, detail) VALUES (?, 'effect', 'saw', '{}')", (ts,))

    store.on_event("run.started", effect)
    store.apply_event(run_started(), seq=2, **where)
    assert seen == [("run.started", 2, tid, cid, "alice", T0 + 1, "running")]
    assert len(store.rows("SELECT 1 FROM audit WHERE actor = 'effect'")) == 1
    store.apply_event({"type": "step.started", "run_id": RUN, "step": 1}, seq=3, **where)  # another type: not called
    assert len(seen) == 1


def test_a_failing_effect_rolls_the_event_back(world):
    store, cid, tid, where = world

    def writes(db, event, **kw):
        db.execute("INSERT INTO audit (ts, actor, action, detail) VALUES (0, 'effect', 'wrote', '{}')")

    def fails(db, event, **kw):
        raise RuntimeError("the effect failed")

    store.on_event("run.started", writes)
    store.on_event("run.started", fails)
    with pytest.raises(RuntimeError):
        store.apply_event(run_started(), seq=2, **where)
    # neither the store's own row nor what the first effect wrote is there: one transaction
    assert store.rows("SELECT 1 FROM runs") == [] and store.rows("SELECT 1 FROM audit") == []
    assert not store._db.in_transaction
    store.apply_event({"type": "step.started", "run_id": RUN, "step": 1}, seq=2, **where)  # the store still works


def test_the_star_effect_gets_every_event_but_the_deltas_after_the_typed_ones(world):
    store, cid, tid, where = world
    order: list[str] = []
    store.on_event("*", lambda db, e, **kw: order.append(f"*:{e['type']}:{kw['seq']}"))
    store.on_event("run.started", lambda db, e, **kw: order.append(f"typed:{e['type']}:{kw['seq']}"))
    store.apply_event(run_started(), seq=1, **where)
    store.apply_event({"type": "step.started", "run_id": RUN, "step": 1}, seq=2, **where)  # no effect of the store's own
    store.apply_event({"type": "text.delta", "run_id": RUN, "message_id": "m_00000000000000b1", "text": "x"}, seq=3, **where)
    store.apply_event({"type": "reasoning.delta", "run_id": RUN, "message_id": "m_00000000000000b1", "text": "x"}, seq=4, **where)
    store.apply_event({"type": "notice", "level": "info", "code": "server_down", "message": "m", "run_id": None}, seq=5, **where)
    assert order == ["typed:run.started:1", "*:run.started:1", "*:step.started:2", "*:notice:5"]
    assert set(contracts.DELTA_TYPES) == {"text.delta", "reasoning.delta"}


def test_tx_commits_or_rolls_back_and_rows_reads(world):
    store, cid, tid, where = world
    with store.tx() as db:
        db.execute("INSERT INTO audit (ts, actor, action, detail) VALUES (0, 'alice', 'kept', '{}')")
    with pytest.raises(ValueError):
        with store.tx() as db:
            db.execute("INSERT INTO audit (ts, actor, action, detail) VALUES (0, 'alice', 'lost', '{}')")
            raise ValueError("no")
    assert [r["action"] for r in store.rows("SELECT action FROM audit")] == ["kept"]
    assert asyncio.run(store.a.rows("SELECT COUNT(*) AS n FROM audit WHERE actor = ?", ("alice",)))[0]["n"] == 1


def test_running_turn_is_the_conversation_s_running_turn(world):
    store, cid, tid, where = world
    other = store.create_conversation("alice", mode="single", model="coder", title=None,
                                      options={"web": True, "servers": []}, now=T0)["id"]  # fmt: skip
    with store.tx() as db:
        assert store.running_turn(db, cid) == tid and store.running_turn(db, other) is None
    done = {"type": "turn.completed", "status": "completed", "reason": None, "usage": {}, "cost_usd": 0.0,
            "cost_known": True, "fallback": False, "duration_ms": 1, "taint": []}  # fmt: skip
    store.apply_event(done, seq=9, **where)
    with store.tx() as db:
        assert store.running_turn(db, cid) is None


def test_turn_classes_joins_the_conversation_the_runs_and_the_tool_calls(world):
    """9.12 "save as file": read from rows, so a worker's taint counts although it never reached the
    conversation."""
    store, cid, tid, where = world
    worker = "r_00000000000000b2"
    store.apply_event(run_started(taint=["external"]), seq=1, **where)
    store.apply_event(run_started(worker, role="worker", parent_run_id=RUN, taint=[]), seq=2, **where)
    store.apply_event(tool_started("k_00000000000000b1", "web_fetch", {"url": "https://www.example.com/"}, worker), seq=3, **where)
    store.apply_event(tool_completed("k_00000000000000b1", "page", "hostile", worker), seq=4, **where)
    store.apply_event({"type": "taint.changed", "taint": ["private"]}, seq=5, **where)
    with store.tx() as db:
        assert store.turn_classes(db, tid) == ["external", "hostile", "private"]
        assert store.turn_classes(db, "t_00000000000000ff") == []  # an unknown turn has no class
    # run.completed reports the run's taint last: it replaces what run.started stored, and a run.completed
    # without the key (an engine of version 1) keeps it
    done = {"type": "run.completed", "run_id": worker, "status": "completed", "reason": None, "steps": 1, "usage": {},
            "cost_usd": 0.0, "model_answered": "coder", "fallback": False}  # fmt: skip
    store.apply_event({**done, "taint": ["confidential", "hostile"]}, seq=6, **where)
    store.apply_event({**done, "run_id": RUN}, seq=7, **where)
    taints = {r["id"]: json.loads(r["taint"]) for r in store.rows("SELECT id, taint FROM runs")}
    assert taints == {RUN: ["external"], worker: ["confidential", "hostile"]}
    with store.tx() as db:
        assert store.turn_classes(db, tid) == ["confidential", "external", "hostile", "private"]


def file_calls(store, where) -> None:
    store.apply_event(run_started(), seq=1, **where)
    calls = [
        ("k_00000000000000c1", "file_read", {"name": "access.log"}, "line of access.log"),
        ("k_00000000000000c2", "file_read", {"name": "notes.md", "start_line": 3}, "line of notes.md"),
        ("k_00000000000000c3", "file_search", {"query": "error"}, "access.log:3: error"),
        ("k_00000000000000c4", "web_fetch", {"url": "https://www.example.com/access.log"}, "a page"),
    ]
    seq = 2
    for kid, name, arguments, result in calls:
        store.apply_event(tool_started(kid, name, arguments), seq=seq, **where)
        store.apply_event(tool_completed(kid, result, "external"), seq=seq + 1, **where)
        seq += 2


def results(store) -> dict[str, str]:
    return {r["id"][-2:]: r["result"] for r in store.rows("SELECT id, result FROM tool_calls")}


def test_scrub_tool_results_of_one_file_and_of_the_conversation(world):
    store, cid, tid, where = world
    file_calls(store, where)
    with store.tx() as db:
        assert store.scrub_tool_results(db, "c_00000000000000ff", file_name=None, text="[gone]") == 0  # another conversation
        changed = store.scrub_tool_results(db, cid, file_name="access.log", text="[removed with the file]")
    # the read of that file and every search; the read of another file and other tools stay
    assert changed == 2
    assert results(store) == {"c1": "[removed with the file]", "c2": "line of notes.md",
                              "c3": "[removed with the file]", "c4": "a page"}  # fmt: skip
    with store.tx() as db:
        assert store.scrub_tool_results(db, cid, file_name=None, text="[removed with the conversation]") == 3
    assert results(store)["c2"] == "[removed with the conversation]" and results(store)["c4"] == "a page"
    item = store.get_tool_call("alice", "k_00000000000000c2")
    assert item["result"] == "[removed with the conversation]"


def test_deleting_a_conversation_scrubs_file_results_and_runs_the_effects_in_one_transaction(world):
    store, cid, tid, where = world
    file_calls(store, where)
    seen: list[tuple] = []

    def effect(db, conversation_id, now):
        assert db.in_transaction
        deleted = db.execute("SELECT deleted FROM conversations WHERE id = ?", (conversation_id,)).fetchone()[0]
        seen.append((conversation_id, now, deleted))
        if len(seen) == 1:
            raise RuntimeError("the effect failed")

    store.on_delete_conversation(effect)
    with pytest.raises(RuntimeError):
        store.delete_conversation("alice", cid, T0 + 5)
    # rolled back with its effect: the conversation is still there, with its results
    assert store.get_conversation("alice", cid) is not None and results(store)["c1"] == "line of access.log"
    assert store.delete_conversation("bob", cid, T0 + 5) is False and len(seen) == 1  # not bob's: no effect runs
    assert store.delete_conversation("alice", cid, T0 + 6) is True
    assert seen[1] == (cid, T0 + 6, T0 + 6)
    assert store.get_conversation("alice", cid) is None
    assert results(store) == {"c1": "[removed with the conversation]", "c2": "[removed with the conversation]",
                              "c3": "[removed with the conversation]", "c4": "a page"}  # fmt: skip
    assert store.delete_conversation("alice", cid, T0 + 7) is False and len(seen) == 2  # already deleted


def test_the_new_columns_are_written_from_the_optional_keys(world):
    store, cid, tid, where = world
    selection = {"policy": "chain", "requested": "coder-fast", "chosen": "coder-fast", "reason": "first_choice"}
    store.apply_event(run_started(selection=selection, max_steps=12, taint=["external"], swarm_id="s_00000000000000b1",
                                  member="reviewer#2", round=1, after=["r_00000000000000b0"]), seq=1, **where)  # fmt: skip
    moved = {**selection, "chosen": "coder", "reason": "failover"}
    store.apply_event({"type": "model.failover", "run_id": RUN, "from": "coder-fast", "to": "coder",
                       "reason": "not_answering", "selection": moved}, seq=2, **where)  # fmt: skip
    store.apply_event({**tool_started("k_00000000000000d1", "artifact_write", {"name": "report.md"}), "rule": "none", "step": 1},
                      seq=3, **where)  # fmt: skip
    artifact = {"file_id": "f_00000000000000d1", "name": "report.md", "version": 2}
    timing = {"queue_ms": 0, "approval_ms": 0, "exec_ms": 6}
    store.apply_event({**tool_completed("k_00000000000000d1", "wrote report.md v2", "internal"), "timing": timing,
                       "artifact": {**artifact, "content": "must not be stored"}}, seq=4, **where)  # fmt: skip
    run = store.rows("SELECT * FROM runs")[0]
    assert run["model_requested"] == "coder" and json.loads(run["selection"]) == moved
    assert (run["max_steps"], run["swarm_id"], run["member"], run["round"]) == (12, "s_00000000000000b1", "reviewer#2", 1)
    assert json.loads(run["after"]) == ["r_00000000000000b0"] and json.loads(run["taint"]) == ["external"]
    call = store.rows("SELECT * FROM tool_calls")[0]
    assert call["rule"] == "none" and json.loads(call["timing"]) == timing
    assert json.loads(call["artifact"]) == artifact  # the three keys of 6.2 and nothing else
    item = store.get_tool_call("alice", "k_00000000000000d1")
    assert item["artifact"] == artifact and item["rule"] == "none" and item["timing"] == timing


def test_hub_observers_get_the_wire_event_after_the_store_write_and_cannot_fail_a_turn(world, caplog):
    store, cid, tid, where = world
    seen: list[tuple] = []

    def observer(event, state):
        stored = store.rows("SELECT COUNT(*) AS n FROM runs")[0]["n"] + store.rows("SELECT COUNT(*) AS n FROM tool_calls")[0]["n"]
        seen.append((event["type"], event["seq"], "private" in event, state.mode, stored, len(state.events)))

    def broken(event, state):
        raise RuntimeError("marker-in-the-exception-text")

    async def go():
        hub = Hub(store, lambda: T0 + 2, observers=[broken, observer])
        state = hub.open(tid, cid, "alice", [], "swarm", "0123456789abcdef0123456789abcdef")
        assert state.mode == "swarm"
        started = await hub.emit(state, {"type": "turn.started", "mode": "swarm", "model": "coder", "limits": {}})
        await hub.emit(state, run_started())
        await hub.emit(state, tool_started("k_00000000000000e1", "file_read", {"name": "a.md"}))
        await hub.emit(state, tool_completed("k_00000000000000e1", "text of a.md", "external"))
        await hub.emit(state, {"type": "text.delta", "run_id": RUN, "message_id": "m_00000000000000e1", "text": "x"})
        return started, state

    with caplog.at_level("ERROR", logger="web_harness.hub"):
        started, state = asyncio.run(go())
    # the trace id is the core's: on the wire even when the engine left the optional key out
    assert started["trace_id"] == "0123456789abcdef0123456789abcdef" and state.trace_id == started["trace_id"]
    assert seen == [("turn.started", 1, False, "swarm", 0, 1), ("run.started", 2, False, "swarm", 1, 2),
                    ("tool.started", 3, False, "swarm", 2, 3), ("tool.completed", 4, False, "swarm", 2, 4),
                    ("text.delta", 5, False, "swarm", 2, 5)]  # fmt: skip
    assert len(state.events) == 5  # the observer that raises stopped nothing
    logged = [r.getMessage() for r in caplog.records]
    assert logged and all("RuntimeError" in line and "marker" not in line for line in logged)  # the class name only


def test_the_hub_passes_the_seq_it_is_about_to_assign(world):
    store, cid, tid, where = world
    seqs: list[tuple[str, int]] = []
    store.on_event("*", lambda db, e, **kw: seqs.append((e["type"], kw["seq"])))

    async def go():
        hub = Hub(store, lambda: T0 + 2)
        state = hub.open(tid, cid, "alice", [])
        await hub.emit(state, {"type": "turn.started", "mode": "single", "model": "coder", "limits": {}})
        await hub.emit(state, run_started())
        await hub.emit(state, {"type": "text.delta", "run_id": RUN, "message_id": "m_00000000000000e1", "text": "x"})
        await hub.emit(state, {"type": "step.started", "run_id": RUN, "step": 1})
        return [e["seq"] for e in state.events]

    assert asyncio.run(go()) == [1, 2, 3, 4]
    assert seqs == [("turn.started", 1), ("run.started", 2), ("step.started", 4)]  # the gap is where the delta was
