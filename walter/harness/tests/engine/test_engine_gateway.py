"""Section 9.1: pacing, retries, the fallback header, the 400 retry, streams that break."""

import asyncio
import contextlib
import json
import re

import httpx
import pytest


def test_the_backoff_schedule(kit):
    from web_harness.engine.gateway import retry_wait

    assert [retry_wait(n, lambda: 0.5) for n in range(1, 7)] == [2, 4, 8, 16, 30, 30]
    assert retry_wait(1, lambda: 0.0) == 1.0 and retry_wait(1, lambda: 1.0) == 3.0  # uniform(0.5, 1.5)
    assert retry_wait(5, lambda: 1.0) == 45.0
    assert retry_wait(3, lambda: 0.5, retry_after=7.0) == 7.0
    assert retry_wait(3, lambda: 0.5, retry_after=60.0) == 60.0
    assert retry_wait(3, lambda: 0.5, retry_after=61.0) == 60.0  # v2: over 60 s it is capped, not discarded
    assert retry_wait(3, lambda: 0.5, retry_after=-1.0) == 8.0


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
    assert h.clock.sleeps == [7.0, 60.0, 8.0]  # v2: a Retry-After above 60 s is capped at 60 s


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


# --- version 2: the scheduler, the breaker, the first-byte bound, the deadline and the retry table -------------
# Helpers of this file only (the directory's conftest belongs to another module): a gateway of its own over a
# scripted transport, with the breaker and the scheduler of the shipped index.
TURN, RUN = "t_00000000000000aa", "r_00000000000000bb"
TRACE = "0123456789abcdef0123456789abcdef"
HANG = "hang"  # a request that is never answered


class Wire:
    """`script`: what each chat request gets, in order: an HTTP status, an exception, HANG, "ok" or a
    callable(request) returning one of these. The last entry repeats."""

    def __init__(self, kit, script, *, health=True, clock=None, **gateway_kw):
        from web_harness.engine import gateway, health as health_module, model_index, scheduler

        self.kit, self.module = kit, gateway
        self.clock = clock or kit.Clock()
        self.index = model_index.load(kit.INDEX_FILE)
        self.script = list(script)
        self.requests: list[httpx.Request] = []
        sleep = getattr(self.clock, "sleep", asyncio.sleep)
        self.health = health_module.ModelHealth(self.index, self.clock, sleep=sleep) if health else None
        self.scheduler = scheduler.Scheduler(self.index, clock=self.clock) if health else None
        self.gateway = gateway.Gateway(kit.GATEWAY_URL, kit.GATEWAY_KEY, scheduler=self.scheduler, health=self.health,
                                       transport=httpx.MockTransport(self.handle), clock=self.clock,
                                       sleep=sleep, rng=lambda: 0.5, **gateway_kw)  # fmt: skip
        self.health, self.scheduler = self.gateway.health, self.gateway.scheduler
        self.items: list[tuple] = []

    async def handle(self, request):
        self.requests.append(request)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if callable(step):
            step = step(request)
        if step == HANG:
            await asyncio.Event().wait()
        if isinstance(step, Exception):
            raise step
        if isinstance(step, httpx.Response):
            return step
        if step == "ok":
            return self.answer("Fine.")
        status, headers = step if isinstance(step, tuple) else (step, {})
        return httpx.Response(status, headers=headers, json={"error": {"message": "scripted"}})

    def answer(self, text, headers=None):
        body = "".join(f"data: {json.dumps(c)}\n\n" for c in self.kit.chunks_for(text)) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream", **(headers or {})}, content=body.encode())

    async def call(self, model="coder", **kw):
        """One stream, read to its end. Returns its items; the exception of a failed call passes through."""
        kw.setdefault("turn_id", TURN)
        kw.setdefault("user_agent", "test-agent")
        self.items = []
        async with contextlib.aclosing(self.gateway.stream({"model": model, "messages": []}, model=model, **kw)) as source:
            async for item in source:
                self.items.append(item)
        return self.items

    def run(self, model="coder", **kw):
        async def go():
            try:
                return await self.call(model, **kw)
            finally:
                await self.gateway.aclose()

        return asyncio.run(go())

    def retries(self):
        return [(data["attempt"], data["kind"], data["wait_s"]) for kind, data in self.items if kind == "retry"]

    def state(self, model="coder"):
        return self.health.snapshot(model)["state"]

    def idle(self):
        """No slot is held and no trial is claimed."""
        return self.scheduler.snapshot()["gateway"]["in_flight"] == 0


def refused():
    return httpx.ConnectError("refused")


def test_version_1_call_still_works_with_the_defaults(kit):
    from web_harness.engine.gateway import Gateway
    from web_harness.engine.health import ModelHealth
    from web_harness.engine.scheduler import Scheduler

    async def go():
        fake = kit.FakeGateway([kit.fail(503), kit.say("Fine.")])
        clock = kit.Clock()
        # the constructor and the call of version 1's build_engine and loop.py, word for word
        gateway = Gateway(kit.GATEWAY_URL, kit.GATEWAY_KEY, transport=fake.transport, clock=clock, sleep=clock.sleep,
                          rng=lambda: 0.5, parallel=3, per_min=50, retries=6)  # fmt: skip
        items = [item async for item in gateway.stream({"model": "coder-fast", "messages": []}, user_agent="agent/1",
                                                        deadline=clock.now + 900)]  # fmt: skip
        await gateway.aclose()
        return gateway, fake, items, clock

    gateway, fake, items, clock = asyncio.run(go())
    kinds = [kind for kind, _ in items]
    assert kinds[:2] == ["retry", "headers"] and set(kinds[2:]) == {"chunk"}
    # the retry item keeps its version 1 keys and gains the three of version 2
    assert items[0][1] == {"attempt": 1, "wait": 2.0, "why": "HTTP 503", "status": 503, "wait_s": 2.0,
                           "kind": "http_unavailable"}  # fmt: skip
    assert items[1][1] == {"fallback": False, "queue_ms": 0, "attempts": 2}
    assert clock.sleeps == [2.0] and len(fake.calls) == 2
    assert fake.calls[0]["headers"]["user-agent"] == "agent/1"
    # without a scheduler: one that has only the process limit; without a health: one that never opens
    assert isinstance(gateway.scheduler, Scheduler) and gateway.scheduler.total == 3
    assert gateway.scheduler.slots("coder") == 3 and gateway.scheduler.snapshot()["gateway"]["in_flight"] == 0
    assert isinstance(gateway.health, ModelHealth) and gateway.health.snapshot("coder-fast")["state"] == "up"
    # the documented defaults of the constructor
    plain = Gateway(kit.GATEWAY_URL, kit.GATEWAY_KEY)
    assert (plain._retries, plain._retries_failover, plain.scheduler.total) == (6, 2, 3)
    asyncio.run(plain.aclose())


def test_the_headers_item_and_the_slot(kit):
    w = Wire(kit, ["ok"])
    items = w.run("coder", role="worker")
    assert items[0] == ("headers", {"fallback": False, "queue_ms": 0, "attempts": 1})
    assert [k for k, _ in items[1:]] == ["chunk"] * (len(items) - 1) and w.idle()
    assert w.state() == "up" and w.health.unreachable is False
    assert len(w.requests) == 1 and json.loads(w.requests[0].content)["model"] == "coder"


def test_a_call_waits_for_a_slot_of_its_model_and_says_how_long(kit):
    async def go():
        w = Wire(kit, ["ok"])
        waits = []

        async def on_wait(position):
            waits.append(position)

        async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="worker", deadline=None):
            task = asyncio.ensure_future(w.call("coder", role="root", on_wait=on_wait, deadline=w.clock.now + 900))
            for _ in range(20):
                await asyncio.sleep(0)
            assert w.requests == []  # coder serves one slot: nothing is sent yet
            w.clock.now += 0.3
            w.scheduler.tick()
            for _ in range(20):
                await asyncio.sleep(0)
            assert waits == [1]  # the loop makes run.waiting (model_slot) of it
            w.clock.now += 1.2
        items = await asyncio.wait_for(task, 2)
        await w.gateway.aclose()
        assert items[0] == ("headers", {"fallback": False, "queue_ms": 1500, "attempts": 1}) and waits == [1]
        assert w.idle()

    asyncio.run(go())


def test_the_bucket_token_is_taken_once_the_slot_is_granted_and_counts_as_queue_time(kit):
    w = Wire(kit, ["ok"])

    async def go():
        for _ in range(11):
            await w.call("coder")
        await w.gateway.aclose()

    asyncio.run(go())
    assert w.clock.sleeps == [pytest.approx(1.2)]  # the burst of ten, then 50 a minute
    assert w.items[0][1]["queue_ms"] == 1200


def test_wall_limit_ends_a_run_that_waits_for_a_slot_of_the_gateway(kit):
    async def go():
        w = Wire(kit, ["ok"])
        async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="worker", deadline=None):
            task = asyncio.ensure_future(w.call("coder", deadline=w.clock.now + 30))
            for _ in range(20):
                await asyncio.sleep(0)
            w.clock.now += 31
            w.scheduler.tick()
            with pytest.raises(w.module.WallExceeded):
                await asyncio.wait_for(task, 2)
        await w.gateway.aclose()
        assert w.requests == [] and w.idle()

    asyncio.run(go())


def test_wall_limit_ends_a_stream_that_never_idles(kit):
    clock = kit.Clock()

    class Endless(httpx.AsyncByteStream):
        sent = 0

        async def __aiter__(self):
            while True:  # a chunk every ten seconds, for ever: the idle time-out never fires
                clock.now += 10
                Endless.sent += 1
                yield f"data: {json.dumps(kit.delta_chunk({'content': 'more '}))}\n\n".encode()
                await asyncio.sleep(0)

    w = Wire(kit, [lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Endless())],
             clock=clock)  # fmt: skip
    with pytest.raises(w.module.WallExceeded):
        w.run("coder", deadline=clock.now + 35)
    chunks = [item for item in w.items if item[0] == "chunk"]
    assert len(chunks) == 4 and Endless.sent <= 5  # the fourth passed the deadline: nothing is read after it
    assert w.idle() and w.state() == "up" and w.clock.sleeps == []
    # and a deadline that has passed before the request sends nothing
    w = Wire(kit, ["ok"])
    with pytest.raises(w.module.WallExceeded):
        w.run("coder", deadline=w.clock.now)
    assert w.requests == [] and w.idle()


def test_wall_limit_ends_a_stream_that_hangs_in_real_time(kit):
    import time

    async def go():
        w = Wire(kit, [HANG], health=False, clock=time.monotonic)
        started = time.monotonic()
        with pytest.raises(w.module.WallExceeded):
            await w.call("coder", deadline=started + 0.15)
        await w.gateway.aclose()
        assert 0.1 < time.monotonic() - started < 2.0 and w.idle()

    asyncio.run(go())


def test_retry_after_is_capped_at_sixty_seconds(kit):
    w = Wire(kit, [(429, {"Retry-After": "600"}), (429, {"Retry-After": "7"}), (503, {"Retry-After": "soon"}), "ok"])
    w.run("coder")
    # version 1 discarded a value above 60 s and retried earlier than the gateway asked
    assert w.retries() == [(1, "http_429", 60.0), (2, "http_429", 7.0), (3, "http_unavailable", 8.0)]
    assert w.clock.sleeps == [60.0, 7.0, 8.0]


# --- the retry table of 9.1, row by row -----------------------------------------------------------------------
@pytest.mark.parametrize("may_fail_over", [True, False])
def test_row_connection_error_keeps_the_full_ladder_and_marks_no_model(kit, may_fail_over):
    # every model is behind the same gateway: another model would fail the same way
    w = Wire(kit, [refused()])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder-fast", may_fail_over=may_fail_over)
    assert len(w.requests) == 6 and w.clock.sleeps == [2, 4, 8, 16, 30]
    assert [kind for _, kind, _ in w.retries()] == ["connect"] * 5
    assert caught.value.message == "the gateway did not answer after 6 attempts: connection error (ConnectError)"
    assert caught.value.kind == "connect" and not isinstance(caught.value, w.module.ModelDown)
    assert w.state("coder-fast") == "up" and w.health.snapshot("coder-fast")["failures"] == 0
    assert w.health.unreachable is True and w.idle()  # its own flag, until the next response of any kind


def test_coder_rides_out_a_gateway_restart(kit):
    w = Wire(kit, [refused(), httpx.ConnectTimeout("slow"), refused(), refused(), "ok"])
    items = w.run("coder", may_fail_over=False)
    assert sum(w.clock.sleeps) == 30 and items[4][0] == "headers" and items[4][1]["attempts"] == 5
    assert w.state() == "up" and w.health.unreachable is False


@pytest.mark.parametrize("status", [502, 503, 504])
def test_row_unavailable_with_another_model_two_attempts_then_failover(kit, status):
    w = Wire(kit, [status])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=True)  # coder is not intermittent: its breaker opens on the second failure
    assert len(w.requests) == 2 and w.clock.sleeps == [2.0]  # GATEWAY_RETRIES_FAILOVER
    assert (caught.value.kind, caught.value.status) == ("http_unavailable", status)
    assert caught.value.message == f"the gateway did not answer after 2 attempts: HTTP {status}"
    assert w.state() == "down" and w.idle()


def test_the_question_is_asked_when_the_attempt_has_failed_not_when_the_call_began(kit):
    """`may_fail_over` as a callable: the run could move when its call began and cannot when coder's
    breaker opens. It is then a run with nowhere to go: the wait for the trial, and the full ladder."""
    w = Wire(kit, [503, 503, "ok"])
    asked = []

    def can_move():
        asked.append(len(w.requests))
        return len(w.requests) < 2  # the other model went down while the second attempt was under way

    items = w.run("coder", may_fail_over=can_move)
    assert len(w.requests) == 3 and w.retries() == [(1, "http_unavailable", 2.0), (2, "breaker_open", 30.0)]
    assert [data["attempts"] for kind, data in items if kind == "headers"] == [3] and w.state() == "up"
    assert asked[0] == 0 and 2 in asked

    w = Wire(kit, [503])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=lambda: False)
    assert len(w.requests) == 6 and caught.value.cut_short is False  # the ladder ran out: nothing was cut short
    w = Wire(kit, [503])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=lambda: True)
    assert len(w.requests) == 2 and caught.value.cut_short is True
    with pytest.raises(w.module.ModelDown) as caught:
        w.run("coder", may_fail_over=True)  # the breaker is open now
    assert len(w.requests) == 2 and caught.value.cut_short is True


def test_row_unavailable_fails_over_at_once_when_the_failure_opened_the_breaker(kit):
    w = Wire(kit, [503])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder-fast", may_fail_over=True)  # always so for an intermittent model
    assert len(w.requests) == 1 and w.clock.sleeps == [] and w.retries() == []
    assert caught.value.message == "the gateway did not answer after 1 attempt: HTTP 503"
    assert w.state("coder-fast") == "down" and w.health.snapshot("coder-fast")["last_error"] == "http_unavailable"


def test_run_without_another_model_keeps_the_full_ladder(kit):
    # 503 for a model that never opens its breaker by itself here (the version 1 defaults): six attempts, the
    # waits of version 1, about a minute
    w = Wire(kit, [503], health=False)
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=False)
    assert len(w.requests) == 6 and w.clock.sleeps == [2, 4, 8, 16, 30]
    assert caught.value.message == "the gateway did not answer after 6 attempts: HTTP 503"
    # with the breaker: still six attempts and never a ModelDown; once the breaker is open, the wait for its
    # trial stands in for the ladder's wait
    w = Wire(kit, [503])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=False)
    assert len(w.requests) == 6 and not isinstance(caught.value, w.module.ModelDown)
    assert w.clock.sleeps == [2.0, 30, 60, 120, 240]
    assert w.retries() == [(1, "http_unavailable", 2.0), (2, "breaker_open", 30.0), (3, "breaker_open", 60.0),
                           (4, "breaker_open", 120.0), (5, "breaker_open", 240.0)]  # fmt: skip
    assert w.idle()
    # and it answers as soon as the model does
    w = Wire(kit, [503, 503, 503, "ok"])
    items = w.run("coder", may_fail_over=False)
    assert [k for k, _ in items[:4]] == ["retry", "retry", "retry", "headers"] and items[3][1]["attempts"] == 4
    assert w.state() == "up"


@pytest.mark.parametrize("may_fail_over, requests", [(True, 2), (False, 6)])
def test_row_500_counts_like_a_502_and_marks_the_model_only_by_the_two_turn_rule(kit, may_fail_over, requests):
    w = Wire(kit, [500])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder-fast", may_fail_over=may_fail_over)
    assert len(w.requests) == requests and caught.value.kind == "http_500" and caught.value.status == 500
    assert w.clock.sleeps == [2, 4, 8, 16, 30][: requests - 1]
    # one turn's 500s say nothing about the model, however many: not even for an intermittent one
    assert w.state("coder-fast") == "up" and w.health.snapshot("coder-fast")["failures"] == 0


def test_two_turns_500s_open_the_breaker_and_then_the_run_moves_at_once(kit):
    async def go():
        w = Wire(kit, [500])
        with pytest.raises(w.module.GatewayError):
            await w.call("coder-fast", may_fail_over=True, turn_id="t_00000000000000a1")
        assert len(w.requests) == 2 and w.state("coder-fast") == "up"
        with pytest.raises(w.module.GatewayError):
            await w.call("coder-fast", may_fail_over=True, turn_id="t_00000000000000a2")
        assert len(w.requests) == 3 and w.state("coder-fast") == "down"  # another turn got one too: at once
        await w.gateway.aclose()

    asyncio.run(go())


def test_first_byte_timeout_is_not_retried_on_the_same_model(kit):
    w = Wire(kit, [HANG])
    start = w.clock.now
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=True)  # the run has another model, so the bound applies
    assert len(w.requests) == 1 and w.retries() == []
    assert w.clock.sleeps == [45] and w.clock.now == start + 45  # FIRST_BYTE_TIMEOUT_S of the injected clock, not 120 s
    assert caught.value.kind == "first_byte_timeout" and not isinstance(caught.value, w.module.ModelDown)
    assert caught.value.message == "the gateway did not answer after 1 attempt: no answer within 45 s"
    assert w.health.snapshot("coder")["failures"] == 1 and w.health.snapshot("coder")["last_error"] == "first_byte_timeout"
    assert w.idle()
    # the caller's bound (a model's first_byte_s of the index) replaces the default
    w = Wire(kit, [HANG])
    with pytest.raises(w.module.GatewayError):
        w.run("coder", may_fail_over=True, first_byte_s=5)
    assert w.clock.sleeps == [5]
    # an intermittent model: its breaker is open after that one attempt
    w = Wire(kit, [HANG])
    with pytest.raises(w.module.GatewayError):
        w.run("coder-fast", may_fail_over=True)
    assert len(w.requests) == 1 and w.state("coder-fast") == "down"


def test_row_first_byte_without_another_model(kit):
    # neither another model nor intermittent: no first-byte bound at all; the idle time-out is its only bound
    # (a frontier model that thinks for a minute before its first chunk is not cut off for it)
    async def go():
        w = Wire(kit, [HANG])
        task = asyncio.ensure_future(w.call(FABLE, may_fail_over=False))
        await asyncio.sleep(0.12)  # well past the grace after which a bounded call starts its timer
        assert not task.done() and w.clock.sleeps == [] and len(w.requests) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await w.gateway.aclose()
        assert w.idle() and w.state(FABLE) == "up"

    asyncio.run(go())
    # an intermittent model has the bound on every call; a run that cannot move tries again, once per trial
    w = Wire(kit, [HANG, HANG, "ok"])
    items = w.run("coder-fast", may_fail_over=False)
    assert len(w.requests) == 3 and w.clock.sleeps == [45, 30, 45, 60]
    assert w.retries() == [(1, "breaker_open", 30.0), (2, "breaker_open", 60.0)]
    assert items[2] == ("headers", {"fallback": False, "queue_ms": 0, "attempts": 3}) and w.state("coder-fast") == "up"


def test_an_answer_that_is_already_there_never_starts_the_first_byte_timer(kit):
    w = Wire(kit, ["ok"])
    items = w.run("coder-fast", may_fail_over=True)  # the injected sleep returns at once; the answer still wins
    assert items[0][0] == "headers" and w.clock.sleeps == []


def test_idle_timeout_is_not_retried_when_the_run_can_move(kit):
    w = Wire(kit, [httpx.ReadTimeout("120 s without a chunk")])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=True)
    assert len(w.requests) == 1 and w.clock.sleeps == []
    assert caught.value.kind == "idle_timeout"
    assert caught.value.message == "the gateway did not answer after 1 attempt: no data for 120 s"
    assert w.health.snapshot("coder")["failures"] == 1 and w.health.unreachable is False  # the model's, not the gateway's


def test_row_idle_timeout_without_another_model_is_retried_as_in_version_1(kit):
    w = Wire(kit, [httpx.ReadTimeout("idle"), "ok"], health=False)
    items = w.run("coder", may_fail_over=False)
    assert len(w.requests) == 2 and w.clock.sleeps == [2.0] and w.retries() == [(1, "idle_timeout", 2.0)]
    assert items[1][0] == "headers"
    # with the breaker it is a failure of the model like a 503
    w = Wire(kit, [httpx.ReadTimeout("idle")])
    with pytest.raises(w.module.GatewayError):
        w.run("coder", may_fail_over=False)
    assert len(w.requests) == 6 and w.state() == "down"


@pytest.mark.parametrize("may_fail_over", [True, False])
def test_row_429_is_pacing_not_health(kit, may_fail_over):
    w = Wire(kit, [429])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=may_fail_over)
    assert len(w.requests) == 6 and w.clock.sleeps == [2, 4, 8, 16, 30]  # the full ladder
    assert caught.value.message == "the gateway did not answer after 6 attempts: HTTP 429"
    assert w.state() == "up" and w.health.snapshot("coder")["failures"] == 0
    # an intermittent model whose 429s carry Retry-After is paced as well
    w = Wire(kit, [(429, {"Retry-After": "3"})])
    with pytest.raises(w.module.GatewayError):
        w.run("coder-fast", may_fail_over=may_fail_over)
    assert len(w.requests) == 6 and w.clock.sleeps == [3, 3, 3, 3, 3] and w.state("coder-fast") == "up"


def test_row_429_the_second_in_a_row_without_retry_after_fails_an_intermittent_model_over(kit):
    # a gateway cool-down for a dead deployment answers so
    w = Wire(kit, [429])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder-fast", may_fail_over=True)
    assert len(w.requests) == 2 and w.clock.sleeps == [2.0]
    assert caught.value.kind == "http_429" and w.state("coder-fast") == "down"
    # a Retry-After in between breaks the row
    w = Wire(kit, [429, (429, {"Retry-After": "1"}), 429, "ok"])
    w.run("coder-fast", may_fail_over=True)
    assert len(w.requests) == 4 and w.state("coder-fast") == "up"
    # a run that cannot move waits for the trial instead
    w = Wire(kit, [429, 429, "ok"])
    items = w.run("coder-fast", may_fail_over=False)
    assert w.retries() == [(1, "http_429", 2.0), (2, "breaker_open", 30.0)] and items[2][1]["attempts"] == 3


def test_model_down_without_a_request(kit):
    w = Wire(kit, ["ok"])
    w.health.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
    with pytest.raises(w.module.ModelDown) as caught:
        w.run("coder-fast", may_fail_over=True)
    # the breaker is open: failover at once, at no cost
    assert w.requests == [] and w.items == [] and w.clock.sleeps == []
    assert (caught.value.why, caught.value.retry_in_s, caught.value.model) == ("breaker_open", 30, "coder-fast")
    assert isinstance(caught.value, w.module.GatewayError) and caught.value.message == "coder-fast is not answering"
    assert w.idle()

    async def held():
        w = Wire(kit, ["ok"])
        w.health.hold("coder", "down")
        for may_fail_over in (True, False):  # a `down` hold has no trial to wait for
            with pytest.raises(w.module.ModelDown) as caught:
                await w.call("coder", may_fail_over=may_fail_over)
            assert (caught.value.why, caught.value.retry_in_s) == ("held", None)
            assert caught.value.message == "coder is switched off by an admin"
        assert w.requests == [] and w.items == []
        # while somebody's trial is in flight, a run that can move does not queue behind it
        w.health.hold("coder", None)
        w.health.record("coder-fast", ok=False, kind="idle_timeout", turn_id="t_00000000000000a1")
        w.clock.now += 30
        assert w.health.admit("coder-fast", turn_id="t_00000000000000a1") is None
        with pytest.raises(w.module.ModelDown) as caught:
            await w.call("coder-fast", may_fail_over=True)
        assert caught.value.why == "half_open_busy" and w.requests == []
        await w.gateway.aclose()

    asyncio.run(held())


def test_open_breaker_makes_a_run_without_another_model_wait_not_fail(kit):
    w = Wire(kit, ["ok"])
    w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
    w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
    w.clock.now += 9
    assert w.state() == "down"
    items = w.run("coder", may_fail_over=False, deadline=w.clock.now + 900)
    # run.waiting (retry) with the time until the trial; then the call is sent, and it is the trial
    assert items[0] == ("retry", {"wait_s": 21.0, "attempt": 0, "kind": "breaker_open", "wait": 21.0,
                                  "why": "coder is not answering", "status": None})  # fmt: skip
    assert items[1] == ("headers", {"fallback": False, "queue_ms": 0, "attempts": 1})
    assert w.clock.sleeps == [21.0] and len(w.requests) == 1 and w.state() == "up" and w.idle()
    # bounded by the run's deadline
    w = Wire(kit, ["ok"])
    w.health.record("coder-fast", ok=False, kind="idle_timeout", turn_id="t_00000000000000a1")
    with pytest.raises(w.module.WallExceeded):
        w.run("coder-fast", may_fail_over=False, deadline=w.clock.now + 20)
    assert w.requests == [] and w.clock.sleeps == []
    # a `probe` hold: the call waits for the next probe, is it, and its answer releases the hold
    w = Wire(kit, ["ok"])
    w.health.hold("coder-fast", "probe")
    items = w.run("coder-fast", may_fail_over=False)
    assert items[0][1]["kind"] == "held" and items[0][1]["wait_s"] == 300 and items[1][0] == "headers"
    assert w.health.holds() == {} and w.state("coder-fast") == "up"


def test_a_breaker_fallback_answer_is_not_a_success_of_the_model(kit):
    async def go():
        w = Wire(kit, [503, lambda request: w.answer("From the local model.", {"x-spark-frontier-fallback": FABLE})])
        w.health.record(FABLE, ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.health.record(FABLE, ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.clock.now += 30
        with pytest.raises(w.module.GatewayError):
            await w.call(FABLE, may_fail_over=True)  # the trial, and it fails: 60 s now
        w.clock.now += 60
        items = await w.call(FABLE, may_fail_over=True)  # the next trial is answered by the budget breaker
        assert items[0] == ("headers", {"fallback": True, "queue_ms": 0, "attempts": 1})
        # that says nothing about the frontier model: the breaker is not closed, and the trial is free again
        assert w.state(FABLE) == "probing" and w.health.snapshot(FABLE)["failures"] == 3
        assert w.health.admit(FABLE, turn_id=TURN) is None
        await w.gateway.aclose()

    FABLE = kit.FABLE
    asyncio.run(go())


FABLE = "frontier/claude-fable-5-2"


def test_a_400_and_other_client_errors_report_nothing_and_give_a_trial_back(kit):
    async def go():
        w = Wire(kit, [400, 404, "ok"])
        w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.clock.now += 30
        with pytest.raises(w.module.GatewayBadRequest):
            await w.call("coder", may_fail_over=True)  # the trial got a 400: that is the request's fault
        assert w.state() == "probing" and w.health.snapshot("coder")["failures"] == 2
        with pytest.raises(w.module.GatewayError) as caught:
            await w.call("coder", may_fail_over=True)
        assert caught.value.status == 404 and caught.value.kind is None and w.state() == "probing"
        await w.call("coder", may_fail_over=True)
        assert w.state() == "up" and len(w.requests) == 3 and w.clock.sleeps == []
        await w.gateway.aclose()

    asyncio.run(go())


def test_a_stopped_call_gives_its_slot_and_its_trial_back(kit):
    async def go():
        w = Wire(kit, [HANG, "ok"])
        w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.clock.now += 30
        task = asyncio.ensure_future(w.call("coder", may_fail_over=False))  # the trial, on a model that hangs
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(w.requests) == 1 and w.health.admit("coder", turn_id="t_00000000000000a2") == "half_open_busy"
        task.cancel()  # the stop button
        await asyncio.gather(task, return_exceptions=True)
        assert w.idle() and w.state() == "probing"
        items = await asyncio.wait_for(w.call("coder", may_fail_over=False, turn_id="t_00000000000000a2"), 2)
        assert items[0][0] == "headers" and w.state() == "up"
        await w.gateway.aclose()

    asyncio.run(go())


def test_a_stream_that_breaks_after_its_first_chunk_is_not_a_failure_of_the_model(kit):
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(kit.delta_chunk({'content': 'Half'}))}\n\n".encode()
            raise httpx.ReadError("the connection broke")

    w = Wire(kit, [lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Broken())])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder-fast", may_fail_over=True)
    assert caught.value.message == "the stream from the gateway broke" and caught.value.kind is None
    assert len(w.requests) == 1 and w.state("coder-fast") == "up" and w.idle()
    assert w.health.snapshot("coder-fast")["failures"] == 0


def test_request_headers_hold_ids_and_enumerations_only(kit):
    from web_harness.engine import gateway as g

    marker = "MARKER-quarterly-report"
    agent = g.user_agent("1.2.3", turn_id=TURN, run_id=RUN, role="worker", step=3, attempt=1, trace_id=TRACE,
                         swarm_id="s_00000000000000cc", round=2)  # fmt: skip
    assert agent == (f"spark-web-harness/1.2.3 (turn={TURN}; run={RUN}; role=worker; step=3; attempt=1; "
                     f"trace={TRACE}; swarm=s_00000000000000cc; round=2)")  # fmt: skip
    assert len(agent) < 300  # the trace hook keeps 300 characters of it
    assert g.user_agent("1.2.3", turn_id=TURN, run_id=RUN, role="root") == \
        f"spark-web-harness/1.2.3 (turn={TURN}; run={RUN}; role=root)"  # version 1's, when nothing more is given
    assert g.traceparent(TRACE, RUN) == f"00-{TRACE}-00000000000000bb-01"
    # nothing that a user, a model or a tool wrote can be put into either: a goal, a file name, a title, a user id
    base = {"turn_id": TURN, "run_id": RUN, "role": "worker"}
    for bad in ({"turn_id": marker}, {"run_id": f"r_{marker}"}, {"role": marker}, {"role": "orchestrator"},
                {"step": marker}, {"step": True}, {"attempt": "1; goal=" + marker}, {"trace_id": marker},
                {"trace_id": TRACE.upper()}, {"swarm_id": marker}, {"swarm_id": "review-panel"},
                {"swarm_id": "s_00000000000000cc", "round": marker}, {"turn_id": "alice"},
                {"run_id": RUN + "\r\nX-Injected: 1"}):  # fmt: skip
        with pytest.raises(ValueError):
            g.user_agent("1.2.3", **{**base, **bad})
    with pytest.raises(ValueError):
        g.user_agent("1.2.3 " + marker, **base)
    for trace, run in ((marker, RUN), (TRACE, marker), (TRACE, "t_00000000000000aa"), (TRACE + "0", RUN)):
        with pytest.raises(ValueError):
            g.traceparent(trace, run)

    # on the wire: the attempt number follows the attempts, and the request carries nothing else of ours
    w = Wire(kit, [503, 503, "ok"], health=False)
    body = {"model": "coder", "messages": [{"role": "user", "content": f"goal {marker}; file {marker}.md; title {marker}"}]}

    async def go():
        source = w.gateway.stream(body, model="coder", turn_id=TURN, role="worker", user_agent=agent,
                                  headers={"traceparent": g.traceparent(TRACE, RUN), "Authorization": "Bearer stolen",
                                           "User-Agent": marker})  # fmt: skip
        async for _ in source:
            pass
        await w.gateway.aclose()

    asyncio.run(go())
    agents = [request.headers["user-agent"] for request in w.requests]
    assert agents == [agent.replace("attempt=1", f"attempt={n}") for n in (1, 2, 3)]
    for request in w.requests:
        headers = dict(request.headers)
        assert headers["traceparent"] == f"00-{TRACE}-00000000000000bb-01"
        assert headers["authorization"] == f"Bearer {kit.GATEWAY_KEY}"  # a caller's header never replaces ours
        assert set(headers) == {"host", "accept", "accept-encoding", "connection", "user-agent", "content-length",
                                "content-type", "authorization", "traceparent"}  # fmt: skip
        assert all(marker not in value for value in headers.values())
        allowed = re.compile(r"^spark-web-harness/[0-9.]+ \((?:(?:turn|run|swarm)=[trs]_[0-9a-f]{16}|role=(?:root|worker)"
                             r"|(?:step|attempt|round)=\d+|trace=[0-9a-f]{32}|; )+\)$")  # fmt: skip
        assert allowed.match(headers["user-agent"])
        assert json.loads(request.content) == body  # the body is unchanged: no litellm_trace_id, no fallbacks


def test_pricing_says_how_old_its_list_is_and_what_the_index_does_not_name(kit):
    # what Engine.routing() reports as gateway.prices_age_s and as a warning of the index (7.2)
    from web_harness.engine.gateway import Gateway
    from web_harness.engine.model_index import load
    from web_harness.engine.pricing import Pricing

    async def go():
        clock = kit.Clock()
        fake = kit.FakeGateway(info=kit.model_info(["coder", "experimental-model", kit.FABLE, "coder"]))
        gateway = Gateway(kit.GATEWAY_URL, kit.GATEWAY_KEY, transport=fake.transport, clock=clock, sleep=clock.sleep)
        pricing = Pricing(gateway, clock=clock)
        assert pricing.age_s() is None and pricing.listed() == () and pricing.unlisted(load(kit.INDEX_FILE)) == []
        await pricing.refresh()
        clock.now += 42
        assert pricing.age_s() == 42 and pricing.listed() == ("coder", "experimental-model", kit.FABLE)
        assert pricing.unlisted(load(kit.INDEX_FILE)) == [
            "the gateway lists experimental-model, which the index does not name"]  # fmt: skip
        fake.info_status = 500  # a failed read keeps the old list, and its age keeps growing
        clock.now += 600
        await pricing.refresh()
        assert pricing.age_s() == 642 and len(pricing.listed()) == 3
        await gateway.aclose()

    asyncio.run(go())


# --- headers, then nothing (9.1: the idle time-out before any chunk) ----------------------------------------
class _Silent(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ReadTimeout("no chunk within the idle time-out")
        yield b""  # pragma: no cover - makes this an async generator


def silent(headers=None):
    return httpx.Response(200, headers={"content-type": "text/event-stream", **(headers or {})}, stream=_Silent())


def test_headers_and_then_silence_is_one_idle_timeout_and_not_a_success(kit):
    w = Wire(kit, [silent()])
    with pytest.raises(w.module.GatewayError) as caught:
        w.run("coder", may_fail_over=True)
    assert [kind for kind, _ in w.items] == ["headers"] and len(w.requests) == 1 and w.clock.sleeps == []
    assert caught.value.kind == "idle_timeout"
    snap = w.health.snapshot("coder")  # one verdict for the attempt: the failure, with no success before it
    assert (snap["failures"], snap["last_error"]) == (1, "idle_timeout") and w.idle()
    assert w.health._models["coder"].flying == {}
    # an intermittent model is down after it, as after any other failure before a chunk
    w = Wire(kit, [silent()])
    with pytest.raises(w.module.GatewayError):
        w.run("coder-fast", may_fail_over=True)
    assert w.state("coder-fast") == "down"


def test_one_verdict_per_attempt_keeps_the_count_of_a_turn_s_calls(kit):
    # two calls of one turn are out on the model; the one that goes silent must not report for the other
    w = Wire(kit, [silent()])
    assert w.health.admit("coder", turn_id=TURN) is None  # the other call, still out
    with pytest.raises(w.module.GatewayError):
        w.run("coder", may_fail_over=True)
    assert w.health._models["coder"].flying == {TURN: 1}


def test_headers_and_then_silence_does_not_release_a_probe_hold(kit):
    w = Wire(kit, [silent(), "ok"])
    w.health.hold("coder-fast", "probe")
    w.clock.now += 300  # the probe is due: this call is it
    with pytest.raises(w.module.GatewayError):
        w.run("coder-fast", may_fail_over=True)
    assert w.health.holds() == {"coder-fast": {"kind": "probe", "until": None}}  # the model produced nothing
    w = Wire(kit, ["ok"])
    w.health.hold("coder-fast", "probe")
    w.clock.now += 300
    w.run("coder-fast", may_fail_over=True)
    assert w.health.holds() == {} and w.state("coder-fast") == "up"  # the first answer releases it


def test_row_headers_and_then_silence_without_another_model_is_retried(kit):
    w = Wire(kit, [silent(), "ok"], health=False)
    items = w.run("coder", may_fail_over=False)
    assert len(w.requests) == 2 and w.retries() == [(1, "idle_timeout", 2.0)]
    assert [kind for kind, _ in items[:3]] == ["headers", "retry", "headers"] and items[2][1]["attempts"] == 2


def test_a_silent_breaker_fallback_answer_says_nothing_about_the_model(kit):
    w = Wire(kit, [silent({"x-spark-frontier-fallback": "1"}), "ok"])
    items = w.run(FABLE, may_fail_over=True)  # not the model's failure: retried, never a reason to move
    assert len(w.requests) == 2 and w.retries() == [(1, "idle_timeout", 2.0)]
    assert items[0] == ("headers", {"fallback": True, "queue_ms": 0, "attempts": 1})
    assert w.health.snapshot(FABLE)["failures"] == 0 and w.idle()


def test_a_lone_surrogate_in_a_result_or_an_answer_does_not_end_the_turn(kit):
    """A model's arguments, its text or a tool may hold half an emoji: the next request can still be sent."""
    call = ("call_1", "web_search", '{"query":"half \\ud83d"}')
    toolbox = kit.FakeToolbox({"web_search": (kit.spec("web_search"), kit.result("nothing for half \ud83d"))})
    h = kit.Harness([kit.say("Let me see \ud83d", calls=[call], piece=100), kit.say("Done.")], toolbox=toolbox)
    h.run()
    assert h.result["status"] == "completed" and len(h.gateway.calls) == 2
    sent = json.dumps(h.gateway.calls[1]["body"]["messages"], ensure_ascii=False)
    sent.encode("utf-8")
    assert "nothing for half ?" in sent and "Let me see ?" in sent


# --- the breaker, asked again when the slot is granted (9.10) -------------------------------------------------
async def spin(times=60):
    for _ in range(times):
        await asyncio.sleep(0)


def test_a_call_that_queued_is_not_sent_to_a_model_that_was_held_meanwhile(kit):
    async def go(move):
        w = Wire(kit, ["ok"])
        waits = []
        async with w.scheduler.slot("coder-fast", turn_id="t_00000000000000ff", role="root", deadline=None):
            task = asyncio.ensure_future(w.call("coder-fast", may_fail_over=move, on_slot=waits.append))
            await spin()
            w.clock.now += 30
            w.health.hold("coder-fast", "down")
        with pytest.raises(w.module.ModelDown) as caught:
            await asyncio.wait_for(task, 2)
        assert (caught.value.why, caught.value.cut_short) == ("held", move)
        assert w.requests == [] and w.idle() and waits == [30_000]  # the wait is known though nothing was sent
        w.health.hold("coder-fast", None)
        await w.call("coder-fast")
        assert w.state("coder-fast") == "up"
        await w.gateway.aclose()

    asyncio.run(go(True))
    asyncio.run(go(False))


def test_calls_that_queued_behind_the_one_that_opened_the_breaker_move_at_once(kit):
    async def go(failure, now):
        w = Wire(kit, [failure])
        calls = [asyncio.ensure_future(w.call("coder-fast", may_fail_over=True, turn_id=f"t_00000000000000a{n}"))
                 for n in range(3)]  # fmt: skip
        ends = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 5)
        assert [type(e).__name__ for e in ends] == ["GatewayError", "ModelDown", "ModelDown"]
        assert len(w.requests) == 1 and w.clock.now - kit.T0 == now and w.idle()
        await w.gateway.aclose()

    class SlowToClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{}"

        async def aclose(self):
            await spin()

    asyncio.run(go(HANG, 45))
    # the verdict is there before the slot is free, however long the failed response takes to close
    asyncio.run(go(lambda request: httpx.Response(503, stream=SlowToClose()), 0))


def test_a_queued_call_without_another_model_waits_for_the_trial_and_keeps_its_attempts(kit):
    async def go():
        w = Wire(kit, ["ok"])
        async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="root", deadline=None):
            task = asyncio.ensure_future(w.call("coder"))
            await spin()
            for _ in range(2):
                w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        items = await asyncio.wait_for(task, 2)
        assert w.retries() == [(0, "breaker_open", 30)] and len(w.requests) == 1
        assert dict(items)["headers"]["attempts"] == 1 and w.state("coder") == "up"
        await w.gateway.aclose()

    asyncio.run(go())


def test_a_trial_that_queued_for_its_slot_is_still_sent(kit):
    async def go():
        w = Wire(kit, ["ok"])
        for _ in range(2):
            w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.clock.now += 30
        async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="root", deadline=None):
            task = asyncio.ensure_future(w.call("coder", may_fail_over=True))
            await spin()
        await asyncio.wait_for(task, 2)
        assert len(w.requests) == 1 and w.state("coder") == "up"
        # the same for the probe of a hold; a hold that is set while the trial queues does stop it
        w.health.hold("coder", "probe")
        w.clock.now += 300
        async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="root", deadline=None):
            task = asyncio.ensure_future(w.call("coder", may_fail_over=True))
            await spin()
        await asyncio.wait_for(task, 2)
        assert len(w.requests) == 2 and w.health.holds() == {}
        for kind in ("down", "probe"):
            for _ in range(2):
                w.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
            w.clock.now += 30
            async with w.scheduler.slot("coder", turn_id="t_00000000000000ff", role="root", deadline=None):
                task = asyncio.ensure_future(w.call("coder", may_fail_over=True))
                await spin()
                w.health.hold("coder", kind)
            with pytest.raises(w.module.ModelDown):
                await asyncio.wait_for(task, 2)
            w.health.hold("coder", None)
            assert len(w.requests) == (2 if kind == "down" else 3)
            await w.call("coder", may_fail_over=True)  # the trial was given back
            assert w.state("coder") == "up"
        await w.gateway.aclose()

    asyncio.run(go())


def test_a_fallback_answer_gives_the_trial_back_at_its_headers(kit):
    class Gated(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(kit.delta_chunk({'content': 'Half'}))}\n\n".encode()
            await gate.wait()
            yield b"data: [DONE]\n\n"

    headers = {"content-type": "text/event-stream", "x-spark-frontier-fallback": FABLE}

    async def go():
        nonlocal gate
        gate = asyncio.Event()
        w = Wire(kit, [lambda request: httpx.Response(200, headers=headers, stream=Gated()),
                       lambda request: w.answer("Local.", {"x-spark-frontier-fallback": FABLE})])  # fmt: skip
        for _ in range(2):
            w.health.record(FABLE, ok=False, kind="http_unavailable", turn_id="t_00000000000000a1")
        w.clock.now += 30
        first = asyncio.ensure_future(w.call(FABLE, may_fail_over=True, turn_id="t_00000000000000a2"))
        await spin()
        assert len(w.requests) == 1 and not first.done() and w.health.usable(FABLE) is None
        await asyncio.wait_for(w.call(FABLE, turn_id="t_00000000000000a3"), 2)  # answered while the first still streams
        assert len(w.requests) == 2 and not first.done()
        gate.set()
        await asyncio.wait_for(first, 2)
        assert w.state(FABLE) == "probing" and w.health.snapshot(FABLE)["failures"] == 2  # no success, no failure
        await w.gateway.aclose()

    gate = None
    asyncio.run(go())
