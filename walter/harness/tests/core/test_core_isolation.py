"""Per-user separation: a conversation, turn, tool call or approval of another user is 404, before any
other answer, whether or not the turn is still in memory."""

import pytest


@pytest.fixture
def world(h):
    """alice owns a finished turn, a held (running) turn with a pending approval, and their ids."""
    done_cid = h.conversation()
    done_tid, done_events = h.run_turn(done_cid)
    held_cid = h.conversation()
    h.engine.hold_at = "tool.completed"
    h.engine.gate.clear()
    # alice already has no running turn; start the held one
    held_tid = h.start(held_cid).json()["turn_id"]
    asked = h.wait_event(held_tid, "approval.requested")
    return {
        "h": h, "done_cid": done_cid, "done_tid": done_tid, "held_cid": held_cid, "held_tid": held_tid,
        "aid": asked["approval_id"],
        "kid": next(e["tool_call_id"] for e in done_events if e["type"] == "tool.started"),
        "held_kid": asked["tool_call_id"],
    }  # fmt: skip


def foreign_requests(w) -> list[tuple[str, str, dict | None]]:
    out = []
    for cid in (w["done_cid"], w["held_cid"]):
        out += [
            ("GET", f"/api/v1/conversations/{cid}", None),
            ("PATCH", f"/api/v1/conversations/{cid}", {"title": "mine now"}),
            ("PATCH", f"/api/v1/conversations/{cid}", {"model": "coder"}),
            ("DELETE", f"/api/v1/conversations/{cid}", None),
            ("POST", f"/api/v1/conversations/{cid}/turns", {"text": "hello", "client_id": "bob-1"}),
        ]
    for tid in (w["done_tid"], w["held_tid"]):
        out += [
            ("GET", f"/api/v1/turns/{tid}", None),
            ("GET", f"/api/v1/turns/{tid}/events", None),
            ("POST", f"/api/v1/turns/{tid}/stop", {}),
            ("POST", f"/api/v1/turns/{tid}/approvals/{w['aid']}", {"decision": "allow"}),
            ("POST", f"/api/v1/turns/{tid}/approvals/{w['aid']}", {"decision": "nonsense"}),
        ]
    out += [("GET", f"/api/v1/tool-calls/{w['kid']}", None), ("GET", f"/api/v1/tool-calls/{w['held_kid']}", None)]
    return out


def test_a_foreign_id_is_404_on_every_route(world):
    h = world["h"]
    for user in ("bob", "root-admin"):  # an admin is not an owner either
        for method, path, body in foreign_requests(world):
            r = h.request(method, path, user, body=body)
            assert r.status_code == 404, (user, method, path, r.text)
            assert r.json() == {"error": {"code": "not_found", "message": "not found"}}
    # nothing bob tried had an effect
    assert h.core.turns.is_running(world["held_tid"])
    assert not h.core.turns._running[world["held_tid"]].control.cancelled.is_set()
    assert h.get(f"/api/v1/conversations/{world['done_cid']}").json()["conversation"]["title"] != "mine now"
    r = h.post(f"/api/v1/turns/{world['held_tid']}/approvals/{world['aid']}", {"decision": "allow"})
    assert r.status_code == 200  # still pending for alice


def test_a_foreign_turn_is_404_after_its_events_are_gone_too(world):
    h = world["h"]
    h.post(f"/api/v1/turns/{world['held_tid']}/approvals/{world['aid']}", {"decision": "allow"})
    h.engine.gate.set()
    h.wait_done(world["held_tid"])
    h.clock.advance(601)
    for tid in (world["done_tid"], world["held_tid"]):
        assert h.get(f"/api/v1/turns/{tid}/events").status_code == 410  # the owner learns they are gone
        assert h.get(f"/api/v1/turns/{tid}/events", "bob").status_code == 404
        assert h.post(f"/api/v1/turns/{tid}/stop", {}, "bob").status_code == 404
        assert h.post(f"/api/v1/turns/{tid}/approvals/{world['aid']}", {"decision": "deny"}, "bob").status_code == 404


def test_unknown_and_malformed_ids_are_404_like_foreign_ones(h):
    for path in ("/api/v1/conversations/c_ffffffffffffffff", "/api/v1/conversations/not-an-id",
                 "/api/v1/conversations/t_ffffffffffffffff", "/api/v1/turns/t_ffffffffffffffff",
                 "/api/v1/turns/c_ffffffffffffffff/events", "/api/v1/turns/t_FFFFFFFFFFFFFFFF/events",
                 "/api/v1/tool-calls/k_ffffffffffffffff", "/api/v1/tool-calls/m_ffffffffffffffff"):  # fmt: skip
        r = h.get(path)
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", path
    assert h.post("/api/v1/turns/t_ffffffffffffffff/approvals/a_ffffffffffffffff", {"decision": "allow"}).status_code == 404


def test_lists_and_counters_are_per_user(world):
    h = world["h"]
    assert h.get("/api/v1/conversations", "bob").json() == {"conversations": [], "more": False}
    mine = h.get("/api/v1/conversations").json()["conversations"]
    assert {c["id"] for c in mine} == {world["done_cid"], world["held_cid"]}
    assert {c["id"]: c["running"] for c in mine} == {world["done_cid"]: False, world["held_cid"]: True}
    h.engine.set_cost(0.75)
    assert h.get("/api/v1/catalogue", "bob").json()["limits"]["user_spent_today_usd"] == 0
    # bob's own turn runs although alice holds one: the per-user cap is per user
    bob_cid = h.conversation("bob", mode="orchestrator")
    assert h.start(bob_cid, user="bob").status_code == 202


def test_the_same_client_id_in_two_users_conversations_is_two_turns(h):
    a, b = h.conversation("alice", mode="orchestrator"), h.conversation("bob", mode="orchestrator")
    ta = h.start(a, user="alice", client_id="same").json()["turn_id"]
    tb = h.start(b, user="bob", client_id="same").json()["turn_id"]
    assert ta != tb
    h.wait_done(ta), h.wait_done(tb)
    assert h.get(f"/api/v1/turns/{tb}", "alice").status_code == 404


def test_a_deleted_conversation_is_gone_for_its_owner(h):
    cid = h.conversation()
    tid, events = h.run_turn(cid)
    kid = next(e["tool_call_id"] for e in events if e["type"] == "tool.started")
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    for path in (f"/api/v1/conversations/{cid}", f"/api/v1/turns/{tid}", f"/api/v1/turns/{tid}/events",
                 f"/api/v1/tool-calls/{kid}"):  # fmt: skip
        assert h.get(path).status_code == 404, path
    assert h.get("/api/v1/conversations").json()["conversations"] == []
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 404
