"""devengine.py (HARNESS_ENGINE=dev): the engine the core runs with on its own."""

import asyncio
import json
import sys

import pytest

from web_harness import contracts
from web_harness.devengine import DevEngine, DevToolbox, load_transcript


class Control:
    """A TurnControl of the test's own: it emits the two approval events through the same emit."""

    def __init__(self, emit, decision="allow", by="alice", stop_at=None):
        self.cancelled = asyncio.Event()
        self.emit, self.decision, self.by, self.stop_at = emit, decision, by, stop_at
        self.asked: list[dict] = []

    async def request_approval(self, **kwargs) -> dict:
        self.asked.append(kwargs)
        approval_id = contracts.new_id("approval")
        await self.emit({"type": "approval.requested", "approval_id": approval_id, "expires": 0.0, **kwargs})
        if self.stop_at == "approval":
            self.cancelled.set()
        await self.emit({"type": "approval.resolved", "approval_id": approval_id, "run_id": kwargs["run_id"],
                         "tool_call_id": kwargs["tool_call_id"], "decision": self.decision, "by": self.by})  # fmt: skip
        return {"decision": self.decision, "by": self.by}


def replay(mode: str, *, text="hello", taint=(), decision="allow", by="alice", stop_at=None, delay=0.0):
    engine = DevEngine(delay)
    events: list[dict] = []

    async def go():
        control: Control

        async def emit(event: dict) -> None:
            contracts.check_event(event)
            assert not {"seq", "ts", "turn_id"} & set(event)  # the hub adds the envelope
            events.append(event)
            if stop_at is not None and stop_at != "approval" and event["type"] == stop_at:
                control.cancelled.set()

        control = Control(emit, decision, by, stop_at)
        request = {"turn_id": "t_00000000000000aa", "conversation_id": "c_00000000000000aa", "user_id": "alice",
                   "is_admin": False, "mode": mode, "model": "coder", "history": [],
                   "text": text, "taint": list(taint), "options": {"web": True, "servers": []}, "cost_ceiling_usd": 1.0}  # fmt: skip
        result = await engine.run_turn(request, emit, control)
        return result, control

    result, control = asyncio.run(go())
    return events, result, control


def ids_of(events: list[dict]) -> set[str]:
    found = set()
    for e in events:
        for key in ("run_id", "parent_run_id", "message_id", "tool_call_id", "delegate_call_id", "child_run_id", "approval_id"):
            if e.get(key):
                found.add(e[key])
    return found


@pytest.mark.parametrize("mode", ["single", "orchestrator"])
def test_replay_has_the_shape_and_content_of_the_golden_transcript(mode):
    golden = load_transcript(mode)
    events, result, _ = replay(mode, text="my own question")
    assert contracts.shape(events) == contracts.shape(golden)
    assert [e["type"] for e in events] == [e["type"] for e in golden]
    for mine, theirs in zip(events, golden):
        assert set(mine) == set(theirs)
    user = next(e for e in events if e["type"] == "message.completed")
    assert user["role"] == "user" and user["text"] == "my own question" and user["replay"] is True
    final = events[-1]
    assert final["type"] == "turn.completed"
    assert result == {k: final[k] for k in ("status", "reason", "usage", "cost_usd", "cost_known", "fallback", "taint")}
    assert result["status"] == "completed" and result["taint"] == golden[-1]["taint"]
    assert sum(e["type"] == "message.completed" and e["replay"] for e in events) == 2


@pytest.mark.parametrize("mode", ["single", "orchestrator"])
def test_two_turns_in_a_row_have_fresh_consistent_ids(mode):
    golden = load_transcript(mode)
    first, _, _ = replay(mode)
    second, _, _ = replay(mode)
    a, b, fixed = ids_of(first), ids_of(second), ids_of(golden)
    assert len(a) == len(b) == len(fixed)  # one fresh id per fixture id, used consistently
    assert not a & b and not a & fixed and not b & fixed
    assert all(contracts.ID_RE.match(i) for i in a | b)
    for events in (first, second):
        runs = {e["run_id"] for e in events if e["type"] == "run.started"}
        assert all(e["run_id"] in runs for e in events if e.get("run_id"))
        started = {e["tool_call_id"]: e for e in events if e["type"] == "tool.started"}
        assert all(e["tool_call_id"] in started for e in events if e["type"] == "tool.completed")
        for e in events:
            if e["type"] == "run.started" and e["role"] == "worker":
                assert e["delegate_call_id"] in started and e["parent_run_id"] in runs
            if e["type"] == "tool.completed" and e["child_run_id"]:
                assert e["child_run_id"] in runs
    # model call ids are the model's own and stay as they are
    assert [e["call_id"] for e in first if e["type"] == "tool.started"] == [e["call_id"] for e in golden if e["type"] == "tool.started"]


def test_the_approval_goes_through_the_control():
    events, result, control = replay("single")
    assert len(control.asked) == 1
    asked = control.asked[0]
    assert set(asked) == {"run_id", "tool_call_id", "name", "server", "arguments", "reason"}
    assert asked["name"] == "docs__search" and asked["server"] == "docs" and asked["arguments"] == '{"query": "log retention"}'
    tool = next(e for e in events if e["type"] == "tool.started")
    assert asked["tool_call_id"] == tool["tool_call_id"] and asked["run_id"] == tool["run_id"]
    assert [e["type"] for e in events].count("approval.requested") == 1
    assert [e["type"] for e in events].count("approval.resolved") == 1  # the control's, not the fixture's as well
    done = next(e for e in events if e["type"] == "tool.completed")
    assert done["status"] == "ok" and result["taint"] == ["external"]


@pytest.mark.parametrize("by, word", [("alice", "user"), ("timeout", "time")])
def test_a_denied_call_is_completed_as_denied(by, word):
    events, result, _ = replay("single", decision="deny", by=by, taint=["internal"])
    done = next(e for e in events if e["type"] == "tool.completed")
    assert done["status"] == "denied" and word in done["preview"] and done["private"]["result"] == done["preview"]
    assert done["result_chars"] == len(done["preview"]) and done["data_class"] is None
    assert not any(e["type"] == "taint.changed" for e in events)  # nothing entered the history
    assert result["status"] == "completed" and result["taint"] == ["internal"]


def test_the_orchestrator_replay_asks_nobody():
    _, result, control = replay("orchestrator", taint=["private"])
    assert control.asked == [] and result["taint"] == ["external", "internal", "private"]


@pytest.mark.parametrize("mode, stop_at", [
    ("single", "run.started"), ("single", "reasoning.delta"), ("single", "tool.started"), ("single", "approval"),
    ("single", "text.delta"), ("orchestrator", "run.tools"), ("orchestrator", "tool.started"),
    ("orchestrator", "text.delta"), ("orchestrator", "tool.completed"),
])  # fmt: skip
def test_stop_closes_the_turn_as_cancelled(mode, stop_at):
    events, result, _ = replay(mode, stop_at=stop_at)
    types = [e["type"] for e in events]
    assert types[-1] == "turn.completed" and events[-1]["status"] == "cancelled" and result["status"] == "cancelled"
    assert not any(e["type"] == "message.completed" and e["role"] == "assistant" and e["replay"] and not e["synthetic"]
                   for e in events)  # the fixture's final answer was never reached
    # every started run is completed, the root last; every started tool call is completed
    started = [e["run_id"] for e in events if e["type"] == "run.started"]
    ended = [e["run_id"] for e in events if e["type"] == "run.completed"]
    assert sorted(started) == sorted(ended) and (not started or ended[-1] == started[0])
    assert types[-2] == "run.completed" or not started
    tools = [e["tool_call_id"] for e in events if e["type"] == "tool.started"]
    assert sorted(tools) == sorted(e["tool_call_id"] for e in events if e["type"] == "tool.completed")
    # exactly one closing message, replayed, in the root run, after the user's message
    replayed = [e for e in events if e["type"] == "message.completed" and e["replay"]]
    if any(e["type"] == "message.completed" and e["role"] == "user" for e in events):
        assert [e["role"] for e in replayed] == ["user", "assistant"]
        closing = replayed[1]
        assert closing["synthetic"] is True and closing["run_id"] == started[0]
        assert closing["text"] == contracts.closing_message("stopped by the user")["content"]
    # a text that was streaming is shown, never replayed
    open_deltas = {e["message_id"] for e in events if e["type"] in contracts.DELTA_TYPES}
    for e in events:
        if e["type"] == "message.completed" and e["message_id"] in open_deltas and not e["tool_calls"] and e["finish_reason"] is None:
            assert e["replay"] is False and e["synthetic"] is False and (e["text"] or e["reasoning"])


def test_stop_mid_stream_keeps_the_partial_text():
    events, _, _ = replay("single", stop_at="text.delta")
    partial = [e for e in events if e["type"] == "message.completed" and e["role"] == "assistant" and not e["synthetic"]][-1]
    assert partial["text"] == "The handbook says container logs are kept for 14 days " and partial["replay"] is False
    assert events[-1]["usage"]["prompt_tokens"] == 412  # the one model call that finished


def test_the_delay_is_between_events_and_a_stop_cuts_it_short():
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    engine = DevEngine(0.25, sleep=sleep)
    events: list[dict] = []

    async def go():
        async def emit(event):
            events.append(event)

        return await engine.run_turn({"mode": "orchestrator", "text": "x", "taint": []}, emit, Control(emit))

    asyncio.run(go())
    assert slept == [0.25] * (len(events) - 1)
    assert DevEngine().delay_s == 0.05

    async def stopped():
        engine = DevEngine(30.0)  # without the cut this test would take twenty minutes
        seen: list[dict] = []
        control: Control

        async def emit(event):
            seen.append(event)
            if event["type"] == "turn.started":
                control.cancelled.set()

        control = Control(emit)
        return await asyncio.wait_for(engine.run_turn({"mode": "single", "text": "x", "taint": []}, emit, control), 5)

    assert asyncio.run(stopped())["status"] == "cancelled"


def test_catalogue_check_turn_and_model_index():
    engine = DevEngine(0)
    catalogue = asyncio.run(engine.catalogue())
    assert set(catalogue) == {"models", "orchestrator", "tasks", "swarms", "budget"}
    assert [m["id"] for m in catalogue["models"]] == ["coder", "frontier/claude-fable-5-2"]
    for model in catalogue["models"]:
        assert set(model) == {"id", "label", "route", "provider", "roles", "available", "reason", "price",
                              "capabilities", "slots", "health"}  # fmt: skip
        assert model["health"] == {"state": "up", "retry_in_s": None, "hold": None}
    # the task types of its fixtures: the orchestrator transcript's workers, then the swarm transcript's members
    task_types = []
    for mode in ("orchestrator", "swarm"):
        for e in load_transcript(mode):
            if e["type"] == "run.started" and e["role"] == "worker" and e["task_type"] not in task_types:
                task_types.append(e["task_type"])
    assert [t["type"] for t in catalogue["tasks"]] == task_types == ["logs", "research", "review"]
    assert {t["type"]: t["model"] for t in catalogue["tasks"]} == {"logs": "coder", "research": "coder-fast", "review": "coder"}
    for task in catalogue["tasks"]:
        assert set(task) == {"type", "model", "description", "models", "effective", "needs", "spread", "tools_group",
                             "local_root_only"}  # fmt: skip
        assert task["models"][0] == task["model"] and task["effective"] == "coder"
    assert set(catalogue["budget"]) == {"spend_usd", "soft_usd", "known"}
    assert engine.check_turn({"mode": "single", "model": "anything", "text": "x" * 10**6}) is None  # refuses nothing
    assert set(engine.model_index()) == {"index", "problems"}
    asyncio.run(engine.aclose())


def test_the_dev_toolbox_is_empty_and_refuses_admin_changes():
    toolbox = DevToolbox()
    assert asyncio.run(toolbox.list_tools({})) == ([], [])
    assert toolbox.decide({}, "web_search", {})["action"] == "deny"
    result = asyncio.run(toolbox.call({}, "web_search", {}))
    assert result["ok"] is False and set(result) == {"ok", "text", "data_class", "truncated", "chars", "duration_ms", "error", "urls"}
    assert toolbox.frontier_block(["private"]) is None and toolbox.known_server("docs") is False
    assert asyncio.run(toolbox.status()) == [] and asyncio.run(toolbox.servers()) == []
    assert toolbox.web_status() == {"provider": "off", "fetch": False}
    for call in (toolbox.add_server({}, "alice"), toolbox.update_server("docs", {}, "alice"),
                 toolbox.remove_server("docs", "alice"), toolbox.refresh_server("docs", "alice"),
                 toolbox.set_tool("docs", "search", {}, "alice")):  # fmt: skip
        with pytest.raises(contracts.ToolAdminError):
            asyncio.run(call)
    with pytest.raises(contracts.ToolAdminError):
        toolbox.set_search_secret("tavily", "k", "alice")
    assert asyncio.run(toolbox.test_search("q"))["ok"] is False
    asyncio.run(toolbox.aclose())


# --- the server on its own: HARNESS_ENGINE=dev, nothing injected ---------------------------------------
def test_the_app_runs_on_the_dev_engine_alone(harness, sse, monkeypatch):
    monkeypatch.setitem(sys.modules, "web_harness.tools", None)  # no importable tools package
    h = harness(fakes=False, env={"DEV_IDENTITY": "demo:admin", "DEV_DELAY_S": "0.001"})
    assert isinstance(h.engine, DevEngine) and isinstance(h.toolbox, DevToolbox)
    assert h.get("/api/v1/catalogue", user=None).json()["tools"] == {"web": {"provider": "off", "fetch": False}, "servers": []}
    catalogue = h.get("/api/v1/catalogue", user=None).json()
    assert [m["id"] for m in catalogue["models"]] == ["coder", "frontier/claude-fable-5-2"]

    cid = h.conversation(user=None, mode="orchestrator", model="frontier/claude-fable-5-2")
    seen: set[str] = set()
    for text in ("first", "second"):  # two turns in a row
        r = h.post(f"/api/v1/conversations/{cid}/turns", {"text": text, "client_id": text}, user=None)
        assert r.status_code == 202
        events, _ = sse(h.get(r.json()["events"], user=None).text)  # the stream ends with the turn
        assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "completed"
        shape = contracts.shape(events)
        if text == "second":  # the taint did not grow again, so there is no second taint.changed
            assert "taint.changed" not in shape["turn"]
            shape["turn"].insert(1, "taint.changed")
        assert shape == contracts.shape(load_transcript("orchestrator"))
        assert not ids_of(events) & seen
        seen |= ids_of(events)
        h.wait_done(r.json()["turn_id"])
    turns = h.get(f"/api/v1/conversations/{cid}", user=None).json()["turns"]
    assert [t["user"]["text"] for t in turns] == ["first", "second"] and all(len(t["runs"]) == 3 for t in turns)


def test_dev_engine_approval_and_stop_through_the_api(harness, monkeypatch):
    monkeypatch.setitem(sys.modules, "web_harness.tools", None)
    h = harness(fakes=False, env={"DEV_IDENTITY": "demo", "DEV_DELAY_S": "0.001"})
    cid = h.conversation(user=None)
    r = h.post(f"/api/v1/conversations/{cid}/turns", {"text": "needs approval", "client_id": "a"}, user=None)
    tid = r.json()["turn_id"]
    asked = h.wait_event(tid, "approval.requested")
    assert h.post(f"/api/v1/turns/{tid}/approvals/{asked['approval_id']}", {"decision": "deny"}, user=None).status_code == 200
    events = h.wait_done(tid)
    assert next(e for e in events if e["type"] == "tool.completed")["status"] == "denied"
    assert next(e for e in events if e["type"] == "approval.resolved")["by"] == "demo"
    assert events[-1]["status"] == "completed"

    h.engine.delay_s = 0.2  # slow enough to stop mid-way
    r = h.post(f"/api/v1/conversations/{cid}/turns", {"text": "stop me", "client_id": "b"}, user=None)
    tid = r.json()["turn_id"]
    h.wait_event(tid, "run.started")
    assert h.post(f"/api/v1/turns/{tid}/stop", {}, user=None).status_code == 202
    events = h.wait_done(tid)
    assert events[-1]["status"] == "cancelled" and len(events) < 12
    assert h.get(f"/api/v1/turns/{tid}", user=None).json()["status"] == "cancelled"
    assert json.loads(json.dumps(h.core.store.history(cid)))[-1]["content"].endswith("stopped by the user]")


def test_a_native_engine_does_not_fall_back_to_the_empty_toolbox(tmp_path, monkeypatch):
    from web_harness import config as config_module
    from web_harness.main import create_app

    monkeypatch.setitem(sys.modules, "web_harness.tools", None)
    (tmp_path / "edge-auth").write_text("e" * 40, encoding="utf-8")
    cfg = config_module.load({"STATE_DIR": str(tmp_path / "state"), "EDGE_AUTH_FILE": str(tmp_path / "edge-auth"),
                              "HARNESS_ENGINE": "native", "LITELLM_URL": "http://gateway.example.com:4000/v1"})  # fmt: skip
    with pytest.raises(ImportError):
        create_app(cfg)
