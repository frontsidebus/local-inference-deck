"""contracts.journal_body: the journal is an allow-list, and holds nothing a user, a model or a tool wrote."""

import json

CANARY = "ZZ-CANARY-7731"


def _holds(value, marker: str = CANARY) -> bool:
    return marker in json.dumps(value, ensure_ascii=False)


def test_journal_keys_are_declared_keys_and_no_text_key(contracts):
    c = contracts
    assert set(c.JOURNAL_KEYS) == set(c.EVENT_TYPES) - set(c.DELTA_TYPES)  # every event but the deltas
    for kind, keys in c.JOURNAL_KEYS.items():
        declared = {*c.EVENT_KEYS[kind], *c.EVENT_OPTIONAL.get(kind, ())}
        assert set(keys) <= declared, (kind, set(keys) - declared)
        assert len(set(keys)) == len(keys)
        assert not set(keys) & set(c.TEXT_KEYS), (kind, set(keys) & set(c.TEXT_KEYS))
        assert not set(keys) & {*c.ENVELOPE_KEYS, c.PRIVATE_KEY}  # type and the envelope are columns of their own
    assert not set(c.JOURNAL_FILE_KEYS) & {*c.TEXT_KEYS, "name"}
    assert set(c.TEXT_KEYS) >= {"text", "reasoning", "preview", "arguments", "goal", "message", "private", "content",
                                "title", "meta", "call_id"}  # fmt: skip
    # what is declared and NOT stored is exactly the text, the free reasons and the names
    dropped = {
        kind: {*c.EVENT_KEYS[kind], *c.EVENT_OPTIONAL.get(kind, ())} - set(c.JOURNAL_KEYS[kind]) for kind in c.JOURNAL_KEYS
    }
    assert {kind: keys for kind, keys in dropped.items() if keys} == {
        "run.started": {"goal"},
        "message.completed": {"text", "reasoning"},
        "tool.started": {"call_id", "arguments"},
        "approval.requested": {"arguments", "reason"},
        "tool.completed": {"preview"},
        "notice": {"message"},
        "run.completed": {"reason"},
        "turn.completed": {"reason"},
        "artifact.written": {"name", "meta"},
    }


def test_journal_body_stores_only_the_listed_keys(contracts, transcript):
    c = contracts
    offered: dict[str, list[str]] = {}
    for event in transcript:
        if event["type"] == "run.tools":
            offered[event["run_id"]] = event["offered"]
        body = c.journal_body({**event, "seq": 7, "ts": 1.5, "turn_id": "t_0000000000000001", "zzz": CANARY},
                              offered.get(event.get("run_id")))  # fmt: skip
        if event["type"] in c.DELTA_TYPES:
            assert body == {}  # a delta is not journalled at all
            continue
        allowed = c.JOURNAL_KEYS[event["type"]]
        assert list(body) == [k for k in allowed if k in event]  # a key outside the list is not stored
        assert not {"type", "seq", "ts", "turn_id", "zzz", c.PRIVATE_KEY} & set(body)
        json.dumps(body)
        # ids, numbers and enumerations come through as they are
        for key, value in body.items():
            if key not in ("tool_calls", "name", "swarm", "files", "artifact", "members", "error", "by"):
                assert value == event[key], (event["type"], key)
    assert c.journal_body({"type": "no.such.event", "mode": "single"}) == {}
    assert c.journal_body({}) == {}


def test_journal_body_of_the_swarm_transcript(contracts, swarm):
    c = contracts
    bodies = [(e, c.journal_body(e, ["swarm", "delegate", "file_list", "file_read", "file_search", "artifact_write"]))
              for e in swarm if e["type"] not in c.DELTA_TYPES]  # fmt: skip
    text = json.dumps([b for _, b in bodies])
    # no file name, no goal, no answer, no result, no title: none of what the turn was about
    for secret in ("design.md", "review.md", "Review the attached", "VERDICT", "The panel approves", "Design note",
                   "Review of the design note", "not answering", "forced_1", "call_w1", "3f9a1c2e"):  # fmt: skip
        assert secret not in text, secret
    by_type = {}
    for event, body in bodies:
        by_type.setdefault(event["type"], []).append(body)
    assert by_type["files.attached"][0]["files"] == [
        {"file_id": "f_c000000000000001", "version": 1, "chars": 1840, "lines": 52, "classes": ["external"], "inline": "full"}
    ]
    assert by_type["turn.started"][0]["swarm"] == {"team": "review-panel"}
    assert by_type["turn.started"][0]["trace_id"] == "c0ffee00" * 4
    assert [b["name"] for b in by_type["tool.started"]] == ["swarm", "file_read", "artifact_write"]
    assert [b["tool_calls"] for b in by_type["message.completed"] if b["tool_calls"]] == [["swarm"], ["file_read"], ["artifact_write"]]
    assert [b["artifact"] for b in by_type["tool.completed"]] == [None, None, {"file_id": "f_c000000000000002", "version": 1}]
    assert by_type["swarm.started"][0]["members"] == [{"name": "reviewer", "role": "review", "count": 3}]
    assert by_type["swarm.completed"][0]["tally"] == next(e for e in swarm if e["type"] == "swarm.completed")["tally"]
    assert "name" not in by_type["artifact.written"][0] and by_type["artifact.written"][0]["sha256"]
    assert by_type["notice"] == [{"level": "warn", "code": "model_down", "run_id": "r_c000000000000000"}]
    assert by_type["model.failover"][0]["selection"]["reason"] == "failover"


def test_journal_body_keeps_no_user_or_model_text(contracts, swarm):
    c = contracts
    offered = ["web_fetch", "file_read"]

    def event(kind, **changes):
        return {**next(e for e in swarm if e["type"] == kind), **changes}

    hostile = [
        # the items of a map swarm, a team and a role the user typed
        event("turn.started", swarm={"pattern": "map", "roles": ["research", f"{CANARY} role"], "count": 2,
                                     "items": [CANARY, f"find {CANARY}"], "team": f"{CANARY}!", "goal": CANARY,
                                     "lens": CANARY}),  # fmt: skip
        event("turn.started", swarm=CANARY),
        event("turn.started", swarm={"pattern": CANARY, "roles": CANARY, "count": CANARY, "items": CANARY}),
        # a tool name the model invented, with its arguments
        event("tool.started", name=CANARY, arguments=json.dumps({"q": CANARY}), call_id=f"call_{CANARY}"),
        event("tool.started", name=f"web_fetch {CANARY}"),
        event("tool.started", name=f"sectel.{CANARY}"),  # well-formed, but nobody offered it
        # no approval in the swarm transcript: built by hand
        {"type": "approval.requested", "approval_id": "a_0000000000000001", "run_id": "r_c000000000000000",
         "tool_call_id": "k_c000000000000001", "name": CANARY, "server": None, "arguments": CANARY, "reason": CANARY,
         "expires": 9.0},  # fmt: skip
        # a tool_calls name
        event("message.completed", text=CANARY, reasoning=CANARY, tool_calls=[{"id": f"call_{CANARY}", "name": CANARY},
                                                                              {"id": "c2", "name": "web_fetch"}]),  # fmt: skip
        # a file name of files.attached and of artifact.written
        event("files.attached", files=[{"file_id": "f_c000000000000001", "name": f"{CANARY}.md", "version": 1, "chars": 1,
                                        "lines": 1, "classes": ["external"], "inline": "full", "title": CANARY}]),  # fmt: skip
        event("artifact.written", name=f"{CANARY}.md", meta={"hidden_chars": 0, "defanged": 0, "title": CANARY},
              private={"content": CANARY, "origin": {"model": "coder", "role": "root", "task_type": None, "tools": [CANARY]}}),  # fmt: skip
        event("tool.completed", preview=CANARY, private={"result": CANARY}, error={"code": "timeout", "message": CANARY},
              artifact={"file_id": "f_c000000000000002", "name": f"{CANARY}.md", "version": 1}),  # fmt: skip
        event("run.started", goal=f"find {CANARY}"),
        event("run.completed", reason=CANARY),
        event("turn.completed", reason=CANARY),
        event("notice", message=f"{CANARY} is not answering"),
        event("swarm.started", name=f"{CANARY} team", members=[{"name": "reviewer", "role": "review", "count": 3, "lens": CANARY}]),
        {"type": "text.delta", "run_id": "r_c000000000000000", "message_id": "m_c000000000000008", "text": CANARY},
        {"type": "reasoning.delta", "run_id": "r_c000000000000000", "message_id": "m_c000000000000008", "text": CANARY},
        # a text key nested where a structure is kept
        event("run.started", selection={"reason": "first_choice", "goal": CANARY, "candidates": [{"model": "coder", "title": CANARY}]}),
        event("swarm.completed", tally={"approve": 1, "voters": [{"member": "reviewer#1", "verdict": "approve", "text": CANARY}]}),
    ]
    for one in hostile:
        assert _holds(one), one["type"]  # the marker is really in the event
        for names in (offered, None, [], [CANARY]):
            body = c.journal_body(one, names)
            if names == [CANARY] and one["type"] in ("tool.started", "approval.requested", "message.completed"):
                continue  # only what the run was offered may be named; the toolbox, not the model, makes that list
            assert not _holds(body), (one["type"], body)

    # and what is kept instead
    assert c.journal_body(hostile[0])["swarm"] == {"team": "other", "pattern": "map", "roles": ["research", "other"],
                                                   "count": 2, "items": 2}  # fmt: skip
    assert c.journal_body(hostile[1])["swarm"] is None and c.journal_body(hostile[2])["swarm"] == {}
    assert c.journal_body(hostile[3], offered)["name"] == "other"
    assert c.journal_body(hostile[4], offered)["name"] == "other"
    assert c.journal_body(hostile[5], offered)["name"] == "other"
    assert c.journal_body(hostile[6], offered)["name"] == "other"
    assert c.journal_body(hostile[7], offered)["tool_calls"] == ["other", "web_fetch"]
    assert c.journal_body(hostile[7])["tool_calls"] == ["other", "other"]  # without the run's list only engine tools
    assert c.journal_body(hostile[15])["name"] == "other"
    assert c.journal_body(hostile[15])["members"] == [{"name": "reviewer", "role": "review", "count": 3}]


def test_journal_body_names_engine_tools_and_offered_tools_only(contracts):
    c = contracts
    start = {"type": "tool.started", "run_id": "r", "tool_call_id": "k", "call_id": "c", "server": None,
             "arguments": "{}", "decision": "run"}  # fmt: skip
    for name in c.ENGINE_TOOLS:
        assert c.journal_body({**start, "name": name})["name"] == name  # whether or not the list is given
        assert c.journal_body({**start, "name": name}, [])["name"] == name
    assert c.journal_body({**start, "name": "sectel.search_logs"}, ["sectel.search_logs"])["name"] == "sectel.search_logs"
    assert c.journal_body({**start, "name": "sectel.search_logs"}, ["web_fetch"])["name"] == "other"
    assert c.journal_body({**start, "name": "sectel.search_logs"})["name"] == "other"
    for bad in (None, 5, ["swarm"], {"name": "swarm"}, "", "x" * 65, "two words"):
        assert c.journal_body({**start, "name": bad}, [bad] if isinstance(bad, str) else None)["name"] == "other"
    calls = {"type": "message.completed", "tool_calls": [{"id": "1", "name": "swarm"}, "junk", {"id": "2"}, {"name": 7}]}
    assert c.journal_body(calls)["tool_calls"] == ["swarm", "other", "other"]
    # a swarm name: an index team, a user's team, a composed one; anything else is "other"
    for name, kept in (("review-panel", "review-panel"), ("my.night-shift", "my.night-shift"), ("custom-map", "custom-map"),
                       ("Review Panel", "other"), ("my.a.b", "other"), (None, "other"), ("x" * 40, "other")):  # fmt: skip
        assert c.journal_body({"type": "swarm.started", "name": name})["name"] == kept
        assert c.journal_body({"type": "turn.started", "swarm": {"team": name}})["swarm"] == ({"team": kept} if name else {})


def test_journal_body_holds_no_user_id(contracts):
    """Who answered an approval is the row's own `user_id` column: the body says a user or the timeout."""
    c = contracts
    resolved = {"type": "approval.resolved", "approval_id": "a_" + "0" * 16, "run_id": "r_" + "0" * 16,
                "tool_call_id": "k_" + "0" * 16, "decision": "allow"}  # fmt: skip
    for by in ("alice", "alice@example.com", "bob", "demo", "", None, 7):
        body = c.journal_body({**resolved, "by": by})
        assert body == {**{k: v for k, v in resolved.items() if k != "type"}, "by": "user"}, by
        assert c.USER_ID_RE.match("alice@example.com") and "alice" not in json.dumps(body)
    assert c.journal_body({**resolved, "decision": "deny", "by": "timeout"})["by"] == "timeout"


def test_journal_body_reduces_error_files_and_artifact(contracts):
    c = contracts
    done = {"type": "tool.completed", "error": {"code": "timeout", "message": "no answer from host.example.com"}}
    assert c.journal_body(done) == {"error": {"code": "timeout"}}
    assert c.journal_body({**done, "error": None}) == {"error": None}
    assert c.journal_body({**done, "error": "timeout: text"}) == {"error": None}
    assert c.journal_body({"type": "tool.completed", "artifact": {"file_id": "f_1", "name": "a.md", "version": 3}}) == {
        "artifact": {"file_id": "f_1", "version": 3}
    }
    assert c.journal_body({"type": "tool.completed", "artifact": "a.md"}) == {"artifact": None}
    files = [{"file_id": "f_1", "name": "a.md", "version": 2, "chars": 10, "lines": 1, "classes": ["hostile"],
              "inline": "head", "extra": "x"}, "a.md", None, {"name": "only-a-name.md"}]  # fmt: skip
    assert c.journal_body({"type": "files.attached", "run_id": "r", "files": files}) == {
        "run_id": "r",
        "files": [
            {"file_id": "f_1", "version": 2, "chars": 10, "lines": 1, "classes": ["hostile"], "inline": "head"},
            dict.fromkeys(c.JOURNAL_FILE_KEYS),
        ],
    }
    members = [{"name": "a", "role": "review", "count": 2, "lens": "the angle"}, "junk"]
    assert c.journal_body({"type": "swarm.started", "members": members}) == {
        "members": [{"name": "a", "role": "review", "count": 2}]
    }
    option = {"pattern": "refine", "roles": ["code", "review", 3, "a b", *["research"] * 9], "count": True, "rounds": 3,
              "items": ["a", "b", "c"]}  # fmt: skip
    kept = c.journal_body({"type": "turn.started", "swarm": option})["swarm"]
    assert kept["roles"] == ["code", "review", "other", "other", "research", "research"]  # six at most
    assert (kept["pattern"], kept["rounds"], kept["items"]) == ("refine", 3, 3)
    assert c.journal_body({"type": "turn.started", "swarm": None}) == {"swarm": None}


def test_journal_body_cuts_strings(contracts):
    c = contracts
    assert c.JOURNAL_STRING_CHARS == 200
    long = "m" * 5_000
    body = c.journal_body({
        "type": "run.started", "run_id": long, "model": long, "member": long, "after": [long, "r_1"], "round": 10**9,
        "selection": {"requested": long, "candidates": [{"model": long, "why": "ok"}], "needs": [long]},
    })  # fmt: skip
    cut = "m" * 200
    assert body == {
        "run_id": cut, "model": cut, "member": cut, "after": [cut, "r_1"], "round": 10**9,
        "selection": {"requested": cut, "candidates": [{"model": cut, "why": "ok"}], "needs": [cut]},
    }  # fmt: skip
    assert len(json.dumps(c.journal_body({"type": "notice", "level": long, "code": long, "message": long, "run_id": None}))) < 500
    # numbers, booleans and None are not strings
    assert c.journal_body({"type": "step.started", "run_id": None, "step": 3}) == {"run_id": None, "step": 3}
    assert c.journal_body({"type": "model.info", "fallback": True, "queue_ms": 12.5}) == {"fallback": True, "queue_ms": 12.5}


def test_journal_body_does_not_change_the_event(contracts, swarm):
    for event in swarm:
        before = json.dumps(event, sort_keys=True)
        contracts.journal_body(event, ["file_read"])
        assert json.dumps(event, sort_keys=True) == before
