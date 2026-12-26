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


# --- version 2: the two new rows, the round of a swarm member, the three switches (section 15.3) ---------
MEMBER_AGENT = "spark-web-harness/0.2.0 (turn=t_00000000000000aa; run=r_00000000000000bb; role=worker; step=1; attempt=1; trace={trace}; swarm=s_00000000000000cc; round={round})"
TRACE = "ab" * 16


class Ticks:
    """A clock that only the test moves, and a sleep that moves it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture()
def gateway(demo_module, asgi_transport):
    """run(coroutine function taking (client, ticks, app)) over a fresh fake gateway with an injected clock."""
    module = demo_module("fake_gateway")

    def run(body):
        ticks = Ticks()
        app = module.create_app(clock=ticks, sleep=ticks.sleep)

        async def go():
            async with httpx.AsyncClient(transport=asgi_transport(app), base_url="http://gateway.test") as client:
                return await body(client, ticks, app)

        return asyncio.run(go())

    run.module = module
    return run


def chat(client, model="coder", text="hi", **headers):
    return client.post("/v1/chat/completions", headers={**AUTH, **headers},
                       json={"model": model, "stream": True, "messages": user(text)})  # fmt: skip


def content(response) -> str:
    out = []
    for line in response.text.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[len("data: "):])["choices"]:
                out.append(choice["delta"].get("content") or "")
    return "".join(out)


def test_integration_fake_model_ends_with_the_verdict_line(ask):
    for verdict in ("approve", "reject", "abstain"):
        _, deltas, finish, _ = ask("coder", user(f"Review this plan.\n!verdict {verdict}\nYour angle: clarity"))
        text = text_of(deltas)
        assert finish == "stop" and text.splitlines()[-1] == f"VERDICT: {verdict}", text
        assert len([d for d in deltas if d.get("reasoning_content")]) == 2
    _, deltas, _, _ = ask("coder", user("!verdict maybe"))
    assert text_of(deltas) == "Echo: !verdict maybe", "a verdict the engine does not know is plain text"
    # the engine reads the verdict with its own expression: the fake's line must match it
    from web_harness import contracts

    assert contracts.VERDICT_RE.findall(text_of(ask("coder", user("!verdict reject"))[1])) == ["reject"]


def test_integration_fake_model_tool_results_come_before_a_verdict(ask):
    messages = user("!verdict approve") + [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "found"},
    ]  # fmt: skip
    assert text_of(ask("coder", messages, [TOOL])[1]) == "Report: found"  # first match wins: the row for role tool


def test_integration_fake_model_writes_n_lines(ask):
    _, deltas, finish, usage = ask("coder", user("Write the log.\n!long 250"))
    lines = text_of(deltas).splitlines()
    assert finish == "stop" and len(lines) == 250 and lines[0] == "line 1 of 250" and lines[-1] == "line 250 of 250"
    assert len([d for d in deltas if d.get("content")]) > 1 and usage["completion_tokens"] > 250
    assert text_of(ask("coder", user("!long 1"))[1]) == "line 1 of 1\n"
    assert text_of(ask("coder", user("!long"))[1]) == "Echo: !long"


def test_integration_fake_model_round_of_a_swarm_member_picks_the_stage(gateway):
    """One text makes a critic reject in round 1 and approve in round 2 (the loop of acceptance step A5 b):
    a member starts every run without an assistant message, so its round counts the stages."""
    text = "Review the draft.\n!verdict reject\n!then\n!verdict approve"

    async def body(client, ticks, app):
        said = {}
        for round_no in (1, 2, 3):
            agent = MEMBER_AGENT.format(trace=TRACE, round=round_no)
            said[round_no] = content(await chat(client, text=text, **{"User-Agent": agent}))
        said["root"] = content(await chat(client, text=text))
        said["unstaged"] = content(await chat(client, text="!verdict reject", **{"User-Agent": MEMBER_AGENT.format(trace=TRACE, round=2)}))
        return said

    said = gateway(body)
    assert said[1].endswith("VERDICT: reject") and said[2].endswith("VERDICT: approve")
    assert said["root"].endswith("VERDICT: reject"), "without a round the first stage is obeyed"
    assert said[3].endswith("VERDICT: approve") or said[3].endswith("VERDICT: reject"), "past the last stage the text decides"
    assert said["unstaged"].endswith("VERDICT: reject"), "a text without !then is the same in every round"


def test_integration_fake_gateway_records_user_agent_traceparent_and_arrival_time(gateway):
    async def body(client, ticks, app):
        agent = MEMBER_AGENT.format(trace=TRACE, round=1)
        await chat(client, **{"User-Agent": agent, "traceparent": f"00-{TRACE}-00000000000000bb-01"})
        ticks.now += 7.5
        await chat(client)
        return (await client.get("/demo/requests", headers=AUTH)).json()["requests"], agent

    (first, second), agent = gateway(body)
    assert first["user_agent"] == agent and first["traceparent"] == f"00-{TRACE}-00000000000000bb-01"
    assert second["traceparent"] is None
    assert first["ts"] == 1000.0 and second["ts"] == 1007.5 and (first["n"], second["n"]) == (1, 2)


def test_integration_fake_gateway_down_answers_503_or_429_without_a_body_and_only_for_that_model(gateway):
    async def body(client, ticks, app):
        out = {}
        for how in ("error", "429"):
            switched = await client.post("/demo/down", headers=AUTH, json={"model": "coder-fast", "down": True, "how": how})
            assert switched.status_code == 200 and switched.json()["down"] == {"coder-fast": how}
            out[how] = await chat(client, model="coder-fast")
            out[how + "-other"] = await chat(client, model="coder")
        default = await client.post("/demo/down", headers=AUTH, json={"model": "coder-fast", "down": True})
        out["default"] = default.json()["down"]
        await client.post("/demo/down", headers=AUTH, json={"model": "coder-fast", "down": False})
        out["up"] = await chat(client, model="coder-fast")
        out["seen"] = (await client.get("/demo/requests", headers=AUTH)).json()["requests"]
        return out

    out = gateway(body)
    assert out["error"].status_code == 503 and out["error"].content == b""
    assert out["429"].status_code == 429 and out["429"].content == b"" and "retry-after" not in out["429"].headers
    assert out["error-other"].status_code == 200 and out["429-other"].status_code == 200
    assert out["default"] == {"coder-fast": "error"}
    assert out["up"].status_code == 200 and content(out["up"]) == "Echo: hi"
    assert [q["model"] for q in out["seen"]].count("coder-fast") == 3, "a refused request is in the log all the same"


def test_integration_fake_gateway_hang_never_answers_until_the_client_gives_up(gateway):
    async def body(client, ticks, app):
        await client.post("/demo/down", headers=AUTH, json={"model": "coder-fast", "down": True, "how": "hang"})
        request = asyncio.ensure_future(chat(client, model="coder-fast"))
        done, _ = await asyncio.wait({request}, timeout=0.5)
        answered_early = bool(done)
        request.cancel()  # the client gives up
        await asyncio.gather(request, return_exceptions=True)
        other = await chat(client, model="coder")
        seen = (await client.get("/demo/requests", headers=AUTH)).json()["requests"]
        return answered_early, other.status_code, [q["model"] for q in seen]

    answered_early, other, models = gateway(body)
    assert answered_early is False and other == 200 and models == ["coder-fast", "coder"]


def test_integration_fake_gateway_slow_takes_the_delay_on_the_injected_sleep(gateway):
    async def body(client, ticks, app):
        switched = await client.post("/demo/slow", headers=AUTH, json={"model": "coder", "delay_s": 2})
        await chat(client)
        await chat(client, model="coder-fast")
        await chat(client)
        after = list(ticks.slept)
        await client.post("/demo/slow", headers=AUTH, json={"model": "coder", "delay_s": 0})
        await chat(client)
        return switched.json(), after, list(ticks.slept), ticks.now

    switched, after, slept, now = gateway(body)
    assert switched["slow"] == {"coder": 2.0}
    assert after == [2.0, 2.0] and slept == [2.0, 2.0] and now == 1004.0, "only the slowed model waits, and only while it is slowed"


def test_integration_fake_gateway_drop_closes_every_chat_connection_for_that_long(gateway):
    async def body(client, ticks, app):
        switched = await client.post("/demo/drop", headers=AUTH, json={"seconds": 20})
        errors = []
        for _ in range(2):
            try:
                await chat(client)
            except httpx.TransportError as exc:  # what the engine sees: a connection error, not a status
                errors.append(type(exc).__name__)
            ticks.now += 9.0
        other = (await client.get("/v1/model/info", headers=AUTH)).status_code  # only chat connections are dropped
        logged = (await client.get("/demo/requests", headers=AUTH)).json()["requests"]
        ticks.now += 2.5
        answered = await chat(client)
        return switched.json()["drop_s"], errors, other, logged, answered.status_code

    drop_s, errors, other, logged, answered = gateway(body)
    assert drop_s == 20.0 and errors == ["RemoteProtocolError", "RemoteProtocolError"]
    assert other == 200 and logged == [], "a dropped connection never reached the gateway's log"
    assert answered == 200


def test_integration_fake_gateway_switches_need_the_key_and_a_well_formed_body(gateway):
    async def body(client, ticks, app):
        out = []
        for path, good in (("/demo/down", {"model": "coder", "down": True}), ("/demo/slow", {"model": "coder", "delay_s": 1}),
                           ("/demo/drop", {"seconds": 1})):  # fmt: skip
            out.append((await client.post(path, json=good)).status_code)
            out.append((await client.post(path, json=good, headers={"Authorization": "Bearer other"})).status_code)
        for path, bad in (("/demo/down", {"model": "no-such-model", "down": True}), ("/demo/down", {"model": "coder", "down": "yes"}),
                          ("/demo/down", {"model": "coder", "down": True, "how": "slowly"}), ("/demo/slow", {"model": "coder", "delay_s": -1}),
                          ("/demo/slow", {"model": "coder", "delay_s": True}), ("/demo/drop", {"seconds": "long"}),
                          ("/demo/drop", {"seconds": 100000}), ("/demo/drop", [1])):  # fmt: skip
            out.append((await client.post(path, json=bad, headers=AUTH)).status_code)
        return out, (await chat(client)).status_code

    codes, still = gateway(body)
    assert codes == [401] * 6 + [400] * 8 and still == 200, "a refused switch changes nothing"


def test_integration_fake_gateway_protocol_closes_a_chat_connection_while_dropping(gateway):
    """Under uvicorn the drop is made below the app: an app that sends nothing would be answered 500."""
    import uvicorn
    from uvicorn.server import ServerState

    class Wire:
        def __init__(self):
            self.closed = False
            self.written = b""

        def close(self):
            self.closed = True

        def write(self, data):
            self.written += data

        def is_closing(self):
            return self.closed

        def get_extra_info(self, name, default=None):
            return default

        def pause_reading(self):
            pass

        def resume_reading(self):
            pass

    async def body(client, ticks, app):
        config = uvicorn.Config(app, http=gateway.module.dropping_protocol(app), log_level="warning")
        config.load()
        chat_line = b"POST /v1/chat/completions HTTP/1.1\r\nHost: gateway.test\r\nContent-Length: 2\r\n\r\n{}"
        await client.post("/demo/drop", headers=AUTH, json={"seconds": 5})
        outcomes = []
        for data, later in ((chat_line, 0.0), (b"GET /healthz HTTP/1.1\r\nHost: gateway.test\r\n\r\n", 0.0), (chat_line, 6.0)):
            ticks.now += later
            protocol, wire = config.http_protocol_class(config=config, server_state=ServerState(), app_state={}), Wire()
            protocol.connection_made(wire)
            protocol.data_received(data)
            for _ in range(20):
                await asyncio.sleep(0)
                if wire.written:
                    break
            outcomes.append((wire.closed and not wire.written, wire.written[:12]))
            protocol.connection_lost(None)
        return outcomes

    dropped, health, later = gateway(body)
    assert dropped == (True, b""), "a chat connection is closed without a byte"
    assert health[1] == b"HTTP/1.1 200", "another route is served while chat connections are dropped"
    assert later[0] is False and later[1].startswith(b"HTTP/1.1 "), "after the time chat is answered again"
