"""Section 9.10, failover: where a run may NOT move, and what a failover costs when the ledger refuses it."""

import asyncio

FABLE = "frontier/claude-fable-5-2"
OPUS = "frontier/claude-opus-5-6"


def index_with(kit, tmp_path, *swaps):
    text = kit.INDEX_FILE.read_text(encoding="utf-8")
    for old, new in swaps:
        assert old in text, old
        text = text.replace(old, new, 1)
    path = tmp_path / "model-index.toml"
    path.write_text(text, encoding="utf-8")
    return path


def game_mode(kit, coder, *, back=False):
    """A turn on coder-fast while its breaker is open: the root starts on coder. Its first step calls a
    tool that takes 31 s (coder-fast reads `probing` from then on); `coder` scripts the second step."""
    h = None

    def slow(ctx, args):
        h.clock.now += 31
        if back:  # another turn's call was the trial, and the model answered it
            assert h.health.admit("coder-fast", turn_id="t_00000000000000b2") is None
            h.health.record("coder-fast", ok=True, turn_id="t_00000000000000b2")
        return kit.result("r")

    script = {"coder": [kit.say(calls=[("c1", "a__t", "{}")]), *coder],
              "coder-fast": [kit.fail(503) for _ in range(8)] if not back else [kit.say("From coder-fast.")]}  # fmt: skip
    h = kit.Harness(script, routing=True, toolbox=kit.FakeToolbox({"a__t": (kit.spec("a__t", "a"), slow)}))
    h.health.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")
    assert h.health.usable("coder-fast") == "breaker_open"
    events = h.run(kit.request(model="coder-fast"))
    kit.well_formed(events, h.contracts)
    started = h.one("run.started")
    assert started["model"] == "coder" and started["selection"]["reason"] == "fallback_down"
    return h


def test_a_run_on_its_fallback_never_fails_over_to_the_model_it_was_kept_from(kit):
    h = game_mode(kit, [kit.fail(503), kit.fail(503), kit.say("Still coder.")])
    # the blip of the always-on model is ridden out on it, as in version 1; the switched-off model is not asked
    assert h.of("model.failover") == []
    assert [body["model"] for body in h.gateway.bodies()] == ["coder"] * 4
    assert h.result["status"] == "completed" and h.of("limit.hit") == []
    assert [e["code"] for e in h.of("notice")] == ["model_down", "gateway_retry"]
    assert h.health.snapshot("coder-fast")["state"] == "probing"  # the trial is left to a run that starts


def test_that_run_is_not_one_that_can_move(kit):
    """`may_fail_over` is what cuts the retries to two and sets the first-byte bound (9.1)."""
    from web_harness.engine import loop

    h = game_mode(kit, [kit.say("Still coder.")])
    selection = h.one("run.started")["selection"]

    async def go():
        turn = h.new_turn(model="coder-fast")
        run = h.new_root(turn, "coder", chain=["coder-fast", "coder"], steps=2, selection=selection)
        assert h.health.usable("coder-fast") is None  # a selection at a run's start would take it: the trial is free
        assert loop.failover_selection(turn, run) is None and not loop.may_fail_over(turn, run)
        # nor is a run that nothing kept from it (the spread rule put it here): an intermittent model has to have answered
        fresh = h.new_root(turn, "coder", chain=["coder-fast", "coder"], steps=2)
        assert loop.failover_selection(turn, fresh) is None and not loop.may_fail_over(turn, fresh)
        assert h.health.admit("coder-fast", turn_id="t_00000000000000b2") is None
        h.health.record("coder-fast", ok=True, turn_id="t_00000000000000b2")
        assert loop.may_fail_over(turn, fresh) == loop.may_fail_over(turn, run) == "coder-fast"
        # under a probe hold whose next trial is due, the same
        h.health.hold("coder-fast", "probe")
        h.clock.now += 301
        held = dict(selection, candidates=[{"model": "coder-fast", "verdict": "skipped", "why": "held"},
                                           {"model": "coder", "verdict": "chosen", "why": "ok"}])  # fmt: skip
        run = h.new_root(turn, "coder", chain=["coder-fast", "coder"], steps=2, selection=held)
        assert h.health.usable("coder-fast") is None and not loop.may_fail_over(turn, run)
        await h.engine.aclose()

    asyncio.run(go())


def test_it_does_move_there_once_that_model_has_answered_again(kit):
    h = game_mode(kit, [kit.fail(503), kit.fail(503), kit.say("never")], back=True)
    move = h.one("model.failover")
    assert (move["from"], move["to"], move["reason"]) == ("coder", "coder-fast", "not_answering")
    assert h.result["status"] == "completed"
    assert [body["model"] for body in h.gateway.bodies()] == ["coder", "coder", "coder", "coder-fast"]


def test_a_failover_the_ledger_refuses_ends_as_a_cost_limit(kit, tmp_path):
    """Two frontier models of one profile in a chain. The first sends its headers and then nothing: its
    prompt estimate stays in the ledger, and the second model's worst case no longer fits."""
    from web_harness.engine.ledger import estimate_tokens, request_chars, worst_case

    index = index_with(kit, tmp_path, ('label = "Claude Fable 5.2"\n', 'label = "Claude Fable 5.2"\nfallback = ["' + OPUS + '"]\n'))

    def harness():
        script = {FABLE: [kit.Reply(silent=True)], OPUS: [kit.say("From Opus.")]}
        h = kit.Harness(script, index_file=index, routing=True)
        asyncio.run(h.engine.pricing.refresh())
        return h

    h = harness()
    h.run(kit.request(model=FABLE, cost_ceiling_usd=1.0))
    assert h.one("model.failover")["to"] == OPUS and h.result["status"] == "completed"
    first, second = h.gateway.bodies()
    price = h.engine.pricing.price
    estimate = estimate_tokens(request_chars(first)) * price(FABLE)["input"]
    worst_first, worst_second = worst_case(first, price(FABLE)), worst_case(second, price(OPUS))
    assert estimate > 0 and worst_first < estimate + worst_second

    # a ceiling that covers the first worst case, and not the silent call's prompt plus the second worst case
    ceiling = max(worst_first, estimate + worst_second - estimate / 2)
    h = harness()
    events = h.run(kit.request(model=FABLE, cost_ceiling_usd=ceiling))
    kit.well_formed(events, h.contracts)
    assert h.one("model.failover")["to"] == OPUS and h.gateway.bodies(OPUS) == []
    hit = h.one("limit.hit")
    assert (hit["limit"], hit["scope"]) == ("cost", "turn")
    assert h.one("run.completed")["status"] == "limit" and h.result["status"] == "limit"
    # the silent call's prompt is charged once, as an estimate
    assert abs(h.result["cost_usd"] - estimate) < 1e-9 and h.result["cost_known"] is False


def moving_target(kit, replies, *, lose_at, held=False):
    """A root on `coder` whose chain also holds `coder-fast`, which is up when the call begins. `coder`
    answers `replies` in order; `coder-fast` goes down (another turn's call fails on it, or with `held` an
    admin switches it off) just before the request number `lose_at` is answered."""
    from web_harness.engine import loop

    replies = list(replies)

    def script(body, request):
        assert body["model"] == "coder"
        if len(h.gateway.calls) == lose_at and held:
            h.health.hold("coder-fast", "down")
        elif len(h.gateway.calls) == lose_at:
            h.health.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")
        return replies.pop(0)

    h = kit.Harness(script, routing=True)

    async def go():
        turn = h.new_turn(model="coder")
        root = h.new_root(turn, chain=["coder", "coder-fast"])
        assert loop.failover_selection(turn, root)["chosen"] == "coder-fast"  # it can move when its call begins
        await h.root_loop(turn, root)
        await h.engine.aclose()
        return root

    return h, asyncio.run(go())


def test_a_run_whose_other_model_went_down_during_its_call_keeps_the_full_ladder(kit):
    """9.1: only a run that can move is cut short, and whether it can is asked when the attempt has failed.
    Both local models stop answering together: the second 503 opens coder's breaker, and by then
    coder-fast's is open too. The run waits for the trial as one with nowhere to go does."""
    h, root = moving_target(kit, [kit.fail(503), kit.fail(503), kit.say("Rode it out.")], lose_at=2)
    assert h.of("model.failover") == []
    assert root.status == "completed" and root.last_text == "Rode it out."
    assert len(h.gateway.calls) == 3  # not given up after GATEWAY_RETRIES_FAILOVER
    waits = [(e["waiting_for"], e["wait_ms"]) for e in h.of("run.waiting")]
    assert waits == [("retry", 2000), ("retry", 30000)]  # the ladder's wait, then the wait for the breaker's trial
    assert h.one("model.info")["attempts"] == 3


def test_that_run_ends_failed_only_after_the_full_ladder(kit):
    h, root = moving_target(kit, [kit.fail(503) for _ in range(6)], lose_at=1, held=True)
    assert h.of("model.failover") == [] and root.status == "failed"
    assert len(h.gateway.calls) == 6  # GATEWAY_RETRIES
    assert root.reason == "gateway error: the gateway did not answer after 6 attempts: HTTP 503"


def test_a_move_that_vanished_after_the_gateway_gave_up_is_not_the_end_of_the_run(kit):
    """The gateway cut the call short for a move that was there when it looked; the other model went down
    before the loop made the move. The call is made again, as that of a run with nowhere to go."""
    replies = [kit.fail(503), kit.fail(503), kit.say("Rode it out.")]
    h = kit.Harness(lambda body, request: replies.pop(0), routing=True)
    stream = h.client.stream
    seen = []

    async def then_lose(body, **kw):
        try:
            async for item in stream(body, **kw):
                yield item
        except h.client_errors.GatewayError as exc:
            seen.append(exc.cut_short)
            h.health.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")
            raise

    async def go():
        from web_harness.engine import gateway

        h.client_errors = gateway
        h.client.stream = then_lose
        turn = h.new_turn(model="coder")
        root = h.new_root(turn, chain=["coder", "coder-fast"])
        await h.root_loop(turn, root)
        await h.engine.aclose()
        return root

    root = asyncio.run(go())
    assert seen == [True]  # two attempts, then given up for the move
    assert h.of("model.failover") == [] and root.status == "completed" and root.last_text == "Rode it out."
    assert len(h.gateway.calls) == 3


def long_down(h, model="coder-fast"):
    """The breaker of `model` after some failed trials: open for 300 s from now."""
    h.health.record(model, ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")
    while h.health.retry_in(model) < 300:
        h.clock.now += h.health.retry_in(model)
        assert h.health.admit(model, turn_id="t_00000000000000b1") is None
        h.health.record(model, ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")


def test_a_run_that_waits_for_a_trial_moves_as_soon_as_its_other_model_is_back(kit):
    h = kit.Harness({"coder": [kit.say("From coder.")], "coder-fast": []}, routing=True)
    long_down(h)
    h.clock.now += 10
    for _ in range(2):  # a short blip of the always-on model
        h.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000b2")
    began = h.clock.now
    events = h.run(kit.request(model="coder-fast"))
    kit.well_formed(events, h.contracts)
    assert h.one("run.waiting")["wait_ms"] == 290_000
    move = h.one("model.failover")
    assert (move["from"], move["to"], move["reason"]) == ("coder-fast", "coder", "breaker_open")
    assert h.clock.now - began == 30 and h.gateway.bodies("coder-fast") == []
    assert h.result["status"] == "completed"


def test_a_run_that_waits_for_the_probe_of_a_held_model_says_that_it_is_held(kit):
    """The admin held a model that answers: the wait is `hold`, and only an outage is a `retry`."""
    h = kit.Harness({"coder": [kit.say("From coder.")]}, routing=True)
    h.health.hold("coder", "probe")
    began = h.clock.now

    async def go():
        turn = h.new_turn(model="coder")
        root = h.new_root(turn, chain=["coder"])
        await h.root_loop(turn, root)
        await h.engine.aclose()
        return root

    root = asyncio.run(go())
    wait = h.one("run.waiting")
    assert (wait["waiting_for"], wait["model"], wait["wait_ms"]) == ("hold", "coder", 300_000)
    assert root.status == "completed" and h.clock.now - began == 300 and h.of("notice") == []


def test_a_run_that_waits_for_the_always_on_model_does_not_leave_it_for_a_switched_off_one(kit):
    """coder's trial is due in 30 s and coder-fast's in 20 s. A free trial of a model that is expected to be off
    is no answer: the run would spend its one failover there and could not come back."""
    h = kit.Harness({"coder": [kit.say("From coder.")], "coder-fast": []}, routing=True)
    h.health.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_00000000000000b1")
    h.clock.now += 10
    for _ in range(2):
        h.health.record("coder", ok=False, kind="http_unavailable", turn_id="t_00000000000000b2")
    began = h.clock.now

    async def go():
        turn = h.new_turn(model="coder")
        root = h.new_root(turn, chain=["coder", "coder-fast"])
        await h.root_loop(turn, root)
        await h.engine.aclose()
        return root

    root = asyncio.run(go())
    assert root.status == "completed" and h.of("model.failover") == [] and h.clock.now - began == 30


def test_a_member_the_spread_rule_put_on_coder_does_not_move_to_the_model_that_is_off(kit):
    """The GPU of coder-fast is off and nobody set a hold: its requests hang. The second member was put on
    `coder` because coder-fast was busy, not because it was down. Once coder-fast's trial is free, a slow
    prompt of that member must not send it there: it would spend its one failover on a dead model."""
    from web_harness.engine import orchestrator, swarm

    async def go():
        never = asyncio.Event()
        slow = []

        async def script(body, request):
            if body["model"] == "coder-fast":
                return kit.Reply(hang=never)
            said = str(body["messages"])
            if "two" in said and not any(m["role"] == "tool" for m in body["messages"]):
                await asyncio.sleep(40)
                return kit.say(calls=[("c1", "a__t", '{"query": "two"}')])
            if "two" in said and not slow:
                slow.append(asyncio.get_running_loop().time())
                await asyncio.sleep(55)  # a long prompt: healthy, and past the 45 s of a run that can move
            return kit.say("Report.")

        async def tool(ctx, args):
            await asyncio.sleep(40)
            return kit.result("r")

        box = kit.FakeToolbox({"a__t": (kit.spec("a__t", "a"), tool)})
        h = kit.Harness(script, routing=True, clock=kit.VirtualClock(), toolbox=box,
                        tools=lambda deps: {**orchestrator.build(deps), **swarm.build(deps)})  # fmt: skip
        events = await h.turn(kit.request("Compare.", mode="swarm", swarm={"team": "research-map", "items": ["one", "two"]}))
        await h.engine.aclose()
        return h, events, slow

    h, events, slow = kit.run_virtual(go())
    kit.well_formed(events, h.contracts)
    first, second = h.of("run.started", role="worker")
    assert (first["model"], second["model"], second["selection"]["reason"]) == ("coder-fast", "coder", "spill_busy")
    assert slow and h.health.first_byte_s("coder") == 45
    assert [(e["run_id"], e["from"], e["to"]) for e in h.of("model.failover")] == [(first["run_id"], "coder-fast", "coder")]
    assert len(h.gateway.bodies("coder-fast")) == 1  # it cost one call, the first
    assert [e["status"] for e in h.of("run.completed")] == ["completed"] * 3
    assert h.one("swarm.completed")["status"] == "completed" and h.of("limit.hit") == []
