"""A turn's life with an injected engine that replays the golden transcripts: start, limits, the event
stream, stop, approvals, and a conversation that is deleted while its turn starts (6.2)."""

import asyncio
import json
import sqlite3
import threading

from web_harness import contracts


def hold(h, at=None):
    h.engine.hold_at = at
    h.engine.gate.clear()


# --- start -------------------------------------------------------------------------------------------
def test_post_turn_answers_202_and_the_stream_url(h):
    cid = h.conversation(mode="orchestrator")
    r = h.start(cid)
    assert r.status_code == 202
    tid = r.json()["turn_id"]
    assert contracts.ID_RE.match(tid) and r.json() == {"turn_id": tid, "events": f"/api/v1/turns/{tid}/events"}
    h.wait_done(tid)
    turn = h.get(f"/api/v1/turns/{tid}").json()
    assert set(turn) == {"id", "conversation_id", "status", "reason", "usage", "cost_usd", "cost_known", "fallback",
                         "started", "ended", "trace_id"}  # fmt: skip
    assert turn["status"] == "completed" and turn["conversation_id"] == cid and turn["cost_usd"] == 0.04512


def test_the_same_client_id_returns_the_same_turn(h):
    cid = h.conversation(mode="orchestrator")
    hold(h)
    first = h.start(cid, client_id="tab-1").json()["turn_id"]
    again = h.start(cid, client_id="tab-1")
    assert again.status_code == 202 and again.json()["turn_id"] == first  # not 409, although the turn runs
    h.engine.gate.set()
    h.wait_done(first)
    assert h.start(cid, client_id="tab-1").json()["turn_id"] == first  # and after it ended
    assert len(h.engine.requests) == 1
    assert len(h.get(f"/api/v1/conversations/{cid}").json()["turns"]) == 1
    assert h.start(cid, client_id="tab-2").json()["turn_id"] != first


def test_the_request_the_engine_gets(h):
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2", options={"web": False, "servers": ["docs"]})
    h.run_turn(cid, "first question")
    h.clock.advance(5)
    tid, _ = h.run_turn(cid, "second question")
    request = h.engine.requests[-1]
    assert request == {
        "turn_id": tid, "conversation_id": cid, "user_id": "alice", "is_admin": False,
        "mode": "orchestrator", "model": "frontier/claude-fable-5-2",
        "history": [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "The stack is healthy: no alerts, GPU 0 at 41 %, coder loaded. "
                                             "The newest llama.cpp release is b9999 from 2026-12-20."},
        ],
        "text": "second question", "taint": ["external", "internal"],
        "options": {"web": False, "servers": ["docs"]},
        "cost_ceiling_usd": 1.0,
        "trace_id": request["trace_id"], "swarm": None, "teams": [], "attachments": [], "files": [],
    }  # fmt: skip
    assert contracts.TRACE_ID_RE.match(request["trace_id"])
    assert h.engine.checked[-1] == request  # check_turn saw the same request before the turn started


def test_an_engine_refusal_starts_nothing(h):
    cid = h.conversation()
    h.engine.refuse = contracts.EngineRefusal("context_full", "the conversation no longer fits the model")
    r = h.start(cid)
    assert r.status_code == 409
    assert r.json() == {"error": {"code": "context_full", "message": "the conversation no longer fits the model"}}
    assert h.engine.requests == [] and h.get(f"/api/v1/conversations/{cid}").json()["turns"] == []
    h.engine.refuse = None
    assert h.start(cid).status_code == 202


def test_model_checks_on_create_and_patch(h):
    h.engine.refuse = contracts.EngineRefusal("model_unavailable", "this model is not on the key")
    r = h.post("/api/v1/conversations", {"mode": "single", "model": "frontier/unknown"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "model_unavailable"
    assert h.engine.checked[-1]["text"] == "" and h.engine.checked[-1]["history"] == []
    h.engine.refuse = None
    cid = h.conversation(mode="orchestrator")
    h.run_turn(cid)
    h.engine.refuse = contracts.EngineRefusal("taint_blocks_model", "this conversation holds data that may not go there")
    r = h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": "frontier/claude-fable-5-2"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "taint_blocks_model"
    checked = h.engine.checked[-1]
    assert checked["model"] == "frontier/claude-fable-5-2" and checked["taint"] == ["external", "internal"]
    assert checked["text"] == "" and len(checked["history"]) == 2 and checked["conversation_id"] == cid
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["model"] == "coder"
    # a title needs no model check
    assert h.request("PATCH", f"/api/v1/conversations/{cid}", body={"title": "Renamed"}).json()["title"] == "Renamed"
    h.engine.refuse = None
    patched = h.request("PATCH", f"/api/v1/conversations/{cid}",
                        body={"mode": "single", "model": "frontier/claude-fable-5-2", "options": {"web": False}}).json()  # fmt: skip
    assert (patched["mode"], patched["model"], patched["options"]) == ("single", "frontier/claude-fable-5-2",
                                                                       {"web": False, "servers": []})  # fmt: skip


def test_one_turn_per_conversation_and_per_user(h):
    one, two = h.conversation(mode="orchestrator"), h.conversation(mode="orchestrator")
    hold(h)
    tid = h.start(one).json()["turn_id"]
    r = h.start(one)
    assert r.status_code == 409 and r.json()["error"]["code"] == "turn_running"
    r = h.start(two)
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_turns"
    # a running turn blocks a change of model or options, not of the title
    r = h.request("PATCH", f"/api/v1/conversations/{one}", body={"model": "coder"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "turn_running"
    assert h.request("PATCH", f"/api/v1/conversations/{one}", body={"options": {"web": False}}).status_code == 409
    assert h.request("PATCH", f"/api/v1/conversations/{one}", body={"title": "While it runs"}).status_code == 200
    h.engine.gate.set()
    h.wait_done(tid)
    assert h.start(two).status_code == 202


# The route looks the conversation up when the headers arrive; the body can come much later. What happens to
# the conversation in between (a turn that ends, a PATCH) must be in what starts then.
def test_a_turn_starts_from_the_conversation_as_it_is_when_the_turn_starts(h):
    cid = h.conversation(mode="orchestrator")
    turns_path, path = f"/api/v1/conversations/{cid}/turns", f"/api/v1/conversations/{cid}"

    async def go():
        release, asked = asyncio.Event(), asyncio.Event()
        held = asyncio.ensure_future(h.asgi("POST", turns_path, {"text": "second question", "client_id": "held"},
                                            hold=release, asked=asked))  # fmt: skip
        await asked.wait()  # the route has read the conversation: no taint, model coder, web on
        status, first = await h.asgi("POST", turns_path, {"text": "first question", "client_id": "first"})
        assert status == 202
        await h.ended(first["turn_id"])  # the turn has left a taint
        status, patched = await h.asgi("PATCH", path, {"mode": "single", "model": "coder-fast",
                                                       "options": {"web": False, "servers": ["docs"]}})  # fmt: skip
        assert status == 200 and patched["taint"] == ["external", "internal"]
        release.set()
        status, second = await held
        assert status == 202
        return second["turn_id"]

    tid = h.on_loop(go)
    asked = h.wait_event(tid, "approval.requested")  # the turn reaches the engine after the 202
    request = h.engine.requests[-1]
    assert request["turn_id"] == tid and request["text"] == "second question"
    assert request["taint"] == ["external", "internal"]  # not the empty set the route saw
    assert (request["mode"], request["model"]) == ("single", "coder-fast")
    assert request["options"] == {"web": False, "servers": ["docs"]}
    assert [m["content"] for m in request["history"]][0] == "first question"
    assert h.engine.checked[-1] == request  # check_turn refuses a taint that blocks the model on this request
    row = h.core.store._one("SELECT mode, model FROM turns WHERE id = ?", (tid,))
    assert (row["mode"], row["model"]) == ("single", "coder-fast")
    h.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "allow"})
    h.wait_done(tid)
    assert h.get(path).json()["conversation"]["taint"] == ["external", "internal"]


def test_a_refusal_for_the_taint_reaches_a_turn_whose_body_came_late(h):
    """The engine refuses a frontier model for a conversation whose taint blocks it. It can only do that
    for the taint it is shown."""
    cid = h.conversation(mode="orchestrator")
    turns_path = f"/api/v1/conversations/{cid}/turns"

    def check_turn(request, record=h.engine.check_turn):
        record(request)
        if request["text"] and request["taint"]:
            raise contracts.EngineRefusal("taint_blocks_model", "this conversation holds data that may not go there")

    h.engine.check_turn = check_turn

    async def go():
        release, asked = asyncio.Event(), asyncio.Event()
        held = asyncio.ensure_future(h.asgi("POST", turns_path, {"text": "late", "client_id": "held"},
                                            hold=release, asked=asked))  # fmt: skip
        await asked.wait()
        h.engine.check_turn = h.engine.__class__.check_turn.__get__(h.engine)  # the first turn is not refused
        status, first = await h.asgi("POST", turns_path, {"text": "first question", "client_id": "first"})
        assert status == 202
        await h.ended(first["turn_id"])
        h.engine.check_turn = check_turn
        release.set()
        return await held

    status, body = h.on_loop(go)
    assert status == 409 and body["error"]["code"] == "taint_blocks_model"
    assert len(h.engine.requests) == 1 and len(h.get(f"/api/v1/conversations/{cid}").json()["turns"]) == 1


def test_a_patch_is_checked_against_the_conversation_as_it_is_when_the_body_arrives(h):
    cid = h.conversation(mode="orchestrator")
    turns_path, path = f"/api/v1/conversations/{cid}/turns", f"/api/v1/conversations/{cid}"

    async def go():
        release, asked = asyncio.Event(), asyncio.Event()
        held = asyncio.ensure_future(h.asgi("PATCH", path, {"model": "frontier/claude-fable-5-2"},
                                            hold=release, asked=asked))  # fmt: skip
        await asked.wait()
        status, first = await h.asgi("POST", turns_path, {"text": "first question", "client_id": "first"})
        assert status == 202
        await h.ended(first["turn_id"])
        release.set()
        return await held

    status, patched = h.on_loop(go)
    assert status == 200 and patched["model"] == "frontier/claude-fable-5-2"
    checked = h.engine.checked[-1]
    assert checked["text"] == "" and checked["model"] == "frontier/claude-fable-5-2"
    assert checked["taint"] == ["external", "internal"] and len(checked["history"]) == 2


def test_a_turn_for_a_conversation_that_was_deleted_meanwhile_is_not_found(h):
    cid = h.conversation(mode="orchestrator")

    async def go():
        release, asked = asyncio.Event(), asyncio.Event()
        held = asyncio.ensure_future(h.asgi("POST", f"/api/v1/conversations/{cid}/turns",
                                            {"text": "late", "client_id": "held"}, hold=release, asked=asked))  # fmt: skip
        await asked.wait()
        status, _ = await h.asgi("DELETE", f"/api/v1/conversations/{cid}")
        assert status == 204
        release.set()
        return await held

    status, body = h.on_loop(go)
    assert status == 404 and body == {"error": {"code": "not_found", "message": "not found"}}
    assert h.engine.requests == [] and [c["text"] for c in h.engine.checked] == [""]  # only the check at creation


def test_a_change_of_what_a_turn_starts_from_waits_for_a_turn_that_is_starting(h):
    cid = h.conversation(mode="orchestrator")
    path = f"/api/v1/conversations/{cid}"

    async def go():
        async with h.core.turns.start_lock:  # a turn is being started
            title = await h.asgi("PATCH", path, {"title": "Renamed"})  # nothing a turn starts from
            change = asyncio.ensure_future(h.asgi("PATCH", path, {"model": "coder-fast"}))
            await asyncio.sleep(0.05)
            waited = not change.done()
        return title, waited, await change

    title, waited, change = h.on_loop(go)
    assert title[0] == 200 and title[1]["title"] == "Renamed"
    assert waited and change[0] == 200 and change[1]["model"] == "coder-fast"


def test_three_turns_per_process(h):
    hold(h)
    tids = []
    for user in ("alice", "bob", "carol"):
        r = h.start(h.conversation(user, mode="orchestrator"), user=user)
        assert r.status_code == 202
        tids.append(r.json()["turn_id"])
    dave = h.conversation("dave", mode="orchestrator")
    r = h.start(dave, user="dave")
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_turns"
    h.engine.gate.set()
    for tid in tids:
        h.wait_done(tid)
    assert h.start(dave, user="dave").status_code == 202


def test_six_starts_a_minute(h):
    cid = h.conversation(mode="orchestrator")
    for _ in range(6):
        h.clock.advance(1)
        h.run_turn(cid)
    r = h.start(cid)
    assert r.status_code == 429 and r.json()["error"]["code"] == "turn_rate"
    bob = h.conversation("bob", mode="orchestrator")
    assert h.start(bob, user="bob").status_code == 202  # per user
    h.clock.advance(55)  # the first start is now more than a minute old
    assert h.start(cid).status_code == 202


def test_the_daily_cost_cap_and_the_turn_ceiling(h):
    h.engine.set_cost(0.40)
    r = h.admin("PUT", "/api/v1/admin/settings", {"limits.user_daily_cost_usd": 1.0, "limits.turn_cost_usd": 0.5})
    assert r.status_code == 200
    cid = h.conversation(mode="orchestrator")
    h.run_turn(cid)
    assert h.engine.requests[-1]["cost_ceiling_usd"] == 0.5  # min(turn ceiling, cap - spent 0)
    h.clock.advance(100)
    h.run_turn(cid)
    assert h.engine.requests[-1]["cost_ceiling_usd"] == 0.5  # min(0.5, 1.0 - 0.4)
    h.clock.advance(100)
    h.run_turn(cid)
    assert abs(h.engine.requests[-1]["cost_ceiling_usd"] - 0.2) < 1e-9  # min(0.5, 1.0 - 0.8): what is left
    assert abs(h.get("/api/v1/catalogue").json()["limits"]["user_spent_today_usd"] - 1.2) < 1e-9
    h.clock.advance(100)
    r = h.start(cid)
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_cost_cap"
    assert len(h.engine.requests) == 3
    assert h.start(h.conversation("bob", mode="orchestrator"), user="bob").status_code == 202  # bob spent nothing
    h.clock.advance(86_400)  # a day later the window is empty again
    assert h.start(cid).status_code == 202


# --- the event stream --------------------------------------------------------------------------------
def test_sse_framing_and_content(h, sse):
    cid = h.conversation()
    tid, held = h.run_turn(cid, "What about retention?")
    r = h.get(f"/api/v1/turns/{tid}/events")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
    assert r.text.endswith("\n\n")
    events, _ = sse(r.text)
    assert events == held
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))  # from 1, no gaps
    assert events[0]["type"] == "turn.started" and events[-1]["type"] == "turn.completed"
    for e in events:
        assert e["turn_id"] == tid and isinstance(e["ts"], float)
        contracts.check_event(e)
        # nothing else on the wire: the type's keys, and of the optional keys of version 2 (8.3) only the
        # trace id the core made for this turn
        contracts.check_event_strict(e)
        extra = set(e) - {"seq", "ts", "turn_id", "type", *contracts.EVENT_KEYS[e["type"]]}
        assert extra == ({"trace_id"} if e["type"] == "turn.started" else set()) and "private" not in e
    user = next(e for e in events if e["type"] == "message.completed")
    assert user["role"] == "user" and user["text"] == "What about retention?"


def test_private_never_reaches_the_wire(h):
    single = h.engine._transcripts["single"]
    secret_result = next(e for e in single if e["type"] == "tool.completed")["private"]["result"]
    for events in h.engine._transcripts.values():
        for e in events:
            if e["type"] == "tool.completed":
                e["preview"] = "short preview"
                e["private"] = {"result": "FULL-RESULT " + secret_result}
    cid = h.conversation()
    tid, _ = h.run_turn(cid)
    body = h.get(f"/api/v1/turns/{tid}/events").text
    assert '"private"' not in body and "FULL-RESULT" not in body and "short preview" in body
    assert all("private" not in e for e in h.events(tid))
    # the hub persisted from it: the stored result is the full text
    kid = next(e["tool_call_id"] for e in h.events(tid) if e["type"] == "tool.started")
    stored = h.get(f"/api/v1/tool-calls/{kid}").json()
    assert stored["result"] == "FULL-RESULT " + secret_result and "preview" not in stored
    assert stored["status"] == "ok" and stored["approval"] == {"decision": "allow", "by": "alice"}
    item = h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["runs"][0]["items"][1]
    assert item["id"] == kid and item["preview"].startswith("FULL-RESULT") and "result" not in item


def test_resume_by_last_event_id_and_after(h, sse):
    cid = h.conversation(mode="orchestrator")
    tid, held = h.run_turn(cid)
    total = len(held)
    url = f"/api/v1/turns/{tid}/events"
    assert [e["seq"] for e in sse(h.get(url + "?after=10").text)[0]] == list(range(11, total + 1))
    assert [e["seq"] for e in sse(h.get(url, headers={"Last-Event-ID": "40"}).text)[0]] == list(range(41, total + 1))
    # a reconnecting EventSource sends both: the newer position wins
    both = sse(h.get(url + "?after=3", headers={"Last-Event-ID": "44"}).text)[0]
    assert [e["seq"] for e in both] == list(range(45, total + 1))
    assert sse(h.get(url + f"?after={total}").text)[0] == []
    assert sse(h.get(url + "?after=0").text)[0] == held
    for bad in ("?after=-1", "?after=x", "?after=1.5"):
        assert h.get(url + bad).status_code == 400
    assert h.get(url, headers={"Last-Event-ID": "abc"}).status_code == 400


def test_a_live_stream_delivers_what_comes_later_and_ends_with_the_turn(h, sse):
    cid = h.conversation(mode="orchestrator")
    hold(h, at="step.started")
    tid = h.start(cid).json()["turn_id"]
    h.wait_event(tid, "run.tools")
    seen = len(h.events(tid))
    threading.Timer(0.15, h.engine.gate.set).start()
    events, _ = sse(h.get(f"/api/v1/turns/{tid}/events?after={seen - 1}").text)  # blocks until turn.completed
    assert events[0]["seq"] == seen and events[-1]["type"] == "turn.completed"
    assert [e["seq"] for e in events] == list(range(seen, events[-1]["seq"] + 1))
    assert contracts.shape(sse(h.get(f"/api/v1/turns/{tid}/events").text)[0]) == contracts.shape(h.engine._transcripts["orchestrator"])


def test_heartbeats_while_nothing_happens(h, sse):
    h.core.hub.heartbeat_s = 0.02
    cid = h.conversation(mode="orchestrator")
    hold(h, at="step.started")
    tid = h.start(cid).json()["turn_id"]
    h.wait_event(tid, "run.tools")
    threading.Timer(0.2, h.engine.gate.set).start()
    body = h.get(f"/api/v1/turns/{tid}/events").text
    events, heartbeats = sse(body)
    assert heartbeats >= 3 and "\n\n: hb\n\n" in body
    assert events == h.wait_done(tid)
    assert contracts.limit("HEARTBEAT_S") == 15


def test_events_are_gone_ten_minutes_after_the_turn_ended(h):
    cid = h.conversation(mode="orchestrator")
    tid, _ = h.run_turn(cid)
    h.clock.advance(599)
    assert h.get(f"/api/v1/turns/{tid}/events").status_code == 200
    h.clock.advance(2)
    r = h.get(f"/api/v1/turns/{tid}/events")
    assert r.status_code == 410 and r.json()["error"]["code"] == "events_gone"
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "completed"  # the turn itself is still there
    assert len(h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["runs"]) == 3


def test_a_running_turn_is_never_pruned(h):
    cid = h.conversation(mode="orchestrator")
    hold(h)
    tid = h.start(cid).json()["turn_id"]
    h.clock.advance(5_000)
    assert h.core.hub.get(tid) is not None
    h.engine.gate.set()
    h.wait_done(tid)


def test_the_active_turn_snapshot_has_no_runs(h):
    cid = h.conversation(mode="orchestrator")
    h.run_turn(cid, "first")
    hold(h, at="tool.started")
    tid = h.start(cid, "second").json()["turn_id"]
    h.wait_event(tid, "message.completed")
    body = h.get(f"/api/v1/conversations/{cid}").json()
    assert body["active_turn"] == tid and len(body["turns"]) == 2
    done, active = body["turns"]
    assert done["status"] == "completed" and done["user"]["text"] == "first" and len(done["runs"]) == 3
    assert active["id"] == tid and active["status"] == "running" and active["runs"] == [] and active["user"] is None
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "running"
    assert h.get("/api/v1/conversations").json()["conversations"][0]["running"] is True
    h.engine.gate.set()
    h.wait_done(tid)
    body = h.get(f"/api/v1/conversations/{cid}").json()
    assert body["active_turn"] is None and body["turns"][1]["user"]["text"] == "second" and len(body["turns"][1]["runs"]) == 3


# --- stop --------------------------------------------------------------------------------------------
def test_stop_ends_the_turn_as_cancelled_and_the_next_turn_completes(h):
    cid = h.conversation(mode="orchestrator")
    hold(h, at="tool.completed")
    tid = h.start(cid, "stop me").json()["turn_id"]
    h.wait_for(lambda: sum(e["type"] == "tool.started" for e in h.events(tid)) == 4)
    r = h.post(f"/api/v1/turns/{tid}/stop", {})
    assert r.status_code == 202
    events = h.wait_done(tid)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "cancelled"
    started = {e["tool_call_id"] for e in events if e["type"] == "tool.started"}
    cancelled = {e["tool_call_id"] for e in events if e["type"] == "tool.completed" and e["status"] == "cancelled"}
    assert started == cancelled and len(started) == 4  # every open call was closed
    runs_started = [e["run_id"] for e in events if e["type"] == "run.started"]
    runs_ended = [e for e in events if e["type"] == "run.completed"]
    assert {e["run_id"] for e in runs_ended} == set(runs_started) and all(e["status"] == "cancelled" for e in runs_ended)
    assert runs_ended[-1]["run_id"] == runs_started[0]  # the root run closes last
    closing = [e for e in events if e["type"] == "message.completed" and e["synthetic"]]
    assert len(closing) == 1 and closing[0]["replay"] is True and closing[0]["run_id"] == runs_started[0]
    assert closing[0]["text"] == "[the turn ended before an answer: stopped by the user]"
    turn = h.get(f"/api/v1/turns/{tid}").json()
    assert turn["status"] == "cancelled" and turn["ended"] is not None
    # idempotent, also for a turn that has ended
    assert h.post(f"/api/v1/turns/{tid}/stop", {}).status_code == 202
    assert h.post(f"/api/v1/turns/{tid}/stop", {"force": True}).status_code == 400
    # the stored history is well formed, and the next turn runs
    h.engine.gate.set()
    h.clock.advance(1)
    _, events = h.run_turn(cid, "and again")
    assert events[-1]["status"] == "completed"
    assert h.engine.requests[-1]["history"] == [
        {"role": "user", "content": "stop me"},
        {"role": "assistant", "content": "[the turn ended before an answer: stopped by the user]"},
    ]


def test_stop_while_an_approval_is_pending(h):
    cid = h.conversation()
    tid = h.start(cid).json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    assert h.post(f"/api/v1/turns/{tid}/stop", {}).status_code == 202
    events = h.wait_done(tid)
    resolved = next(e for e in events if e["type"] == "approval.resolved")
    assert resolved["decision"] == "deny" and events[-1]["status"] == "cancelled"
    r = h.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "allow"})
    assert r.status_code == 409


def test_a_turn_cancelled_while_an_event_is_being_stored_is_closed_once(h):
    """The store's write runs in a thread that a cancellation cannot stop. The event it writes has to be
    in memory too before anybody closes the turn, or the forced close writes a second closing message."""
    store, entered, release = h.core.store, threading.Event(), threading.Event()
    apply_event = store.apply_event

    def slow(event, **where):
        if event["type"] == "message.completed" and event["role"] == "assistant" and event["replay"]:
            entered.set()
            assert release.wait(5)
        return apply_event(event, **where)

    store.apply_event = slow
    cid = h.conversation(mode="orchestrator")
    tid = h.start(cid, "cancel me").json()["turn_id"]
    assert entered.wait(5)  # the final answer is on its way into the database
    running = h.core.turns._running[tid]

    async def cancel():
        running.task.cancel()
        await asyncio.sleep(0.02)
        return running.task.done()

    assert h.on_loop(cancel) is False  # the cancellation waits for the write it cannot undo
    release.set()
    events = h.wait_done(tid)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "cancelled"
    closing = [e for e in events if e["type"] == "message.completed" and e["role"] == "assistant" and e["replay"]]
    assert len(closing) == 1 and closing[0]["synthetic"] is False  # the stream has the stored answer, once
    history = store.history(cid)
    assert [m["role"] for m in history] == ["user", "assistant"] and history[1]["content"] == closing[0]["text"]
    (turn,) = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    stored = [i["id"] for run in turn["runs"] for i in run["items"] if i["kind"] == "message"]
    streamed = [e["message_id"] for e in events if e["type"] == "message.completed" and e["role"] == "assistant"]
    assert sorted(stored) == sorted(streamed)  # nothing is stored that the stream does not hold


def test_delete_stops_a_running_turn_first(h):
    cid = h.conversation(mode="orchestrator")
    hold(h)
    tid = h.start(cid).json()["turn_id"]
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    assert not h.core.turns.is_running(tid)
    assert h.core.hub._turns[tid].events[-1]["status"] == "cancelled"
    h.engine.gate.set()
    assert h.start(h.conversation(mode="orchestrator")).status_code == 202  # the user's slot is free again


# --- approvals ---------------------------------------------------------------------------------------
def test_approval_allow(h):
    cid = h.conversation()
    tid = h.start(cid).json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    assert contracts.ID_RE.match(asked["approval_id"]) and asked["approval_id"].startswith("a_")
    assert asked["arguments"] == '{"query": "log retention"}' and asked["name"] == "docs__search"
    assert asked["expires"] == h.clock() + 120
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "running"  # it waits
    r = h.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "allow"})
    assert r.status_code == 200 and r.json() == {"approval_id": asked["approval_id"], "decision": "allow"}
    events = h.wait_done(tid)
    resolved = [e for e in events if e["type"] == "approval.resolved"]
    assert len(resolved) == 1 and resolved[0]["decision"] == "allow" and resolved[0]["by"] == "alice"
    assert resolved[0]["approval_id"] == asked["approval_id"] and resolved[0]["tool_call_id"] == asked["tool_call_id"]
    assert contracts.shape(events) == contracts.shape(h.engine._transcripts["single"])
    assert next(e for e in events if e["type"] == "tool.completed")["status"] == "ok"


def test_approval_deny(h):
    cid = h.conversation()
    tid, events = h.run_turn(cid, decision="deny")
    resolved = next(e for e in events if e["type"] == "approval.resolved")
    assert resolved["decision"] == "deny" and resolved["by"] == "alice"
    done = next(e for e in events if e["type"] == "tool.completed")
    assert done["status"] == "denied"
    item = h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["runs"][0]["items"][1]
    assert item["status"] == "denied" and item["approval"] == {"decision": "deny", "by": "alice"}
    assert h.get(f"/api/v1/conversations/{cid}").json()["conversation"]["taint"] == []  # nothing came back


def test_approval_timeout(h):
    h.core.turns.approval_timeout_s = 0.05
    cid = h.conversation()
    tid = h.start(cid).json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    events = h.wait_done(tid)
    resolved = next(e for e in events if e["type"] == "approval.resolved")
    assert resolved["decision"] == "deny" and resolved["by"] == "timeout"
    assert next(e for e in events if e["type"] == "tool.completed")["status"] == "denied"
    r = h.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "allow"})
    assert r.status_code == 410 and r.json()["error"]["code"] == "expired"
    item = h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]["runs"][0]["items"][1]
    assert item["approval"] == {"decision": "deny", "by": "timeout"}
    assert contracts.limit("APPROVAL_TIMEOUT_S") == 120


def test_approval_answered_twice(h):
    cid = h.conversation()
    hold(h, at="tool.completed")  # the turn stays alive after the answer
    tid = h.start(cid).json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    url = f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}"
    assert h.post(url, {"decision": "deny"}).status_code == 200
    for decision in ("allow", "deny"):
        r = h.post(url, {"decision": decision})
        assert r.status_code == 409 and r.json()["error"]["code"] == "already_resolved"
    h.engine.gate.set()
    events = h.wait_done(tid)
    assert [e["decision"] for e in events if e["type"] == "approval.resolved"] == ["deny"]  # the first answer stands
    assert h.post(url, {"decision": "allow"}).status_code == 409


def test_approval_bodies_and_unknown_ids(h):
    cid = h.conversation()
    tid = h.start(cid).json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    url = f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}"
    for body in ({}, {"decision": "maybe"}, {"decision": True}, {"decision": "allow", "for": "turn"}):
        assert h.post(url, body).status_code == 400, body
    assert h.post(f"/api/v1/turns/{tid}/approvals/a_ffffffffffffffff", {"decision": "allow"}).status_code == 404
    assert h.post(f"/api/v1/turns/{tid}/approvals/nonsense", {"decision": "allow"}).status_code == 404
    assert h.post(url, {"decision": "allow"}).status_code == 200  # still pending after all of that
    h.wait_done(tid)


# --- an engine that breaks its contract ----------------------------------------------------------------
def test_an_engine_that_raises_ends_the_turn_as_failed(h):
    cid = h.conversation(mode="orchestrator")
    h.engine.crash_at = "tool.completed"
    tid = h.start(cid, "this will break").json()["turn_id"]
    events = h.wait_done(tid)
    for e in events:
        contracts.check_event(e)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "failed"
    assert events[-1]["reason"] == "internal error" and "scripted crash" not in json.dumps(events)
    assert sum(e["type"] == "tool.completed" and e["status"] == "cancelled" for e in events) == 4
    assert {e["run_id"] for e in events if e["type"] == "run.completed"} == {e["run_id"] for e in events if e["type"] == "run.started"}
    assert all(e["status"] == "failed" for e in events if e["type"] == "run.completed")
    # what was spent before the crash is still counted (three model calls, one of them priced)
    assert events[-1]["cost_usd"] == 0.0232 and events[-1]["usage"]["prompt_tokens"] == 1840 + 620 + 540
    body = h.get(f"/api/v1/conversations/{cid}").json()
    assert body["active_turn"] is None and body["turns"][0]["status"] == "failed"
    h.engine.crash_at = None
    h.clock.advance(1)
    h.run_turn(cid, "after the crash")
    assert h.engine.requests[-1]["history"] == [
        {"role": "user", "content": "this will break"},
        {"role": "assistant", "content": "[the turn ended before an answer: internal error]"},
    ]


def test_an_engine_that_returns_early_or_emits_rubbish(h):
    async def early(request, emit, control):
        await emit({"type": "turn.started", "mode": "single", "model": "coder", "limits": {}})
        return {}

    h.engine.run_turn = early
    cid = h.conversation()
    tid = h.start(cid).json()["turn_id"]
    events = h.wait_done(tid)
    assert [e["type"] for e in events] == ["turn.started", "turn.completed"] and events[-1]["status"] == "failed"

    async def rubbish(request, emit, control):
        await emit({"type": "turn.started", "mode": "single", "model": "coder", "limits": {}})
        await emit({"type": "text.delta", "text": "no run id"})

    h.engine.run_turn = rubbish
    h.clock.advance(1)
    tid = h.start(cid).json()["turn_id"]
    events = h.wait_done(tid)
    assert [e["type"] for e in events] == ["turn.started", "turn.completed"] and events[-1]["status"] == "failed"
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "failed"


SWARM = {"team": "review-panel"}


# --- a conversation deleted while its turn starts (6.2) ---------------------------------------------------
def test_a_conversation_deleted_while_its_turn_starts_runs_no_turn(h):
    """The awaits of a start stand between the look at the conversation and the turn's row. A DELETE that
    lands there waits for the start, then stops the turn it finds: nothing of the turn outlives the
    conversation, and no turn runs in a deleted one."""
    cid = h.conversation()
    files = h.fake_files()
    manifest = files.manifest
    core = h.core

    async def scenario():
        inside, go = asyncio.Event(), asyncio.Event()

        async def slow_manifest(user_id, conversation_id):
            inside.set()
            await go.wait()
            return await manifest(user_id, conversation_id)

        files.manifest = slow_manifest
        start = asyncio.ensure_future(h.asgi("POST", f"/api/v1/conversations/{cid}/turns",
                                             {"text": "review", "client_id": "race-1", "swarm": SWARM}))  # fmt: skip
        await asyncio.wait_for(inside.wait(), 5)  # the start holds the lock and has read the conversation
        delete = asyncio.ensure_future(h.asgi("DELETE", f"/api/v1/conversations/{cid}"))
        await asyncio.sleep(0.05)
        waited = not delete.done()  # no active turn yet, and still it does not delete under the start
        go.set()
        (status, body), (deleted, _) = await start, await delete
        assert waited
        if status == 202:
            await h.ended(body["turn_id"])
        return status, deleted

    status, deleted = h.on_loop(scenario)
    assert deleted == 204 and status == 202
    assert h.get(f"/api/v1/conversations/{cid}").status_code == 404
    (turn,) = core.store.rows("SELECT id, status FROM turns WHERE conversation_id = ?", (cid,))
    assert turn["status"] == "cancelled"  # stopped by the delete, as a turn that was already running is
    assert core.turns.active_turn(cid) is None
    # after the delete nothing of the turn is written any more
    last = core.store.rows("SELECT MAX(ended) AS ended FROM runs WHERE turn_id = ?", (turn["id"],))[0]["ended"]
    deleted_at = core.store.rows("SELECT deleted FROM conversations WHERE id = ?", (cid,))[0]["deleted"]
    assert deleted_at is not None and (last is None or last <= deleted_at)


def test_a_turn_cannot_start_in_a_conversation_that_was_deleted_first(h):
    cid = h.conversation()
    core = h.core

    async def scenario():
        async with core.turns.start_lock:  # something else is starting: both requests queue behind it
            delete = asyncio.ensure_future(h.asgi("DELETE", f"/api/v1/conversations/{cid}"))
            await asyncio.sleep(0.02)
            start = asyncio.ensure_future(h.asgi("POST", f"/api/v1/conversations/{cid}/turns",
                                                 {"text": "review", "client_id": "race-2"}))  # fmt: skip
            await asyncio.sleep(0.02)
            assert not delete.done() and not start.done()
        return (await delete)[0], (await start)[0]

    assert h.on_loop(scenario) == (204, 404)
    assert core.store.rows("SELECT 1 FROM turns") == []


def test_delete_still_stops_a_running_turn_and_answers_once_it_ended(h):
    cid = h.conversation()
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "to be deleted").json()["turn_id"]
    h.wait_event(tid, "approval.requested")
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    assert not h.core.turns.is_running(tid)
    assert h.core.store.rows("SELECT status FROM turns WHERE id = ?", (tid,))[0]["status"] == "cancelled"
    # the lock is free again: the user's next turn elsewhere starts
    h.engine.gate.set()
    other = h.conversation()
    assert h.run_turn(other)[1][-1]["status"] == "completed"


# --- a store that refuses the end of a turn (6.2) ------------------------------------------------------------
class FullDisk:
    """An effect that refuses the given event types while `on`, as a full disk does."""

    def __init__(self, store, *kinds):
        self.on, self.refused = True, 0
        for kind in kinds:
            store.on_event(kind, self)

    def __call__(self, db, event, **_ids) -> None:
        if self.on:
            self.refused += 1
            raise sqlite3.OperationalError("database or disk is full")


def test_a_turn_whose_end_the_store_refused_is_closed_when_it_works_again(h):
    disk = FullDisk(h.core.store, "turn.completed")
    h.core.turns.close_retry_s = 0.02
    cid = h.conversation(mode="orchestrator")
    tid = h.start(cid, "first").json()["turn_id"]
    h.wait_for(lambda: h.get(f"/api/v1/turns/{tid}").json()["status"] == "failed")  # nobody asked for it
    assert disk.refused >= 1 and not h.core.turns.is_running(tid) and not h.core.turns._unclosed
    turn = h.get(f"/api/v1/turns/{tid}").json()
    assert turn["reason"] == "internal error" and turn["ended"] is not None and turn["cost_known"] is False


def test_an_unclosed_turn_is_closed_before_the_next_one_starts(h):
    """Everything the core emits to close the turn is refused; the next turn finds it closed, and its
    history alternates."""
    disk = FullDisk(h.core.store, "tool.completed", "message.completed", "run.completed", "turn.completed")
    disk.on = False
    h.core.turns.close_retry_s = 3600.0  # the background does not come first
    cid = h.conversation(mode="orchestrator")
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    tid = h.start(cid, "first").json()["turn_id"]
    h.wait_event(tid, "tool.started")
    disk.on = True
    h.engine.gate.set()
    h.wait_for(lambda: not h.core.turns.is_running(tid))
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "running"

    # while the store refuses the closing itself, no turn starts after the open one
    close, h.core.store.close_turn = h.core.store.close_turn, lambda *a: disk(None, None)
    h.clock.advance(1)
    assert h.start(cid, "too early").status_code == 500
    h.core.store.close_turn = close
    disk.on = False
    h.run_turn(cid, "second")
    first, second = h.get(f"/api/v1/conversations/{cid}").json()["turns"]
    assert (first["id"], first["status"], second["status"]) == (tid, "failed", "completed")
    assert {run["status"] for run in first["runs"]} == {"failed"}
    assert all(i["status"] != "running" for run in first["runs"] for i in run["items"] if i["kind"] == "tool")
    assert first["cost_usd"] == 0.0232  # the one priced call it had made
    assert [m["role"] for m in h.core.store.history(cid)] == ["user", "assistant"] * 2
    assert h.engine.requests[-1]["history"][1]["content"] == contracts.closing_message("internal error")["content"]
