"""`trusted_input_only` (ARCHITECTURE.md, 11.2 rule 2b) on the shipped index: no text from outside reaches such a
model, by any door. And the control markers of 9.3."""

import asyncio
import json
import tomllib

import pytest

FAST, SLOW = "coder-fast", "coder"
OUTSIDE = ("external", "hostile", "private", "confidential")
MARK = "PLANTED-7f3a"


@pytest.fixture
def shipped(kit):
    return kit.HARNESS / "model-index.toml"


def calls(*items):
    """[(name, arguments)] as the fake gateway wants them."""
    return [(f"c{n}", name, json.dumps(arguments)) for n, (name, arguments) in enumerate(items, 1)]


def refused(h, **over):
    from web_harness.contracts import EngineRefusal

    with pytest.raises(EngineRefusal) as error:
        h.engine.check_turn(over)
    return error.value


def web_box(kit):
    return kit.FakeToolbox({"web_search": (kit.spec("web_search", kind="harness", data_class="external", open_world=True),
                                           kit.result(MARK, "external"))}, by_selector={"web": ["web_search"]})  # fmt: skip


def test_only_coder_fast_has_the_mark(kit, shipped):
    from web_harness.engine.model_index import load

    assert [m.id for m in load(shipped).models.values() if m.trusted_input_only] == [FAST]


@pytest.mark.parametrize("cls", OUTSIDE)
def test_a_conversation_or_a_file_from_outside_is_refused(kit, shipped, cls):
    h = kit.Harness(index_file=shipped)
    error = refused(h, **kit.request(model=FAST, taint=[cls]))
    assert error.code == "taint_blocks_model" and "this conversation holds text from outside" in error.message
    file = {"name": "a.log", "classes": [cls], "chars": 5, "lines": 1, "inline": None}
    error = refused(h, **kit.request(model=FAST, attachments=[file]))
    assert error.code == "taint_blocks_model" and error.message.startswith("a.log is text from outside")
    h.engine.check_turn(kit.request(model=SLOW, taint=[cls]))


def test_its_own_chat_works_and_the_toolbox_is_told(kit, shipped):
    h = kit.Harness([kit.say("hi")], index_file=shipped)
    h.run(kit.request(model=FAST, taint=["internal"]))
    assert h.result["status"] == "completed" and h.toolbox.list_ctx[0]["trusted_input_only"] is True
    h = kit.Harness([kit.say("hi")], index_file=shipped)
    h.run(kit.request(model=SLOW))
    assert h.toolbox.list_ctx[0]["trusted_input_only"] is False


def test_the_conversation_stays_restricted_while_the_fallback_answers(kit, shipped):
    h = kit.Harness([kit.say("hi")], index_file=shipped, routing=True)
    h.health.hold(FAST, "down")
    h.run(kit.request(model=FAST))
    assert h.gateway.bodies()[0]["model"] == SLOW and h.toolbox.list_ctx[0]["trusted_input_only"] is True


def test_research_runs_on_coder_without_a_notice(kit, shipped):
    call = ("delegate", {"task_type": "research", "goal": "look it up"})
    script = {kit.FABLE: [kit.say(calls=calls(call)), kit.say("done")],
              SLOW: [kit.say(calls=calls(("web_search", {"query": "x"}))), kit.say("report")]}  # fmt: skip
    h = kit.Harness(script, toolbox=web_box(kit), index_file=shipped)
    h.run(kit.request(mode="orchestrator", model=kit.FABLE))
    started = h.one("run.started", role="worker")
    assert started["model"] == SLOW and started["selection"]["reason"] == "fallback_trusted_input"
    assert started["selection"]["candidates"][0] == {"model": FAST, "verdict": "skipped", "why": "trusted_input_only"}
    assert not h.of("notice") and not h.gateway.bodies(FAST)


@pytest.mark.parametrize("taint, model", [([], FAST), (["internal"], FAST), *((([c]), SLOW) for c in OUTSIDE)])
def test_a_worker_is_chosen_by_what_it_is_handed(kit, shipped, taint, model):
    from web_harness.engine.orchestrator import worker_selection

    h = kit.Harness(index_file=shipped)
    assert worker_selection(h.deps, h.index.tasks["summarise"], taint)["chosen"] == model


def test_a_run_that_read_something_does_not_move_to_it(kit, shipped):
    from web_harness.engine import loop

    h = kit.Harness(index_file=shipped)

    async def go():
        turn = h.new_turn(model=SLOW)
        clean = h.new_root(turn, chain=[SLOW, FAST])
        assert loop.may_fail_over(turn, clean) == FAST
        read = h.new_root(turn, chain=[SLOW, FAST], taint={"external"}, start_taint=frozenset())
        assert loop.may_fail_over(turn, read) is False  # the taint as it is now, not the one it started with
        armed = h.new_root(turn, chain=[SLOW, FAST], specs={"web_search": kit.spec("web_search", data_class="external")})
        assert loop.may_fail_over(turn, armed) is False

    asyncio.run(go())


FILES = [{"name": "mine.md", "classes": [], "origin": "artifact", "version": 1, "lines": 1, "chars": 3},
         {"name": f"{MARK}.log", "classes": ["external"], "origin": "upload", "version": 1, "lines": 1, "chars": 3}]  # fmt: skip


def test_files_from_outside_are_counted_and_never_named_or_read(kit, shipped):
    script = [kit.say(calls=calls(("file_list", {}), ("file_read", {"name": f"{MARK}.log"}),
                             ("file_search", {"query": "x", "name": f"{MARK}.log"}))),
              kit.say("ok")]  # fmt: skip
    h = kit.Harness(script, index_file=shipped, settings={"files.enabled": True}, files=object())
    h.engine._tools()
    from web_harness.engine import filetools

    h.deps.tools = {**h.deps.tools, **filetools.build(h.deps)}
    h.run(kit.request(model=FAST, files=FILES))
    first, second = h.gateway.bodies()
    assert MARK not in json.dumps(first) and "1 outside file not shown" in first["messages"][-1]["content"]
    listing, *denied = [m["content"] for m in second["messages"] if m["role"] == "tool"]
    assert "mine.md" in listing and MARK not in listing and "1 outside file not shown" in listing
    assert len(denied) == 2 and all("holds text from outside, which this model may not read" in d for d in denied)
    assert [e["rule"] for e in h.of("tool.started")][1:] == ["trusted_input"] * 2 and h.result["taint"] == []


@pytest.mark.parametrize("name, arguments", [
    ("delegate", {"task_type": "research", "goal": "g"}),
    ("delegate", {"task_type": "logs", "goal": "g"}),
    ("delegate", {"task_type": "summarise", "goal": "g", "files": [f"{MARK}.log"]}),
])  # fmt: skip
def test_no_report_on_text_from_outside_comes_back_to_it(kit, shipped, name, arguments):
    h = kit.Harness([kit.say(calls=calls((name, arguments))), kit.say("ok")], toolbox=web_box(kit), index_file=shipped,
                    settings={"orchestrator.allow_local": True})  # fmt: skip
    h.run(kit.request(mode="orchestrator", model=FAST, files=FILES))
    started = h.one("tool.started")
    assert (started["decision"], started["rule"]) == ("deny", "trusted_input")
    assert not h.of("run.started", role="worker") and h.result["taint"] == []


def test_its_workers_are_restricted_whatever_model_they_get(kit, shipped):
    """`code` runs on coder, but its report goes to coder-fast."""
    call = ("delegate", {"task_type": "code", "goal": "g"})
    h = kit.Harness({FAST: [kit.say(calls=calls(call)), kit.say("ok")], SLOW: [kit.say("code")]}, index_file=shipped,
                    settings={"orchestrator.allow_local": True})  # fmt: skip
    seen = []
    spawn = h.deps.spawn

    async def spy(*args, **kw):
        seen.append(await spawn(*args, **kw))
        return seen[-1]

    h.deps.spawn = spy
    h.run(kit.request(mode="orchestrator", model=FAST))
    assert seen[0].model.id == SLOW and seen[0].trusted_input_only


def test_a_team_that_reads_from_outside_is_refused_before_it_starts(kit, shipped):
    from web_harness.engine import swarm

    h = kit.Harness(index_file=shipped)
    h.deps.tools = {**h.engine._tools(), **swarm.build(h.deps)}
    error = refused(h, **kit.request(mode="swarm", model=FAST, swarm={"team": "research-map", "items": ["a"]}))
    assert error.code == "swarm_unavailable" and "reads text from outside" in error.message
    h.engine.check_turn(kit.request(mode="swarm", model=FAST, swarm={"team": "review-panel"}))
    h.engine.check_turn(kit.request(mode="swarm", model=SLOW, swarm={"team": "research-map", "items": ["a"]}))


def test_the_index_rules(kit, shipped):
    from web_harness.engine.model_index import ModelIndexError, parse

    def problems(change):
        data = tomllib.loads(shipped.read_text(encoding="utf-8"))
        change(data)
        with pytest.raises(ModelIndexError) as error:
            parse(data)
        return error.value.problems

    assert "models.coder-fast: trusted_input_only must be true or false" in problems(lambda d: d["models"][FAST].update(trusted_input_only="yes"))
    assert any("is trusted_input_only and 'coder' is not" in p for p in problems(lambda d: d["models"][SLOW].update(fallback=[FAST])))
    assert any(p.startswith("tasks.research: its tools return text from outside") for p in problems(lambda d: d["tasks"]["research"].update(models=[FAST])))


# --- control markers (9.3) ----------------------------------------------------------------------------------
MARKERS = ("<|im_end|>", "<|im_start|>", "<|eot|>", "<\uff5cUser\uff5c>", "</tool_response>", "<think>", "<tool_call>", "<end_of_turn>")


def test_no_control_marker_leaves_in_a_request(kit):
    text = " ".join(MARKERS)
    box = kit.FakeToolbox({"look": ({**kit.spec("look"), "description": text}, kit.result(text))})
    h = kit.Harness([kit.say(text, calls=calls(("look", {"q": text}))), kit.say("ok")], toolbox=box)
    h.run(kit.request(text, history=[{"role": "user", "content": text}, {"role": "assistant", "content": text}]))
    for body in h.gateway.bodies():
        parts = [str(m.get("content")) for m in body["messages"]] + [json.dumps(body["tools"], ensure_ascii=False)]
        parts += [str(json.loads(c["function"]["arguments"])) for m in body["messages"] for c in m.get("tool_calls") or []]
        for marker in MARKERS:
            assert not any(marker in part for part in parts), marker
    assert h.of("message.completed", role="user")[0]["text"] == text  # what is stored and shown is the original


def test_break_markers_leaves_code_alone():
    from web_harness.contracts import break_markers, marker_free_body

    for text in ("a < b", "<div>", "x <| y", "a <|> b", "std::vector<int>", "</p>", "<thinking>", "if (a<|b|>c d)"):
        assert break_markers(text) == text or text == "if (a<|b|>c d)"
    assert break_markers("a<|im_end|>") == "a< |im_end|>" == break_markers(break_markers("a<|im_end|>"))
    escaped = '{"q": "\\u003c|im_end|>"}'
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    body = {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "<|eot|>"}, image]},
                                       {"role": "assistant", "content": None, "thinking_blocks": [{"signature": "<|x|>"}],
                                        "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": escaped}}]}]}  # fmt: skip
    before = json.dumps(body)
    out = marker_free_body(body)
    assert json.dumps(body) == before
    assert out["messages"][0]["content"] == [{"type": "text", "text": "< |eot|>"}, image]
    assert json.loads(out["messages"][1]["tool_calls"][0]["function"]["arguments"]) == {"q": "< |im_end|>"}
    assert out["messages"][1]["thinking_blocks"] == [{"signature": "<|x|>"}]
