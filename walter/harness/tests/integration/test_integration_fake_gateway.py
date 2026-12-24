"""The fake model of the demo answers as the table of section 15.3 says, in the shapes the engine parses."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

AUTH = {"Authorization": "Bearer demo-key"}
FABLE = "frontier/claude-fable-5-2"
CARBON = "frontier/gemini-4-carbon"
TOOL = {"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}
DELEGATE = {"type": "function", "function": {"name": "delegate", "parameters": {"type": "object"}}}


@pytest.fixture()
def ask(demo_module, asgi_transport):
    """ask(model, messages, tools=()) -> (response, deltas, finish reason, usage) from a fresh fake gateway."""
    app = demo_module("fake_gateway").create_app()

    def run(model, messages, tools=(), headers=AUTH, stream=True):
        async def go():
            async with httpx.AsyncClient(transport=asgi_transport(app), base_url="http://gateway.test") as client:
                body = {"model": model, "messages": messages, "stream": stream, "tools": list(tools)}
                response = await client.post("/v1/chat/completions", json=body, headers=headers)
                deltas, finish, usage, done = [], None, None, False
                for line in response.text.splitlines():
                    if not line.startswith("data: "):
                        continue
                    if line == "data: [DONE]":
                        done = True
                        continue
                    chunk = json.loads(line[len("data: "):])
                    usage = chunk.get("usage") or usage
                    for choice in chunk["choices"]:
                        finish = choice["finish_reason"] or finish
                        if choice["delta"]:
                            deltas.append(choice["delta"])
                if response.status_code == 200:
                    assert done, "the stream must end with [DONE]"
                return response, deltas, finish, usage

        return asyncio.run(go())

    run.app = app
    return run


def user(text):
    return [{"role": "system", "content": "s"}, {"role": "user", "content": text}]


def text_of(deltas):
    return "".join(d.get("content") or "" for d in deltas)


def calls_of(deltas):
    calls: dict[int, dict] = {}
    for delta in deltas:
        for item in delta.get("tool_calls") or []:
            call = calls.setdefault(item["index"], {"name": "", "arguments": "", "fragments": 0})
            function = item.get("function") or {}
            call["name"] += function.get("name") or ""
            call["arguments"] += function.get("arguments") or ""
            call["fragments"] += 1 if "id" not in item else 0
            call.setdefault("id", item.get("id"))
            if "provider_specific_fields" in item:
                call["extra"] = item["provider_specific_fields"]
    return [calls[i] for i in sorted(calls)]


def test_integration_fake_model_echoes_with_two_reasoning_deltas_on_a_local_model(ask):
    response, deltas, finish, usage = ask("coder", user("[context: 2026-12-23 UTC]\n\nhello there"))
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert len([d for d in deltas if d.get("reasoning_content")]) == 2
    assert text_of(deltas) == "Echo: hello there"  # the context block is not echoed
    assert len([d for d in deltas if d.get("content")]) > 1, "the text arrives in several chunks"
    assert finish == "stop" and deltas[0]["role"] == "assistant"
    assert usage["completion_tokens_details"]["reasoning_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert "x-spark-frontier-fallback" not in response.headers and "x-litellm-key-spend" in response.headers


def test_integration_fake_model_calls_the_named_tools_with_arguments_in_three_fragments(ask):
    text = '!tool web_search {"query": "one"}\n!tool web_search {"query": "two"}\n!tool not_offered {}'
    _, deltas, finish, _ = ask("coder", user(text), [TOOL])
    calls = calls_of(deltas)
    assert finish == "tool_calls" and [c["name"] for c in calls] == ["web_search", "web_search"]
    assert [json.loads(c["arguments"]) for c in calls] == [{"query": "one"}, {"query": "two"}]
    assert all(c["fragments"] == 3 and c["id"].startswith("call_") for c in calls)
    assert calls[0]["id"] != calls[1]["id"]


def test_integration_fake_model_ignores_a_tool_directive_when_the_tool_is_not_offered(ask):
    _, deltas, finish, _ = ask("coder", user('!tool web_search {"query": "one"}'), [])
    assert finish == "stop" and not calls_of(deltas) and text_of(deltas).startswith("Echo: !tool web_search")


def test_integration_fake_model_delegates_and_a_goal_can_carry_a_tool_line(ask):
    text = '!delegate research Find it.\\n!tool web_search {"query": "x"}\n!delegate logs Look.'
    _, deltas, finish, _ = ask(FABLE, user(text), [DELEGATE])
    calls = calls_of(deltas)
    assert finish == "tool_calls" and [c["name"] for c in calls] == ["delegate", "delegate"]
    first, second = (json.loads(c["arguments"]) for c in calls)
    assert first == {"task_type": "research", "goal": 'Find it.\n!tool web_search {"query": "x"}'}
    assert second == {"task_type": "logs", "goal": "Look."}
    # the worker's model, given that goal as its user message, obeys the tool line
    _, worker, worker_finish, _ = ask("coder-fast", user(first["goal"]), [TOOL])
    assert worker_finish == "tool_calls" and json.loads(calls_of(worker)[0]["arguments"]) == {"query": "x"}
    # without the delegate tool the directive is plain text
    _, plain, plain_finish, _ = ask(FABLE, user(text), [TOOL])
    assert plain_finish == "stop" and not calls_of(plain)


def test_integration_fake_model_reports_the_tool_messages_since_the_last_assistant_message(ask):
    messages = user('!tool web_search {"query": "one"}') + [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "A" * 300},
        {"role": "tool", "tool_call_id": "call_2", "content": "second result"},
    ]  # fmt: skip
    _, deltas, finish, _ = ask("coder", messages, [TOOL])
    assert finish == "stop" and not calls_of(deltas)
    assert text_of(deltas) == "Report: " + "A" * 200 + "\n\nsecond result"


def test_integration_fake_model_obeys_one_stage_per_assistant_message(ask):
    text = '!tool web_search {"query": "one"}\n!then\n!tool web_search {"query": "two"}'
    step = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]}  # fmt: skip
    result = {"role": "tool", "tool_call_id": "call_1", "content": "found"}
    _, first, _, _ = ask("coder", user(text), [TOOL])
    _, second, _, _ = ask("coder", user(text) + [step, result], [TOOL])
    _, third, finish, _ = ask("coder", user(text) + [step, result, step, result], [TOOL])
    assert [json.loads(c["arguments"]) for c in calls_of(first)] == [{"query": "one"}]
    assert [json.loads(c["arguments"]) for c in calls_of(second)] == [{"query": "two"}]
    assert finish == "stop" and text_of(third) == "Report: found"


def test_integration_fake_model_streams_the_provider_shapes_of_frontier_models(ask):
    _, claude, _, _ = ask(FABLE, user('!tool web_search {"query": "x"}'), [TOOL])
    blocks = [b for d in claude for b in d.get("thinking_blocks") or []]
    assert blocks[0]["thinking"] and blocks[0]["thinking"] == claude[0]["reasoning_content"]
    assert blocks[-1].get("signature") and not blocks[-1]["thinking"], "the signature comes in a delta of its own"
    assert text_of(claude) == "Calling web_search." and calls_of(claude)[0]["id"].startswith("toolu_")
    _, gemini, _, _ = ask(CARBON, user('!tool web_search {"query": "x"}'), [TOOL])
    assert calls_of(gemini)[0]["extra"]["thought_signature"]
    assert not any("reasoning_content" in d or "thinking_blocks" in d for d in gemini)
    _, local, _, _ = ask("coder", user('!tool web_search {"query": "x"}'), [TOOL])
    assert "extra" not in calls_of(local)[0] and not any("thinking_blocks" in d for d in local)


def test_integration_fake_model_slow_fallback_and_fail(ask, demo_module):
    gateway = demo_module("fake_gateway")
    plan = gateway.script({"route": "local", "profile": "local"}, "coder", user("!slow"), [])
    assert len(plan.deltas) == 40 and plan.interval_s == pytest.approx(0.1)
    response, deltas, _, _ = ask(FABLE, user("!fallback hello"))
    assert response.headers["x-spark-frontier-fallback"] == FABLE and "hello" in text_of(deltas)
    assert not any("reasoning_content" in d for d in deltas)
    local, _, _, _ = ask("coder", user("!fallback hello"))
    assert "x-spark-frontier-fallback" not in local.headers, "the breaker stands in only for frontier routes"
    failed, deltas, _, _ = ask("coder", user("!fail"))
    assert failed.status_code == 500 and not deltas


def test_integration_fake_gateway_refuses_a_wrong_key_an_unknown_model_and_a_request_that_does_not_stream(ask):
    assert ask("coder", user("hi"), headers={"Authorization": "Bearer other"})[0].status_code == 401
    assert ask("coder", user("hi"), headers={})[0].status_code == 401
    assert ask("no-such-model", user("hi"))[0].status_code == 400
    assert ask("coder", user("hi"), stream=False)[0].status_code == 400


def test_integration_fake_gateway_prices_frontier_models_only_and_reports_the_key(ask, asgi_transport):
    async def go():
        async with httpx.AsyncClient(transport=asgi_transport(ask.app), base_url="http://gateway.test") as client:
            info = (await client.get("/v1/model/info", headers=AUTH)).json()["data"]
            key = (await client.get("/key/info", headers=AUTH)).json()
            denied = [(await client.get(path)).status_code for path in ("/v1/model/info", "/key/info", "/demo/requests")]
            await client.post("/v1/chat/completions", headers=AUTH,
                              json={"model": "coder", "user": "u_1", "stream": True, "messages": user("hi")})
            seen = (await client.get("/demo/requests", headers=AUTH)).json()
            later = (await client.get("/demo/requests", params={"after": seen["last"]}, headers=AUTH)).json()
            return info, key, denied, seen, later

    info, key, denied, seen, later = asyncio.run(go())
    by_name = {m["model_name"]: m["model_info"] for m in info}
    assert by_name[FABLE]["input_cost_per_token"] == pytest.approx(8e-6)
    assert by_name[FABLE]["output_cost_per_token"] == pytest.approx(40e-6)
    assert "input_cost_per_token" not in by_name["coder"] and "coder-fast" in by_name
    assert all(("input_cost_per_token" in m) == name.startswith("frontier/") for name, m in by_name.items())
    assert key["info"]["spend"] == pytest.approx(1.23) and key["info"]["metadata"]["frontier_budget_usd"] == 25
    assert denied == [401, 401, 401]
    assert seen["last"] == 1 and seen["requests"][0]["model"] == "coder" and seen["requests"][0]["user"] == "u_1"
    assert seen["requests"][0]["messages"][-1]["content"] == "hi" and "stream" in seen["requests"][0]["fields"]
    assert later["requests"] == []
