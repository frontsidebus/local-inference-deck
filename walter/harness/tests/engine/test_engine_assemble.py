"""Section 9.2: assembling a streamed message, with the thinking-block and the Gemini tool-call fixtures."""

import json

import pytest


@pytest.fixture
def assemble():
    import web_harness.engine.assemble as module

    return module


def delta(d, finish=None):
    return {"choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


# The chunk sequence of a thinking stream: two text fragments, a signature, a redacted block, a signed block
# without text, and a fragment that never gets a signature.
THINKING_STREAM = [
    delta({"role": "assistant", "content": ""}),
    delta({"reasoning_content": "First I ", "thinking_blocks": [{"type": "thinking", "thinking": "First I "}]}),
    delta({"reasoning_content": "check the logs.", "thinking_blocks": [{"type": "thinking", "thinking": "check the logs."}]}),
    delta({"thinking_blocks": [{"type": "thinking", "thinking": "", "signature": "sig-AAA"}]}),
    delta({"thinking_blocks": [{"type": "thinking", "thinking": "dropped by the redaction"}]}),
    delta({"thinking_blocks": [{"type": "redacted_thinking", "data": "opaque-BBB"}]}),
    delta({"thinking_blocks": [{"type": "redacted_thinking"}]}),
    delta({"thinking_blocks": [{"type": "thinking", "signature": "sig-CCC"}]}),
    delta({"thinking_blocks": [{"type": "thinking", "thinking": "never signed"}]}),
    delta({"content": "Here is "}),
    delta({"content": "the answer."}, finish="stop"),
    {"choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 20,
                              "prompt_tokens_details": {"cached_tokens": 12},
                              "completion_tokens_details": {"reasoning_tokens": 9}, "cost": 0.0042}},
]  # fmt: skip

# A Gemini-style tool call: provider fields on the item and inside `function`, a signature inside the id.
GEMINI_ID = "call_7f3a__thought__" + "Q" * 300
GEMINI_STREAM = [
    delta({"role": "assistant", "content": None, "provider_specific_fields": {"model_version": "g-1"}}),
    delta({"tool_calls": [{"index": 0, "id": GEMINI_ID, "type": "function",
                           "function": {"name": "web_search", "arguments": "",
                                        "provider_specific_fields": {"thought_signature": "sig-in-function"}},
                           "provider_specific_fields": {"origin": "item"}, "extra_dict": {"a": 1}, "flag": 1}]}),
    delta({"tool_calls": [{"index": 0, "id": "", "function": {"name": "", "arguments": '{"query": "llama'}}]}),
    delta({"tool_calls": [{"index": 0, "function": {"arguments": '.cpp"}'}, "extra_dict": {"b": 2}, "flag": 2,
                           "provider_specific_fields": {"late": True}}]}),
    delta({"tool_calls": [{"index": 1, "id": "call_second", "type": "function",
                           "function": {"name": "web_fetch", "arguments": '{"url": "https://example.com/"}'}}]},
          finish="stop"),
    delta({"provider_specific_fields": {"safety": "ok"}}),
]  # fmt: skip


def run(assemble, chunks):
    asm = assemble.Assembler()
    deltas = [d for chunk in chunks for d in asm.feed(chunk)]
    return asm, deltas


def test_the_thinking_stream(assemble):
    asm, deltas = run(assemble, THINKING_STREAM)
    assert deltas == [("reasoning", "First I "), ("reasoning", "check the logs."), ("text", "Here is "),
                      ("text", "the answer.")]  # fmt: skip
    assert asm.thinking_blocks == [
        {"type": "thinking", "thinking": "First I check the logs.", "signature": "sig-AAA"},
        {"type": "redacted_thinking", "data": "opaque-BBB"},  # the unsigned text before it is discarded
        {"type": "thinking", "thinking": "", "signature": "sig-CCC"},  # kept, unlike the gateway's builder
    ]
    raw = asm.raw()
    assert raw == {"role": "assistant", "content": "Here is the answer.",
                   "thinking_blocks": asm.thinking_blocks, "reasoning_content": "First I check the logs."}  # fmt: skip
    assert "never signed" not in json.dumps(raw) and "dropped by the redaction" not in json.dumps(raw)
    assert asm.finish_reason == "stop" and asm.tool_calls() == []
    usage, cost = assemble.normalise_usage(asm.usage)
    assert usage == {"prompt_tokens": 30, "completion_tokens": 20, "cached_tokens": 12, "reasoning_tokens": 9}
    assert cost == 0.0042


def test_the_gemini_tool_call(assemble):
    asm, deltas = run(assemble, GEMINI_STREAM)
    assert deltas == []
    first, second = asm.tool_calls()
    assert first == {"id": GEMINI_ID, "type": "function",
                     "function": {"name": "web_search", "arguments": '{"query": "llama.cpp"}'},
                     "provider_specific_fields": {"origin": "item", "thought_signature": "sig-in-function",
                                                  "late": True},
                     "extra_dict": {"a": 1, "b": 2}, "flag": 2}  # fmt: skip
    assert second == {"id": "call_second", "type": "function",
                      "function": {"name": "web_fetch", "arguments": '{"url": "https://example.com/"}'}}  # fmt: skip
    raw = asm.raw()
    assert raw["content"] is None and raw["tool_calls"] == [first, second]
    assert raw["provider_specific_fields"] == {"model_version": "g-1", "safety": "ok"}
    assert raw["tool_calls"][0]["id"] == GEMINI_ID and len(GEMINI_ID) > 300  # verbatim, however long
    assert "reasoning_content" not in raw and "thinking_blocks" not in raw


def test_calls_are_accumulated_by_index_not_by_arrival(assemble):
    chunks = [delta({"tool_calls": [{"index": 1, "id": "b", "function": {"name": "two", "arguments": '{"x"'}},
                                    {"index": 0, "id": "a", "function": {"name": "one", "arguments": "{"}}]}),
              delta({"tool_calls": [{"index": 0, "function": {"arguments": "}"}}, {"index": 1, "function": {"arguments": ": 1}"}}]})]  # fmt: skip
    asm, _ = run(assemble, chunks)
    assert [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in asm.tool_calls()] == \
        [("a", "one", "{}"), ("b", "two", '{"x": 1}')]


def test_a_call_without_an_id_gets_one_and_keeps_it(assemble):
    asm, _ = run(assemble, [delta({"tool_calls": [{"index": 0, "function": {"name": "one", "arguments": "{}"}}]})])
    first = asm.tool_calls()[0]["id"]
    assert first.startswith("call_") and asm.tool_calls()[0]["id"] == first == asm.raw()["tool_calls"][0]["id"]


def test_arguments_are_parsed_only_at_the_end(assemble):
    assert assemble.parse_arguments('{"a": 1}', 100) == ({"a": 1}, None)
    assert assemble.parse_arguments("", 100) == ({}, None)
    assert assemble.parse_arguments("  ", 100) == ({}, None)
    assert assemble.parse_arguments('{"a": ', 100)[0] is None
    assert assemble.parse_arguments("[1]", 100) == (None, "the arguments must be a JSON object")
    assert assemble.parse_arguments('"text"', 100)[0] is None
    assert assemble.parse_arguments('{"a": "' + "x" * 100 + '"}', 100)[0] is None
    exact = '{"a": "' + "x" * 91 + '"}'
    assert len(exact) == 100 and assemble.parse_arguments(exact, 100)[0] == {"a": "x" * 91}


def test_usage_is_normalised_and_missing_counts_are_zero(assemble):
    zero = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}
    assert assemble.normalise_usage(None) == (zero, None)
    assert assemble.normalise_usage({}) == (zero, None)
    usage, cost = assemble.normalise_usage({"prompt_tokens": 7, "completion_tokens": None, "cache_read_input_tokens": 99,
                                            "cost": "free"})  # fmt: skip
    assert usage == {"prompt_tokens": 7, "completion_tokens": 0, "cached_tokens": 7, "reasoning_tokens": 0}
    assert cost is None
    assert assemble.normalise_usage({"cost": 0})[1] == 0.0


def test_strip_thinking_removes_exactly_the_three_fields(assemble):
    asm, _ = run(assemble, THINKING_STREAM + GEMINI_STREAM)
    raw = asm.raw()
    assert assemble.carries_thinking([{"role": "user", "content": "x"}, raw])
    stripped = assemble.strip_thinking(raw)
    assert set(raw) - set(stripped) == {"thinking_blocks", "reasoning_content", "provider_specific_fields"}
    assert stripped["tool_calls"] == raw["tool_calls"] and not assemble.carries_thinking([stripped])


def test_chunks_without_choices_or_with_odd_values_are_harmless(assemble):
    asm, deltas = run(assemble, [{}, {"choices": []}, {"choices": [None]}, {"choices": [{"delta": None}]},
                                 delta({"content": None, "reasoning_content": "", "tool_calls": None,
                                        "thinking_blocks": [None, "x"], "provider_specific_fields": None})])  # fmt: skip
    assert deltas == [] and asm.raw() == {"role": "assistant", "content": None} and asm.usage is None


def test_started_says_whether_anything_of_an_answer_arrived():
    """Failover (9.10) moves a call only while nothing of its answer was received."""
    from web_harness.engine.assemble import Assembler

    def chunk(delta, **more):
        return {"choices": [{"index": 0, "delta": delta, **more}]}

    asm = Assembler()
    assert asm.started is False
    asm.feed({"id": "x", "model": "coder", "choices": []})  # a chunk that carries nothing
    asm.feed(chunk({"role": "assistant", "content": ""}))
    asm.feed({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 0}})
    assert asm.started is False
    asm.feed(chunk({"content": "H"}))
    assert asm.started is True
    for delta in ({"reasoning_content": "Hm."}, {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "t", "arguments": ""}}]}):
        asm = Assembler()
        asm.feed(chunk(delta))
        assert asm.started is True
