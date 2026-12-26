"""Who may call now (ARCHITECTURE.md, section 9.10): slots per model, one fair queue, worker admission.

A gateway call holds one slot of its model and one of the process, from just before the request is sent
until its stream ends or breaks. Among the calls that could be granted: a root run before a worker, then the
turn that was granted longest ago, then first come. A worker run is admitted when its turn runs fewer than
`parallel` workers and fewer workers on the run's model than the model has slots, and keeps that admission
for its whole run, so that a one-slot model works for one agent at a time and keeps its prompt cache.

Nothing here sleeps on a timer of its own that a test would have to wait for: a waiter is woken by a grant,
by a release, or by `tick()`, and then looks at the injected clock; a real timer only makes sure that it
looks again once its notice or its deadline is due.
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from .. import contracts

RECHECK_S = 0.05  # the shortest real wait between two looks at the injected clock
TURNS_REMEMBERED = 256  # of the rotation: turn id -> when it was last granted

OnWait = Callable[[int], Awaitable[None]]


class _Call:
    __slots__ = ("model", "turn_id", "root", "order", "queued_at", "granted", "wake")

    def __init__(self, model: str, turn_id: str, root: bool, order: int, queued_at: float):
        self.model, self.turn_id, self.root, self.order, self.queued_at = model, turn_id, root, order, queued_at
        self.granted = False
        self.wake: asyncio.Future | None = None


class _Worker:
    __slots__ = ("model", "turn_id", "parallel", "order", "queued_at", "admitted", "wake")

    def __init__(self, model: str, turn_id: str, parallel: int, order: int, queued_at: float):
        self.model, self.turn_id, self.parallel, self.order, self.queued_at = model, turn_id, parallel, order, queued_at
        self.admitted = False
        self.wake: asyncio.Future | None = None


def _poke(entry) -> None:
    if entry.wake is not None and not entry.wake.done():
        entry.wake.set_result(None)


class Ticket:
    """One gateway call's slot. `wait_ms`: how long it queued. `position`: the calls served before it when it
    was queued, the ones in flight included (0 when it did not queue)."""

    def __init__(self, scheduler: "Scheduler", model_id: str, turn_id: str, role: str, deadline: float | None,
                 on_wait: OnWait | None):  # fmt: skip
        self._scheduler, self._deadline, self._on_wait = scheduler, deadline, on_wait
        self._call = _Call(model_id, turn_id, role == "root", 0, 0.0)
        self.wait_ms = 0
        self.position = 0

    async def __aenter__(self) -> "Ticket":
        await self._scheduler._enter_call(self)
        return self

    async def __aexit__(self, *exc) -> None:
        self._scheduler._leave_call(self._call)


class WorkerTicket:
    """One worker run's admission. `wait_ms`: how long it queued. `move(model_id)` after a failover."""

    def __init__(self, scheduler: "Scheduler", model_id: str, turn_id: str, parallel: int, deadline: float | None,
                 on_wait: OnWait | None):  # fmt: skip
        self._scheduler, self._deadline, self._on_wait = scheduler, deadline, on_wait
        self._worker = _Worker(model_id, turn_id, max(1, int(parallel)), 0, 0.0)
        self.wait_ms = 0
        self.position = 0

    @property
    def model(self) -> str:
        return self._worker.model

    def move(self, model_id: str) -> None:
        """The run failed over: its admission is now on `model_id`, without waiting again."""
        self._scheduler._move_worker(self._worker, model_id)

    async def __aenter__(self) -> "WorkerTicket":
        await self._scheduler._enter_worker(self)
        return self

    async def __aexit__(self, *exc) -> None:
        self._scheduler._leave_worker(self._worker)


class Scheduler:
    """`index` gives a model's `slots`; without one (or for a model it does not list) only the process limit
    `total` holds."""

    def __init__(self, index=None, total: int | None = None, clock: Callable[[], float] = time.monotonic):
        self._index = index
        self.total = int(total if total is not None else contracts.limit("GATEWAY_PARALLEL"))
        self._clock = clock
        self._notice_s = contracts.limit("SLOT_NOTICE_MS") / 1000.0
        self._order = 0
        self._grants = 0
        self._granted_at: dict[str, int] = {}  # turn id -> the number of its last grant (the rotation)
        self._queue: list[_Call] = []
        self._flying: list[_Call] = []
        self._workers: list[_Worker] = []  # every worker run that has not ended, queued or admitted

    # --- what the index says -----------------------------------------------------------------------------
    def slots(self, model_id: str) -> int:
        model = self._index.models.get(model_id) if self._index is not None else None
        return int(model.slots) if model is not None else self.total

    def _next_order(self) -> int:
        self._order += 1
        return self._order

    # --- gateway calls -----------------------------------------------------------------------------------
    def slot(self, model_id: str, *, turn_id: str, role: str, deadline: float | None,
             on_wait: OnWait | None = None) -> Ticket:  # fmt: skip
        """`async with scheduler.slot(...) as ticket:` around one gateway call. Raises WallExceeded when the
        deadline passes while it waits. `on_wait(position)` is called once, after SLOT_NOTICE_MS of waiting."""
        return Ticket(self, model_id, turn_id, role, deadline, on_wait)

    def _in_flight(self, model_id: str) -> int:
        return sum(1 for call in self._flying if call.model == model_id)

    def _key(self, call: _Call):
        return (not call.root, self._granted_at.get(call.turn_id, 0), call.order)

    def _grantable(self, call: _Call) -> bool:
        return len(self._flying) < self.total and self._in_flight(call.model) < self.slots(call.model)

    def _pump(self) -> None:
        while True:
            ready = [call for call in self._queue if self._grantable(call)]
            if not ready:
                return
            call = min(ready, key=self._key)
            self._queue.remove(call)
            self._flying.append(call)
            call.granted = True
            self._grants += 1
            self._granted_at.pop(call.turn_id, None)
            self._granted_at[call.turn_id] = self._grants
            while len(self._granted_at) > TURNS_REMEMBERED:
                del self._granted_at[next(iter(self._granted_at))]
            _poke(call)

    def _position(self, call: _Call) -> int:
        """The calls that will be served before this one, the ones in flight included."""
        key = self._key(call)
        if self._in_flight(call.model) >= self.slots(call.model):  # it waits for its model
            ahead = sum(1 for other in self._queue if other.model == call.model and self._key(other) < key)
            return self._in_flight(call.model) + ahead
        return len(self._flying) + sum(1 for other in self._queue if self._key(other) < key)

    async def _enter_call(self, ticket: Ticket) -> None:
        call = ticket._call
        call.order, call.queued_at = self._next_order(), self._clock()
        self._queue.append(call)
        self._pump()
        if call.granted:
            return
        ticket.position = self._position(call)
        try:
            await self._wait(call, lambda: call.granted, ticket._deadline, ticket._on_wait,
                             lambda: self._position(call), self._notice_s)  # fmt: skip
        except BaseException:
            self._leave_call(call)  # also when the grant and the cancellation came together: no slot leaks
            raise
        finally:
            ticket.wait_ms = max(0, int(round((self._clock() - call.queued_at) * 1000)))

    def _leave_call(self, call: _Call) -> None:
        if call in self._queue:
            self._queue.remove(call)
        if call in self._flying:
            self._flying.remove(call)
        self._pump()
        for other in self._queue:  # their positions changed, and one of them may be due for its notice
            _poke(other)

    # --- worker admission --------------------------------------------------------------------------------
    def worker(self, model_id: str, *, turn_id: str, parallel: int, deadline: float | None,
               on_wait: OnWait | None = None) -> WorkerTicket:  # fmt: skip
        """`async with scheduler.worker(...) as ticket:` around one worker run. It counts towards `load` from
        the moment it is entered; `on_wait(position)` is called once, at once, when the run has to queue."""
        return WorkerTicket(self, model_id, turn_id, parallel, deadline, on_wait)

    def _admitted(self, turn_id: str, model_id: str | None = None) -> int:
        return sum(1 for w in self._workers
                   if w.admitted and w.turn_id == turn_id and (model_id is None or w.model == model_id))  # fmt: skip

    def _admissible(self, worker: _Worker) -> bool:
        return (self._admitted(worker.turn_id) < worker.parallel
                and self._admitted(worker.turn_id, worker.model) < self.slots(worker.model))  # fmt: skip

    def _admit(self, turn_id: str) -> None:
        """First come within the turn; a run whose model is busy does not hold back one whose model is free."""
        for worker in sorted((w for w in self._workers if w.turn_id == turn_id and not w.admitted),
                             key=lambda w: w.order):  # fmt: skip
            if self._admissible(worker):
                worker.admitted = True
                _poke(worker)

    def _worker_position(self, worker: _Worker) -> int:
        """The workers of the turn that are served before it on what it waits for, the ones at work included."""
        queued = [w for w in self._workers if w.turn_id == worker.turn_id and not w.admitted and w.order < worker.order]
        if self._admitted(worker.turn_id) >= worker.parallel:  # it waits for the turn
            return self._admitted(worker.turn_id) + len(queued)
        return self._admitted(worker.turn_id, worker.model) + sum(1 for w in queued if w.model == worker.model)

    async def _enter_worker(self, ticket: WorkerTicket) -> None:
        worker = ticket._worker
        worker.order, worker.queued_at = self._next_order(), self._clock()
        self._workers.append(worker)
        self._admit(worker.turn_id)
        if worker.admitted:
            return
        ticket.position = self._worker_position(worker)
        try:
            await self._wait(worker, lambda: worker.admitted, ticket._deadline, ticket._on_wait,
                             lambda: ticket.position, 0.0)  # fmt: skip
        except BaseException:
            self._leave_worker(worker)
            raise
        finally:  # a wait that ended without admission was a wait as well
            ticket.wait_ms = max(0, int(round((self._clock() - worker.queued_at) * 1000)))

    def _leave_worker(self, worker: _Worker) -> None:
        if worker in self._workers:
            self._workers.remove(worker)
        self._admit(worker.turn_id)

    def _move_worker(self, worker: _Worker, model_id: str) -> None:
        worker.model = model_id
        self._admit(worker.turn_id)  # its old model has a free place now

    # --- waiting -----------------------------------------------------------------------------------------
    async def _wait(self, entry, done: Callable[[], bool], deadline: float | None, on_wait: OnWait | None,
                    position: Callable[[], int], notice_s: float) -> None:  # fmt: skip
        from .gateway import WallExceeded  # gateway.py imports this module

        noticed = on_wait is None
        loop = asyncio.get_running_loop()
        while not done():
            now = self._clock()
            if deadline is not None and now >= deadline:
                raise WallExceeded()
            if not noticed and now - entry.queued_at >= notice_s:
                noticed = True
                await on_wait(position())
                continue
            due = [] if noticed else [entry.queued_at + notice_s - now]
            if deadline is not None:
                due.append(deadline - now)
            entry.wake = loop.create_future()
            await asyncio.wait({entry.wake}, timeout=max(RECHECK_S, min(due)) if due else None)

    def tick(self) -> None:
        """Make every waiter look at the clock again (a test that moved an injected clock)."""
        for entry in (*self._queue, *self._workers):
            _poke(entry)

    # --- what selection and the admin view read ----------------------------------------------------------
    def load(self, model_id: str) -> int:
        """Worker runs selected onto the model that have not ended (queued for admission or admitted, of every
        turn), plus the calls of root runs in flight or queued on it."""
        workers = sum(1 for w in self._workers if w.model == model_id)
        roots = sum(1 for c in (*self._flying, *self._queue) if c.root and c.model == model_id)
        return workers + roots

    def snapshot(self) -> dict:
        now = self._clock()
        ids = list(self._index.models) if self._index is not None else []
        for entry in (*self._flying, *self._queue, *self._workers):
            if entry.model not in ids:
                ids.append(entry.model)
        models = {}
        for model_id in ids:
            queued = [c for c in self._queue if c.model == model_id]
            oldest = max((now - c.queued_at for c in queued), default=0.0)
            models[model_id] = {"slots": self.slots(model_id), "in_flight": self._in_flight(model_id),
                                "queued": len(queued), "oldest_wait_ms": max(0, int(round(oldest * 1000))),
                                "runs": sum(1 for w in self._workers if w.model == model_id)}  # fmt: skip
        return {"models": models, "gateway": {"in_flight": len(self._flying), "limit": self.total}}
