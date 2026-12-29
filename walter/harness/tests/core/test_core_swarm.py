"""A swarm turn through the core: the request (trace id, swarm, attachments), what the events leave in
the store, the Turn object of 7.4 for the third transcript, how such a turn is stopped, and what a swarm
that a restart interrupted is left with (6.2)."""

import asyncio
import json

import pytest

from web_harness import contracts
from web_harness.devengine import DevEngine, load_transcript

SWARM = {"team": "review-panel"}


def events_of(h, tid: str, kind: str) -> list[dict]:
    return [e for e in h.events(tid) if e["type"] == kind]


# --- the Turn object --------------------------------------------------------------------------------------
def test_the_turn_object_of_the_third_transcript_field_by_field(h, reduce, strip_times):
    files = h.fake_files()
    cid = h.conversation(mode="orchestrator", model="coder-fast")  # the model of the transcript
    design = files.add("alice", cid, "design.md")
    tid, events = h.run_swarm(cid, "Review the attached design note.", attachments=[design["file_id"]])
    for e in events:
        contracts.check_event_strict(e)
    assert contracts.shape(events) == contracts.shape(load_transcript("swarm"))

    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert strip_times(turn) == reduce(events)  # a reload equals the stream, the new fields included

    # the turn
    assert turn["mode"] == "swarm" and turn["swarm"] == SWARM and turn["status"] == "completed"
    assert contracts.TRACE_ID_RE.match(turn["trace_id"]) and turn["trace_id"] == events[0]["trace_id"]
    (swarm,) = turn["swarms"]
    root, first, second, third = turn["runs"]
    assert swarm == {
        "id": swarm["id"], "run_id": root["id"], "tool_call_id": root["items"][1]["id"], "name": "review-panel",
        "pattern": "panel", "members": [{"name": "reviewer", "role": "review", "count": 3}], "rounds_max": 1,
        "runs_max": 3, "status": "completed", "stop_reason": "done", "rounds": 1, "runs": 3, "verdict": "approve",
        "tally": {"approve": 2, "reject": 1, "abstain": 0, "voters": [
            {"member": "reviewer#1", "verdict": "approve", "classes": ["external"]},
            {"member": "reviewer#2", "verdict": "reject", "classes": ["external"]},
            {"member": "reviewer#3", "verdict": "approve", "classes": ["external"]}], "quorum": "majority"},
        "usage": {"prompt_tokens": 2030, "completion_tokens": 200, "cached_tokens": 0, "reasoning_tokens": 18},
        "cost_usd": 0.0,
    }  # fmt: skip
    assert contracts.ID_RE.match(swarm["id"]) and swarm["id"].startswith("s_")

    # the user message and what the turn was sent with, as stored, with the file's state of this moment
    assert turn["user"]["text"] == "Review the attached design note."
    assert turn["user"]["attachments"] == [{
        "file_id": design["file_id"], "name": "design.md", "version": 1, "chars": 1840, "lines": 52,
        "classes": ["external"], "inline": "full", "state": "live",
    }]  # fmt: skip

    # the runs
    assert [r["role"] for r in turn["runs"]] == ["root", "worker", "worker", "worker"]
    assert root["model_requested"] == "coder" and root["model_answered"] == "coder"  # model.failover moved it
    assert root["selection"]["reason"] == "failover" and root["selection"]["chosen"] == "coder"
    assert root["timing"] == {"queue_ms": 0, "model_ms": 3200, "tool_ms": 4126, "duration_ms": 7800}
    assert (root["swarm_id"], root["member"], root["round"], root["after"], root["max_steps"]) == (None, None, None, [], 12)
    assert [r["member"] for r in (first, second, third)] == ["reviewer#1", "reviewer#2", "reviewer#3"]
    for member in (first, second, third):
        assert member["swarm_id"] == swarm["id"] and member["round"] == 1 and member["after"] == []
        assert member["delegate_call_id"] == swarm["tool_call_id"] and member["task_type"] == "review"
        assert member["selection"]["reason"] == "first_choice" and member["max_steps"] == 12
    assert second["timing"] == {"queue_ms": 2050, "model_ms": 1000, "tool_ms": 0, "duration_ms": 3080}
    assert "taint" not in root  # stored for "save as file", not part of the Turn object

    # the items
    forced, swarm_call, _, write, answer = root["items"]
    assert forced["synthetic"] is True and forced["timing"] is None and forced["model"] is None
    assert swarm_call["name"] == "swarm" and swarm_call["rule"] == "none" and swarm_call["artifact"] is None
    assert swarm_call["timing"] == {"queue_ms": 0, "approval_ms": 0, "exec_ms": 4120}
    assert json.loads(swarm_call["arguments"]) == {"team": "review-panel", "goal": "Review the attached design note.",
                                                   "files": ["design.md"]}  # fmt: skip
    assert write["name"] == "artifact_write" and write["rule"] == "none"
    assert write["artifact"] == {"file_id": write["artifact"]["file_id"], "name": "review.md", "version": 1}
    assert contracts.FILE_ID_RE.match(write["artifact"]["file_id"])
    assert json.loads(write["arguments"])["content"] == "<103 chars>"  # the display form: never the content
    assert answer["timing"] == {"queue_ms": 0, "ttft_ms": 300, "duration_ms": 800, "attempts": 1, "completion_tps": 88.0}
    read = first["items"][1]
    assert read["name"] == "file_read" and read["data_class"] == "external" and read["timing"]["exec_ms"] == 12

    # a file deleted later does not rewrite what the turn was sent with: only its state changes
    files.delete(design["file_id"])
    (again,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert again["user"]["attachments"][0] == {**turn["user"]["attachments"][0], "state": "deleted"}
    assert strip_times(again) == strip_times(turn)


def test_the_active_turn_has_no_runs_and_no_swarms(h):
    cid = h.conversation()
    h.engine.hold_when = lambda index, event: event["type"] == "swarm.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    h.wait_event(tid, "swarm.started")
    body = h.get(f"/api/v1/conversations/{cid}").json()
    (turn,) = body["turns"]
    assert body["active_turn"] == tid and turn["status"] == "running"
    assert turn["runs"] == [] and turn["swarms"] == [] and turn["user"] is None
    assert turn["mode"] == "swarm" and turn["swarm"] == SWARM and turn["trace_id"]
    h.engine.gate.set()
    h.wait_done(tid)


# --- the request ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode, model", [("single", "coder"), ("orchestrator", "frontier/claude-fable-5-2")])
def test_a_swarm_turn_is_stored_as_swarm_and_leaves_the_conversation_s_mode(h, mode, model):
    cid = h.conversation(mode=mode, model=model)
    tid, events = h.run_swarm(cid)
    request = h.engine.requests[-1]
    assert request["mode"] == "swarm" and request["swarm"] == SWARM and request["model"] == model
    assert h.engine.checked[-1] == request  # check_turn judged the same request, swarm included
    assert events[0]["mode"] == "swarm"
    assert h.core.store.rows("SELECT mode, swarm FROM turns WHERE id = ?", (tid,))[0]["mode"] == "swarm"
    assert h.core.hub.get(tid).mode == "swarm"
    conversation = h.get(f"/api/v1/conversations/{cid}").json()["conversation"]
    assert conversation["mode"] == mode  # a swarm is a turn option, not a conversation mode
    # the next ordinary turn of the conversation is of the conversation's mode again
    h.clock.advance(1)
    tid2, _ = h.run_turn(cid, "and an ordinary question")
    assert h.engine.requests[-1]["mode"] == mode and h.engine.requests[-1]["swarm"] is None
    turns = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert [(t["mode"], t["swarm"]) for t in turns] == [("swarm", SWARM), (mode, None)]


GOOD_SWARMS = [
    {"team": "review-panel"},
    {"team": "my.night-review", "rounds": 2},
    {"team": "x" * 64, "items": ["one", "two"]},
    {"team": "no such team"},  # what a name means is the engine's to judge
    {"pattern": "panel", "roles": ["review"], "count": 3},
    {"pattern": "refine", "roles": ["research", "review"], "rounds": 9},
    {"pattern": "map", "roles": ["research"], "items": ["x" * 500] * 12},
    {"pattern": "pipeline", "roles": ["a", "b", "c", "d", "e", "f"]},
    {"pattern": "fanout", "roles": ["r" * 64], "count": -1, "items": []},
]
BAD_SWARMS = [
    {}, [], "review-panel", 5,
    {"team": "review-panel", "pattern": "panel", "roles": ["review"]},  # both forms at once
    {"rounds": 2}, {"roles": ["review"]},  # neither
    {"team": ""}, {"team": "x" * 65}, {"team": 5}, {"team": None},
    {"team": "review-panel", "roles": ["review"]}, {"team": "review-panel", "count": 2},  # not of the team form
    {"team": "review-panel", "model": "frontier/claude-fable-5-2"}, {"team": "review-panel", "goal": "x"},
    {"pattern": "panel"}, {"pattern": "swarm", "roles": ["review"]}, {"pattern": 1, "roles": ["review"]},
    {"pattern": "panel", "roles": []}, {"pattern": "panel", "roles": ["r"] * 7}, {"pattern": "panel", "roles": "review"},
    {"pattern": "panel", "roles": [5]}, {"pattern": "panel", "roles": ["r" * 65]},
    {"pattern": "panel", "roles": ["review"], "model": "coder"}, {"pattern": "panel", "roles": ["review"], "prompt": "x"},
    {"team": "review-panel", "rounds": "2"}, {"team": "review-panel", "rounds": 2.0}, {"team": "review-panel", "rounds": True},
    {"pattern": "panel", "roles": ["review"], "count": "3"}, {"pattern": "panel", "roles": ["review"], "count": None},
    {"team": "review-panel", "items": "one"}, {"team": "review-panel", "items": [1]},
    {"team": "review-panel", "items": ["x"] * 13}, {"team": "review-panel", "items": ["x" * 501]},
]  # fmt: skip


@pytest.mark.parametrize("swarm", GOOD_SWARMS)
def test_a_swarm_option_of_either_form_reaches_the_engine_as_it_was_sent(h, swarm):
    cid = h.conversation()
    tid, _ = h.run_swarm(cid, swarm=swarm)
    assert h.engine.requests[-1]["swarm"] == swarm
    assert json.loads(h.core.store.rows("SELECT swarm FROM turns WHERE id = ?", (tid,))[0]["swarm"]) == swarm


@pytest.mark.parametrize("swarm", BAD_SWARMS)
def test_the_shape_check_of_the_swarm_option(h, swarm):
    cid = h.conversation()
    r = h.start(cid, "review", swarm=swarm)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", (swarm, r.text)
    assert h.engine.checked == h.engine.checked[:1] and h.engine.requests == []  # only the POST of the conversation
    assert h.core.store.rows("SELECT 1 FROM turns") == []


def test_an_engine_refusal_of_a_swarm_starts_nothing(h):
    cid = h.conversation()
    h.engine.refuse = contracts.EngineRefusal("swarm_unavailable", "there is no team review-panel")
    r = h.start(cid, "review", swarm=SWARM)
    assert r.status_code == 409 and r.json() == {"error": {"code": "swarm_unavailable", "message": "there is no team review-panel"}}
    assert h.core.store.rows("SELECT 1 FROM turns") == [] and h.engine.requests == []
    assert h.engine.checked[-1]["mode"] == "swarm"


def test_a_conversation_is_checked_without_swarm_teams_or_attachments(h):
    cid = h.conversation()
    assert h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": "frontier/claude-fable-5-2"}).status_code == 200
    for request in h.engine.checked:  # the POST and the PATCH
        assert request["text"] == "" and request["turn_id"] is None and request["trace_id"] is None
        assert (request["attachments"], request["teams"], request["swarm"], request["files"]) == ([], [], None, [])
        assert request["mode"] == "single"


# --- the trace id -----------------------------------------------------------------------------------------
def test_the_trace_id_is_made_stored_and_in_the_request_and_never_derived_from_the_user(h):
    seen = []
    for index in range(3):  # the same user, conversation, text and clock every time
        cid = h.conversation()
        tid, events = h.run_turn(cid, "the same text")
        trace_id = h.engine.requests[-1]["trace_id"]
        assert contracts.TRACE_ID_RE.match(trace_id)
        assert h.engine.checked[-1]["trace_id"] == trace_id  # check_turn saw it too
        assert h.core.store.rows("SELECT trace_id FROM turns WHERE id = ?", (tid,))[0]["trace_id"] == trace_id
        assert h.get(f"/api/v1/turns/{tid}").json()["trace_id"] == trace_id
        assert events[0]["type"] == "turn.started" and events[0]["trace_id"] == trace_id
        assert h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["trace_id"] == trace_id
        for part in ("alice", tid[2:], cid[2:]):
            assert part not in trace_id
        seen.append(trace_id)
    assert len(set(seen)) == 3  # random: nothing the user sends or is decides it
    # the same client id again is the same turn, with the same trace id, and makes no new one
    cid = h.conversation()
    first = h.start(cid, "again", client_id="tab-1").json()["turn_id"]
    h.post(f"/api/v1/turns/{first}/approvals/{h.wait_event(first, 'approval.requested')['approval_id']}", {"decision": "allow"})
    h.wait_done(first)
    assert h.start(cid, "again", client_id="tab-1").json()["turn_id"] == first
    assert h.get(f"/api/v1/turns/{first}").json()["trace_id"] == h.engine.requests[-1]["trace_id"]


def test_a_request_cannot_name_its_trace_id(h):
    cid = h.conversation()
    r = h.post(f"/api/v1/conversations/{cid}/turns", {"text": "x", "client_id": "a", "trace_id": "0" * 32})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


# --- attachments ------------------------------------------------------------------------------------------
def test_attachments_are_resolved_under_the_start_lock_and_reach_the_request(h):
    files = h.fake_files()
    cid = h.conversation()
    log = files.add("alice", cid, "access.log", ["hostile"])
    note = files.add("alice", cid, "notes.md")
    files.add("alice", h.conversation(), "elsewhere.md")
    tid, events = h.run_swarm(cid, attachments=[note["file_id"], log["file_id"], note["file_id"]])
    assert files.locked == [True]  # resolved once, while the start lock was held
    request = h.engine.requests[-1]
    assert request["attachments"] == [note, log]  # FileInfo objects, in the order named, each once
    assert sorted(f["name"] for f in request["files"]) == ["access.log", "notes.md"]  # this conversation's manifest
    assert h.engine.checked[-1]["attachments"] == [note, log]  # check_turn judges their classes before anything runs
    attached = events_of(h, tid, "files.attached")[0]["files"]
    assert [(f["file_id"], f["classes"]) for f in attached] == [(note["file_id"], ["external"]), (log["file_id"], ["hostile"])]
    assert events[0]["taint"] == ["external", "hostile"]
    rows = h.core.store.rows("SELECT file_id, inline, info FROM turn_files WHERE turn_id = ? ORDER BY rowid", (tid,))
    assert [(r["file_id"], r["inline"]) for r in rows] == [(note["file_id"], "full"), (log["file_id"], "full")]
    # with what the turn's tools returned on top (the transcript's `internal` result)
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["taint"] == ["external", "hostile", "internal"]


def test_attachments_that_are_not_the_conversation_s_start_nothing(h):
    files = h.fake_files()
    cid, other = h.conversation(), h.conversation()
    mine = files.add("alice", cid, "notes.md")
    elsewhere = files.add("alice", other, "elsewhere.md")
    bobs = files.add("bob", h.conversation("bob"), "bob.md")
    refused = [
        ([elsewhere["file_id"]], 404, "not_found"), ([bobs["file_id"]], 404, "not_found"),
        ([mine["file_id"], "f_00000000000000ff"], 404, "not_found"),  # unknown
        (["../../etc/passwd"], 404, "not_found"), (["c_00000000000000aa"], 404, "not_found"),  # not a file id at all
        ([f"f_{i:016x}" for i in range(9)], 409, "too_many_files"),  # more than FILES_PER_TURN
        ("f_00000000000000aa", 400, "bad_request"), ([5], 400, "bad_request"), ([None], 400, "bad_request"),
    ]  # fmt: skip
    for attachments, status, code in refused:
        r = h.start(cid, "hello", attachments=attachments)
        assert (r.status_code, r.json()["error"]["code"]) == (status, code), attachments
    assert h.engine.requests == [] and h.core.store.rows("SELECT 1 FROM turns") == []
    # eight is allowed, and the file store says which of them exist
    assert h.start(cid, "hello", attachments=[f"f_{i:016x}" for i in range(8)]).status_code == 404
    # bob cannot attach alice's file to a conversation of his own either
    r = h.start(h.conversation("bob"), "hello", "bob", attachments=[mine["file_id"]])
    assert r.status_code == 404


def test_a_foreign_file_is_404_before_any_other_refusal(h):
    """Section 5: no 409 or 429 may reveal anything before ownership is settled."""
    files = h.fake_files()
    cid = h.conversation()
    bobs = files.add("bob", h.conversation("bob"), "bob.md")
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    running = h.start(cid, "held").json()["turn_id"]
    h.wait_event(running, "approval.requested")
    assert h.start(cid, "second").json()["error"]["code"] == "turn_running"
    r = h.start(cid, "second", attachments=[bobs["file_id"]])
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_without_a_file_store_nothing_can_be_attached(h):
    cid = h.conversation()
    r = h.start(cid, "hello", attachments=["f_00000000000000aa"])
    assert r.status_code == 404
    r = h.start(cid, "hello", swarm=SWARM, attachments=[])
    assert r.status_code == 202
    h.wait_done(r.json()["turn_id"])  # the turn reaches the engine after the 202
    assert h.engine.requests[-1]["attachments"] == [] and h.engine.requests[-1]["files"] == []


# --- what the core's own effects write ----------------------------------------------------------------------
def test_tool_calls_artifact_and_runs_taint_are_written_by_the_core_s_effects(h):
    """No file store is present: these two columns are the core's, whoever stores the file itself."""
    cid = h.conversation()
    tid, events = h.run_swarm(cid)
    written = events_of(h, tid, "artifact.written")[0]
    (call,) = h.core.store.rows("SELECT * FROM tool_calls WHERE turn_id = ? AND name = 'artifact_write'", (tid,))
    assert json.loads(call["artifact"]) == {"file_id": written["file_id"], "name": "review.md", "version": 1}
    assert json.loads(call["timing"]) == {"queue_ms": 0, "approval_ms": 0, "exec_ms": 6} and call["rule"] == "none"
    assert "private" not in written and "content" not in json.dumps(written)  # the content never goes on the wire
    others = h.core.store.rows("SELECT artifact FROM tool_calls WHERE turn_id = ? AND name != 'artifact_write'", (tid,))
    assert others and all(row["artifact"] is None for row in others)
    taints = [json.loads(r["taint"]) for r in h.core.store.rows("SELECT taint FROM runs WHERE turn_id = ? ORDER BY rowid", (tid,))]
    assert taints == [["external"]] * 4  # as last reported: run.started, then run.completed
    with h.core.store.tx() as db:
        assert h.core.store.turn_classes(db, tid) == ["external", "internal"]
    (swarm,) = h.core.store.rows("SELECT * FROM swarms WHERE turn_id = ?", (tid,))
    assert (swarm["status"], swarm["stop_reason"], swarm["rounds"], swarm["runs"], swarm["verdict"]) == (
        "completed", "done", 1, 3, "approve")  # fmt: skip
    assert json.loads(swarm["spec"]) == {"members": [{"name": "reviewer", "role": "review", "count": 3}],
                                         "rounds_max": 1, "runs_max": 3}  # fmt: skip
    assert swarm["user_id"] == "alice" and swarm["ended"] is not None


def test_artifact_classes_reach_the_conversation_even_when_the_turn_is_cancelled(h):
    """8.1: `artifact.written` joins its classes into the conversation's taint in the event's own
    transaction. A hard cancel right after the write cannot leave the conversation less classed than a file
    it holds."""
    cid = h.conversation()
    stored_taint = lambda: json.loads(h.core.store.rows("SELECT taint FROM conversations WHERE id = ?", (cid,))[0]["taint"])  # noqa: E731
    seen: list[list[str]] = []

    def effect(db, event, **where):  # runs after the core's own effect, inside the same transaction
        seen.append(json.loads(db.execute("SELECT taint FROM conversations WHERE id = ?", (cid,)).fetchone()[0]))

    h.core.store.on_event("artifact.written", effect)
    # hold the engine right after the write, before the call's tool.completed, any taint.changed and the end
    h.engine.hold_when = lambda index, event: event["type"] == "tool.completed" and bool(event.get("artifact"))
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    written = h.wait_event(tid, "artifact.written")
    assert written["classes"] == ["external"] and not events_of(h, tid, "taint.changed")
    assert seen == [["external"]] and stored_taint() == ["external"]  # already there: nothing else said so yet
    running = h.core.turns._running[tid]

    async def cancel():
        running.task.cancel()  # hard: the engine closes nothing
        await h.ended(tid)

    h.on_loop(cancel)
    events = h.events(tid)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "cancelled"
    assert events[-1]["taint"] == ["external"]
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["taint"] == ["external"]


def test_a_written_artifact_stays_on_its_tool_call_however_the_turn_ends(harness, reduce, strip_times):
    """6.2, 7.4: the file version is committed with `artifact.written`, so its tool call names it from that
    event on. A turn that is closed before the call's own `tool.completed` (the engine raises, a hard
    cancel, a restart) stores the call with its artifact, as the stream showed it."""
    h = harness()
    after_write = lambda index, event: event["type"] == "tool.completed" and bool(event.get("artifact"))  # noqa: E731

    def stored_write(app, cid: str, tid: str) -> dict:
        (turn,) = [t for t in app.get(f"/api/v1/conversations/{cid}").json()["turns"] if t["id"] == tid]
        (write,) = [i for run in turn["runs"] for i in run["items"] if i["kind"] == "tool" and i["name"] == "artifact_write"]
        return write

    # the engine raises between the write and the end of its call
    h.engine.crash_when = after_write
    cid = h.conversation(mode="orchestrator", model="coder-fast")  # the model of the transcript
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    events = h.wait_done(tid)
    h.engine.crash_when = None
    (written,) = [e for e in events if e["type"] == "artifact.written"]
    artifact = {"file_id": written["file_id"], "name": "review.md", "version": 1}
    (closed,) = [e for e in events if e["type"] == "tool.completed" and e["tool_call_id"] == written["tool_call_id"]]
    assert closed["status"] == "cancelled" and closed.get("artifact") is None and events[-1]["status"] == "failed"
    write = stored_write(h, cid, tid)
    assert (write["status"], write["artifact"]) == ("cancelled", artifact)
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert strip_times(turn) == reduce(events)  # a reload equals the stream

    # a hard cancel at the same point
    h.clock.advance(11)
    h.engine.hold_when = after_write
    h.engine.gate.clear()
    cid = h.conversation(mode="orchestrator", model="coder-fast")
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    written = h.wait_event(tid, "artifact.written")
    running = h.core.turns._running[tid]

    async def cancel():
        running.task.cancel()
        await h.ended(tid)

    h.on_loop(cancel)
    events = h.events(tid)
    assert events[-1]["status"] == "cancelled"
    write = stored_write(h, cid, tid)
    assert (write["status"], write["artifact"]) == ("cancelled", {"file_id": written["file_id"], "name": "review.md", "version": 1})
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert strip_times(turn) == reduce(events)

    # a restart at the same point
    h.clock.advance(11)
    cid = h.conversation(mode="orchestrator", model="coder-fast")
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    written = h.wait_event(tid, "artifact.written")
    h.close()
    h2 = harness(path=h.tmp_path, clock=h.clock)
    write = stored_write(h2, cid, tid)
    assert (write["status"], write["artifact"]) == ("cancelled", {"file_id": written["file_id"], "name": "review.md", "version": 1})
    assert h2.get(f"/api/v1/turns/{tid}").json()["status"] == "interrupted"

    # a later `tool.completed` that names an artifact is what the call keeps (the same three keys)
    h2.engine.gate.set()
    h2.engine.hold_when = None
    h2.clock.advance(11)
    cid = h2.conversation()
    tid, events = h2.run_swarm(cid)
    assert stored_write(h2, cid, tid)["artifact"] == next(e for e in events if e["type"] == "tool.completed" and e.get("artifact"))["artifact"]


def test_a_failing_file_effect_ends_the_turn_and_stores_no_half_event(h):
    """An effect of another module raises inside `artifact.written` (a name taken under the engine's feet,
    7.7): the event is rolled back whole, the core's taint join included, and the turn ends as failed."""
    cid = h.conversation()

    def effect(db, event, **where):
        raise RuntimeError("UNIQUE constraint failed")

    h.core.store.on_event("artifact.written", effect)
    r = h.start(cid, "review", swarm=SWARM)
    events = h.wait_done(r.json()["turn_id"])
    assert events[-1]["status"] == "failed" and not [e for e in events if e["type"] == "artifact.written"]
    # closed in order all the same: the open artifact_write call, the closing message, the run, the turn
    assert [e["type"] for e in events[-4:]] == ["tool.completed", "message.completed", "run.completed", "turn.completed"]


# --- stop -------------------------------------------------------------------------------------------------
def closing(events: list[dict], after: str) -> list[dict]:
    index = max(i for i, e in enumerate(events) if e["type"] == after)
    return events[index + 1 :]


def check_swarm_closing(h, tid: str, tail: list[dict], members: list[str], root: str, swarm_call: str) -> None:
    kinds = [e["type"] for e in tail]
    # every member, then the swarm, then the swarm's tool call, the closing message, the root run, the turn
    assert kinds == ["run.completed"] * 3 + ["swarm.completed", "tool.completed", "message.completed", "run.completed",
                                             "turn.completed"]  # fmt: skip
    assert sorted(e["run_id"] for e in tail[:3]) == sorted(members)
    assert all(e["status"] == "cancelled" for e in tail[:3])
    swarm = tail[3]
    assert (swarm["status"], swarm["stop_reason"], swarm["runs"], swarm["verdict"], swarm["tally"]) == (
        "cancelled", "cancelled", 3, None, None)  # fmt: skip
    assert swarm["run_id"] == root and swarm["rounds"] == 1
    assert tail[4]["tool_call_id"] == swarm_call and tail[4]["status"] == "cancelled"
    assert tail[5]["synthetic"] is True and tail[5]["replay"] is True and tail[5]["run_id"] == root
    assert tail[6]["run_id"] == root and tail[7]["status"] == "cancelled"
    for e in h.events(tid):
        contracts.check_event_strict(e)
    stored = h.core.store.rows("SELECT status, stop_reason, runs FROM swarms WHERE turn_id = ?", (tid,))
    assert [tuple(r) for r in stored] == [("cancelled", "cancelled", 3)]
    statuses = [r["status"] for r in h.core.store.rows("SELECT status FROM runs WHERE turn_id = ? ORDER BY rowid", (tid,))]
    assert statuses == ["cancelled"] * 4
    assert h.core.store.rows("SELECT 1 FROM tool_calls WHERE turn_id = ? AND status = 'running'", (tid,)) == []
    assert h.core.store.history(h.core.hub.get(tid).conversation_id)[-1]["content"].endswith("stopped by the user]")


def held_swarm(h) -> tuple[str, list[str], str, str]:
    """A swarm turn held when its three members have started and none has ended."""
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_when = lambda index, event: event["type"] == "run.tools" and index > 6
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    h.wait_for(lambda: len(events_of(h, tid, "run.waiting")) == 2)
    runs = events_of(h, tid, "run.started")
    members = [e["run_id"] for e in runs if e["role"] == "worker"]
    assert len(members) == 3
    return tid, members, runs[0]["run_id"], events_of(h, tid, "swarm.started")[0]["tool_call_id"]


def test_stop_during_a_swarm_closes_every_member_in_order(h):
    tid, members, root, swarm_call = held_swarm(h)
    assert h.post(f"/api/v1/turns/{tid}/stop", {}).status_code == 202
    events = h.wait_done(tid)
    check_swarm_closing(h, tid, closing(events, "run.waiting"), members, root, swarm_call)
    (turn,) = h.get(f"/api/v1/conversations/{h.core.hub.get(tid).conversation_id}").json()["turns"]
    assert turn["status"] == "cancelled" and turn["swarms"][0]["status"] == "cancelled"


def test_a_hard_cancel_during_a_swarm_closes_every_member_in_order(h):
    """The engine closes nothing (its task is cancelled): the core closes the turn from what it tracked."""
    tid, members, root, swarm_call = held_swarm(h)
    running = h.core.turns._running[tid]

    async def cancel():
        running.task.cancel()
        await h.ended(tid)

    h.on_loop(cancel)
    check_swarm_closing(h, tid, closing(h.events(tid), "run.waiting"), members, root, swarm_call)


def test_a_worker_s_open_call_is_closed_before_its_run(h):
    """The same order for a delegate: what is open inside a worker, the worker, then the root's own calls."""
    cid = h.conversation(mode="orchestrator")
    # held where the first worker waits for its tool result and the root for both delegates
    h.engine.hold_when = lambda index, event: event["type"] == "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "how is the stack").json()["turn_id"]
    h.wait_for(lambda: len(events_of(h, tid, "tool.started")) >= 3)
    before = len(h.events(tid))
    running = h.core.turns._running[tid]

    async def cancel():
        running.task.cancel()
        await h.ended(tid)

    h.on_loop(cancel)
    events = h.events(tid)
    role = {e["run_id"]: e["role"] for e in events if e["type"] == "run.started"}
    tail = [(e["type"], role.get(e.get("run_id"), "turn")) for e in events[before:]]
    kinds = [t for t, _ in tail]
    assert tail[-3:] == [("message.completed", "root"), ("run.completed", "root"), ("turn.completed", "turn")]
    worker_done = max(i for i, t in enumerate(tail) if t == ("run.completed", "worker"))
    assert all(i < worker_done for i, t in enumerate(tail) if t == ("tool.completed", "worker"))
    assert all(i > worker_done for i, t in enumerate(tail) if t == ("tool.completed", "root"))
    assert kinds.count("turn.completed") == 1 and events[-1]["status"] == "cancelled"


# --- the development engine -------------------------------------------------------------------------------
class Control:
    def __init__(self):
        self.cancelled = asyncio.Event()

    async def request_approval(self, **call) -> dict:
        raise AssertionError("the swarm transcript asks for no approval")


def replay(request: dict) -> tuple[list[dict], dict]:
    async def go():
        events: list[dict] = []

        async def emit(event: dict) -> None:
            contracts.check_event_strict(event)
            events.append(event)

        return events, await DevEngine(0).run_turn(request, emit, Control())

    return asyncio.run(go())


def test_devengine_replays_the_third_transcript():
    golden = load_transcript("swarm")
    info = {"file_id": "f_00000000000000a1", "name": "spec.md", "origin": "upload", "kind": "markdown", "version": 3,
            "chars": 10, "lines": 2, "classes": ["confidential"]}  # fmt: skip
    request = {"mode": "swarm", "model": "coder", "text": "Is this sound?", "taint": [], "trace_id": "ab" * 16,
               "swarm": {"pattern": "panel", "roles": ["review"], "count": 3}, "attachments": [info], "files": [info]}  # fmt: skip
    events, result = replay(request)
    assert contracts.shape(events) == contracts.shape(golden) and len(events) == len(golden)
    assert [e["type"] for e in events] == [e["type"] for e in golden]
    # every id is fresh, and mapped consistently
    old = {v for e in golden for k, v in e.items() if isinstance(v, str) and contracts.ID_RE.match(v)}
    new = {v for e in events for k, v in e.items() if isinstance(v, str) and contracts.ID_RE.match(v)}
    assert not old & (new - {info["file_id"]}) and len(new) == len(old)
    swarm_id = next(e["swarm_id"] for e in events if e["type"] == "swarm.started")
    assert {e["swarm_id"] for e in events if e["type"] == "run.started" and e["role"] == "worker"} == {swarm_id}
    # the user's text, the attachments, the swarm option and the trace id are the request's
    started = events[0]
    assert (started["mode"], started["trace_id"], started["swarm"]) == ("swarm", "ab" * 16, request["swarm"])
    assert started["taint"] == ["confidential"]
    assert next(e for e in events if e["type"] == "message.completed")["text"] == "Is this sound?"
    attached = next(e for e in events if e["type"] == "files.attached")
    assert attached["files"] == [{"file_id": info["file_id"], "name": "spec.md", "version": 3, "chars": 10, "lines": 2,
                                  "classes": ["confidential"], "inline": "full"}]  # fmt: skip
    forced = next(e for e in events if e["type"] == "tool.started" and e["name"] == "swarm")
    assert json.loads(forced["arguments"]) == {"team": "review-panel", "goal": "Is this sound?", "files": ["spec.md"]}
    # the taint: the attachment's class is announced after files.attached, and the artifact carries the writer's
    assert [e["taint"] for e in events if e["type"] == "taint.changed"] == [["confidential"]]
    written = next(e for e in events if e["type"] == "artifact.written")
    assert written["classes"] == ["confidential", "external"] and written["created"] is True and written["version"] == 1
    done = next(e for e in events if e["type"] == "tool.completed" and e.get("artifact"))
    assert done["artifact"] == {"file_id": written["file_id"], "name": "review.md", "version": 1}
    assert result["status"] == "completed" and result["taint"] == ["confidential", "external", "internal"]


def test_devengine_swarm_replay_without_attachments_and_onto_an_existing_file():
    held = {"file_id": "f_00000000000000b1", "name": "review.md", "origin": "artifact", "kind": "markdown",
            "version": 4, "chars": 1, "lines": 1, "classes": []}  # fmt: skip
    events, _ = replay({"mode": "single", "text": "x", "taint": [], "swarm": {"team": "review-panel"}, "files": [held]})
    kinds = [e["type"] for e in events]
    assert "files.attached" not in kinds and "taint.changed" not in kinds  # nothing attached, nothing to announce
    assert events[0]["trace_id"] is None  # the request named none: never the transcript's
    written = next(e for e in events if e["type"] == "artifact.written")
    assert (written["file_id"], written["version"], written["created"]) == ("f_00000000000000b1", 5, False)
    done = next(e for e in events if e["type"] == "tool.completed" and e.get("artifact"))
    assert done["preview"] == "wrote review.md v5: 103 chars, 5 lines" and done["result_chars"] == len(done["preview"])
    # the name of an upload is never taken: the artifact gets another
    upload = {**held, "origin": "upload"}
    events, _ = replay({"mode": "single", "text": "x", "taint": [], "swarm": {"team": "review-panel"}, "files": [upload]})
    written = next(e for e in events if e["type"] == "artifact.written")
    assert (written["name"], written["version"], written["created"]) == ("review-2.md", 1, True)
    assert written["file_id"] != held["file_id"]


def test_devengine_swarm_turns_through_the_api_twice(harness):
    h = harness(fakes=False, env={"DEV_IDENTITY": "demo:admin"})
    cid = h.post("/api/v1/conversations", {"mode": "single", "model": "coder"}, user=None).json()["id"]
    seen: set[str] = set()
    for index in range(2):
        h.clock.advance(1)
        r = h.post(f"/api/v1/conversations/{cid}/turns",
                   {"text": "review", "client_id": f"c{index}", "swarm": {"team": "review-panel"}}, user=None)  # fmt: skip
        events = h.wait_done(r.json()["turn_id"])
        ids = {v for e in events for v in e.values() if isinstance(v, str) and contracts.ID_RE.match(v)}
        assert not ids & seen and events[-1]["status"] == "completed"
        seen |= ids
    turns = h.get(f"/api/v1/conversations/{cid}", user=None).json()["turns"]
    assert [t["mode"] for t in turns] == ["swarm", "swarm"] and [len(t["swarms"]) for t in turns] == [1, 1]
    assert h.get(f"/api/v1/conversations/{cid}", user=None).json()["conversation"]["mode"] == "single"


# --- a swarm that a restart interrupted (6.2) -------------------------------------------------------------
def test_an_interrupted_swarm_gets_what_its_stored_member_runs_say(harness):
    h = harness()
    costs = {20: 0.1, 26: 0.2, 27: 0.3, 32: 0.25}  # the first member's two calls and its run; the second's call
    for index, event in enumerate(h.engine._transcripts["swarm"]):
        if index in costs:
            event["cost_usd"] = costs[index]
    cid = h.conversation()
    # the first member has ended, the second has answered and is still open, the third has not called yet
    h.engine.hold_when = lambda index, event: index >= 33
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    h.wait_for(lambda: sum(e["type"] == "message.completed" for e in h.events(tid)) == 5)
    h.clock.advance(7)
    h.close()

    h2 = harness(path=h.tmp_path, clock=h.clock)
    (turn,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"]
    (swarm,) = turn["swarms"]
    members = [run for run in turn["runs"] if run["swarm_id"] == swarm["id"]]
    assert [run["status"] for run in members] == ["completed", "interrupted", "interrupted"]
    assert swarm["status"] == "interrupted" and swarm["stop_reason"] is None and swarm["verdict"] is None
    # like a run: the numbers of what is stored beside it, not the defaults of the row
    assert swarm["runs"] == len(members) == 3 and swarm["rounds"] == 1
    assert swarm["usage"] == {"prompt_tokens": 1320 + 360, "completion_tokens": 100 + 52, "cached_tokens": 0,
                              "reasoning_tokens": 18}  # fmt: skip
    assert swarm["usage"] == {key: sum(run["usage"][key] for run in members) for key in contracts.USAGE_KEYS}
    assert swarm["cost_usd"] == pytest.approx(0.3 + 0.25) == pytest.approx(sum(run["cost_usd"] for run in members))
    ended = h2.core.store.rows("SELECT ended FROM swarms WHERE id = ?", (swarm["id"],))[0]["ended"]
    assert ended == h2.clock()
    # the turn's own sums are those of its messages, as before
    assert turn["status"] == "interrupted" and turn["usage"]["prompt_tokens"] == 380 + 940 + 360


def test_an_interrupted_swarm_without_a_member_keeps_zeroes(harness):
    h = harness()
    cid = h.conversation()
    h.engine.hold_when = lambda index, event: event["type"] == "swarm.progress"
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    h.wait_event(tid, "swarm.started")
    h.close()
    h2 = harness(path=h.tmp_path, clock=h.clock)
    (swarm,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["swarms"]
    assert (swarm["status"], swarm["rounds"], swarm["runs"], swarm["cost_usd"]) == ("interrupted", 0, 0, 0.0)
    assert swarm["usage"] == dict.fromkeys(contracts.USAGE_KEYS, 0)


def test_a_swarm_that_ended_before_the_restart_keeps_its_own_numbers(harness):
    h = harness()
    cid = h.conversation()
    h.engine.hold_when = lambda index, event: event["type"] == "tool.completed" and index > 41
    h.engine.gate.clear()
    tid = h.start(cid, "review", swarm=SWARM).json()["turn_id"]
    done = h.wait_event(tid, "swarm.completed")
    h.close()
    h2 = harness(path=h.tmp_path, clock=h.clock)
    (swarm,) = h2.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["swarms"]
    assert swarm["status"] == "completed" and (swarm["rounds"], swarm["runs"]) == (done["rounds"], done["runs"])
    assert swarm["usage"] == done["usage"] and swarm["verdict"] == done["verdict"]
