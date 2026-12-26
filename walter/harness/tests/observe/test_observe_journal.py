"""The turn journal (section 9.13): one row per non-delta event, no text, a row cap, retention, and the
trace route."""

import asyncio
import json

from web_harness import contracts
from web_harness.journal import ALWAYS_WRITTEN, Journal

DAY = 86_400.0


def value(samples, name, **labels) -> float:
    return samples.get((name, tuple(sorted(labels.items()))), 0.0)


def test_one_row_per_non_delta_event_with_the_hub_s_seq(kit):
    h = kit.harness()
    for name, mode, model in (("turn-single", "single", "coder"),
                              ("turn-orchestrator", "orchestrator", "frontier/claude-fable-5-2"),
                              ("turn-swarm", "single", "coder")):  # fmt: skip
        cid = h.conversation(mode=mode, model=model)
        more = {"swarm": {"team": "review-panel"}} if name == "turn-swarm" else {}
        h.clock.advance(1.5)
        tid, events = h.run(cid, kit.script(name), **more)
        kept = [e for e in events if e["type"] not in contracts.DELTA_TYPES]
        assert len(kept) < len(events)  # each transcript has deltas
        rows = h.journal_rows(tid)
        assert [(r["seq"], r["type"]) for r in rows] == [(e["seq"], e["type"]) for e in kept]
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))  # so the gaps are the deltas
        assert not [r for r in rows if r["type"] in contracts.DELTA_TYPES]
        offered: dict[str, list] = {}
        for row, event in zip(rows, kept):
            assert row["ts"] == event["ts"] and row["turn_id"] == tid
            assert row["user_id"] == "alice" and row["conversation_id"] == cid
            if event["type"] == "run.tools":
                offered[event["run_id"]] = event["offered"]
            body = json.loads(row["body"])
            assert body == contracts.journal_body(event, offered.get(event.get("run_id"), ()))
            assert set(body) <= set(contracts.JOURNAL_KEYS[event["type"]])
            assert not set(body) & set(contracts.TEXT_KEYS) and not set(body) & set(contracts.ENVELOPE_KEYS)

        trace = h.get(f"/api/v1/turns/{tid}/trace")
        assert trace.status_code == 200
        body = trace.json()
        assert set(body) == {"turn_id", "trace_id", "complete", "events"}
        assert body["turn_id"] == tid and body["complete"] is True
        assert body["trace_id"] == h.get(f"/api/v1/turns/{tid}").json()["trace_id"] == events[0]["trace_id"]
        assert [(e["seq"], e["ts"], e["turn_id"], e["type"]) for e in body["events"]] == [
            (e["seq"], e["ts"], tid, e["type"]) for e in kept]  # fmt: skip
        for stored, live in zip(body["events"], kept):
            for key, item in stored.items():  # what the journal kept of an enumeration, an id or a number is the event's
                if key in ("run_id", "parent_run_id", "role", "model", "status", "step", "usage", "selection", "timing",
                           "swarm_id", "member", "round", "after", "decision", "rule", "pattern", "members", "taint",
                           "waiting_for", "from", "to", "phase", "done", "total", "tally", "verdict", "mode"):  # fmt: skip
                    assert item == live[key], (stored["type"], key)
        # an offered tool keeps its name, in the call and in the message that asked for it
        names = [e["name"] for e in body["events"] if e["type"] == "tool.started"]
        assert names == [e["name"] for e in kept if e["type"] == "tool.started"] and "other" not in names
        # the graph's edges and the timeline's times survive
        if name == "turn-swarm":
            started = [e for e in body["events"] if e["type"] == "run.started"]
            assert [e["member"] for e in started] == [None, "reviewer#1", "reviewer#2", "reviewer#3"]
            assert all(e["selection"]["chosen"] == e["model"] for e in started)
            done = [e for e in body["events"] if e["type"] == "swarm.completed"][0]
            assert done["tally"]["approve"] == 2 and done["verdict"] == "approve" and done["runs"] == 3
            attached = [e for e in body["events"] if e["type"] == "files.attached"][0]
            assert attached["files"] == [{"file_id": attached["files"][0]["file_id"], "version": 1, "chars": 1840,
                                          "lines": 52, "classes": ["external"], "inline": "full"}]  # fmt: skip
            written = [e for e in body["events"] if e["type"] == "artifact.written"][0]
            assert "name" not in written and "meta" not in written and written["kind"] == "markdown"


def test_journal_holds_no_canary(kit):
    """A marker in every text field of a turn, in the items of a map swarm, in a tool name the model
    invented and in a refused artifact name: none is in the table or in the trace."""
    h = kit.harness()
    script, markers = kit.marked_script("turn-swarm")
    assert len(markers) > 40 and kit.INVENTED_TOOL in markers
    planted = json.dumps(script)
    for marker in markers:
        assert marker in planted  # each marker really is in the stream
    for needle in ("item", "refused", "upload", "title", "content", "result", "error", "goal", "arguments", "preview"):
        assert any(needle in m for m in markers), needle
    cid = h.conversation()
    items = ["CANARYREQUESTITEM first", "CANARYREQUESTITEM second"]
    tid, events = h.run(cid, script, text="CANARYREQUESTTEXT what is in the note?",
                        swarm={"pattern": "map", "roles": ["review"], "items": items})  # fmt: skip
    assert any(e["type"] == "tool.completed" and e["status"] == "error" for e in events)  # a failing tool is in it
    rows = h.journal_rows(tid)
    assert len(rows) == len([e for e in events if e["type"] not in contracts.DELTA_TYPES])
    table = json.dumps(rows)
    for marker in markers + ["CANARY", "canary"]:
        assert marker not in table, marker
    # what was reduced instead
    bodies = {(r["seq"]): json.loads(r["body"]) for r in rows}
    by_type = lambda kind: [json.loads(r["body"]) for r in rows if r["type"] == kind]  # noqa: E731
    assert by_type("turn.started")[0]["swarm"] == {"pattern": "map", "roles": ["review"], "items": 2}
    assert {b["name"] for b in by_type("tool.started")} == {"swarm", "other"}
    assert [name for b in by_type("message.completed") for name in b["tool_calls"]] == ["swarm", "other", "other"]
    assert [b["error"] for b in by_type("tool.completed") if b["error"]] == [{"code": "internal"}]
    assert all("name" not in f for b in by_type("files.attached") for f in b["files"])
    assert [b["artifact"] for b in by_type("tool.completed") if b["artifact"]] == [
        {"file_id": by_type("artifact.written")[0]["file_id"], "version": 1}]  # fmt: skip
    assert by_type("notice") == [{"level": "warn", "code": "model_down", "run_id": by_type("notice")[0]["run_id"]}]
    assert all(len(v) <= contracts.JOURNAL_STRING_CHARS for b in bodies.values() for v in b.values() if isinstance(v, str))

    # the trace gives the owner the goal back, from `runs`, and nothing else of the text
    trace = h.get(f"/api/v1/turns/{tid}/trace").json()
    goals = {e["run_id"]: e["goal"] for e in events if e["type"] == "run.started"}
    assert sum(1 for g in goals.values() if g) == 3
    for event in trace["events"]:
        if event["type"] == "run.started":
            assert event["goal"] == goals[event["run_id"]]
            event["goal"] = None
        else:
            assert "goal" not in event
    without_goals = json.dumps(trace)
    for marker in markers + ["CANARY"]:
        assert marker not in without_goals, marker


def test_a_tool_name_is_kept_only_when_the_run_was_offered_it(kit):
    """`offered` is per run: a name offered to one worker is still `other` in a worker that was not offered it."""
    h = kit.harness()
    script = kit.script("turn-orchestrator")
    root, first, second = [e for e in script if e["type"] == "run.tools"]
    assert "web_search" in second["offered"] and "web_search" not in first["offered"]
    snapshot = "telemetry__telemetry_snapshot"
    assert snapshot in first["offered"]
    position = max(script.index(first), script.index(second)) + 1

    def call(run_id: str, name: str) -> list[dict]:
        kid = contracts.new_id("tool_call")
        return [
            {"type": "tool.started", "run_id": run_id, "tool_call_id": kid, "call_id": "call_x", "name": name,
             "server": None, "arguments": "{}", "decision": "deny", "rule": "not_offered"},
            {"type": "tool.completed", "run_id": run_id, "tool_call_id": kid, "status": "denied", "preview": "",
             "result_chars": 0, "truncated": False, "data_class": None, "duration_ms": 0, "error": None,
             "child_run_id": None, "private": {"result": ""}},
        ]  # fmt: skip

    # the first worker calls the second's tool, the second the first's, and each calls an engine tool
    extra = [*call(first["run_id"], "web_search"), *call(second["run_id"], snapshot),
             *call(first["run_id"], "delegate"), *call(second["run_id"], "swarm")]  # fmt: skip
    script[position:position] = extra
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    tid, events = h.run(cid, script)
    started = [json.loads(r["body"]) for r in h.journal_rows(tid) if r["type"] == "tool.started"]
    names = lambda run: [b["name"] for b in started if b["run_id"] == run["run_id"]]  # noqa: E731
    assert names(root) == ["delegate", "delegate"]
    assert names(first) == ["other", "delegate", snapshot]  # an engine tool keeps its name anyway
    assert names(second) == ["other", "swarm", "web_search"]
    # the memory of offered names goes with the turn
    assert h.core.journal._offered == {}


def test_row_cap_and_complete_false(kit):
    h = kit.harness()
    script = kit.script("turn-swarm")
    kept = [e for e in script if e["type"] not in contracts.DELTA_TYPES]
    cap = 20
    h.core.journal.cap = cap
    cid = h.conversation()
    tid, events = h.run(cid, script, swarm={"team": "review-panel"})
    rows = h.journal_rows(tid)
    first, beyond = rows[:cap], rows[cap:]
    assert [r["type"] for r in first] == [e["type"] for e in kept[:cap]]
    assert beyond and {r["type"] for r in beyond} <= set(ALWAYS_WRITTEN)
    assert [r["type"] for r in beyond] == [e["type"] for e in kept[cap:] if e["type"] in ALWAYS_WRITTEN]
    assert rows[-1]["type"] == "turn.completed"  # the turn still closes in the journal
    dropped = len(kept) - len(rows)
    assert dropped > 0
    trace = h.get(f"/api/v1/turns/{tid}/trace").json()
    assert trace["complete"] is False and len(trace["events"]) == len(rows)
    samples = kit.parse(h.scrape().text)
    assert value(samples, "harness_journal_rows_dropped_total") == dropped
    # the turn itself is whole: the cap is the journal's, not the store's
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "completed"
    stored = [t for t in h.get(f"/api/v1/conversations/{cid}").json()["turns"] if t["id"] == tid][0]
    assert len(stored["runs"]) == 4 and stored["swarms"][0]["status"] == "completed"

    # exactly at the cap is complete, and so is a turn whose only rows beyond the cap are its own closing
    # events; a turn of which an event was left out is not, and keeps its closing events
    assert contracts.limit("JOURNAL_EVENTS_PER_TURN") == 4_000
    single = kit.script("turn-single")
    count = len([e for e in single if e["type"] not in contracts.DELTA_TYPES])
    assert [e["type"] for e in single[-2:]] == ["run.completed", "turn.completed"]
    for cap, complete, rows in ((count, True, count), (count + 1, True, count), (count - 1, True, count),
                                (count - 2, True, count), (count - 3, False, count - 1), (0, False, 2)):  # fmt: skip
        h.core.journal.cap = cap
        h.clock.advance(11)  # six starts a minute
        before = value(kit.parse(h.scrape().text), "harness_journal_rows_dropped_total")
        tid, _ = h.run(h.conversation(), kit.script("turn-single"))
        trace = h.get(f"/api/v1/turns/{tid}/trace").json()
        assert trace["complete"] is complete, cap
        assert len(trace["events"]) == rows, cap
        assert trace["events"][-1]["type"] == "turn.completed"
        left_out = value(kit.parse(h.scrape().text), "harness_journal_rows_dropped_total") - before
        assert left_out == count - rows and (left_out == 0) is complete, cap  # incomplete exactly when a row was dropped
        assert not any(k.startswith("_") for e in trace["events"] for k in e), cap  # the mark never leaves the table
        assert h.core.journal._dropped == {}
    # a turn that a restart interrupted at the cap simply ends, and is not called complete
    with h.core.store.tx() as db:
        db.execute("DELETE FROM turn_events WHERE turn_id = ? AND type = 'turn.completed'", (tid,))
        db.execute("DELETE FROM turn_events WHERE turn_id = ? AND type = 'run.completed'", (tid,))
    assert h.get(f"/api/v1/turns/{tid}/trace").json() == {
        "turn_id": tid, "trace_id": trace["trace_id"], "complete": False, "events": []}  # fmt: skip
    assert Journal.__init__.__kwdefaults__ == {"metrics": None}


def test_retention(kit):
    h = kit.harness()
    assert h.core.settings.get("retention.journal_days") == 30
    cid = h.conversation()
    old, _ = h.run(cid, kit.script("turn-orchestrator"))
    h.clock.advance(20 * DAY)
    mid, _ = h.run(cid, kit.script("turn-orchestrator"))
    h.clock.advance(11 * DAY)  # the first turn is 31 days old, the second 11
    new, _ = h.run(cid, kit.script("turn-orchestrator"))
    counts = {tid: len(h.journal_rows(tid)) for tid in (old, mid, new)}
    assert all(counts.values())

    removed = h.client.portal.call(h.core.journal.prune)
    assert removed == counts[old]
    assert h.journal_rows(old) == [] and len(h.journal_rows(mid)) == counts[mid] and len(h.journal_rows(new)) == counts[new]
    assert h.client.portal.call(h.core.journal.prune) == 0
    # the turn is still there; its trace is empty, and says that a journal there was is gone
    trace = h.get(f"/api/v1/turns/{old}/trace")
    assert trace.status_code == 200 and trace.json()["events"] == [] and trace.json()["turn_id"] == old
    assert trace.json()["complete"] is False and contracts.TRACE_ID_RE.match(trace.json()["trace_id"])
    assert h.get(f"/api/v1/turns/{new}/trace").json()["complete"] is True
    assert h.get(f"/api/v1/turns/{old}").json()["status"] == "completed"

    # the admin setting shortens it: rows older than 7 days go at the next pruning
    r = h.request("PUT", "/api/v1/admin/settings", "root-admin", body={"retention.journal_days": 7})
    assert r.status_code == 200, r.text
    assert h.client.portal.call(h.core.journal.prune) == counts[mid]
    assert h.journal_rows(mid) == [] and len(h.journal_rows(new)) == counts[new]


def test_a_trace_that_lost_its_head_to_retention_is_not_complete(kit):
    """Retention deletes row by row: a turn that straddles the cut-off keeps its tail, and says so."""
    h = kit.harness()
    cid = h.conversation()
    tid, _ = h.run(cid, kit.script("turn-swarm"), swarm={"team": "review-panel"})
    rows = h.journal_rows(tid)
    whole = h.get(f"/api/v1/turns/{tid}/trace").json()
    assert whole["complete"] is True and whole["events"][0]["type"] == "turn.started" and len(rows) > 10
    half = len(rows) // 2
    with h.core.store.tx() as db:  # the first half of the turn is 31 days old, the rest is not
        db.execute("UPDATE turn_events SET ts = ts - ? WHERE turn_id = ? AND seq <= ?", (31 * DAY, tid, rows[half - 1]["seq"]))
    assert h.client.portal.call(h.core.journal.prune) == half
    trace = h.get(f"/api/v1/turns/{tid}/trace").json()
    assert len(trace["events"]) == len(rows) - half and trace["events"][0]["type"] != "turn.started"
    assert trace["events"][-1]["type"] == "turn.completed"
    assert trace["complete"] is False
    # a turn that lost every row had a journal (it has a trace id, and it ended): the whole of it is missing.
    # Only a turn of version 1, which never had one, is empty and complete.
    with h.core.store.tx() as db:
        db.execute("UPDATE turn_events SET ts = ts - ? WHERE turn_id = ?", (31 * DAY, tid))
    assert h.client.portal.call(h.core.journal.prune) == len(rows) - half
    assert h.get(f"/api/v1/turns/{tid}/trace").json() == {
        "turn_id": tid, "trace_id": whole["trace_id"], "complete": False, "events": []}  # fmt: skip
    with h.core.store.tx() as db:
        db.execute("UPDATE turns SET trace_id = NULL WHERE id = ?", (tid,))
    assert h.get(f"/api/v1/turns/{tid}/trace").json() == {"turn_id": tid, "trace_id": None, "complete": True, "events": []}


def test_a_turn_the_core_closed_before_its_first_event_has_a_complete_trace(kit):
    """The engine raises before `turn.started`: the core closes the turn, and its journal is the one row
    `turn.completed` with seq 1. Nothing was left out and nothing was deleted, so the trace is complete: a
    journal lacks its head when its first row is not the turn's first event, whatever type that is."""
    h = kit.harness()

    async def broken(request, emit, control):
        raise RuntimeError("before the first event")

    replay, h.engine.run_turn = h.engine.run_turn, broken
    cid = h.conversation()
    r = h.request("POST", f"/api/v1/conversations/{cid}/turns", body={"text": "hello", "client_id": "c-broken"})
    assert r.status_code == 202, r.text
    tid = r.json()["turn_id"]
    h.wait_for(lambda: h.get(f"/api/v1/turns/{tid}").json()["status"] == "failed")
    h.engine.run_turn = replay
    trace = h.get(f"/api/v1/turns/{tid}/trace").json()
    assert [(e["type"], e["seq"]) for e in trace["events"]] == [("turn.completed", 1)]
    assert trace["complete"] is True
    # a running turn that has emitted nothing yet is complete so far: nothing is missing
    with h.core.store.tx() as db:
        db.execute("DELETE FROM turn_events WHERE turn_id = ?", (tid,))
        db.execute("UPDATE turns SET status = 'running' WHERE id = ?", (tid,))
    assert h.get(f"/api/v1/turns/{tid}/trace").json()["complete"] is True
    with h.core.store.tx() as db:
        db.execute("UPDATE turns SET status = 'failed' WHERE id = ?", (tid,))
    assert h.get(f"/api/v1/turns/{tid}/trace").json()["complete"] is False


def test_retention_runs_at_start(kit):
    """Rows past retention are deleted when the app starts (and then once a day)."""
    h = kit.harness()
    cid = h.conversation()
    tid, _ = h.run(cid, kit.script("turn-single"))
    kept, _ = h.run(cid, kit.script("turn-single"))
    with h.core.store.tx() as db:
        db.execute("UPDATE turn_events SET ts = ts - ? WHERE turn_id = ?", (31 * DAY, tid))
    h.close()

    from web_harness.main import JOURNAL_PRUNE_S, create_app
    from starlette.testclient import TestClient

    assert JOURNAL_PRUNE_S == DAY
    app = create_app(h.config, engine=h.engine, toolbox=h.toolbox, clock=h.clock)
    with TestClient(app):
        store = app.state.core.store
        left = h.wait_for(lambda: {r["turn_id"] for r in store.rows("SELECT DISTINCT turn_id FROM turn_events")} == {kept})
        assert left


def test_rows_go_with_their_conversation(kit):
    h = kit.harness()
    mine, other, bobs = h.conversation(), h.conversation(), h.conversation("bob")
    tid, _ = h.run(mine, kit.script("turn-swarm"), swarm={"team": "review-panel"})
    h.run(mine, kit.script("turn-single"))
    kept, _ = h.run(other, kit.script("turn-single"))
    bob_turn, _ = h.run(bobs, kit.script("turn-single"), "bob")
    assert {r["conversation_id"] for r in h.journal_rows()} == {mine, other, bobs}

    # bob cannot delete alice's conversation, and nothing of the journal goes
    before = len(h.journal_rows())
    assert h.request("DELETE", f"/api/v1/conversations/{mine}", "bob").status_code == 404
    assert len(h.journal_rows()) == before

    assert h.request("DELETE", f"/api/v1/conversations/{mine}").status_code == 204
    assert {r["conversation_id"] for r in h.journal_rows()} == {other, bobs}
    assert {r["turn_id"] for r in h.journal_rows()} == {kept, bob_turn}
    assert h.get(f"/api/v1/turns/{tid}/trace").status_code == 404  # and the trace with it
    assert h.get(f"/api/v1/turns/{kept}/trace").status_code == 200

    # the delete effect runs in the transaction that deletes the conversation: when that fails, the rows stay
    def failing(db, conversation_id, now):
        raise RuntimeError("a later effect failed")

    h.core.store.on_delete_conversation(failing)
    before = len(h.journal_rows(kept))
    assert h.request("DELETE", f"/api/v1/conversations/{other}").status_code == 500
    assert len(h.journal_rows(kept)) == before and h.get(f"/api/v1/conversations/{other}").status_code == 200


def test_the_journal_row_is_in_the_transaction_of_the_event(kit):
    """An event whose durable effect fails leaves no journal row, and the journal never fails an event."""
    h = kit.harness()
    store, journal = h.core.store, h.core.journal
    cid = h.conversation()
    tid, events = h.run(cid, kit.script("turn-single"))
    before = len(h.journal_rows())
    started = next(e for e in kit.script("turn-single") if e["type"] == "run.started")
    again = {**started, "run_id": next(e["run_id"] for e in events if e["type"] == "run.started")}  # a primary key twice
    try:
        store.apply_event(again, seq=900, turn_id=tid, conversation_id=cid, user_id="alice", ts=kit.T0)
    except Exception as exc:  # noqa: BLE001 - sqlite3.IntegrityError, from the store's own effect
        assert type(exc).__name__ == "IntegrityError"
    else:
        raise AssertionError("the store accepted a second run with the same id")
    assert len(h.journal_rows()) == before

    # an event the reducer cannot read is journalled with an empty body rather than failing the turn
    store.apply_event({"type": "notice", "level": "info", "code": "tools_withheld", "message": "x", "run_id": None},
                      seq=901, turn_id=tid, conversation_id=cid, user_id="alice", ts=kit.T0)  # fmt: skip
    assert json.loads(h.journal_rows(tid)[-1]["body"]) == {"level": "info", "code": "tools_withheld", "run_id": None}
    journal._write(store._db, {"type": "tool.completed", "error": "not an object", "artifact": 7}, seq=902,
                   turn_id=tid, cid=cid, user_id="alice", ts=kit.T0)  # fmt: skip
    assert json.loads(h.journal_rows(tid)[-1]["body"]) == {"error": None, "artifact": None}
    # a delta is never written, whoever calls the effect
    journal._write(store._db, {"type": "text.delta", "run_id": "r", "message_id": "m", "text": "CANARY"}, seq=903,
                   turn_id=tid, cid=cid, user_id="alice", ts=kit.T0)  # fmt: skip
    assert [r["seq"] for r in h.journal_rows(tid)][-2:] == [901, 902]


def test_trace_is_404_for_another_user_and_re_attaches_goals(kit):
    h = kit.harness()
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    script = kit.script("turn-orchestrator")
    goals = {e["run_id"]: e["goal"] for e in script if e["type"] == "run.started"}
    assert [bool(g) for g in goals.values()] == [False, True, True]
    tid, events = h.run(cid, script)
    assert not any("goal" in json.loads(r["body"]) for r in h.journal_rows(tid))  # not in the journal

    mine = h.get(f"/api/v1/turns/{tid}/trace")
    assert mine.status_code == 200
    started = [e for e in mine.json()["events"] if e["type"] == "run.started"]
    assert {e["run_id"]: e["goal"] for e in started} == goals  # from runs.goal, null for the root
    for event in started:
        contracts.check_event(event)  # a run.started of the trace has every required key again

    # bob gets what he gets for an id that does not exist: the same status, the same body
    foreign = h.get(f"/api/v1/turns/{tid}/trace", "bob")
    unknown = h.get("/api/v1/turns/t_00000000000000aa/trace", "bob")
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json() == unknown.json() == {"error": {"code": "not_found", "message": "not found"}}
    assert h.core.journal is not None
    assert asyncio.run(h.core.journal.trace("bob", tid)) is None
    assert asyncio.run(h.core.journal.trace("alice", tid))["turn_id"] == tid
    for bad in ("x", "c_00000000000000aa", "t_short", tid.upper(), tid + "0"):
        assert h.get(f"/api/v1/turns/{bad}/trace").status_code == 404
    # the route is a route of the app like any other: the edge secret and a user, and GET only
    assert h.client.get(f"/api/v1/turns/{tid}/trace").status_code == 401
    assert h.client.get(f"/api/v1/turns/{tid}/trace", headers={"Authorization": f"Bearer {kit.METRICS_TOKEN}"}).status_code == 401
    assert h.request("POST", f"/api/v1/turns/{tid}/trace").status_code == 405

    # a turn that has no journal (a turn of version 1, or one past retention): events is empty
    with h.core.store.tx() as db:
        db.execute("DELETE FROM turn_events WHERE turn_id = ?", (tid,))
        db.execute("UPDATE turns SET trace_id = NULL WHERE id = ?", (tid,))
    assert h.get(f"/api/v1/turns/{tid}/trace").json() == {"turn_id": tid, "trace_id": None, "complete": True, "events": []}
