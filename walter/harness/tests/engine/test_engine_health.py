"""Section 9.10, health: the passive circuit breaker per model, with the injected clock."""

import asyncio

import pytest


@pytest.fixture
def hx(kit):
    """A breaker over the shipped index (coder-fast is intermittent, coder is not) and its clock."""
    from web_harness.engine import gateway, health, model_index

    clock = kit.Clock()
    index = model_index.load(kit.INDEX_FILE)

    class Kit:
        ModelDown, WallExceeded = gateway.ModelDown, gateway.WallExceeded
        ModelHealth = health.ModelHealth

        def __init__(self):
            self.clock, self.index = clock, index
            self.h = health.ModelHealth(index, clock, sleep=clock.sleep)

        def fail(self, model="coder", kind="http_unavailable", turn="t_a", n=1):
            for _ in range(n):
                self.h.record(model, ok=False, kind=kind, turn_id=turn)

        def state(self, model="coder"):
            return self.h.snapshot(model)["state"]

    return Kit()


async def spin(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


def test_two_failures_open_the_breaker(hx):
    h = hx.h
    assert h.admit("coder") is None and h.usable("coder") is None and h.retry_in("coder") is None
    assert h.snapshot("coder") == {"state": "up", "failures": 0, "retry_in_s": None, "last_error": None, "hold": None,
                                   "held_until": None, "transitions": {"up": 0, "down": 0, "probing": 0}}  # fmt: skip
    hx.fail()
    assert hx.state() == "up" and h.admit("coder") is None and h.snapshot("coder")["failures"] == 1
    hx.fail(kind="idle_timeout")
    assert h.admit("coder") == "breaker_open" and h.usable("coder") == "breaker_open"
    assert h.retry_in("coder") == 30
    snap = h.snapshot("coder")
    assert (snap["state"], snap["failures"], snap["retry_in_s"], snap["last_error"]) == ("down", 2, 30, "idle_timeout")
    assert snap["transitions"] == {"up": 0, "down": 1, "probing": 0}
    assert hx.state("coder-fast") == "up"  # every model has its own breaker


def test_a_success_between_two_failures_zeroes_the_count(hx):
    hx.fail()
    hx.h.record("coder", ok=True, turn_id="t_a")
    hx.fail()
    assert hx.state() == "up" and hx.h.snapshot("coder")["failures"] == 1
    hx.fail()
    assert hx.state() == "down"


def test_one_failure_opens_the_breaker_of_an_intermittent_model(hx):
    for kind in ("first_byte_timeout", "idle_timeout", "http_unavailable"):
        h = hx.ModelHealth(hx.index, hx.clock)
        h.record("coder-fast", ok=False, kind=kind, turn_id="t_a")
        assert h.admit("coder-fast") == "breaker_open", kind
        assert h.snapshot("coder-fast")["last_error"] == kind
    assert hx.h.intermittent("coder-fast") and not hx.h.intermittent("coder") and not hx.h.intermittent("ghost")
    assert hx.h.first_byte_s("coder-fast") == 45.0


def test_a_400_never_opens_the_breaker(hx):
    for kind in (None, "http_400", "connect", "bad_request"):
        for _ in range(10):
            hx.h.record("coder-fast", ok=False, kind=kind, turn_id="t_a")
    assert hx.state("coder-fast") == "up" and hx.h.snapshot("coder-fast")["failures"] == 0
    assert hx.h.snapshot("coder-fast")["last_error"] is None


def test_a_429_counts_only_as_the_second_in_a_row_without_retry_after_on_an_intermittent_model(hx):
    h = hx.h
    # a model that is expected to answer: a 429 is pacing, however many
    hx.fail("coder", "http_429", n=10)
    assert hx.state("coder") == "up" and h.snapshot("coder")["failures"] == 0
    # an intermittent one: the first is pacing too
    hx.fail("coder-fast", "http_429")
    assert hx.state("coder-fast") == "up"
    # a 429 WITH Retry-After is reported without a kind and breaks the row
    h.record("coder-fast", ok=False, kind=None, turn_id="t_a")
    hx.fail("coder-fast", "http_429")
    assert hx.state("coder-fast") == "up"
    # so does an answer
    h.record("coder-fast", ok=True, turn_id="t_a")
    hx.fail("coder-fast", "http_429")
    assert hx.state("coder-fast") == "up"
    # the second in a row is what a gateway cool-down for a dead deployment looks like
    hx.fail("coder-fast", "http_429")
    assert hx.state("coder-fast") == "down" and h.snapshot("coder-fast")["last_error"] == "http_429"


def test_connection_error_marks_no_model(hx):
    h = hx.h
    assert h.unreachable is False
    for _ in range(10):
        h.gateway_unreachable(True)
        h.record("coder-fast", ok=False, kind="connect", turn_id="t_a")
        h.record("coder", ok=False, kind="connect", turn_id="t_a")
    assert hx.state("coder") == "up" and hx.state("coder-fast") == "up"
    assert h.snapshot("coder-fast")["failures"] == 0 and h.unreachable is True  # its own flag, for /readyz
    h.gateway_unreachable(False)
    assert h.unreachable is False
    from web_harness import contracts

    assert contracts.GATEWAY_FAILURE not in contracts.FAILURE_KINDS


def test_one_turn_s_500s_do_not_open_the_breaker(hx):
    # a local server answers 500 to some requests that are wrong in themselves; one turn that repeats such a
    # request must not take the model away from everybody
    hx.fail("coder", "http_500", turn="t_a", n=20)
    assert hx.state("coder") == "up" and hx.h.snapshot("coder")["failures"] == 0
    hx.fail("coder-fast", "http_500", turn="t_a", n=20)
    assert hx.state("coder-fast") == "up"


def test_two_turns_500s_do_open_it(hx):
    h = hx.h
    hx.fail("coder", "http_500", turn="t_a")
    hx.fail("coder", "http_500", turn="t_b")  # another turn got one too, within the window
    assert h.snapshot("coder")["failures"] == 1 and hx.state("coder") == "up"
    hx.fail("coder", "http_500", turn="t_a")
    assert hx.state("coder") == "down" and h.snapshot("coder")["last_error"] == "http_500"
    # outside the window of 60 s the other turn's 500 no longer counts
    h2 = hx.ModelHealth(hx.index, hx.clock)
    h2.record("coder-fast", ok=False, kind="http_500", turn_id="t_a")
    hx.clock.now += 61
    h2.record("coder-fast", ok=False, kind="http_500", turn_id="t_b")
    assert h2.snapshot("coder-fast")["state"] == "up"
    hx.clock.now += 59
    h2.record("coder-fast", ok=False, kind="http_500", turn_id="t_a")
    assert h2.snapshot("coder-fast")["state"] == "down"


def test_the_open_time_doubles_with_every_failed_trial_up_to_its_cap(hx):
    h, clock = hx.h, hx.clock
    hx.fail(n=2)
    seen = []
    for _ in range(6):
        wait = h.retry_in("coder")
        seen.append(wait)
        clock.now += wait - 1
        assert h.admit("coder") == "breaker_open" and hx.state() == "down"
        clock.now += 1
        assert hx.state() == "probing" and h.usable("coder") is None  # selection may pick it: the call is the trial
        assert h.admit("coder", turn_id="t_b") is None
        hx.fail(turn="t_b")  # the trial fails
    assert seen == [30, 60, 120, 240, 300, 300]
    # a success resets it
    clock.now += 300
    assert h.admit("coder") is None
    h.record("coder", ok=True)
    assert hx.state() == "up" and h.snapshot("coder")["failures"] == 0
    hx.fail(n=2)
    assert h.retry_in("coder") == 30
    assert h.snapshot("coder")["transitions"] == {"up": 1, "down": 8, "probing": 7}


def test_breaker_admits_one_trial(hx):
    h, clock = hx.h, hx.clock
    hx.fail(n=2)
    clock.now += 30
    assert h.usable("coder") is None and h.usable("coder") is None  # asking claims nothing
    assert h.admit("coder", turn_id="t_b") is None  # the trial
    for _ in range(5):
        assert h.admit("coder", turn_id="t_c") == "half_open_busy"
    assert h.usable("coder") == "half_open_busy" and hx.state() == "probing" and h.retry_in("coder") == 0
    h.record("coder", ok=True, turn_id="t_b")
    assert h.admit("coder", turn_id="t_c") is None and hx.state() == "up"


def test_a_trial_that_ends_without_a_verdict_is_free_again(hx):
    h, clock = hx.h, hx.clock
    hx.fail(n=2)
    clock.now += 30
    assert h.admit("coder", turn_id="t_b") is None
    h.record("coder", ok=False, kind=None, turn_id="t_c")  # somebody else's call: the trial stays claimed
    assert h.admit("coder", turn_id="t_c") == "half_open_busy"
    h.record("coder", ok=False, kind=None, turn_id="t_b")  # the trial got a 400, or was stopped
    assert hx.state() == "probing" and h.retry_in("coder") == 0
    assert h.admit("coder", turn_id="t_c") is None  # at once, and at the same open time
    hx.fail(turn="t_c")
    assert h.retry_in("coder") == 60


def test_a_breaker_fallback_answer_is_not_a_success(hx):
    # The gateway reports an answer that carried x-spark-frontier-fallback without a verdict (kind None): the
    # budget breaker answering for a frontier model says nothing about that model.
    fable = "frontier/claude-fable-5-2"
    hx.fail(fable)
    hx.h.record(fable, ok=False, kind=None, turn_id="t_a")
    assert hx.h.snapshot(fable)["failures"] == 1
    hx.fail(fable)
    assert hx.state(fable) == "down"
    hx.clock.now += 30
    assert hx.h.admit(fable, turn_id="t_b") is None
    hx.h.record(fable, ok=False, kind=None, turn_id="t_b")
    assert hx.state(fable) == "probing"  # not closed


def test_never_opens_is_the_default_of_a_gateway_without_a_health(hx):
    h = hx.ModelHealth(None, hx.clock, never_opens=True)
    for _ in range(10):
        h.record("anything", ok=False, kind="http_unavailable", turn_id="t_a")
    assert h.admit("anything") is None and h.snapshot("anything")["state"] == "up"
    assert h.snapshot("anything")["failures"] == 10 and not h.intermittent("anything")


def test_calls_without_another_model_queue_behind_the_trial(hx):
    async def go():
        h, clock = hx.h, hx.clock
        hx.fail(n=2, turn="t_x")
        order = []

        async def call(name, turn):
            await h.wait_trial("coder", turn_id=turn, deadline=clock.now + 900)
            order.append(name)

        tasks = [asyncio.ensure_future(call(name, turn)) for name, turn in (("a", "t_a"), ("b", "t_b"), ("c", "t_c"))]
        await spin()
        # all three slept through the open time on the injected clock; one of them is the trial, the others
        # wait for its answer and are never failed for having arrived a second late
        assert order == ["a"] and clock.now >= hx.T0 + 30 and hx.state() == "probing"
        assert h.admit("coder", turn_id="t_d") == "half_open_busy"
        h.record("coder", ok=True, turn_id="t_a")
        await asyncio.gather(*tasks)
        assert order == ["a", "b", "c"] and hx.state() == "up"

    hx.T0 = hx.clock.now
    asyncio.run(go())


def test_waiting_calls_ride_out_a_failed_trial(hx):
    async def go():
        h, clock = hx.h, hx.clock
        start = clock.now
        hx.fail(n=2, turn="t_x")
        order = []

        async def call(name, turn):
            await h.wait_trial("coder", turn_id=turn, deadline=None)
            order.append(name)

        tasks = [asyncio.ensure_future(call(name, turn)) for name, turn in (("a", "t_a"), ("b", "t_b"))]
        await spin()
        assert order == ["a"]
        hx.fail(turn="t_a")  # the trial failed: open again, for twice as long
        await spin()
        assert order == ["a", "b"] and clock.now >= start + 30 + 60  # b is the next trial
        h.record("coder", ok=True, turn_id="t_b")
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_trial_goes_to_another_turn_than_the_one_that_opened_the_breaker(hx):
    async def go():
        h, clock = hx.h, hx.clock
        hx.fail(n=2, turn="t_poison")
        order = []

        async def call(name, turn):
            await h.wait_trial("coder", turn_id=turn, deadline=None)
            order.append(name)

        # the turn that opened the breaker asks first, twice; another turn arrives after it
        tasks = [asyncio.ensure_future(call(name, turn))
                 for name, turn in (("poison-1", "t_poison"), ("poison-2", "t_poison"), ("other", "t_b"))]  # fmt: skip
        await spin()
        assert order == ["other"]  # the oldest of the calls that belong to another turn
        h.record("coder", ok=True, turn_id="t_b")
        await asyncio.gather(*tasks)
        assert order == ["other", "poison-1", "poison-2"]

        # with nobody else waiting, the turn that opened it is the trial itself
        hx.fail(n=2, turn="t_poison")
        await asyncio.wait_for(h.wait_trial("coder", turn_id="t_poison", deadline=None), 2)
        assert hx.state() == "probing"

    asyncio.run(go())


def test_wait_trial_ends_at_the_deadline(hx):
    async def go():
        h, clock = hx.h, hx.clock
        hx.fail(n=2)
        with pytest.raises(hx.WallExceeded):
            await h.wait_trial("coder", turn_id="t_a", deadline=clock.now + 10)  # the trial is 30 s away
        assert clock.sleeps == []  # it does not sleep towards a deadline it cannot make
        clock.now += 30
        assert h.admit("coder", turn_id="t_b") is None  # somebody's trial is in flight ...
        waiting = asyncio.ensure_future(h.wait_trial("coder", turn_id="t_a", deadline=clock.now + 5))
        await spin()
        assert not waiting.done()
        clock.now += 6  # ... and it has not answered when this call's deadline passes
        h.tick()
        with pytest.raises(hx.WallExceeded):
            await asyncio.wait_for(waiting, 2)
        # a waiter that left is no longer in line
        h.record("coder", ok=True, turn_id="t_b")
        assert h.admit("coder", turn_id="t_c") is None

    asyncio.run(go())


def test_a_waiting_call_leaves_when_another_model_answers_or_is_released(hx, kit):
    """`may_leave` is asked again when the state of another model changes, not only when a time has passed."""
    async def go():
        for change in ("answer", "release"):
            clock = kit.VirtualClock()
            h = hx.ModelHealth(hx.index, clock, sleep=clock.sleep)
            h.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_a")
            if change == "answer":
                h.record("coder", ok=False, kind="http_unavailable", turn_id="t_a")
                h.record("coder", ok=False, kind="http_unavailable", turn_id="t_a")
            else:
                h.hold("coder", "down")
            began = clock()

            def may_leave(h=h):
                return "coder" if h.usable("coder") is None else False

            waiting = asyncio.ensure_future(h.wait_trial("coder-fast", turn_id="t_b", deadline=None, may_leave=may_leave))
            await asyncio.sleep(5)
            assert not waiting.done()
            if change == "answer":  # a call that was in flight when the breaker opened
                h.record("coder", ok=True, turn_id="t_c")
            else:
                h.hold("coder", None)
            with pytest.raises(hx.ModelDown) as caught:
                await waiting
            assert caught.value.cut_short and caught.value.why == "breaker_open" and clock() - began == 5
            assert h.usable("coder-fast") == "breaker_open"  # no trial was claimed

    kit.run_virtual(go())


def test_a_cancelled_waiter_gives_its_place_to_the_next(hx):
    async def go():
        h = hx.h
        hx.fail(n=2, turn="t_x")
        hx.clock.now += 30
        assert h.admit("coder", turn_id="t_x") is None  # a trial in flight
        first = asyncio.ensure_future(h.wait_trial("coder", turn_id="t_a", deadline=None))
        second = asyncio.ensure_future(h.wait_trial("coder", turn_id="t_b", deadline=None))
        await spin()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        hx.fail(turn="t_x")  # the trial failed; the next one belongs to the call that is still waiting
        await asyncio.wait_for(second, 2)
        assert hx.state() == "probing"

    asyncio.run(go())


def test_a_down_hold_sends_nothing_until_it_is_released_or_twelve_hours_passed(hx):
    async def go():
        h, clock = hx.h, hx.clock
        start = clock.now
        h.hold("coder-fast", "down")
        assert h.admit("coder-fast") == "held" and h.usable("coder-fast") == "held"
        assert h.retry_in("coder-fast") is None  # no trial is coming
        snap = h.snapshot("coder-fast")
        assert (snap["state"], snap["hold"], snap["held_until"], snap["retry_in_s"]) == ("down", "down", start + 43_200, None)
        with pytest.raises(hx.ModelDown) as caught:
            await h.wait_trial("coder-fast", turn_id="t_a", deadline=None)
        assert caught.value.why == "held" and caught.value.retry_in_s is None
        assert caught.value.message == "coder-fast is switched off by an admin"
        clock.now += 43_199
        assert h.admit("coder-fast") == "held"
        clock.now += 1
        assert h.admit("coder-fast") is None and h.holds() == {} and hx.state("coder-fast") == "up"
        # released by hand, and a waiter is told
        h.hold("coder", "down", until=clock.now + 600)
        assert h.holds() == {"coder": {"kind": "down", "until": clock.now + 600}}
        h.hold("coder", None)
        assert h.admit("coder") is None and h.holds() == {} and h.snapshot("coder")["hold"] is None

    asyncio.run(go())


def test_a_probe_hold_tries_one_real_call_every_five_minutes(hx):
    h, clock = hx.h, hx.clock
    h.hold("coder-fast", "probe")
    assert h.holds() == {"coder-fast": {"kind": "probe", "until": None}}
    assert h.admit("coder-fast") == "held" and h.retry_in("coder-fast") == 300
    assert hx.state("coder-fast") == "down"  # the model counts as down
    clock.now += 299
    assert h.usable("coder-fast") == "held"
    clock.now += 1
    assert h.usable("coder-fast") is None
    assert h.admit("coder-fast", turn_id="t_a") is None  # the one real call
    assert h.admit("coder-fast", turn_id="t_b") == "held" and h.retry_in("coder-fast") == 300
    # a failed trial changes nothing: the hold stays, and the breaker's own open time is not what counts
    h.record("coder-fast", ok=False, kind="first_byte_timeout", turn_id="t_a")
    snap = h.snapshot("coder-fast")
    assert (snap["state"], snap["hold"], snap["retry_in_s"]) == ("down", "probe", 300)
    clock.now += 300
    assert h.admit("coder-fast", turn_id="t_b") is None
    assert hx.state("coder-fast") == "down"


def test_probe_hold_releases_itself_on_the_first_answer(hx):
    async def go():
        h, clock = hx.h, hx.clock
        h.hold("coder-fast", "probe")
        # a run with no other model waits for the probe; nobody has to switch the model back on
        waiting = asyncio.ensure_future(h.wait_trial("coder-fast", turn_id="t_a", deadline=clock.now + 900))
        await spin()
        assert waiting.done() and clock.sleeps == [300]  # it is the trial
        await waiting
        h.record("coder-fast", ok=True, turn_id="t_a")
        assert h.holds() == {} and hx.state("coder-fast") == "up" and h.admit("coder-fast") is None
        assert h.snapshot("coder-fast")["hold"] is None

    asyncio.run(go())


def test_holds_round_trip_through_holds(hx):
    h, clock = hx.h, hx.clock
    h.hold("coder-fast", "probe")
    h.hold("coder", "down")
    stored = h.holds()
    assert stored == {"coder-fast": {"kind": "probe", "until": None}, "coder": {"kind": "down", "until": clock.now + 43_200}}
    # a restart: every model is up, except the ones an admin holds
    again = hx.ModelHealth(hx.index, clock)
    stored["frontier/claude-fable-5-2"] = {"kind": "down", "until": clock.now - 1}  # its time has passed: dropped
    for model, hold in stored.items():
        again.hold(model, hold["kind"], hold["until"])
    assert again.holds() == h.holds()
    assert again.admit("coder") == "held" and again.admit("coder-fast") == "held"
    assert again.admit("frontier/claude-fable-5-2") is None
    with pytest.raises(ValueError):
        again.hold("ghost", "down")  # a model the index does not list
    with pytest.raises(ValueError):
        again.hold("coder", "sideways")
    again.hold("coder", "probe")  # the kind can be changed
    assert again.holds()["coder"] == {"kind": "probe", "until": None}


def test_a_hold_keeps_what_the_breaker_knew(hx):
    h = hx.h
    hx.fail(n=2)
    h.hold("coder", "down")
    assert h.snapshot("coder")["state"] == "down"
    h.hold("coder", None)
    assert h.admit("coder") == "breaker_open"  # the release is not a verdict about the model


def test_a_hold_is_no_transition_of_the_breaker(hx):
    none = {"up": 0, "down": 0, "probing": 0}
    h, clock = hx.h, hx.clock
    for kind in ("down", "probe"):
        h.hold("coder", kind)
        snap = h.snapshot("coder")
        assert (snap["state"], snap["transitions"]) == ("down", none)
        h.hold("coder", None)
        assert h.snapshot("coder")["transitions"] == none and hx.state() == "up"
    h.hold("coder-fast", "probe")
    clock.now += 300
    assert h.admit("coder-fast", turn_id="t_a") is None
    h.record("coder-fast", ok=True, turn_id="t_a")  # the probe's answer releases the hold
    assert h.snapshot("coder-fast")["transitions"] == none
    # a model that stopped answering is counted once, whatever an admin does to it meanwhile
    hx.fail(n=2)
    h.hold("coder", "down")
    h.hold("coder", None)
    assert h.snapshot("coder")["transitions"] == {"up": 0, "down": 1, "probing": 0}


def test_a_hold_set_while_the_trial_is_in_flight_does_not_wedge_the_breaker(hx):
    # Game mode: the GPU goes off, a trial hangs, the admin sets the hold, the trial fails, the hold goes.
    for kind in ("down", "probe"):
        h, clock = hx.ModelHealth(hx.index, hx.clock, sleep=hx.clock.sleep), hx.clock
        for _ in range(2):
            h.record("coder", ok=False, kind="http_unavailable", turn_id="t_a")
        clock.now += 31
        assert h.admit("coder", turn_id="t_b") is None  # the trial
        h.hold("coder", kind)
        assert h.admit("coder", turn_id="t_c") == "held"  # also a `probe` hold starts no second call meanwhile
        h.record("coder", ok=False, kind="first_byte_timeout", turn_id="t_b")
        h.hold("coder", None)
        assert h.admit("coder", turn_id="t_c") == "breaker_open" and h.retry_in("coder") == 60  # a failed trial
        clock.now += 60
        assert h.snapshot("coder")["state"] == "probing" and h.usable("coder") is None
        assert h.admit("coder", turn_id="t_c") is None  # the next trial
        h.record("coder", ok=True, turn_id="t_c")
        assert h.snapshot("coder")["state"] == "up"


def test_a_trial_given_back_under_a_hold_leaves_the_breaker_open_not_half_open(hx):
    for kind in ("down", "probe"):
        h, clock = hx.ModelHealth(hx.index, hx.clock, sleep=hx.clock.sleep), hx.clock
        for _ in range(2):
            h.record("coder", ok=False, kind="http_unavailable", turn_id="t_a")
        clock.now += 31
        assert h.admit("coder", turn_id="t_b") is None
        h.hold("coder", kind)
        h.record("coder", ok=False, kind=None, turn_id="t_b")  # the trial was stopped
        h.hold("coder", None)
        assert h.usable("coder") is None and h.admit("coder", turn_id="t_c") is None  # the trial is free
        assert h.admit("coder", turn_id="t_d") == "half_open_busy"


def test_a_down_hold_that_expires_after_its_trial_failed_does_not_wedge_the_breaker(hx):
    h, clock = hx.h, hx.clock
    hx.fail(n=2)
    clock.now += 31
    assert h.admit("coder", turn_id="t_b") is None
    h.hold("coder", "down")
    h.record("coder", ok=False, kind="idle_timeout", turn_id="t_b")
    clock.now += 43_200
    assert h.holds() == {} and h.usable("coder") is None
    assert h.admit("coder", turn_id="t_c") is None and h.admit("coder", turn_id="t_d") == "half_open_busy"


def test_another_call_of_the_trial_s_turn_does_not_give_the_trial_back(hx):
    h, clock = hx.h, hx.clock
    fable = "frontier/claude-fable-5-2"  # three slots: one turn can have two calls out on it
    assert h.admit(fable, turn_id="t_t") is None  # call Y, before the breaker opens
    h.record(fable, ok=False, kind="http_unavailable", turn_id="t_o")
    h.record(fable, ok=False, kind="http_unavailable", turn_id="t_o")
    clock.now += 31
    assert h.admit(fable, turn_id="t_t") is None  # call X of the same turn: the trial
    h.record(fable, ok=False, kind=None, turn_id="t_t")  # one of the two got a 400 or was stopped
    assert h.admit(fable, turn_id="t_u") == "half_open_busy"  # no second trial
    assert h.snapshot(fable)["state"] == "probing"
    h.record(fable, ok=False, kind=None, turn_id="t_t")  # the other one too: now the trial is free
    assert h.admit(fable, turn_id="t_u") is None
    h.record(fable, ok=True, turn_id="t_u")
    assert h.snapshot(fable)["state"] == "up"
    # the count does not outlive the calls: a later lone trial of that turn is given back at once
    h.record(fable, ok=False, kind="http_unavailable", turn_id="t_o")
    h.record(fable, ok=False, kind="http_unavailable", turn_id="t_o")
    clock.now += 31
    assert h.admit(fable, turn_id="t_t") is None
    h.record(fable, ok=False, kind=None, turn_id="t_t")
    assert h.admit(fable, turn_id="t_u") is None


def test_random_holds_and_answers_never_leave_half_open_without_a_trial(hx):
    import random

    kinds = [None, "http_unavailable", "first_byte_timeout", "idle_timeout", "http_500", "http_429"]
    for seed in range(40):
        rng = random.Random(seed)
        h, clock = hx.ModelHealth(hx.index, hx.clock, sleep=hx.clock.sleep), hx.clock
        out = []  # the admitted calls that have not reported: turn ids
        for _ in range(300):
            roll = rng.random()
            if roll < 0.35:
                turn = f"t_{rng.randrange(4)}"
                if h.admit("coder", turn_id=turn) is None:
                    out.append(turn)
            elif roll < 0.7 and out:
                turn = out.pop(rng.randrange(len(out)))
                if rng.random() < 0.3:
                    h.record("coder", ok=True, turn_id=turn)
                else:
                    h.record("coder", ok=False, kind=rng.choice(kinds), turn_id=turn)
            elif roll < 0.8:
                h.hold("coder", rng.choice(["down", "probe", None]))
            else:
                clock.now += rng.choice([1, 31, 301, 43_201])
            state = h._get("coder")
            assert state.state != "half_open" or (state.trial and out), seed
        h.hold("coder", None)
        while out:
            h.record("coder", ok=False, kind=None, turn_id=out.pop())
        clock.now += 301
        assert h.usable("coder") is None, seed  # nothing in flight: a call is admitted


def test_probe_hold_is_not_released_by_a_call_that_was_sent_before_it(hx):
    h, clock = hx.h, hx.clock
    assert h.admit("coder-fast", turn_id="t_a") is None and h.admit("coder-fast", turn_id="t_c") is None
    h.hold("coder-fast", "probe")  # the admin, just before the GPU goes away; two calls are still out
    h.record("coder-fast", ok=True, turn_id="t_a")
    assert h.holds() == {"coder-fast": {"kind": "probe", "until": None}}
    snap = h.snapshot("coder-fast")
    assert (snap["state"], snap["hold"]) == ("down", "probe") and h.admit("coder-fast", turn_id="t_a") == "held"
    clock.now += 300
    assert h.admit("coder-fast", turn_id="t_b") is None  # the hold's own trial
    # the other early call answers while the trial is out: the hold stays, and so does the trial
    h.record("coder-fast", ok=True, turn_id="t_c")
    assert h.holds() != {} and h.admit("coder-fast", turn_id="t_d") == "held"
    h.record("coder-fast", ok=True, turn_id="t_b")
    assert h.holds() == {} and hx.state("coder-fast") == "up" and h.admit("coder-fast", turn_id="t_d") is None


def test_probe_hold_set_during_the_breaker_s_trial_outlives_that_trial(hx):
    h, clock = hx.h, hx.clock
    hx.fail("coder-fast", kind="first_byte_timeout")
    clock.now += 30
    assert h.admit("coder-fast", turn_id="t_a") is None and hx.state("coder-fast") == "probing"
    h.hold("coder-fast", "probe")
    h.record("coder-fast", ok=True, turn_id="t_a")  # the breaker closes; the hold was not this call's to release
    assert h.snapshot("coder-fast")["hold"] == "probe" and h.admit("coder-fast", turn_id="t_b") == "held"
    clock.now += 300
    assert h.admit("coder-fast", turn_id="t_b") is None
    h.record("coder-fast", ok=True, turn_id="t_b")
    assert h.holds() == {} and hx.state("coder-fast") == "up"


def test_the_late_failure_of_an_earlier_call_is_not_the_trial_s(hx):
    h, clock = hx.h, hx.clock
    for turn in ("t_3", "t_1", "t_1"):  # admitted while closed; two of them sit in the model's slot queue
        assert h.admit("coder-fast", turn_id=turn) is None
    h.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_3")  # opens: the model is intermittent
    h.record("coder-fast", ok=False, kind="idle_timeout", turn_id="t_1")  # already open: nothing changes
    clock.now += 31
    assert h.admit("coder-fast", turn_id="t_2") is None and h._get("coder-fast").state == "half_open"  # the trial
    h.record("coder-fast", ok=False, kind="idle_timeout", turn_id="t_1")  # the other early call, only now
    state = h._get("coder-fast")
    assert (state.state, state.trial, state.trial_turn, state.open_s) == ("half_open", True, "t_2", 30.0)
    snap = h.snapshot("coder-fast")
    assert (snap["failures"], snap["last_error"]) == (3, "idle_timeout")  # it is counted; it is not the verdict
    clock.now += 301
    assert h.admit("coder-fast", turn_id="t_1") == "half_open_busy"  # exactly one trial is in flight
    h.record("coder-fast", ok=False, kind="first_byte_timeout", turn_id="t_2")  # the trial's own answer
    assert hx.state("coder-fast") == "down" and h.retry_in("coder-fast") == 60.0
    clock.now += 60
    assert h.admit("coder-fast", turn_id="t_1") is None


def test_a_failure_of_the_trial_s_turn_is_the_verdict_only_when_its_last_call_reported(hx):
    h, clock = hx.h, hx.clock
    fable = "frontier/claude-fable-5-2"
    assert h.admit(fable, turn_id="t_t") is None  # before the breaker opens
    hx.fail(fable, turn="t_o", n=2)
    clock.now += 31
    assert h.admit(fable, turn_id="t_t") is None  # the trial, of the same turn
    h.record(fable, ok=False, kind="http_unavailable", turn_id="t_t")  # one of the two: which is not known
    assert h._get(fable).state == "half_open" and h.admit(fable, turn_id="t_u") == "half_open_busy"
    clock.now += 301
    assert h.admit(fable, turn_id="t_u") == "half_open_busy"
    h.record(fable, ok=False, kind=None, turn_id="t_t")  # the other was stopped: a trial of this turn did fail
    assert hx.state(fable) == "down" and h.retry_in(fable) == 60.0
    # and when the other one is answered, the model answers
    clock.now += 60
    assert h.admit(fable, turn_id="t_t") is None and h.admit(fable, turn_id="t_t") == "half_open_busy"
    h.record(fable, ok=True, turn_id="t_t")
    assert hx.state(fable) == "up"


def test_the_late_failure_of_an_earlier_call_does_not_free_a_probe_in_flight(hx):
    h, clock = hx.h, hx.clock
    assert h.admit("coder-fast", turn_id="t_1") is None  # sent before the hold
    h.hold("coder-fast", "probe")
    clock.now += 301
    assert h.admit("coder-fast", turn_id="t_2") is None  # the probe
    h.record("coder-fast", ok=False, kind="idle_timeout", turn_id="t_1")
    assert h.admit("coder-fast", turn_id="t_3") == "held"
    clock.now += 301
    assert h.admit("coder-fast", turn_id="t_3") == "held"  # the first probe has not reported
    h.record("coder-fast", ok=False, kind="first_byte_timeout", turn_id="t_2")  # a failed probe changes nothing
    assert h.holds() == {"coder-fast": {"kind": "probe", "until": None}}
    assert h.admit("coder-fast", turn_id="t_3") is None  # the next one was due


def test_random_calls_never_put_two_trials_in_flight(hx):
    """Every call is tagged here, which `record` cannot see: a trial is claimed only when the one before
    it has reported, whatever the calls that were admitted before the breaker opened do meanwhile."""
    import random

    kinds = [None, "http_unavailable", "first_byte_timeout", "idle_timeout", "http_500", "http_429"]
    for model in ("coder-fast", "frontier/claude-fable-5-2"):
        for seed in range(150):
            rng = random.Random(seed)
            h, clock = hx.ModelHealth(hx.index, hx.clock, sleep=hx.clock.sleep), hx.clock
            out = []  # [turn, is a trial]
            for _ in range(200):
                roll = rng.random()
                state = h._get(model)
                if roll < 0.4:
                    turn = f"t_{rng.randrange(3)}"
                    before = (state.trial,)
                    if h.admit(model, turn_id=turn) is None:
                        claimed = state.trial and not before[0]
                        if claimed:
                            assert not any(trial for _, trial in out), (model, seed)
                        out.append([turn, bool(claimed)])
                elif roll < 0.8 and out:
                    turn, _ = out.pop(rng.randrange(len(out)))
                    if rng.random() < 0.25:
                        h.record(model, ok=True, turn_id=turn)
                        if not state.trial:  # an answer closes the breaker: the call that was its trial is one of many
                            for call in out:
                                call[1] = False
                    else:
                        h.record(model, ok=False, kind=rng.choice(kinds), turn_id=turn)
                elif roll < 0.85:
                    h.hold(model, rng.choice(["probe", None]))
                    for call in out:
                        call[1] = call[1] and state.trial
                else:
                    clock.now += rng.choice([1, 31, 301])


def test_only_an_intermittent_model_that_answered_is_one_to_move_to(hx):
    h, clock = hx.h, hx.clock
    assert h.usable_for_move("coder-fast") is None and h.usable_for_move("coder") is None
    h.record("coder-fast", ok=False, kind="http_unavailable", turn_id="t_a")
    hx.fail(n=2)
    assert h.usable_for_move("coder-fast") == h.usable_for_move("coder") == "breaker_open"
    clock.now += 31  # both trials are free
    assert h.usable("coder-fast") is None and h.usable_for_move("coder-fast") == "breaker_open"
    assert h.usable_for_move("coder") is None  # expected to be on: its trial is worth a move
    h.hold("coder-fast", "probe")
    clock.now += 301
    assert h.usable("coder-fast") is None and h.usable_for_move("coder-fast") == "held"
    assert h.admit("coder-fast", turn_id="t_b") is None
    h.record("coder-fast", ok=True, turn_id="t_b")
    assert h.usable_for_move("coder-fast") is None
