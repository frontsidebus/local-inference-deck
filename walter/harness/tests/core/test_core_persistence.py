"""What the store keeps: the Turn object of 7.4, the shared seq, the history, restarts, titles."""

import copy

from web_harness import contracts

TURN_KEYS = {"id", "status", "reason", "mode", "model", "usage", "cost_usd", "cost_known", "fallback", "started",
             "ended", "user", "runs"}  # fmt: skip
RUN_KEYS = {"id", "parent_run_id", "role", "task_type", "goal", "delegate_call_id", "model_requested", "model_answered",
            "fallback", "status", "reason", "steps", "usage", "cost_usd", "items"}  # fmt: skip
MESSAGE_KEYS = {"kind", "id", "text", "reasoning", "model", "fallback_from", "synthetic", "finish_reason", "usage",
                "cost_usd"}  # fmt: skip
TOOL_KEYS = {"kind", "id", "call_id", "name", "server", "arguments", "decision", "status", "preview", "result_chars",
             "truncated", "data_class", "error", "approval", "child_run_id", "duration_ms"}  # fmt: skip


def reduce(events: list[dict]) -> dict:
    """The Turn object a client builds from the wire events: the reference for the equality of 7.4."""
    turn: dict = {"runs": [], "user": None}
    runs: dict[str, dict] = {}
    tools: dict[str, dict] = {}
    for e in events:
        kind = e["type"]
        if kind == "turn.started":
            turn.update(id=e["turn_id"], mode=e["mode"], model=e["model"])
        elif kind == "run.started":
            run = {"id": e["run_id"], "parent_run_id": e["parent_run_id"], "role": e["role"],
                   "task_type": e["task_type"], "goal": e["goal"], "delegate_call_id": e["delegate_call_id"],
                   "model_requested": e["model"], "model_answered": None, "fallback": False, "status": "running",
                   "reason": None, "steps": 0, "usage": {}, "cost_usd": None, "items": []}  # fmt: skip
            runs[e["run_id"]] = run
            turn["runs"].append(run)
        elif kind == "message.completed":
            if e["role"] == "user":
                turn["user"] = {"id": e["message_id"], "text": e["text"]}
            else:
                runs[e["run_id"]]["items"].append({
                    "kind": "message", "id": e["message_id"], "text": e["text"], "reasoning": e["reasoning"],
                    "model": e["model"], "fallback_from": e["fallback_from"], "synthetic": e["synthetic"],
                    "finish_reason": e["finish_reason"], "usage": e["usage"], "cost_usd": e["cost_usd"],
                })  # fmt: skip
        elif kind == "tool.started":
            tool = {"kind": "tool", "id": e["tool_call_id"], "call_id": e["call_id"], "name": e["name"],
                    "server": e["server"], "arguments": e["arguments"], "decision": e["decision"], "status": "running",
                    "preview": "", "result_chars": 0, "truncated": False, "data_class": None, "error": None,
                    "approval": None, "child_run_id": None, "duration_ms": 0}  # fmt: skip
            tools[e["tool_call_id"]] = tool
            runs[e["run_id"]]["items"].append(tool)
        elif kind == "approval.resolved":
            tools[e["tool_call_id"]]["approval"] = {"decision": e["decision"], "by": e["by"]}
        elif kind == "tool.completed":
            tools[e["tool_call_id"]].update({k: e[k] for k in ("status", "preview", "result_chars", "truncated",
                                                               "data_class", "error", "child_run_id", "duration_ms")})  # fmt: skip
        elif kind == "run.completed":
            runs[e["run_id"]].update({k: e[k] for k in ("status", "reason", "steps", "usage", "cost_usd",
                                                        "model_answered", "fallback")})  # fmt: skip
        elif kind == "turn.completed":
            turn.update({k: e[k] for k in ("status", "reason", "usage", "cost_usd", "cost_known", "fallback")})
    return turn


def without_times(turn: dict) -> dict:
    out = copy.deepcopy(turn)
    out.pop("started", None), out.pop("ended", None)
    return out


def check_fields(turn: dict) -> None:
    assert set(turn) == TURN_KEYS
    assert set(turn["user"]) == {"id", "text"}
    assert set(turn["usage"]) == set(contracts.USAGE_KEYS)
    for run in turn["runs"]:
        assert set(run) == RUN_KEYS
        for item in run["items"]:
            assert set(item) == (MESSAGE_KEYS if item["kind"] == "message" else TOOL_KEYS), item["kind"]


def test_single_turn_reload_equals_the_stream(h):
    cid = h.conversation(mode="single", model="coder")
    tid, events = h.run_turn(cid)
    body = h.get(f"/api/v1/conversations/{cid}").json()
    assert set(body) == {"conversation", "turns", "active_turn"} and body["active_turn"] is None
    assert set(body["conversation"]) == {"id", "title", "mode", "model", "options", "taint", "created", "updated"}
    assert body["conversation"]["taint"] == ["external"]
    (turn,) = body["turns"]
    check_fields(turn)
    assert without_times(turn) == reduce(events)
    assert turn["started"] <= turn["ended"]
    (run,) = turn["runs"]
    assert [item["kind"] for item in run["items"]] == ["message", "tool", "message"]
    tool = run["items"][1]
    assert tool["name"] == "docs__search" and tool["server"] == "docs" and tool["decision"] == "ask"
    assert tool["approval"] == {"decision": "allow", "by": "alice"} and tool["data_class"] == "external"
    assert tool["preview"] == "Handbook, section 4: container logs are kept for 14 days, traces for 90 days."
    assert run["items"][0]["reasoning"] == "The handbook is on the docs server. I will search it."
    assert run["items"][2]["text"].startswith("The handbook says container logs")


def test_orchestrator_turn_reload_equals_the_stream(h):
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    tid, events = h.run_turn(cid)
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    check_fields(turn)
    assert without_times(turn) == reduce(events)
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
    where = {"turn_id": tid, "conversation_id": cid, "user_id": "alice", "ts": h.clock()}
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


def test_a_turn_without_a_user_message_gets_no_closing_message(harness):
    h = harness()
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_at = "run.started"
    h.engine.gate.clear()
    tid = h.start(cid).json()["turn_id"]
    h.wait_event(tid, "turn.started")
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


def test_completed_turns_survive_a_restart_unchanged(harness):
    h = harness()
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    _, events = h.run_turn(cid)
    before = h.get(f"/api/v1/conversations/{cid}").json()
    h2 = restart(harness, h)
    assert h2.get(f"/api/v1/conversations/{cid}").json() == before
    assert without_times(before["turns"][0]) == reduce(events)
