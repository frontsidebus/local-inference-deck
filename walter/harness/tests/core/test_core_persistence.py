"""What the store keeps: the Turn object of 7.4, the shared seq, the history, restarts, titles.

The reference reducer (`reduce`) and `strip_times` are fixtures of this directory."""

import copy
import json

from web_harness import contracts

TURN_KEYS = {"id", "status", "reason", "mode", "model", "usage", "cost_usd", "cost_known", "fallback", "started",
             "ended", "user", "runs", "trace_id", "swarm", "swarms", "notices", "hits"}  # fmt: skip
RUN_KEYS = {"id", "parent_run_id", "role", "task_type", "goal", "delegate_call_id", "model_requested", "model_answered",
            "fallback", "status", "reason", "steps", "usage", "cost_usd", "items",
            "selection", "timing", "swarm_id", "member", "round", "after", "max_steps"}  # fmt: skip
MESSAGE_KEYS = {"kind", "id", "text", "reasoning", "model", "fallback_from", "synthetic", "finish_reason", "usage",
                "cost_usd", "timing"}  # fmt: skip
TOOL_KEYS = {"kind", "id", "call_id", "name", "server", "arguments", "decision", "status", "preview", "result_chars",
             "truncated", "data_class", "error", "approval", "child_run_id", "duration_ms",
             "rule", "timing", "artifact"}  # fmt: skip
SWARM_KEYS = {"id", "run_id", "tool_call_id", "name", "pattern", "members", "rounds_max", "runs_max", "status",
              "stop_reason", "rounds", "runs", "verdict", "tally", "usage", "cost_usd"}  # fmt: skip


def check_fields(turn: dict) -> None:
    assert set(turn) == TURN_KEYS
    assert set(turn["user"]) == {"id", "text", "attachments"}
    for swarm in turn["swarms"]:
        assert set(swarm) == SWARM_KEYS
    assert set(turn["usage"]) == set(contracts.USAGE_KEYS)
    for run in turn["runs"]:
        assert set(run) == RUN_KEYS
        for item in run["items"]:
            assert set(item) == (MESSAGE_KEYS if item["kind"] == "message" else TOOL_KEYS), item["kind"]


def test_single_turn_reload_equals_the_stream(h, reduce, strip_times):
    cid = h.conversation(mode="single", model="coder")
    tid, events = h.run_turn(cid)
    body = h.get(f"/api/v1/conversations/{cid}").json()
    assert set(body) == {"conversation", "turns", "active_turn"} and body["active_turn"] is None
    assert set(body["conversation"]) == {"id", "title", "mode", "model", "options", "taint", "created", "updated"}
    assert body["conversation"]["taint"] == ["external"]
    (turn,) = body["turns"]
    check_fields(turn)
    assert strip_times(turn) == reduce(events)
    assert turn["started"] <= turn["ended"]
    (run,) = turn["runs"]
    assert [item["kind"] for item in run["items"]] == ["message", "tool", "message"]
    tool = run["items"][1]
    assert tool["name"] == "docs__search" and tool["server"] == "docs" and tool["decision"] == "ask"
    assert tool["approval"] == {"decision": "allow", "by": "alice"} and tool["data_class"] == "external"
    assert tool["preview"] == "Handbook, section 4: container logs are kept for 14 days, traces for 90 days."
    assert run["items"][0]["reasoning"] == "The handbook is on the docs server. I will search it."
    assert run["items"][2]["text"].startswith("The handbook says container logs")


def test_a_reload_still_has_what_the_turn_was_warned_about(h):
    """`notice` and `limit.hit` are part of the Turn, with their words: the journal keeps their codes only."""
    cid = h.conversation(mode="single", model="coder")
    tid, _ = h.run_turn(cid)
    (before,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert before["notices"] == [] and before["hits"] == []
    head = {"level": "warn", "code": "upload_head_only", "message": "only the beginning of app.log is in the prompt", "run_id": None}
    retry = {"level": "info", "code": "gateway_retry", "message": "trying again", "run_id": before["runs"][0]["id"]}
    hit = {"scope": "turn", "run_id": None, "limit": "cost", "value": 2.0, "max": 1.0}
    for seq, event in enumerate([{"type": "notice", **head}, {"type": "limit.hit", **hit}, {"type": "notice", **retry}], 500):
        h.core.store.apply_event(event, seq=seq, turn_id=tid, conversation_id=cid, user_id="alice", ts=before["ended"])
    (after,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert after == {**before, "notices": [head, retry], "hits": [hit]}


def test_orchestrator_turn_reload_equals_the_stream(h, reduce, strip_times):
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    tid, events = h.run_turn(cid)
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    check_fields(turn)
    assert strip_times(turn) == reduce(events)
    root, logs, research = turn["runs"]  # in the order of run.started
    assert (root["role"], logs["role"], research["role"]) == ("root", "worker", "worker")
    assert (logs["task_type"], logs["model_requested"]) == ("logs", "coder")
    assert (research["task_type"], research["model_answered"]) == ("research", "coder-fast")
    assert logs["parent_run_id"] == research["parent_run_id"] == root["id"]
    delegates = [item for item in root["items"] if item["kind"] == "tool"]
    assert [d["child_run_id"] for d in delegates] == [logs["id"], research["id"]]
    assert [logs["delegate_call_id"], research["delegate_call_id"]] == [d["id"] for d in delegates]
    assert [item["kind"] for item in root["items"]] == ["message", "tool", "tool", "message"]
    assert turn["cost_usd"] == 0.04512 and turn["usage"]["prompt_tokens"] == 6750
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["taint"] == ["external", "internal"]


def test_a_stored_taint_only_grows(h):
    """11.2: whatever set of classes a run started from or ends with, the write joins it with what is
    stored. A turn that ends with less than the conversation holds takes nothing away."""
    cid = h.conversation(mode="orchestrator")
    tid, events = h.run_turn(cid)
    taint = lambda: h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["taint"]  # noqa: E731
    assert taint() == ["external", "internal"]
    where = {"seq": len(events) + 1, "turn_id": tid, "conversation_id": cid, "user_id": "alice", "ts": h.clock()}
    h.core.store.apply_event({"type": "taint.changed", "taint": ["private"]}, **where)
    assert taint() == ["external", "internal", "private"]
    h.core.store.apply_event({"type": "taint.changed", "taint": []}, **where)
    assert taint() == ["external", "internal", "private"]
    h.core.store.apply_event({**events[-1], "taint": ["hostile"]}, **where)  # turn.completed
    assert taint() == ["external", "hostile", "internal", "private"]
    h.core.store.apply_event({**events[-1], "taint": []}, **where)
    assert taint() == ["external", "hostile", "internal", "private"]


def test_seq_is_shared_ordered_and_continues_across_turns(h):
    cid = h.conversation(mode="orchestrator")
    h.run_turn(cid)
    h.clock.advance(1)
    h.run_turn(cid)
    db = h.core.store._db
    rows = db.execute(
        "SELECT seq, id FROM messages WHERE conversation_id = ? UNION ALL "
        "SELECT seq, id FROM tool_calls WHERE conversation_id = ? ORDER BY seq", (cid, cid)
    ).fetchall()  # fmt: skip
    seqs = [r[0] for r in rows]
    assert seqs == list(range(1, len(seqs) + 1)) and len(seqs) == 2 * (7 + 4)  # one counter, no gaps, no repeats
    assert db.execute("SELECT next_seq FROM conversations WHERE id = ?", (cid,)).fetchone()[0] == len(seqs) + 1
    # the order of the rows is the order in which the events arrived
    wire = [e for tid in list(h.core.hub._turns) for e in h.events(tid)]
    arrived = [e["message_id"] if e["type"] == "message.completed" else e["tool_call_id"]
               for e in wire if e["type"] in ("message.completed", "tool.started")]  # fmt: skip
    assert [r[1] for r in rows] == arrived
    other = h.conversation(mode="orchestrator")
    h.clock.advance(1)
    h.run_turn(other)
    assert db.execute("SELECT MIN(seq) FROM messages WHERE conversation_id = ?", (other,)).fetchone()[0] == 1


def test_history_is_two_messages_per_turn(h):
    cid = h.conversation(mode="orchestrator")
    for i in range(3):
        h.clock.advance(1)
        h.run_turn(cid, f"question {i}")
    history = h.core.store.history(cid)
    assert [m["role"] for m in history] == ["user", "assistant"] * 3
    assert [m["content"] for m in history[::2]] == ["question 0", "question 1", "question 2"]
    assert set(history[0]) == {"role", "content"}
    replayed = h.core.store._db.execute(
        "SELECT turn_id, COUNT(*) FROM messages WHERE conversation_id = ? AND replay = 1 GROUP BY turn_id", (cid,)
    ).fetchall()
    assert [r[1] for r in replayed] == [2, 2, 2]
    total = h.core.store._db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (cid,)).fetchone()[0]
    assert total == 3 * 7  # worker and intermediate messages are stored, not replayed


def test_every_row_carries_the_user(h):
    h.run_turn(h.conversation("alice", mode="orchestrator"), user="alice")
    h.run_turn(h.conversation("bob"), user="bob")
    db = h.core.store._db
    for table in ("conversations", "turns", "runs", "messages", "tool_calls"):
        users = {r[0] for r in db.execute(f"SELECT DISTINCT user_id FROM {table}")}
        assert users == {"alice", "bob"}, table


def test_the_default_title(h):
    cid = h.conversation(mode="orchestrator")
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["title"] == "New chat"
    long = "  How   is the\n\tstack doing, " + "and what about the logs " * 5
    h.run_turn(cid, long)
    title = h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["title"]
    assert title == " ".join(long.split())[:60].strip() and len(title) <= 60 and "  " not in title and "\n" not in title
    h.clock.advance(1)
    h.run_turn(cid, "a second message does not rename it")
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["title"] == title
    named = h.conversation(mode="orchestrator", title="Set by the user")
    h.clock.advance(1)
    h.run_turn(named, "hello")
    assert h.get(f"/api/v1/conversations/{named}").json()["conversation"]["title"] == "Set by the user"


def test_a_turn_updates_the_conversation(h):
    cid = h.conversation(mode="orchestrator")
    before = h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["updated"]
    h.clock.advance(30)
    h.run_turn(cid)
    after = h.get(f"/api/v1/conversations/{cid}").json()["conversation"]
    assert after["updated"] == before + 30 and after["created"] == before


def test_the_database_files_are_private(h):
    import stat

    state = h.config.state_dir
    assert stat.S_IMODE((state / "harness.db").stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "user-salt").stat().st_mode) == 0o600
    salt = (state / "user-salt").read_text().strip()
    assert len(salt) == 64 and int(salt, 16) >= 0 and h.core.user_salt == salt
    journal = h.core.store._db.execute("PRAGMA journal_mode").fetchone()[0]
    assert journal == "wal" and h.core.store._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


# --- restart -----------------------------------------------------------------------------------------
def restart(harness, h):
    h.close()
    return harness(path=h.tmp_path, clock=h.clock)


def test_a_restart_marks_running_turns_interrupted_and_closes_them(harness):
    h = harness()
    cid = h.conversation()
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "interrupted question").json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    h.clock.advance(42)
    h2 = restart(harness, h)
    assert h2.core.user_salt == h.core.user_salt  # the salt is created once

    body = h2.get(f"/api/v1/conversations/{cid}").json()
    assert body["active_turn"] is None
    (turn,) = body["turns"]
    assert turn["status"] == "interrupted" and turn["ended"] == h2.clock()
    assert turn["user"]["text"] == "interrupted question"
    (run,) = turn["runs"]
    assert run["status"] == "interrupted" and run["role"] == "root"
    message, tool, closing = run["items"]
    assert tool["status"] == "cancelled" and tool["id"] == asked["tool_call_id"]
    assert closing["kind"] == "message" and closing["synthetic"] is True
    assert closing["text"] == "[the turn ended before an answer: interrupted by a restart]"
    assert closing["text"] == contracts.closing_message("interrupted by a restart")["content"]
    assert h2.core.store.history(cid) == [
        {"role": "user", "content": "interrupted question"},
        {"role": "assistant", "content": closing["text"]},
    ]
    # its events did not survive, the turn did; the conversation goes on
    assert h2.get(f"/api/v1/turns/{tid}/events").status_code == 410
    assert h2.get(f"/api/v1/turns/{tid}").json()["status"] == "interrupted"
    assert h2.post(f"/api/v1/turns/{tid}/stop", {}).status_code == 202
    assert h2.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "allow"}).status_code == 404
    _, events = h2.run_turn(cid, "after the restart")
    assert events[-1]["status"] == "completed" and len(h2.engine.requests[-1]["history"]) == 2
    # a second restart changes nothing more
    h3 = restart(harness, h2)
    turns = h3.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert [t["status"] for t in turns] == ["interrupted", "completed"] and len(turns[0]["runs"][0]["items"]) == 3


def test_what_an_interrupted_turn_spent_counts_towards_the_daily_cap(harness):
    h = harness()
    h.admin("PUT", "/api/v1/admin/settings", {"limits.user_daily_cost_usd": 1.0, "limits.turn_cost_usd": 0.5})
    spent = {"prompt_tokens": 900, "completion_tokens": 40, "cached_tokens": 0, "reasoning_tokens": 7}
    for event in h.engine._transcripts["single"]:  # the model call before the approval has a stated cost
        if event["type"] == "message.completed" and event["role"] == "assistant":
            event.update(cost_usd=0.6, usage=dict(spent))
            break
    cid = h.conversation()
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "an expensive question").json()["turn_id"]
    h.wait_event(tid, "approval.requested")
    assert h.core.store.cost_since("alice", 0) == 0.0  # nothing is counted while it runs
    h.clock.advance(10)
    h2 = restart(harness, h)

    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert (turn["status"], turn["cost_usd"], turn["cost_known"], turn["usage"]) == ("interrupted", 0.6, False, spent)
    (run,) = turn["runs"]
    assert (run["status"], run["cost_usd"], run["usage"]) == ("interrupted", 0.6, spent)
    assert h2.core.store.cost_since("alice", 0) == 0.6
    assert h2.get("/api/v1/catalogue").json()["limits"]["user_spent_today_usd"] == 0.6
    h2.run_turn(h2.conversation(mode="orchestrator"))
    assert abs(h2.engine.requests[-1]["cost_ceiling_usd"] - 0.4) < 1e-9  # min(0.5, 1.0 - 0.6): what is left
    # a second restart counts nothing twice
    before = h2.core.store.cost_since("alice", 0)
    h3 = restart(harness, h2)
    assert h3.core.store.cost_since("alice", 0) == before
    assert h3.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["cost_usd"] == 0.6


def test_an_interrupted_run_keeps_its_steps_and_who_answered(harness):
    """What the stream said of an open run is in its row while it runs: a restart at any point leaves the
    steps and the answering model that a client had counted up to there, never less than the run's items."""
    h = harness()
    root, worker = None, None
    for event in h.engine._transcripts["orchestrator"]:
        if event["type"] == "run.started":
            root, worker = root or event["run_id"], event["run_id"]
        elif event["type"] == "model.info" and event["run_id"] == root:  # the budget breaker answered the root
            event.update(answered="coder", fallback=True)
    assert root != worker
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_at = "turn.completed"  # recover() is given a copy of every state of the database up to here
    h.engine.gate.clear()
    states, store = [], h.core.store

    def copied(db, event, **where):
        """The runs of the turn as this event leaves them, open ones only."""
        states.append((event, [dict(r) for r in db.execute("SELECT * FROM runs WHERE turn_id = ?", (where["turn_id"],))]))

    store.on_event("*", copied)
    tid = h.start(cid).json()["turn_id"]
    h.wait_for(lambda: any(e["type"] == "run.completed" and e["run_id"] == h.core.hub._turns[tid].root_run for e in h.events(tid)))
    steps, answered, fallback = {}, {}, {}
    for event, rows in states:
        run = event.get("run_id")
        if event["type"] == "step.started":
            steps[run] = event["step"]
        elif event["type"] == "model.info":
            answered[run], fallback[run] = event["answered"], event["fallback"] or fallback.get(run, False)
        for row in rows:
            if row["status"] == "running":
                assert (row["steps"], row["model_answered"], bool(row["fallback"])) == (
                    steps.get(row["id"], 0), answered.get(row["id"]), fallback.get(row["id"], False)), event["type"]  # fmt: skip
    assert max(steps.values()) >= 2 and any(fallback.values())


def test_a_restart_leaves_steps_answering_model_and_fallback(harness):
    h = harness()
    for event in h.engine._transcripts["single"]:
        if event["type"] == "model.info":
            event.update(answered="coder-fast", fallback=True)
    cid = h.conversation()
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "a question").json()["turn_id"]
    h.wait_event(tid, "approval.requested")
    h2 = restart(harness, h)
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    (run,) = turn["runs"]
    assert (run["status"], run["steps"], run["model_answered"], run["fallback"]) == ("interrupted", 1, "coder-fast", True)
    assert turn["fallback"] is True


def test_a_failover_forgets_who_answered_before_it(h):
    """Like the engine's own `run.completed`: after a failover nobody has answered until the new model does."""
    store, (cid, tid, run) = h.core.store, ("c_00000000000000f1", "t_00000000000000f1", "r_00000000000000f1")
    with store.tx() as db:
        db.execute("INSERT INTO conversations (id, user_id, title, mode, model, options, created, updated) "
                   "VALUES (?, 'alice', 'x', 'single', 'coder', '{}', 1, 1)", (cid,))  # fmt: skip
    store.insert_turn(turn_id=tid, cid=cid, user_id="alice", client_id="k", mode="single", model="coder", text="x", now=1.0)

    def apply(seq, event):
        store.apply_event({"run_id": run, **event}, seq=seq, turn_id=tid, conversation_id=cid, user_id="alice", ts=2.0)
        return tuple(store.rows("SELECT model_requested, model_answered, steps, fallback FROM runs WHERE id = ?", (run,))[0])

    info = {"type": "model.info", "message_id": "m_00000000000000f1", "requested": "coder", "fallback": False}
    apply(1, {"type": "run.started", "parent_run_id": None, "role": "root", "task_type": None, "goal": None,
              "delegate_call_id": None, "model": "coder"})  # fmt: skip
    assert apply(2, {"type": "step.started", "step": 1}) == ("coder", None, 1, 0)
    assert apply(3, {**info, "answered": "coder"}) == ("coder", "coder", 1, 0)
    moved = {"type": "model.failover", "from": "coder", "to": "coder-fast", "reason": "not_answering", "selection": {}}
    assert apply(4, moved) == ("coder-fast", None, 1, 0)
    assert apply(5, {**info, "answered": "coder-fast"}) == ("coder-fast", "coder-fast", 1, 0)


def test_a_turn_the_core_closes_names_who_answered(h, reduce, strip_times):
    h.engine.crash_at = "tool.completed"
    cid = h.conversation()
    _, events = h.run_turn(cid)
    (run,) = [e for e in events if e["type"] == "run.completed"]
    info = [e for e in events if e["type"] == "model.info"][-1]
    assert run["status"] == "failed" and (run["model_answered"], run["fallback"]) == (info["answered"], info["fallback"])
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert strip_times(turn) == reduce(events)


def test_a_turn_without_a_user_message_gets_no_closing_message(harness):
    """A turn of version 1: nothing holds what the user sent (`user_text` is NULL)."""
    h = harness()
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_at = "run.started"
    h.engine.gate.clear()
    tid = h.start(cid).json()["turn_id"]
    h.wait_event(tid, "turn.started")
    with h.core.store.tx() as db:
        db.execute("UPDATE turns SET user_text = NULL WHERE id = ?", (tid,))
    h2 = restart(harness, h)
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert turn["status"] == "interrupted" and turn["user"] is None
    # the shutdown may have found the root run's start on its way into the database: an event that is
    # being stored is stored (and known in memory) before the task ends. It has no message either way.
    assert [(run["role"], run["status"], run["items"], run["cost_usd"]) for run in turn["runs"]] in (
        [], [("root", "interrupted", [], 0.0)])
    assert (turn["cost_usd"], turn["cost_known"]) == (0.0, False)
    assert h2.core.store.history(cid) == []


def test_a_turn_that_had_answered_keeps_its_answer(harness):
    h = harness()
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_at = "turn.completed"  # the final answer is out; the turn is still open
    h.engine.gate.clear()
    tid = h.start(cid).json()["turn_id"]
    h.wait_for(lambda: sum(e["type"] == "message.completed" and e["replay"] for e in h.events(tid)) == 2)
    h2 = restart(harness, h)
    history = h2.core.store.history(cid)
    assert len(history) == 2 and history[1]["content"].startswith("The stack is healthy")
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert turn["status"] == "interrupted"
    assert not any(item.get("synthetic") for run in turn["runs"] for item in run["items"])


def test_completed_turns_survive_a_restart_unchanged(harness, reduce, strip_times):
    h = harness()
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    _, events = h.run_turn(cid)
    before = h.get(f"/api/v1/conversations/{cid}").json()
    h2 = restart(harness, h)
    assert h2.get(f"/api/v1/conversations/{cid}").json() == before
    assert strip_times(before["turns"][0]) == reduce(events)


def test_a_lone_surrogate_of_a_model_or_a_tool_cannot_end_a_turn(h):
    """What a model or a tool wrote is made storable once, in the hub: the rows, the events in memory and
    the stream say the same, with a question mark for what is no character."""
    half = "half \ud83d"
    arguments = contracts.display_arguments("artifact_write", '{"name":"a.md","content":"hello","title":"Report \\ud83d"}')
    assert "\ud83d" in arguments  # the case the hub is there for
    h.engine._transcripts = copy.deepcopy(h.engine._transcripts)
    for event in h.engine._transcripts["orchestrator"]:
        if event["type"] == "tool.started":
            event["arguments"] = arguments
        elif event["type"] == "tool.completed":
            event["preview"], event["private"] = half, {"result": half}
            event["error"] = {"code": "tool_error", "message": half}
        elif event["type"] in ("text.delta", "reasoning.delta"):
            event["text"] = half
        elif event["type"] == "message.completed" and event["role"] == "assistant":
            event["text"], event["reasoning"] = half, half
    cid = h.conversation(mode="orchestrator")
    tid, events = h.run_turn(cid)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "completed"
    json.dumps(events, ensure_ascii=False).encode("utf-8")
    assert h.get(f"/api/v1/turns/{tid}/events").status_code == 200
    started = [e for e in events if e["type"] == "tool.started"]
    assert started and all(json.loads(e["arguments"])["title"] == "Report ?" for e in started)
    rows = h.core.store.rows("SELECT arguments, result FROM tool_calls WHERE turn_id = ?", (tid,))
    assert {r["arguments"] for r in rows} == {started[0]["arguments"]} and "half ?" in {r["result"] for r in rows}
    assert "half ?" in {e["text"] for e in events if e["type"] == "text.delta"}


def test_an_accepted_message_survives_a_restart_before_the_engine_stored_it(harness):
    """6.2: the 202 promises the message. The engine may wait for the gateway before its first event, and
    the process may stop in that window, or between the turn's first events and the user's message."""
    h = harness()
    cid = h.conversation()
    h.engine.hold_when = lambda index, event: True
    h.engine.gate.clear()
    tid = h.start(cid, "do not lose this").json()["turn_id"]
    assert h.events(tid) == []
    h2 = restart(harness, h)
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert turn["status"] == "interrupted" and turn["user"]["text"] == "do not lose this"
    (run,) = turn["runs"]
    assert (run["role"], run["status"], run["model_requested"], run["steps"]) == ("root", "interrupted", "coder", 0)
    assert [item["synthetic"] for item in run["items"]] == [True]
    history = [
        {"role": "user", "content": "do not lose this"},
        {"role": "assistant", "content": contracts.closing_message("interrupted by a restart")["content"]},
    ]
    assert h2.core.store.history(cid) == history

    # with a stored root run the message goes into that run
    other = h2.conversation()
    h2.engine.hold_when = lambda index, event: event["type"] == "message.completed"
    h2.engine.gate.clear()
    tid = h2.start(other, "nor this").json()["turn_id"]
    started = h2.wait_event(tid, "run.started")
    h3 = restart(harness, h2)
    (turn,) = h3.get(f"/api/v1/conversations/{other}").json()["turns"]
    assert turn["user"]["text"] == "nor this" and [r["id"] for r in turn["runs"]] == [started["run_id"]]
    assert h3.core.store.history(cid) == history  # and a second restart adds nothing to the first

    # once the message is stored the turn's row holds no second copy
    tid, _ = h3.run_turn(cid, "a turn that runs")
    assert h3.core.store.rows("SELECT user_text FROM turns WHERE id = ?", (tid,))[0][0] is None
