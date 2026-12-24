"""The golden transcripts of appendix B against contracts.py and the order of section 8.2."""

import re

# --- section 8.2 as a grammar over the per-run order that contracts.shape() yields -----------------------
_TOOLS = r"(?:tool\.started )+(?:approval\.requested approval\.resolved |tool\.completed )+"
_STEP = (
    r"step\.started (?:model\.info )+(?:reasoning\.delta |text\.delta )*message\.completed "
    rf"(?:{_TOOLS})?"
)
_TAIL = r"(?:limit\.hit )?(?:message\.completed )?run\.completed $"
ROOT_RE = re.compile(rf"^run\.started message\.completed run\.tools (?:{_STEP})*{_TAIL}")
WORKER_RE = re.compile(rf"^run\.started run\.tools (?:{_STEP})*(?:limit\.hit )?run\.completed $")
TURN_RE = re.compile(r"^turn\.started (?:taint\.changed |limit\.hit )*turn\.completed $")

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


def _line(types: list[str]) -> str:
    return "".join(f"{t} " for t in types if t != "notice")


def check_order(contracts, events: list[dict]) -> None:
    """Assert that a stream follows section 8.2, however its parallel workers interleaved."""
    shape = contracts.shape(events)
    assert TURN_RE.match(_line(shape["turn"])), shape["turn"]
    assert ROOT_RE.match(_line(shape["root"])), shape["root"]
    for key, types in shape.items():
        if key.startswith("worker"):
            assert WORKER_RE.match(_line(types)), (key, types)
    assert set(shape) <= {"turn", "root"} | {f"worker{n}" for n in range(1, len(shape))}

    assert events[0]["type"] == "turn.started"
    assert events[-1]["type"] == "turn.completed"
    assert events[1]["type"] == "run.started" and events[1]["role"] == "root"
    root = events[1]["run_id"]
    assert events[2]["type"] == "message.completed"
    assert (events[2]["role"], events[2]["run_id"], events[2]["replay"]) == ("user", root, True)
    assert events[3]["type"] == "run.tools" and events[3]["run_id"] == root
    assert events[-2]["type"] == "run.completed" and events[-2]["run_id"] == root

    at = {(e["type"], e.get("tool_call_id") or e.get("run_id")): i for i, e in enumerate(events)}
    started = {e["tool_call_id"]: e for e in events if e["type"] == "tool.started"}
    completed = {e["tool_call_id"]: e for e in events if e["type"] == "tool.completed"}
    assert set(started) == set(completed)
    for call_id, done in completed.items():
        assert at["tool.started", call_id] < at["tool.completed", call_id]
        assert done["run_id"] == started[call_id]["run_id"]

    # a message's tool.started events come first, all of them, in the order of the model's calls
    for i, e in enumerate(events):
        if e["type"] == "message.completed" and e["tool_calls"]:
            own = [x for x in events[i + 1 :] if x.get("run_id") == e["run_id"]][: len(e["tool_calls"])]
            assert [x["type"] for x in own] == ["tool.started"] * len(e["tool_calls"])
            assert [(x["call_id"], x["name"]) for x in own] == [(c["id"], c["name"]) for c in e["tool_calls"]]

    # an approval sits between its call's tool.started and tool.completed
    for e in events:
        if e["type"] in ("approval.requested", "approval.resolved"):
            i = events.index(e)
            assert at["tool.started", e["tool_call_id"]] < i < at["tool.completed", e["tool_call_id"]]
            assert started[e["tool_call_id"]]["decision"] == "ask"

    # a whole worker run sits between its delegate call's tool.started and tool.completed
    for e in events:
        if e["type"] == "run.started" and e["role"] == "worker":
            call = e["delegate_call_id"]
            assert started[call]["name"] == "delegate" and started[call]["run_id"] == e["parent_run_id"]
            assert e["parent_run_id"] == root  # depth 1
            assert completed[call]["child_run_id"] == e["run_id"]
            assert at["tool.started", call] < at["run.started", e["run_id"]]
            assert at["run.completed", e["run_id"]] < at["tool.completed", call]

    # taint.changed: the whole set, sorted, growing, after a tool.completed and before the next step
    taint: set[str] = set()
    for i, e in enumerate(events):
        if e["type"] == "taint.changed":
            assert e["taint"] == sorted(e["taint"]) and set(e["taint"]) > taint
            taint = set(e["taint"])
            assert events[i - 1]["type"] == "tool.completed"
    assert events[-1]["taint"] == sorted(taint)


def test_every_line_passes_check_event(contracts, transcript):
    for event in transcript:
        contracts.check_event(event)


def test_every_line_carries_exactly_the_keys_of_its_type(contracts, transcript):
    for event in transcript:
        expected = {"type", *contracts.EVENT_KEYS[event["type"]]}
        if event["type"] == "tool.completed":
            expected.add(contracts.PRIVATE_KEY)
            assert set(event[contracts.PRIVATE_KEY]) == {"result"}
        assert set(event) == expected, event["type"]
        assert not {"seq", "ts", "turn_id"} & set(event)


def test_shape_of_the_single_transcript(contracts, single):
    assert contracts.shape(single) == SINGLE_SHAPE
    check_order(contracts, single)


def test_shape_of_the_orchestrator_transcript(contracts, orchestrator):
    assert contracts.shape(orchestrator) == ORCHESTRATOR_SHAPE
    check_order(contracts, orchestrator)


def test_order_check_refuses_a_broken_stream(contracts, single, orchestrator):
    import pytest

    def without(events, kind, nth=0):
        hits = [i for i, e in enumerate(events) if e["type"] == kind]
        return events[: hits[nth]] + events[hits[nth] + 1 :]

    def swapped(events, i, j):
        out = list(events)
        out[i], out[j] = out[j], out[i]
        return out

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
                    "delegate_call_id"):  # fmt: skip
            if e.get(key) is not None:
                assert c.ID_RE.match(e[key]), (key, e[key])
                prefix = {"parent_run_id": "r", "child_run_id": "r", "delegate_call_id": "k",
                          "tool_call_id": "k"}.get(key, key[0])  # fmt: skip
                assert e[key].startswith(prefix + "_")
        if "usage" in e:
            assert tuple(e["usage"]) == c.USAGE_KEYS
        kind = e["type"]
        if kind == "turn.started":
            assert set(e["limits"]) == {"steps", "turn_cost_usd", "turn_wall_s"}
            assert e["limits"] == {"steps": c.limit("LIMIT_STEPS"), "turn_cost_usd": c.limit("LIMIT_TURN_COST_USD"),
                                   "turn_wall_s": c.limit("LIMIT_TURN_WALL_S")}  # fmt: skip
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
        elif kind == "turn.completed":
            assert e["status"] in c.TURN_STATUSES
        elif kind == "approval.resolved":
            assert e["decision"] in ("allow", "deny") and c.USER_ID_RE.match(e["by"])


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
