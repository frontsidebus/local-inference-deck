"""Section 9.1: pacing, retries, the fallback header, the 400 retry, streams that break."""

import asyncio
import json

import httpx
import pytest


def test_the_backoff_schedule(kit):
    from web_harness.engine.gateway import retry_wait

    assert [retry_wait(n, lambda: 0.5) for n in range(1, 7)] == [2, 4, 8, 16, 30, 30]
    assert retry_wait(1, lambda: 0.0) == 1.0 and retry_wait(1, lambda: 1.0) == 3.0  # uniform(0.5, 1.5)
    assert retry_wait(5, lambda: 1.0) == 45.0
    assert retry_wait(3, lambda: 0.5, retry_after=7.0) == 7.0
    assert retry_wait(3, lambda: 0.5, retry_after=60.0) == 60.0
    assert retry_wait(3, lambda: 0.5, retry_after=61.0) == 8.0  # over 60 s: the computed wait stands


def test_429_and_5xx_and_connection_errors_are_retried_before_the_first_chunk(kit):
    script = [kit.fail(429), kit.fail(503), kit.Reply(raises=httpx.ConnectError("refused")), kit.say("Finally.")]
    h = kit.Harness(script, rng=lambda: 0.25)
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert h.result["status"] == "completed" and len(h.gateway.calls) == 4
    assert h.clock.sleeps == [2 * 0.75, 4 * 0.75, 8 * 0.75]
    # The first retry of each kind says so, once per run: the 429 as a rate limit, the 503 as a failure. The
    # connection error is a failure too and adds no third notice.
    run_id = h.one("run.started")["run_id"]
    assert [(n["code"], n["level"], n["run_id"]) for n in h.of("notice")] == [
        ("rate_limited", "info", run_id), ("gateway_retry", "info", run_id)]  # fmt: skip
    assert len(h.of("model.info")) == 1  # once per gateway call that was answered


@pytest.mark.parametrize("failure", [500, 502, 503, "connection"])
def test_a_server_error_is_never_called_a_rate_limit(kit, failure):
    reply = (lambda: kit.Reply(raises=httpx.ConnectError("refused"))) if failure == "connection" else (lambda: kit.fail(failure))
    h = kit.Harness([reply() for _ in range(10)])
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert len(h.gateway.calls) == 6 and h.result["status"] == "failed"
    notice = h.one("notice")  # five retries, one notice
    assert notice["code"] == "gateway_retry" and "rate limit" not in notice["message"]
    assert "error" in notice["message"] and "retried" in notice["message"]


def test_a_429_is_the_only_thing_called_a_rate_limit(kit):
    h = kit.Harness([kit.fail(429), kit.fail(429), kit.say("ok")])
    h.run()
    notice = h.one("notice")
    assert notice["code"] == "rate_limited" and "rate limiting" in notice["message"]


def test_retry_after_replaces_the_computed_wait(kit):
    script = [kit.fail(429, {"Retry-After": "7"}), kit.fail(429, {"Retry-After": "600"}),
              kit.fail(500, {"Retry-After": "soon"}), kit.say("ok")]  # fmt: skip
    h = kit.Harness(script)
    h.run()
    assert h.clock.sleeps == [7.0, 4.0, 8.0]


def test_the_attempt_cap(kit):
    h = kit.Harness([kit.fail(429) for _ in range(10)])
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert len(h.gateway.calls) == 6 and h.clock.sleeps == [2, 4, 8, 16, 30]
    assert h.result["status"] == "failed"
    assert h.result["reason"] == "gateway error: the gateway did not answer after 6 attempts: HTTP 429"
    closing = h.of("message.completed")[-1]
    assert closing["synthetic"] is True and closing["replay"] is True
    assert closing["text"] == f"[the turn ended before an answer: {h.result['reason']}]"
    assert h.of("model.info") == []


def test_other_client_errors_are_not_retried(kit):
    for status in (401, 403, 404, 422):
        h = kit.Harness([kit.fail(status), kit.say("never")])
        h.run()
        assert len(h.gateway.calls) == 1 and h.clock.sleeps == []
        assert h.result["reason"] == f"gateway error: the gateway answered HTTP {status}"


def test_a_retry_never_passes_the_wall_clock_limit(kit):
    h = kit.Harness([kit.fail(429) for _ in range(10)], limits={"LIMIT_TURN_WALL_S": 20})
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert h.clock.sleeps == [2, 4, 8]  # the next wait of 16 s would end after second 20
    hit = h.one("limit.hit")
    assert (hit["limit"], hit["scope"], hit["max"]) == ("wall", "turn", 20)
    assert h.result["status"] == "limit"


def test_the_token_bucket(kit):
    from web_harness.engine.gateway import TokenBucket, WallExceeded

    clock = kit.Clock()
    bucket = TokenBucket(per_min=50, burst=10, clock=clock, sleep=clock.sleep)

    async def go():
        for _ in range(10):
            await bucket.take()
        assert clock.sleeps == []  # the burst
        await bucket.take()
        assert clock.sleeps == [pytest.approx(1.2)]  # 50 a minute: one token every 1.2 s
        clock.now += 6.0  # five tokens' worth of quiet
        for _ in range(5):
            await bucket.take()
        assert len(clock.sleeps) == 1
        await bucket.take()
        assert len(clock.sleeps) == 2
        clock.now += 3600
        for _ in range(10):  # never more than the burst, however long the quiet
            await bucket.take()
        assert len(clock.sleeps) == 2
        with pytest.raises(WallExceeded):
            await bucket.take(deadline=clock.now + 0.5)

    asyncio.run(go())


def test_gateway_calls_are_paced_by_the_bucket(kit):
    tools = {"a__t": (kit.spec("a__t", "a"), kit.result("r"))}
    script = [kit.say(calls=[(f"c{i}", "a__t", "{}")]) for i in range(11)] + [kit.say("Done.")]
    h = kit.Harness(script, toolbox=kit.FakeToolbox(tools), limits={"LIMIT_STEPS": 30})
    h.run()
    assert len(h.gateway.calls) == 12 and h.clock.sleeps == [pytest.approx(1.2), pytest.approx(1.2)]


def test_at_most_three_gateway_calls_at_once(kit):
    gate = asyncio.Event

    async def go():
        release = gate()
        script = lambda body, request: kit.say("Done.", gate=(1, release))  # noqa: E731
        h = kit.Harness(script)
        engines = [h.engine.run_turn(kit.request(turn_id=f"t_{i:016x}"), _collect([]), kit.Control()) for i in range(6)]
        tasks = [asyncio.ensure_future(e) for e in engines]
        for _ in range(50):
            await asyncio.sleep(0)
        assert h.gateway.active == 3 and len(h.gateway.calls) == 3
        release.set()
        results = await asyncio.gather(*tasks)
        await h.engine.aclose()
        assert h.gateway.peak == 3 and [r["status"] for r in results] == ["completed"] * 6

    def _collect(sink):
        async def emit(event):
            sink.append(event)

        return emit

    asyncio.run(go())


def test_the_fallback_header(kit):
    tools = {"a__t": (kit.spec("a__t", "a"), kit.result("r"))}
    thinking = [kit.delta_chunk({"reasoning_content": "Hm.", "thinking_blocks": [{"type": "thinking", "thinking": "Hm.",
                                                                                 "signature": "sig-1"}]}),
                kit.delta_chunk({"tool_calls": [{"index": 0, "id": "toolu_1", "type": "function",
                                                 "function": {"name": "a__t", "arguments": "{}"}}]}, finish="tool_calls"),
                kit.usage_chunk(kit.usage_obj(1000, 100))]  # fmt: skip
    breaker = {"x-spark-frontier-fallback": kit.FABLE}
    script = [kit.Reply(chunks=thinking),
              kit.say(calls=[("call_2", "a__t", "{}")], reasoning="Local thoughts.", headers=breaker,
                      usage=kit.usage_obj(900, 50, cost=0.5)),
              kit.say("From the local model.", headers=breaker, usage=kit.usage_obj(950, 20))]  # fmt: skip
    h = kit.Harness(script, toolbox=kit.FakeToolbox(tools))
    events = h.run(model=kit.FABLE)
    kit.well_formed(events, h.contracts)
    infos = h.of("model.info")
    assert [(i["requested"], i["answered"], i["fallback"]) for i in infos] == \
        [(kit.FABLE, kit.FABLE, False), (kit.FABLE, "coder", True), (kit.FABLE, "coder", True)]
    first, second, third = h.of("message.completed")[1:]
    assert (first["model"], first["fallback_from"]) == (kit.FABLE, None)
    assert first["cost_usd"] == pytest.approx(1000 * 8e-6 + 100 * 40e-6)
    assert (second["model"], second["fallback_from"], second["cost_usd"]) == ("coder", kit.FABLE, 0.0)
    assert (third["model"], third["fallback_from"], third["cost_usd"]) == ("coder", kit.FABLE, 0.0)
    notice = h.one("notice")
    assert notice["code"] == "frontier_fallback" and "coder" in notice["message"]
    run = h.one("run.completed")
    assert run["model_answered"] == "coder" and run["fallback"] is True
    assert h.result["fallback"] is True and h.result["cost_usd"] == first["cost_usd"]
    # The engine learns of the fallback from the response headers: the first rerouted call still carries the
    # thinking fields, the next one does not; the local model's own reasoning stays.
    bodies = h.gateway.bodies()
    assert "thinking_blocks" in bodies[1]["messages"][2] and "reasoning_content" in bodies[1]["messages"][2]
    frontier_message, _, local_message, _ = bodies[2]["messages"][2:]
    assert set(frontier_message) == {"role", "content", "tool_calls"}
    assert local_message["reasoning_content"] == "Local thoughts."
    assert all(b["model"] == kit.FABLE for b in bodies)  # the engine never reroutes by itself


def test_a_400_is_retried_once_without_the_thinking_fields(kit):
    tools = {"a__t": (kit.spec("a__t", "a"), kit.result("r"))}
    script = [kit.say(calls=[("c1", "a__t", "{}")], reasoning="Thoughts."), kit.fail(400), kit.say(calls=[("c2", "a__t", "{}")],
                                                                                                reasoning="More."),
              kit.say("Done.")]  # fmt: skip
    h = kit.Harness(script, toolbox=kit.FakeToolbox(tools))
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert h.result["status"] == "completed" and len(h.gateway.calls) == 4
    refused, repeated, later = (b["messages"] for b in h.gateway.bodies()[1:])
    assert "reasoning_content" in refused[2]
    assert "reasoning_content" not in repeated[2] and repeated[2]["tool_calls"] == refused[2]["tool_calls"]
    assert all("reasoning_content" not in m for m in later)  # and it stays off for the rest of the run
    notice = h.one("notice")
    assert notice["code"] == "thinking_dropped"
    assert h.clock.sleeps == [] and len(h.of("step.started")) == 3


def test_a_400_without_thinking_fields_or_a_second_400_fails_the_turn(kit):
    h = kit.Harness([kit.fail(400), kit.say("never")])
    h.run()
    assert len(h.gateway.calls) == 1 and h.result["status"] == "failed"
    assert h.result["reason"] == "gateway error: the gateway refused the request (HTTP 400)"

    tools = {"a__t": (kit.spec("a__t", "a"), kit.result("r"))}
    h = kit.Harness([kit.say(calls=[("c1", "a__t", "{}")], reasoning="Thoughts."), kit.fail(400), kit.fail(400),
                     kit.say("never")], toolbox=kit.FakeToolbox(tools))  # fmt: skip
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert len(h.gateway.calls) == 3 and h.result["status"] == "failed"


def test_a_stream_that_breaks_after_the_first_chunk_is_not_retried(kit):
    h = kit.Harness([kit.say("This sentence will never be finished.", break_after=3, piece=8), kit.say("never")])
    events = h.run()
    kit.well_formed(events, h.contracts)
    assert len(h.gateway.calls) == 1 and h.clock.sleeps == []
    assert h.result == {"status": "failed", "reason": "gateway error: the stream from the gateway broke",
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0},
                        "cost_usd": 0.0, "cost_known": True, "fallback": False, "taint": []}  # fmt: skip
    partial, closing = h.of("message.completed")[1:]
    assert partial["text"] == "This sentence wil" [:16] and partial["replay"] is False and partial["synthetic"] is False
    assert closing["synthetic"] is True and closing["replay"] is True
    assert h.types()[-3:] == ["message.completed", "run.completed", "turn.completed"]


def test_a_stream_that_breaks_before_the_first_chunk_is_retried(kit):
    h = kit.Harness([kit.say("lost", break_after=0), kit.say("Second try.")])
    h.run()
    assert h.result["status"] == "completed" and h.clock.sleeps == [2.0]
    assert h.of("message.completed")[-1]["text"] == "Second try."


def test_a_stream_that_ends_without_a_finish_is_a_failure(kit):
    cut = kit.chunks_for("Half an ans", usage=False)[:-1]  # no finish_reason, no [DONE]
    h = kit.Harness([kit.Reply(chunks=cut, done=False)])
    h.run()
    assert h.result["status"] == "failed" and h.of("message.completed")[1]["text"] == "Half an ans"


def test_an_error_inside_the_stream_fails_the_turn(kit):
    chunks = [kit.delta_chunk({"content": "Sta"}), {"error": {"message": "upstream said something private"}}]
    h = kit.Harness([kit.Reply(chunks=chunks)])
    events = h.run()
    assert h.result["reason"] == "gateway error: the gateway reported an error inside the stream"
    assert "private" not in json.dumps(events)


def test_a_frontier_stream_that_breaks_has_an_estimated_cost_that_is_marked_unknown(kit):
    h = kit.Harness([kit.say("x" * 300, break_after=20, piece=10)])
    h.run(model=kit.FABLE)
    partial = h.of("message.completed")[1]
    assert partial["cost_usd"] is None and partial["replay"] is False
    assert h.result["cost_known"] is False and 0 < h.result["cost_usd"] < 0.01
    assert h.one("turn.completed")["cost_known"] is False
