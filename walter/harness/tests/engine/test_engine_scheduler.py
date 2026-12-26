"""Section 9.10, scheduler: slots per model, one fair queue, worker admission, load."""

import asyncio

import pytest

FABLE = "frontier/claude-fable-5-2"


@pytest.fixture
def sx(kit):
    from web_harness.engine import gateway, model_index, scheduler

    clock = kit.Clock()
    index = model_index.load(kit.INDEX_FILE)

    class Kit:
        WallExceeded = gateway.WallExceeded
        Scheduler = scheduler.Scheduler

        def __init__(self):
            self.clock, self.index = clock, index
            self.s = scheduler.Scheduler(index, clock=clock)
            self.order: list[str] = []
            self.waits: dict[str, int] = {}
            self.tickets: dict[str, object] = {}

        def call(self, name, model="coder", turn="t_a", role="worker", deadline=None, hold=None, scheduler=None):
            """A task that takes a slot, notes its name, and keeps the slot until `hold` is set."""

            async def run():
                async def on_wait(position):
                    assert name not in self.waits, "on_wait is called once"
                    self.waits[name] = position

                async with (scheduler or self.s).slot(model, turn_id=turn, role=role, deadline=deadline,
                                                      on_wait=on_wait) as ticket:  # fmt: skip
                    self.order.append(name)
                    self.tickets[name] = ticket
                    if hold is not None:
                        await hold.wait()

            return asyncio.ensure_future(run())

        def worker(self, name, model="coder", turn="t_a", parallel=4, deadline=None, hold=None):
            async def run():
                async def on_wait(position):
                    assert name not in self.waits, "on_wait is called once"
                    self.waits[name] = position

                async with self.s.worker(model, turn_id=turn, parallel=parallel, deadline=deadline,
                                         on_wait=on_wait) as ticket:  # fmt: skip
                    self.order.append(name)
                    self.tickets[name] = ticket
                    if hold is not None:
                        await hold.wait()

            return asyncio.ensure_future(run())

    return Kit()


async def spin(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


def test_the_per_model_limit(sx):
    async def go():
        gate = asyncio.Event()
        tasks = [sx.call(f"c{i}", "coder", turn=f"t_{i}", hold=gate) for i in range(3)]
        tasks += [sx.call(f"f{i}", FABLE, turn=f"t_{i}", hold=gate) for i in range(2)]
        await spin()
        # coder serves one slot; a frontier route three; the process three
        assert sx.order == ["c0", "f0", "f1"]
        snap = sx.s.snapshot()
        assert snap["gateway"] == {"in_flight": 3, "limit": 3}
        assert snap["models"]["coder"] == {"slots": 1, "in_flight": 1, "queued": 2, "oldest_wait_ms": 0, "runs": 0}
        assert snap["models"][FABLE]["in_flight"] == 2 and snap["models"][FABLE]["slots"] == 3
        assert set(snap["models"]) == set(sx.index.models)
        gate.set()
        await asyncio.gather(*tasks)
        assert sorted(sx.order) == ["c0", "c1", "c2", "f0", "f1"]
        assert sx.s.snapshot()["gateway"]["in_flight"] == 0

    asyncio.run(go())


def test_the_process_limit(sx):
    async def go():
        gates = [asyncio.Event() for _ in range(5)]
        models = [FABLE, FABLE, FABLE, "frontier/gpt-6-luna", "coder"]
        tasks = [sx.call(f"c{i}", model, turn=f"t_{i}", hold=gates[i]) for i, model in enumerate(models)]
        await spin()
        assert sx.order == ["c0", "c1", "c2"]  # three in flight, whatever the models
        assert sx.s.snapshot()["gateway"]["in_flight"] == 3
        gates[0].set()
        await spin()
        assert sx.order == ["c0", "c1", "c2", "c3"]
        for gate in gates:
            gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_a_scheduler_without_an_index_has_only_the_process_limit(sx):
    async def go():
        s = sx.Scheduler(None, total=2, clock=sx.clock)
        gate = asyncio.Event()
        tasks = [sx.call(f"c{i}", "coder", hold=gate, scheduler=s) for i in range(3)]
        await spin()
        assert sx.order == ["c0", "c1"] and s.slots("coder") == 2
        assert s.snapshot() == {"models": {"coder": {"slots": 2, "in_flight": 2, "queued": 1, "oldest_wait_ms": 0, "runs": 0}},
                                "gateway": {"in_flight": 2, "limit": 2}}  # fmt: skip
        gate.set()
        await asyncio.gather(*tasks)
        assert sx.Scheduler(None, clock=sx.clock).total == 3  # GATEWAY_PARALLEL

    asyncio.run(go())


def test_a_slot_is_given_without_waiting_when_one_is_free(sx):
    async def go():
        await sx.call("a")
        ticket = sx.tickets["a"]
        assert (ticket.wait_ms, ticket.position) == (0, 0) and sx.waits == {}

    asyncio.run(go())


def test_root_run_is_served_before_queued_swarm_members(sx):
    async def go():
        first, rest = asyncio.Event(), asyncio.Event()
        rest.set()
        tasks = [sx.call("member-1", turn="t_a", hold=first)]
        await spin()
        tasks += [sx.call(f"member-{i}", turn="t_a") for i in (2, 3, 4)]
        await spin()
        tasks.append(sx.call("root-of-b", turn="t_b", role="root"))  # somebody is watching a root run
        tasks.append(sx.call("root-of-a", turn="t_a", role="root"))
        await spin()
        assert sx.order == ["member-1"]
        first.set()
        await asyncio.gather(*tasks)
        assert sx.order[1:3] == ["root-of-b", "root-of-a"]
        assert sx.order[3:] == ["member-2", "member-3", "member-4"]  # within a turn, first come

    asyncio.run(go())


def test_two_turns_share_a_lane_fairly(sx):
    async def go():
        first = asyncio.Event()
        tasks = [sx.call("a1", turn="t_a", hold=first)]
        await spin()
        tasks += [sx.call(f"a{i}", turn="t_a") for i in (2, 3, 4)]  # one turn's swarm queues first ...
        await spin()
        tasks += [sx.call(f"b{i}", turn="t_b") for i in (1, 2)]  # ... and cannot starve another turn
        await spin()
        first.set()
        await asyncio.gather(*tasks)
        # always the turn that was granted longest ago
        assert sx.order == ["a1", "b1", "a2", "b2", "a3", "a4"]

    asyncio.run(go())


def test_wall_limit_ends_a_run_that_waits_for_a_slot(sx):
    async def go():
        gate = asyncio.Event()
        holder = sx.call("holder", hold=gate)
        await spin()
        waiting = sx.call("late", deadline=sx.clock.now + 10)
        patient = sx.call("patient", deadline=sx.clock.now + 100)
        await spin()
        assert not waiting.done()
        sx.clock.now += 11
        sx.s.tick()
        with pytest.raises(sx.WallExceeded):
            await asyncio.wait_for(waiting, 2)
        # its place is gone: the next in line gets the slot, and nothing leaks
        snap = sx.s.snapshot()["models"]["coder"]
        assert (snap["in_flight"], snap["queued"], snap["oldest_wait_ms"]) == (1, 1, 11_000)
        gate.set()
        await asyncio.gather(holder, patient)
        assert sx.order == ["holder", "patient"] and sx.tickets["patient"].wait_ms == 11_000
        assert sx.s.snapshot()["gateway"]["in_flight"] == 0
        # a deadline that has already passed never waits
        gate.clear()
        holder = sx.call("holder-2", hold=gate)
        await spin()
        with pytest.raises(sx.WallExceeded):
            await sx.call("too-late", deadline=sx.clock.now)
        gate.set()
        await holder

    asyncio.run(go())


def test_a_real_timer_ends_the_wait_when_nobody_ticks(sx):
    async def go():
        import time

        s = sx.Scheduler(sx.index, clock=time.monotonic)
        gate = asyncio.Event()
        holder = sx.call("holder", hold=gate, scheduler=s)
        await spin()
        with pytest.raises(sx.WallExceeded):
            await asyncio.wait_for(sx.call("late", deadline=time.monotonic() + 0.1, scheduler=s), 2)
        gate.set()
        await holder

    asyncio.run(go())


def test_a_cancelled_waiter_frees_its_place(sx):
    async def go():
        gate = asyncio.Event()
        holder = sx.call("holder", hold=gate)
        await spin()
        stopped, kept = sx.call("stopped"), sx.call("kept")
        await spin()
        assert sx.s.snapshot()["models"]["coder"]["queued"] == 2
        stopped.cancel()  # the stop button races every wait
        await asyncio.gather(stopped, return_exceptions=True)
        assert sx.s.snapshot()["models"]["coder"]["queued"] == 1
        gate.set()
        await asyncio.gather(holder, kept)
        assert sx.order == ["holder", "kept"]
        assert sx.s.snapshot() == sx.Scheduler(sx.index, clock=sx.clock).snapshot()  # no slot leaks

    asyncio.run(go())


def test_a_waiter_cancelled_in_the_moment_of_its_grant_leaks_no_slot(sx):
    async def go():
        gate = asyncio.Event()
        holder = sx.call("holder", hold=gate)
        await spin()
        unlucky = sx.call("unlucky")
        await spin()
        gate.set()
        await holder  # the slot is granted to the waiter in this very step ...
        unlucky.cancel()  # ... and its task is cancelled before it ran again
        await asyncio.gather(unlucky, return_exceptions=True)
        assert sx.s.snapshot()["gateway"]["in_flight"] == 0
        await asyncio.wait_for(sx.call("next"), 2)

    asyncio.run(go())


def test_a_cancelled_holder_gives_its_slot_back(sx):
    async def go():
        holder = sx.call("holder", hold=asyncio.Event())
        await spin()
        waiting = sx.call("waiting")
        await spin()
        holder.cancel()  # a stream that breaks, a turn that is stopped
        await asyncio.gather(holder, return_exceptions=True)
        await asyncio.wait_for(waiting, 2)
        assert sx.s.snapshot()["gateway"]["in_flight"] == 0

    asyncio.run(go())


def test_on_wait_is_called_once_with_the_position_that_counts_calls_in_flight(sx):
    async def go():
        gate = asyncio.Event()
        tasks = [sx.call("holder", hold=gate)]
        await spin()
        tasks += [sx.call("second"), sx.call("third")]
        await spin()
        assert sx.waits == {}  # not before SLOT_NOTICE_MS of waiting
        assert (sx.s.snapshot()["models"]["coder"]["queued"]) == 2
        sx.clock.now += 0.2
        sx.s.tick()
        await spin()
        assert sx.waits == {}
        sx.clock.now += 0.05
        sx.s.tick()
        await spin()
        # the calls that will be served before it, the one in flight included
        assert sx.waits == {"second": 1, "third": 2}
        sx.clock.now += 5
        sx.s.tick()
        await spin()
        gate.set()
        await asyncio.gather(*tasks)
        assert sx.waits == {"second": 1, "third": 2}  # never repeated for the same wait
        assert sx.tickets["second"].position == 1 and sx.tickets["third"].position == 2
        assert sx.tickets["second"].wait_ms == 5250 and sx.tickets["holder"].position == 0

    asyncio.run(go())


def test_the_position_of_a_call_that_waits_for_the_process(sx):
    async def go():
        gate = asyncio.Event()
        tasks = [sx.call(f"f{i}", FABLE, hold=gate) for i in range(3)]
        await spin()
        tasks.append(sx.call("local", "coder"))  # its own model is free; the process is not
        await spin()
        sx.clock.now += 1
        sx.s.tick()
        await spin()
        assert sx.waits == {"local": 3}
        gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_a_call_that_did_not_wait_long_is_not_announced(sx):
    async def go():
        gate = asyncio.Event()
        holder = sx.call("holder", hold=gate)
        await spin()
        quick = sx.call("quick")
        await spin()
        sx.clock.now += 0.1
        gate.set()
        await asyncio.gather(holder, quick)
        assert sx.waits == {} and sx.tickets["quick"].wait_ms == 100

    asyncio.run(go())


# --- worker admission -----------------------------------------------------------------------------------
def test_a_turn_starts_no_more_workers_on_a_model_than_it_has_slots(sx):
    async def go():
        gates = [asyncio.Event() for _ in range(4)]
        tasks = [sx.worker(f"w{i}", "coder", hold=gates[i]) for i in range(4)]
        await spin()
        # a one-slot model works for one agent at a time: the others queue, and are told so at once
        assert sx.order == ["w0"] and sx.waits == {"w1": 1, "w2": 2, "w3": 3}
        assert sx.s.snapshot()["models"]["coder"]["runs"] == 4
        for i in range(3):
            sx.clock.now += 60
            gates[i].set()
            await spin()
            assert sx.order == [f"w{n}" for n in range(i + 2)]  # one after the other, each from first call to last
        gates[3].set()
        await asyncio.gather(*tasks)
        assert [sx.tickets[f"w{i}"].wait_ms for i in range(4)] == [0, 60_000, 120_000, 180_000]
        assert sx.s.snapshot()["models"]["coder"]["runs"] == 0

    asyncio.run(go())


def test_three_workers_at_once_on_a_three_slot_model(sx):
    async def go():
        gate = asyncio.Event()
        tasks = [sx.worker(f"w{i}", FABLE, hold=gate) for i in range(5)]
        await spin()
        assert sx.order == ["w0", "w1", "w2"] and sx.waits == {"w3": 3, "w4": 4}
        gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_the_turn_s_own_limit_of_workers(sx):
    async def go():
        gate = asyncio.Event()
        models = [FABLE, FABLE, "coder", "frontier/gpt-6-luna"]
        tasks = [sx.worker(f"w{i}", model, parallel=2, hold=gate) for i, model in enumerate(models)]
        await spin()
        assert sx.order == ["w0", "w1"]  # WORKERS_PARALLEL of the turn, whatever the models
        assert sx.waits == {"w2": 2, "w3": 3}
        gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_a_worker_whose_model_is_free_does_not_wait_behind_one_whose_model_is_busy(sx):
    async def go():
        gates = {name: asyncio.Event() for name in ("fast-1", "coder-1", "fast-2", "coder-2")}
        tasks = [sx.worker(name, "coder-fast" if name.startswith("fast") else "coder", hold=gate)
                 for name, gate in gates.items()]  # fmt: skip
        await spin()
        assert sx.order == ["fast-1", "coder-1"] and sx.waits == {"fast-2": 1, "coder-2": 1}
        gates["coder-1"].set()  # coder is free first: its next worker starts, although fast-2 came before it
        await spin()
        assert sx.order == ["fast-1", "coder-1", "coder-2"]
        for gate in gates.values():
            gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_admission_is_per_turn(sx):
    async def go():
        gate = asyncio.Event()
        tasks = [sx.worker("a", "coder", turn="t_a", hold=gate), sx.worker("b", "coder", turn="t_b", hold=gate)]
        await spin()
        assert sx.order == ["a", "b"] and sx.waits == {}  # two turns share the model call by call, by the rotation
        gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(go())


def test_a_worker_holds_no_call_slot_by_being_admitted(sx):
    async def go():
        gate = asyncio.Event()
        worker = sx.worker("w", "coder", hold=gate)
        await spin()
        await asyncio.wait_for(sx.call("call-of-another-turn", "coder", turn="t_b"), 2)  # it is running tools just now
        gate.set()
        await worker

    asyncio.run(go())


def test_move_after_a_failover(sx):
    async def go():
        gates = [asyncio.Event() for _ in range(3)]
        tasks = [sx.worker("w0", "coder-fast", hold=gates[0]), sx.worker("w1", "coder-fast", hold=gates[1])]
        await spin()
        tasks.append(sx.worker("w2", "coder", hold=gates[2]))
        await spin()
        assert sx.order == ["w0", "w2"] and sx.s.load("coder-fast") == 2 and sx.s.load("coder") == 1
        ticket = sx.tickets["w0"]
        assert ticket.model == "coder-fast"
        ticket.move("coder")  # w0 failed over: its admission is on coder now, without waiting again
        await spin()
        assert ticket.model == "coder" and sx.s.load("coder") == 2 and sx.s.load("coder-fast") == 1
        assert sx.order == ["w0", "w2", "w1"]  # and the place it left on coder-fast went to the next in line
        # a later worker on coder waits behind both
        late = sx.worker("w3", "coder")
        await spin()
        assert sx.waits["w3"] == 2
        for gate in gates:
            gate.set()
        await asyncio.gather(*tasks, late)
        assert sx.s.load("coder") == 0 and sx.s.load("coder-fast") == 0

    asyncio.run(go())


def test_a_queued_worker_ends_at_its_deadline_and_a_cancelled_one_leaves(sx):
    async def go():
        gate = asyncio.Event()
        first = sx.worker("w0", hold=gate)
        await spin()
        late = sx.worker("late", deadline=sx.clock.now + 30)
        stopped = sx.worker("stopped")
        await spin()
        assert sx.s.load("coder") == 3
        sx.clock.now += 31
        sx.s.tick()
        with pytest.raises(sx.WallExceeded):
            await asyncio.wait_for(late, 2)
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)
        assert sx.s.load("coder") == 1
        gate.set()
        await first
        await asyncio.wait_for(sx.worker("next"), 2)
        assert sx.s.load("coder") == 0

    asyncio.run(go())


def test_load_counts_queued_and_admitted_workers(sx):
    async def go():
        gate = asyncio.Event()
        assert sx.s.load("coder") == 0
        workers = [sx.worker(f"w{i}", "coder", turn="t_a", hold=gate) for i in range(3)]
        workers.append(sx.worker("other-turn", "coder", turn="t_b", hold=gate))
        await spin()
        assert sx.order == ["w0", "other-turn"]
        assert sx.s.load("coder") == 4 and sx.s.load("coder-fast") == 0  # queued or admitted, of every turn
        # plus the calls of root runs in flight or queued on it; a worker's own calls add nothing
        calls = [sx.call("root-1", "coder", turn="t_c", role="root", hold=gate),
                 sx.call("root-2", "coder", turn="t_d", role="root", hold=gate),
                 sx.call("call-of-w0", "coder", turn="t_a", role="worker", hold=gate)]  # fmt: skip
        await spin()
        assert sx.s.load("coder") == 6
        gate.set()
        await asyncio.gather(*workers, *calls)
        assert sx.s.load("coder") == 0

    asyncio.run(go())
