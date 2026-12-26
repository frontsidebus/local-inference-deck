"""The golden transcripts of appendix B against contracts.py and the order of sections 8.2 and 8.3."""

import hashlib
import json
import re

import pytest

# --- sections 8.2 and 8.3 as a grammar over the per-run order that contracts.shape() yields ----------------
# What version 2 adds is optional everywhere, so one grammar reads a version 1 stream and a version 2 one.
_INSIDE = r"approval\.requested approval\.resolved |artifact\.written |tool\.completed "
_SWARM = r"swarm\.started (?:swarm\.progress )*swarm\.completed "  # root only: its events carry the root's id
_CALL = r"(?:run\.waiting )*(?:model\.failover )?(?:model\.info )"  # waits, then the answer's headers


def _step(inside: str) -> str:
    return (
        rf"step\.started (?:{_CALL})+(?:reasoning\.delta |text\.delta )*message\.completed "
        rf"(?:(?:tool\.started )+(?:{inside})+)?"
    )


# step 1 of a swarm turn is written by the engine: no gateway call, one swarm call (section 9.11)
_FORCED = rf"(?:step\.started message\.completed tool\.started (?:{_INSIDE}|{_SWARM})+)?"
_TAIL = r"(?:limit\.hit )?(?:message\.completed )?run\.completed $"
ROOT_RE = re.compile(
    r"^run\.started message\.completed (?:files\.attached )?run\.tools "
    rf"{_FORCED}(?:{_step(_INSIDE + '|' + _SWARM)})*{_TAIL}"
)
WORKER_RE = re.compile(
    rf"^run\.started (?:run\.waiting )?run\.tools (?:{_step(_INSIDE)})*(?:limit\.hit )?run\.completed $"
)
TURN_RE = re.compile(r"^turn\.started (?:taint\.changed |limit\.hit )*turn\.completed $")
ALIAS_RE = re.compile(r"^worker[1-9][0-9]*(?:\.[1-9][0-9]*)?$")

_STEP_TOOL = ["step.started", "model.info", "reasoning.delta", "message.completed", "tool.started"]
_STEP_TEXT = ["step.started", "model.info", "text.delta", "message.completed"]
_WORKER = ["run.started", "run.tools", *_STEP_TOOL[:3], *_STEP_TOOL[3:], "tool.completed", *_STEP_TEXT, "run.completed"]

SINGLE_SHAPE = {
    "turn": ["turn.started", "taint.changed", "turn.completed"],
    "root": [
        "run.started", "message.completed", "run.tools",
        *_STEP_TOOL, "approval.requested", "approval.resolved", "tool.completed",
        *_STEP_TEXT, "run.completed",
    ],
}  # fmt: skip
ORCHESTRATOR_SHAPE = {
    "turn": ["turn.started", "taint.changed", "turn.completed"],
    "root": [
        "run.started", "message.completed", "run.tools",
        *_STEP_TEXT, "tool.started", "tool.started", "tool.completed", "tool.completed",
        *_STEP_TEXT, "run.completed",
    ],
    "worker1": _WORKER,
    "worker2": [t for t in _WORKER if t != "reasoning.delta"],
}  # fmt: skip


_MEMBER = ["run.started", "run.waiting", "run.tools", *_STEP_TEXT, "run.completed"]
SWARM_SHAPE = {
    "turn": ["turn.started", "taint.changed", "turn.completed"],
    "root": [
        "run.started", "message.completed", "files.attached", "run.tools",
        # step 1, forced: no model.info and no delta
        "step.started", "message.completed", "tool.started",
        "swarm.started", "swarm.progress", "swarm.progress", "swarm.completed", "tool.completed",
        # step 2: the model that was asked does not answer
        "step.started", "model.failover", "notice", *_STEP_TOOL[1:], "artifact.written", "tool.completed",
        *_STEP_TEXT, "run.completed",
    ],
    "worker1.1": ["run.started", "run.tools", *_STEP_TOOL, "tool.completed", *_STEP_TEXT, "run.completed"],
    "worker1.2": _MEMBER,
    "worker1.3": _MEMBER,
}  # fmt: skip


def _line(types: list[str]) -> str:
    return "".join(f"{t} " for t in types if t != "notice")


def check_order(contracts, events: list[dict]) -> None:
    """Assert that a stream follows sections 8.2 and 8.3, however its parallel workers interleaved."""
    shape = contracts.shape(events)
    assert TURN_RE.match(_line(shape["turn"])), shape["turn"]
    assert ROOT_RE.match(_line(shape["root"])), shape["root"]
    for key, types in shape.items():
        if key not in ("turn", "root"):
            assert ALIAS_RE.match(key), key
            assert WORKER_RE.match(_line(types)), (key, types)
    assert events[0]["type"] == "turn.started"  # a notice may appear anywhere after it, and is no part of the order
    events = [e for e in events if e["type"] != "notice"]

    assert events[0]["type"] == "turn.started"
    assert events[-1]["type"] == "turn.completed"
    assert events[1]["type"] == "run.started" and events[1]["role"] == "root"
    root = events[1]["run_id"]
    assert events[2]["type"] == "message.completed"
    assert (events[2]["role"], events[2]["run_id"], events[2]["replay"]) == ("user", root, True)
    # [files.attached], then [taint.changed] when the attachments' classes grew the set, then run.tools
    head = [e["type"] for e in events[3:6]]
    if head[0] == "files.attached":
        assert events[3]["run_id"] == root and events[3]["files"]
        head = head[2:] if head[1] == "taint.changed" else head[1:]
    assert head[0] == "run.tools"
    assert next(e for e in events if e["type"] == "run.tools")["run_id"] == root
    assert events[-2]["type"] == "run.completed" and events[-2]["run_id"] == root
    assert sum(1 for e in events if e["type"] == "run.started" and e["role"] == "root") == 1

    at = {(e["type"], e.get("tool_call_id") or e.get("run_id")): i for i, e in enumerate(events)}
    started = {e["tool_call_id"]: e for e in events if e["type"] == "tool.started"}
    completed = {e["tool_call_id"]: e for e in events if e["type"] == "tool.completed"}
    assert set(started) == set(completed)
    for call_id, done in completed.items():
        assert at["tool.started", call_id] < at["tool.completed", call_id]
        assert done["run_id"] == started[call_id]["run_id"]

    def of_run(run_id, begin=0):
        return [x for x in events[begin:] if x.get("run_id") == run_id]

    # a message's tool.started events come first, all of them, in the order of the model's calls
    for i, e in enumerate(events):
        if e["type"] == "message.completed" and e["tool_calls"]:
            own = of_run(e["run_id"], i + 1)[: len(e["tool_calls"])]
            assert [x["type"] for x in own] == ["tool.started"] * len(e["tool_calls"])
            assert [(x["call_id"], x["name"]) for x in own] == [(c["id"], c["name"]) for c in e["tool_calls"]]

    # an approval sits between its call's tool.started and tool.completed
    for i, e in enumerate(events):
        if e["type"] in ("approval.requested", "approval.resolved"):
            assert at["tool.started", e["tool_call_id"]] < i < at["tool.completed", e["tool_call_id"]]
            assert started[e["tool_call_id"]]["decision"] == "ask"

    # a step without a gateway call is the forced first step of a swarm turn, and nothing else is
    for i, e in enumerate(events):
        if e["type"] == "step.started":
            nxt = of_run(e["run_id"], i + 1)[0]
            if nxt["type"] == "message.completed":
                assert (e["run_id"], e["step"], events[0]["mode"]) == (root, 1, "swarm")
                assert nxt["tool_calls"] == [{"id": "forced_1", "name": "swarm"}]
                assert (nxt["role"], nxt["text"], nxt["synthetic"], nxt["replay"], nxt["model"]) == (
                    "assistant", "", True, False, None,
                )  # fmt: skip
                assert not any(nxt["usage"].values())

    # a whole worker run sits between its call's tool.started and tool.completed; depth 1
    swarms = {e["swarm_id"]: e for e in events if e["type"] == "swarm.started"}
    by_call = {e["tool_call_id"]: e for e in swarms.values()}
    assert len(by_call) == len(swarms)
    ends = [e["swarm_id"] for e in events if e["type"] == "swarm.completed"]
    assert sorted(ends) == sorted(swarms)  # each swarm that started is closed, once
    swarm_at = {(e["type"], e["swarm_id"]): i for i, e in enumerate(events)
                if e["type"] in ("swarm.started", "swarm.completed")}  # fmt: skip
    for e in events:
        if e["type"] == "run.started" and e["role"] == "worker":
            call = e["delegate_call_id"]
            assert started[call]["name"] in contracts.ROOT_ONLY_TOOLS and started[call]["run_id"] == e["parent_run_id"]
            assert e["parent_run_id"] == root  # depth 1
            assert at["tool.started", call] < at["run.started", e["run_id"]]
            assert at["run.completed", e["run_id"]] < at["tool.completed", call]
            if started[call]["name"] == "delegate":
                assert completed[call]["child_run_id"] == e["run_id"] and e.get("swarm_id") is None
            else:  # a member: inside its swarm, which is inside the call
                swarm = by_call[call]
                assert e["swarm_id"] == swarm["swarm_id"] and completed[call]["child_run_id"] is None
                assert swarm_at["swarm.started", e["swarm_id"]] < at["run.started", e["run_id"]]
                assert at["run.completed", e["run_id"]] < swarm_at["swarm.completed", e["swarm_id"]]

    # swarm.started .. swarm.completed inside the swarm call; progress in between
    for i, e in enumerate(events):
        if e["type"].startswith("swarm."):
            call = swarms[e["swarm_id"]]["tool_call_id"]
            assert started[call]["name"] == "swarm" and e["run_id"] == started[call]["run_id"] == root
            assert at["tool.started", call] < i < at["tool.completed", call]
            if e["type"] == "swarm.progress":
                assert swarm_at["swarm.started", e["swarm_id"]] < i < swarm_at["swarm.completed", e["swarm_id"]]

    # run.waiting: worker_slot right after run.started and before run.tools; the others inside a step
    for i, e in enumerate(events):
        if e["type"] == "run.waiting":
            before = of_run(e["run_id"])
            before = before[: before.index(e)]
            if e["waiting_for"] == "worker_slot":
                assert [x["type"] for x in before] == ["run.started"] and before[0]["role"] == "worker"
            else:
                assert e["waiting_for"] in ("model_slot", "retry", "hold")
                assert "step.started" in [x["type"] for x in before]

    # model.failover: at most once per run, before the model.info of the call it concerns
    failovers = [e for e in events if e["type"] == "model.failover"]
    assert len({e["run_id"] for e in failovers}) == len(failovers)
    for e in failovers:
        info = next(x for x in of_run(e["run_id"], events.index(e) + 1) if x["type"] != "run.waiting")
        assert info["type"] == "model.info" and info["requested"] == e["to"] != e["from"]

    # artifact.written, then its tool.completed
    for i, e in enumerate(events):
        if e["type"] == "artifact.written":
            call = started[e["tool_call_id"]]
            assert call["name"] == "artifact_write" and call["run_id"] == e["run_id"]
            assert at["tool.started", e["tool_call_id"]] < i
            assert events[i + 1] is completed[e["tool_call_id"]]

    # taint.changed: the whole set, sorted, growing; after a tool.completed, or after files.attached
    taint: set[str] = set()
    for i, e in enumerate(events):
        if e["type"] == "taint.changed":
            assert e["taint"] == sorted(e["taint"]) and set(e["taint"]) > taint
            taint = set(e["taint"])
            assert events[i - 1]["type"] in ("tool.completed", "files.attached")
    assert events[-1]["taint"] == sorted(taint)


def test_every_line_passes_check_event(contracts, transcript):
    for event in transcript:
        contracts.check_event(event)


def test_every_line_passes_check_event_strict(contracts, transcript):
    for event in transcript:
        contracts.check_event_strict(event)
        assert not {"seq", "ts", "turn_id"} & set(event)  # the engine-side form: the hub adds the envelope
        private = event.get(contracts.PRIVATE_KEY)
        assert (private is not None) == (event["type"] in PRIVATE_PAYLOAD)
        if private is not None:
            assert set(private) == PRIVATE_PAYLOAD[event["type"]]


PRIVATE_PAYLOAD = {"tool.completed": {"result"}, "artifact.written": {"content", "origin"}}


def test_v1_transcripts_have_no_optional_key(contracts, v1_transcript):
    """A stream without any optional key is valid: every line carries exactly the keys of its type."""
    for event in v1_transcript:
        expected = {"type", *contracts.EVENT_KEYS[event["type"]]}
        if event["type"] == "tool.completed":
            expected.add(contracts.PRIVATE_KEY)
        assert set(event) == expected, event["type"]
        assert not set(event) & set(contracts.EVENT_OPTIONAL.get(event["type"], ()))
        assert event["type"] in contracts.EVENT_TYPES[:17]
    assert {e["type"] for e in v1_transcript} <= set(contracts.EVENT_TYPES[:17])


def test_swarm_transcript_carries_every_new_type_and_every_optional_key(contracts, swarm):
    c = contracts
    assert {e["type"] for e in swarm} >= set(c.EVENT_TYPES[17:])
    for event in swarm:
        known = {"type", *c.EVENT_KEYS[event["type"]], *c.EVENT_OPTIONAL.get(event["type"], ())}
        assert set(event) - {c.PRIVATE_KEY} <= known, event["type"]
    for kind, keys in c.EVENT_OPTIONAL.items():
        for key in keys:
            assert any(key in e for e in swarm if e["type"] == kind), (kind, key)
            # and somewhere with a value, so that a consumer's reading of it is exercised
            assert any(e.get(key) is not None for e in swarm if e["type"] == kind), (kind, key)


def test_shape_of_the_single_transcript(contracts, single):
    assert contracts.shape(single) == SINGLE_SHAPE
    check_order(contracts, single)


def test_shape_of_the_orchestrator_transcript(contracts, orchestrator):
    assert contracts.shape(orchestrator) == ORCHESTRATOR_SHAPE
    check_order(contracts, orchestrator)


def test_shape_of_the_swarm_transcript(contracts, swarm):
    assert contracts.shape(swarm) == SWARM_SHAPE
    check_order(contracts, swarm)


def test_old_fixtures_keep_the_old_aliases(contracts, single, orchestrator, swarm):
    assert set(contracts.shape(single)) == {"turn", "root"}
    assert set(contracts.shape(orchestrator)) == {"turn", "root", "worker1", "worker2"}
    assert set(contracts.shape(swarm)) == {"turn", "root", "worker1.1", "worker1.2", "worker1.3"}
    # k follows the members' run.started, which is the order of their names here
    alias = {v: k for k, v in _aliases(contracts, swarm).items()}
    members = {e["run_id"]: e["member"] for e in swarm if e["type"] == "run.started" and e["role"] == "worker"}
    assert {alias[k]: v for k, v in members.items()} == {
        "worker1.1": "reviewer#1", "worker1.2": "reviewer#2", "worker1.3": "reviewer#3",
    }  # fmt: skip


def _aliases(contracts, events) -> dict[str, str]:
    """alias -> run id, read back from shape() by giving every run one event type of its own."""
    out = {}
    for run in {e["run_id"] for e in events if e["type"] == "run.started"}:
        probe = [*events, {"type": "probe", "run_id": run}]
        (alias,) = [k for k, v in contracts.shape(probe).items() if "probe" in v]
        out[alias] = run
    return out


def _without(events, kind, nth=0):
    hits = [i for i, e in enumerate(events) if e["type"] == kind]
    return events[: hits[nth]] + events[hits[nth] + 1 :]


def _swapped(events, i, j):
    out = list(events)
    out[i], out[j] = out[j], out[i]
    return out


def _moved(events, i, to):
    out = list(events)
    out.insert(to, out.pop(i))
    return out


def _index(events, kind, nth=0, **where):
    hits = [i for i, e in enumerate(events) if e["type"] == kind and all(e.get(k) == v for k, v in where.items())]
    return hits[nth]


def test_order_check_refuses_a_broken_stream(contracts, single, orchestrator):
    without, swapped = _without, _swapped
    broken = [
        without(single, "run.tools"),
        without(single, "model.info"),
        without(single, "approval.resolved"),
        without(single, "tool.completed"),
        without(single, "run.completed"),
        swapped(single, 0, 1),
        swapped(single, len(single) - 1, len(single) - 2),
        without(orchestrator, "run.tools", 1),
        without(orchestrator, "run.completed", 0),
    ]
    # the worker's run.completed after its delegate's tool.completed
    done = next(i for i, e in enumerate(orchestrator) if e["type"] == "tool.completed" and e["child_run_id"])
    broken.append(swapped(orchestrator, done, done - 1))
    for events in broken:
        with pytest.raises(AssertionError):
            check_order(contracts, events)


def test_order_check_refuses_a_broken_swarm_stream(contracts, swarm):
    """Section 8.3 as a grammar: each rule it adds, broken once."""
    ix = lambda kind, nth=0, **where: _index(swarm, kind, nth, **where)  # noqa: E731
    root = swarm[1]["run_id"]
    members = [e["run_id"] for e in swarm if e["type"] == "run.started" and e["role"] == "worker"]
    waiting = ix("run.waiting")
    broken = {
        "files.attached after run.tools": _swapped(swarm, ix("files.attached"), ix("run.tools")),
        "files.attached before the user message": _swapped(swarm, 2, 3),
        "run.tools before the attachments' taint.changed": _moved(swarm, ix("run.tools"), ix("taint.changed")),
        "a member before swarm.started": _moved(swarm, ix("run.started", run_id=members[0]), ix("swarm.started")),
        "swarm.started before its tool.started": _swapped(swarm, ix("swarm.started"), ix("tool.started")),
        "no swarm.completed": _without(swarm, "swarm.completed"),
        "no swarm.started": _without(swarm, "swarm.started"),
        "a member's run.completed after swarm.completed": _moved(
            swarm, ix("run.completed", run_id=members[2]), ix("swarm.completed")
        ),
        "swarm.completed after the call's tool.completed": _swapped(
            swarm, ix("swarm.completed"), ix("swarm.completed") + 1
        ),
        "swarm.progress after swarm.completed": _swapped(swarm, ix("swarm.progress", 1), ix("swarm.completed")),
        "swarm.progress before swarm.started": _swapped(swarm, ix("swarm.progress"), ix("swarm.started")),
        "worker_slot wait after run.tools": _moved(swarm, waiting, ix("run.tools", run_id=swarm[waiting]["run_id"]) + 1),
        "two worker_slot waits of one run": swarm[:waiting] + [swarm[waiting]] + swarm[waiting:],
        "a model_slot wait outside a step": [
            {**e, "waiting_for": "model_slot"} if i == waiting else e for i, e in enumerate(swarm)
        ],
        "model.failover after its model.info": _swapped(swarm, ix("model.failover"), ix("model.info", run_id=root)),
        "model.failover to the model it left": [
            {**e, "to": e["from"]} if e["type"] == "model.failover" else e for e in swarm
        ],
        "two failovers of one run": _moved(
            swarm + [swarm[ix("model.failover")]], len(swarm), ix("model.info", 1, run_id=root)
        ),
        "artifact.written after its tool.completed": _swapped(swarm, ix("artifact.written"), ix("artifact.written") + 1),
        "artifact.written before its tool.started": _swapped(swarm, ix("artifact.written"), ix("artifact.written") - 1),
        "a forced step that is not step 1": [
            {**e, "step": 4} if e["type"] == "step.started" and e["run_id"] == root and e["step"] == 1 else e
            for e in swarm
        ],
        "a step without a gateway call in a worker": _without(
            swarm, "model.info", sum(1 for e in swarm[: ix("model.info", run_id=members[1])] if e["type"] == "model.info")
        ),
        "a forced step outside a swarm turn": [{**swarm[0], "mode": "single"}, *swarm[1:]],
        "a member that names another swarm": [
            {**e, "swarm_id": "s_ffffffffffffffff"} if e.get("run_id") == members[1] and e["type"] == "run.started" else e
            for e in swarm
        ],
        "a worker of a worker": [
            {**e, "parent_run_id": members[0]} if e.get("run_id") == members[1] and e["type"] == "run.started" else e
            for e in swarm
        ],
    }
    check_order(contracts, swarm)
    for what, events in broken.items():
        assert events != swarm, what
        try:
            check_order(contracts, events)
        except AssertionError:
            continue
        raise AssertionError(f"accepted: {what}")


def test_order_check_accepts_what_8_3_allows(contracts, swarm):
    """Waits and a failover in a worker, a root that waits, members that interleave, a second swarm phase."""
    ix = lambda kind, nth=0, **where: _index(swarm, kind, nth, **where)  # noqa: E731
    root = swarm[1]["run_id"]
    members = [e["run_id"] for e in swarm if e["type"] == "run.started" and e["role"] == "worker"]
    wait = lambda run, kind: {"type": "run.waiting", "run_id": run, "waiting_for": kind, "model": "coder",
                              "position": 1, "wait_ms": 500}  # noqa: E731  # fmt: skip

    info = ix("model.info", run_id=members[1])
    failover = {**swarm[ix("model.failover")], "run_id": members[1], "from": "coder-fast", "to": "coder"}
    events = swarm[:info] + [wait(members[1], "retry"), wait(members[1], "hold"), wait(members[1], "model_slot"), failover] + swarm[info:]
    check_order(contracts, events)

    info = ix("model.info", 1, run_id=root)
    check_order(contracts, swarm[:info] + [wait(root, "model_slot")] + swarm[info:])

    # the same members, served in another order
    first, last = ix("run.tools", run_id=members[0]), ix("run.completed", run_id=members[2])
    span = swarm[first : last + 1]
    mixed = [e for m in (members[2], members[0], members[1]) for e in span if e["run_id"] == m]
    assert sorted(map(id, mixed)) == sorted(map(id, span)) and mixed != span
    reordered = swarm[:first] + mixed + swarm[last + 1 :]
    check_order(contracts, reordered)
    assert contracts.shape(reordered) == contracts.shape(swarm)

    # a notice anywhere after turn.started
    notice = swarm[ix("notice")]
    for at in (1, 5, 20, len(swarm) - 1):
        check_order(contracts, swarm[:at] + [{**notice, "run_id": None}] + swarm[at:])


def test_shape_ignores_how_parallel_workers_interleave(contracts, orchestrator):
    runs = [e["run_id"] for e in orchestrator if e["type"] == "run.started" and e["role"] == "worker"]
    first_start = next(i for i, e in enumerate(orchestrator) if e.get("run_id") == runs[0])
    last_done = max(i for i, e in enumerate(orchestrator) if e.get("run_id") in runs)
    span = orchestrator[first_start : last_done + 1]
    rest = [e for e in span if e.get("run_id") not in runs]
    serial = [e for e in span if e.get("run_id") == runs[1]] + [e for e in span if e.get("run_id") == runs[0]]
    reordered = orchestrator[:first_start] + serial + rest + orchestrator[last_done + 1 :]
    assert reordered != orchestrator
    assert contracts.shape(reordered) == contracts.shape(orchestrator)


def test_exactly_two_replay_messages_user_then_assistant(transcript):
    replay = [e for e in transcript if e["type"] == "message.completed" and e["replay"]]
    assert [e["role"] for e in replay] == ["user", "assistant"]
    root = transcript[1]["run_id"]
    assert all(e["run_id"] == root and not e["synthetic"] for e in replay)
    assert replay[1]["finish_reason"] == "stop" and replay[1]["tool_calls"] == [] and replay[1]["text"]


def test_vocabulary_and_ids(contracts, transcript):
    c = contracts
    for e in transcript:
        for key in ("run_id", "parent_run_id", "message_id", "tool_call_id", "approval_id", "child_run_id",
                    "delegate_call_id", "swarm_id", "file_id"):  # fmt: skip
            if e.get(key) is not None:
                assert c.ID_RE.match(e[key]), (key, e[key])
                prefix = {"parent_run_id": "r", "child_run_id": "r", "delegate_call_id": "k",
                          "tool_call_id": "k"}.get(key, key[0])  # fmt: skip
                assert e[key].startswith(prefix + "_")
        if "usage" in e:
            assert tuple(e["usage"]) == c.USAGE_KEYS
        kind = e["type"]
        if kind == "turn.started":
            assert e["mode"] in c.TURN_MODES
            limits = {"steps": "LIMIT_STEPS", "turn_cost_usd": "LIMIT_TURN_COST_USD", "turn_wall_s": "LIMIT_TURN_WALL_S"}
            more = {"worker_steps": "LIMIT_WORKER_STEPS", "delegations": "LIMIT_DELEGATIONS",
                    "tool_calls": "LIMIT_TOOL_CALLS", "workers_parallel": "WORKERS_PARALLEL",
                    "swarm_rounds": "LIMIT_SWARM_ROUNDS", "turn_tokens": "LIMIT_TURN_TOKENS"}  # fmt: skip
            # version 1: exactly the three; version 2 may add the six of section 8.3, all or none here
            assert set(e["limits"]) in (set(limits), set(limits) | set(more))
            assert e["limits"] == {k: c.limit(n) for k, n in {**limits, **more}.items() if k in e["limits"]}
        elif kind == "run.tools":
            assert all(set(w) == {"name", "reason"} and w["reason"] in c.WITHHELD_REASONS for w in e["withheld"])
        elif kind == "tool.started":
            assert e["decision"] in c.DECISIONS
            assert len(e["arguments"]) <= c.limit("TOOL_ARGS_CHARS")
        elif kind == "tool.completed":
            assert e["status"] in c.TOOL_STATUSES and e["data_class"] in c.DATA_CLASSES
            result = e[c.PRIVATE_KEY]["result"]
            assert e["result_chars"] == len(result)
            assert e["preview"] == result[: int(c.limit("TOOL_PREVIEW_CHARS"))]
        elif kind == "taint.changed":
            assert set(e["taint"]) <= set(c.DATA_CLASSES)
        elif kind == "run.completed":
            assert e["status"] in c.RUN_STATUSES
        elif kind == "notice":
            assert e["code"] in c.NOTICE_CODES and e["level"] in ("info", "warn")
        elif kind == "turn.completed":
            assert e["status"] in c.TURN_STATUSES
        elif kind == "approval.resolved":
            assert e["decision"] in ("allow", "deny") and c.USER_ID_RE.match(e["by"])


def _selections(events):
    return [e["selection"] for e in events if e["type"] in ("run.started", "model.failover") and e.get("selection")]


def test_swarm_transcript_names_are_in_their_constants(contracts, swarm):
    """Every verdict, why, reason and rule of the third transcript is in its constant (section 17)."""
    c = contracts
    assert c.SELECT_VERDICTS == ("chosen", "skipped", "not_tried")
    assert "internal" in c.RULES and len(set(c.RULES)) == len(c.RULES) == 14
    selections = _selections(swarm)
    assert len(selections) == 5  # the root, three members, the failover
    for record in selections:
        assert list(record) == ["policy", "index_version", "requested", "chosen", "reason", "needs", "candidates"]
        assert record["reason"] in c.SELECT_REASONS and (record["policy"], record["index_version"]) == ("chain", 2)
        assert set(record["needs"]) <= set(c.CAPABILITIES) and 1 <= len(record["candidates"]) <= 8
        verdicts = [k["verdict"] for k in record["candidates"]]
        for candidate in record["candidates"]:
            assert set(candidate) == {"model", "verdict", "why"}
            assert candidate["verdict"] in c.SELECT_VERDICTS and candidate["why"] in c.SELECT_WHY
            assert (candidate["verdict"] == "chosen") == (candidate["why"] == "ok")
            assert (candidate["verdict"] == "not_tried") == (candidate["why"] == "not_tried")
        # one is chosen, and it is the record's; what comes after it was not judged
        chosen = verdicts.index("chosen")
        assert verdicts.count("chosen") == 1 and record["candidates"][chosen]["model"] == record["chosen"]
        assert verdicts[:chosen] == ["skipped"] * chosen and verdicts[chosen + 1 :] == ["not_tried"] * (len(verdicts) - chosen - 1)
    assert {r["reason"] for r in selections} == {"user_choice", "first_choice", "failover"}

    rules = [e["rule"] for e in swarm if e["type"] == "tool.started"]
    assert len(rules) == 3 and set(rules) <= set(c.RULES)
    for e in swarm:
        kind = e["type"]
        if kind == "run.started":
            assert e["model"] == e["selection"]["chosen"] and e["max_steps"] == c.limit("LIMIT_WORKER_STEPS")
            assert set(e["taint"]) <= set(c.DATA_CLASSES) and e["taint"] == sorted(e["taint"])
            assert all(c.ID_RE.match(r) and r.startswith("r_") for r in e["after"])
        elif kind == "run.completed":
            assert set(e["taint"]) <= set(c.DATA_CLASSES) and e["taint"] == sorted(e["taint"])
        elif kind == "run.waiting":
            assert e["waiting_for"] in c.WAITING_FOR
        elif kind == "model.failover":
            assert e["reason"] in c.FAILOVER_REASONS
            assert (e["from"], e["to"]) == (e["selection"]["requested"], e["selection"]["chosen"])
            assert e["selection"]["reason"] == "failover"
            skipped = next(k for k in e["selection"]["candidates"] if k["model"] == e["from"])
            assert (skipped["verdict"], skipped["why"]) == ("skipped", "excluded")
        elif kind == "swarm.started":
            assert e["pattern"] in c.SWARM_PATTERNS and c.TEAM_WIRE_RE.match(e["name"])
            for member in e["members"]:
                assert set(member) == {"name", "role", "count"} and c.TEAM_NAME_RE.match(member["name"])
            assert sum(m["count"] for m in e["members"]) <= c.limit("SWARM_MEMBERS_MAX")
            assert e["rounds_max"] <= c.limit("LIMIT_SWARM_ROUNDS") and e["runs_max"] <= c.limit("LIMIT_DELEGATIONS")
        elif kind == "swarm.progress":
            assert e["phase"] in c.SWARM_PHASES and 0 <= e["done"] <= e["total"] and e["round"] >= 1
        elif kind == "swarm.completed":
            assert e["status"] in c.SWARM_STATUSES and e["stop_reason"] in c.SWARM_STOP_REASONS
            assert e["verdict"] in c.VERDICTS
            assert list(e["tally"]) == [*c.VERDICTS, "voters", "quorum"] and e["tally"]["quorum"] in c.SWARM_QUORUMS
            for voter in e["tally"]["voters"]:
                assert set(voter) == {"member", "verdict", "classes"}
                assert voter["verdict"] in c.VERDICTS and set(voter["classes"]) <= set(c.DATA_CLASSES)
        elif kind == "files.attached":
            for entry in e["files"]:
                assert list(entry) == ["file_id", "name", "version", "chars", "lines", "classes", "inline"]
                assert c.FILE_ID_RE.match(entry["file_id"]) and c.FILE_NAME_RE.match(entry["name"])
                assert c.clean_file_name(entry["name"]) == entry["name"] and c.file_kind(entry["name"]) in c.FILE_KINDS
                assert entry["inline"] in c.INLINE_MODES and set(entry["classes"]) <= set(c.UPLOAD_CLASSES)
            assert len(e["files"]) <= c.limit("FILES_PER_TURN")
        elif kind == "notice":
            assert e["code"] in c.NOTICE_CODES
    start = swarm[0]
    assert start["mode"] == "swarm" and c.TRACE_ID_RE.match(start["trace_id"])
    assert c.TEAM_WIRE_RE.match(start["swarm"]["team"]) and start["taint"] == ["external"]
    assert swarm[1]["max_steps"] == c.limit("LIMIT_STEPS")


def test_swarm_transcript_members_tally_and_result(contracts, swarm):
    c = contracts
    (begin,) = [e for e in swarm if e["type"] == "swarm.started"]
    (end,) = [e for e in swarm if e["type"] == "swarm.completed"]
    members = [e for e in swarm if e["type"] == "run.started" and e["role"] == "worker"]
    assert [m["member"] for m in members] == ["reviewer#1", "reviewer#2", "reviewer#3"]  # <name>#<k>, count above 1
    assert all((m["swarm_id"], m["round"], m["after"]) == (begin["swarm_id"], 1, []) for m in members)
    assert all(m["task_type"] == begin["members"][0]["role"] and len(m["goal"]) <= 500 for m in members)
    assert begin["runs_max"] == end["runs"] == len(members) == 3 and end["rounds"] == begin["rounds_max"] == 1

    # one slot on the model: the second and the third wait for a worker slot, in line
    waits = [e for e in swarm if e["type"] == "run.waiting"]
    assert [(w["run_id"], w["waiting_for"], w["position"]) for w in waits] == [
        (members[1]["run_id"], "worker_slot", 1), (members[2]["run_id"], "worker_slot", 2),
    ]  # fmt: skip
    assert all(w["model"] == "coder" == m["model"] for w, m in zip(waits, members[1:]))
    # ... and each member then runs from its first event to its last without another member's in between
    order = [e["run_id"] for e in swarm if e.get("run_id") in {m["run_id"] for m in members} and e["type"] not in ("run.started", "run.waiting")]
    assert [r for i, r in enumerate(order) if i == 0 or order[i - 1] != r] == [m["run_id"] for m in members]

    # the tally is the engine's reading of each member's last message: the last VERDICT line
    voters = []
    for m in members:
        last = [e for e in swarm if e["type"] == "message.completed" and e["run_id"] == m["run_id"]][-1]
        done = next(e for e in swarm if e["type"] == "run.completed" and e["run_id"] == m["run_id"])
        voters.append({"member": m["member"], "verdict": c.VERDICT_RE.findall(last["text"])[-1].lower(), "classes": done["taint"]})
    assert end["tally"]["voters"] == voters
    for verdict in c.VERDICTS:
        assert end["tally"][verdict] == sum(1 for v in voters if v["verdict"] == verdict)
    assert end["verdict"] == "approve" and end["tally"]["approve"] * 2 > len(voters)  # majority
    runs = [e for e in swarm if e["type"] == "run.completed" and e["run_id"] != swarm[1]["run_id"]]
    assert end["usage"] == {k: sum(r["usage"][k] for r in runs) for k in c.USAGE_KEYS}
    assert end["cost_usd"] == sum(r["cost_usd"] for r in runs)

    # the result the root reads: one summary line with the turn's nonce, first, then one framed report each
    result = next(e for e in swarm if e["type"] == "tool.completed" and e["tool_call_id"] == begin["tool_call_id"])
    lines = result[c.PRIVATE_KEY]["result"].split("\n")
    head = re.fullmatch(r"\[swarm ([0-9a-f]{8}): name=(\S+) pattern=(\w+) runs=(\d+) rounds=(\d+) verdict=(\w+) "
                        r"tally=(\d+)/(\d+)/(\d+) stop=(\w+)\]", lines[0])  # fmt: skip
    nonce = head[1]
    assert head.groups()[1:] == (begin["name"], begin["pattern"], "3", "1", end["verdict"], "2", "1", "0", end["stop_reason"])
    assert sum(1 for line in lines if line.startswith("[swarm")) == 1
    opened = [line for line in lines if line.startswith(f"[report {nonce} begin: ")]
    assert [line.split(": ", 1)[1].split(";")[0] for line in opened] == [m["member"] for m in members]
    assert lines.count(f"[report {nonce} end]") == len(members)
    assert all(line.startswith(c.FRAME_OPENERS) for line in lines if line.startswith("["))
    assert result["data_class"] == "external" and len(result[c.PRIVATE_KEY]["result"]) <= c.limit("SWARM_RESULT_CHARS")


def test_swarm_transcript_artifact(contracts, swarm):
    c = contracts
    (written,) = [e for e in swarm if e["type"] == "artifact.written"]
    call = next(e for e in swarm if e["type"] == "tool.started" and e["tool_call_id"] == written["tool_call_id"])
    done = next(e for e in swarm if e["type"] == "tool.completed" and e["tool_call_id"] == written["tool_call_id"])
    content, origin = written[c.PRIVATE_KEY]["content"], written[c.PRIVATE_KEY]["origin"]

    assert c.FILE_ID_RE.match(written["file_id"]) and c.FILE_NAME_RE.match(written["name"])
    assert written["kind"] == c.file_kind(written["name"], c.ARTIFACT_EXTENSIONS) == "markdown"
    assert written["bytes"] == len(content.encode()) and written["chars"] == len(content)
    assert written["lines"] == len(content.splitlines())
    assert written["sha256"] == hashlib.sha256(content.encode()).hexdigest()
    assert (written["version"], written["created"]) == (1, True)
    # what is stored went through the one write path, with the classes of the run that wrote it
    run_taint = next(e["taint"] for e in swarm if e["type"] == "run.started" and e["run_id"] == written["run_id"])
    assert written["classes"] == run_taint == ["external"] and c.untrusted(written["classes"])
    stored, meta = c.artifact_text(content, kind=written["kind"], classes=written["classes"])
    assert stored == content and written["meta"] == {**meta, "title": "Review of the design note"}
    assert list(origin) == ["model", "role", "task_type", "tools"] and origin["role"] == "root"
    assert origin["model"] == next(e["to"] for e in swarm if e["type"] == "model.failover")

    # the call's arguments in the stream hold the content's size, not the content
    shown = json.loads(call["arguments"])
    assert shown == {"name": written["name"], "content": f"<{len(content)} chars>", "title": written["meta"]["title"]}
    assert c.display_arguments("artifact_write", json.dumps({**shown, "content": content})) == call["arguments"]
    assert done["artifact"] == {"file_id": written["file_id"], "name": written["name"], "version": written["version"]}
    assert done[c.PRIVATE_KEY]["result"] == f"wrote {written['name']} v1: {written['chars']} chars, {written['lines']} lines"
    assert [e["artifact"] for e in swarm if e["type"] == "tool.completed" and e is not done] == [None, None]


def test_swarm_transcript_timings(contracts, swarm):
    c = contracts
    for e in swarm:
        if e["type"] == "message.completed":
            gateway = e["role"] == "assistant" and not e["synthetic"]
            assert (e.get("timing") is not None) == gateway  # null or absent on the user's and on synthetic messages
            if gateway:
                t = e["timing"]
                assert list(t) == ["queue_ms", "ttft_ms", "duration_ms", "attempts", "completion_tps"]
                assert t["completion_tps"] == c.completion_tps(e["usage"]["completion_tokens"], t["duration_ms"], t["ttft_ms"])
                assert all(isinstance(t[k], int) and t[k] >= 0 for k in list(t)[:4]) and t["ttft_ms"] <= t["duration_ms"]
                info = next(x for x in swarm if x["type"] == "model.info" and x["message_id"] == e["message_id"])
                assert (info["queue_ms"], info["attempts"]) == (t["queue_ms"], t["attempts"])
        elif e["type"] == "tool.completed":
            t = e["timing"]
            assert list(t) == ["queue_ms", "approval_ms", "exec_ms"]
            assert sum(t.values()) == e["duration_ms"]  # duration_ms stays the whole time from decision to result
        elif e["type"] == "run.completed":
            t = e["timing"]
            assert list(t) == ["queue_ms", "model_ms", "tool_ms", "duration_ms"]
            tools = [x for x in swarm if x["type"] == "tool.completed" and x["run_id"] == e["run_id"]]
            assert t["tool_ms"] == sum(x["duration_ms"] for x in tools)
            calls = [x["timing"] for x in swarm if x["type"] == "message.completed" and x["run_id"] == e["run_id"] and x.get("timing")]
            assert t["model_ms"] == sum(x["duration_ms"] for x in calls)
            assert t["queue_ms"] >= sum(x["queue_ms"] for x in calls) and t["duration_ms"] >= t["model_ms"]
    # a member's queue time is its wait for the worker slot: the members before it, one after the other
    done = [e for e in swarm if e["type"] == "run.completed"][:3]
    assert [e["timing"]["queue_ms"] for e in done] == [0, 2050, 3080]
    assert done[1]["timing"]["queue_ms"] == done[0]["timing"]["duration_ms"]
    assert swarm[-1]["duration_ms"] == swarm[-2]["timing"]["duration_ms"]


def test_usage_and_cost_add_up(contracts, transcript):
    def total(items):
        return {k: sum(i["usage"][k] for i in items) for k in contracts.USAGE_KEYS}

    runs = [e for e in transcript if e["type"] == "run.completed"]
    for run in runs:
        own = [e for e in transcript if e["type"] == "message.completed" and e["run_id"] == run["run_id"]]
        assert run["usage"] == total(own)
        assert abs(run["cost_usd"] - sum(e["cost_usd"] or 0 for e in own)) < 1e-9
        assert run["steps"] == sum(1 for e in transcript if e["type"] == "step.started" and e["run_id"] == run["run_id"])
    end = transcript[-1]
    assert end["usage"] == total(runs)
    assert abs(end["cost_usd"] - sum(r["cost_usd"] for r in runs)) < 1e-9


def test_deltas_assemble_to_the_message(transcript):
    for message in (e for e in transcript if e["type"] == "message.completed" and e["role"] == "assistant"):
        for kind, key in (("text.delta", "text"), ("reasoning.delta", "reasoning")):
            parts = [e["text"] for e in transcript if e["type"] == kind and e["message_id"] == message["message_id"]]
            assert "".join(parts) == message[key]
