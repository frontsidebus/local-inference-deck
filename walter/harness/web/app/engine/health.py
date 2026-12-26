"""Is a model answering: a passive circuit breaker per model (ARCHITECTURE.md, section 9.10).

One `ModelHealth` per process, in memory. It sends nothing itself: the gateway reports every attempt
(`record`) and asks before every call (`admit`). A restart starts with every model up, except the models an
admin holds, which the engine reads back from the setting `routing.holds`.

closed (up) -> open (down; probing once the open time has passed) -> half_open (probing: one trial in flight)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Awaitable, Callable

from .. import contracts

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
WHY_OPEN, WHY_BUSY, WHY_HELD = "breaker_open", "half_open_busy", "held"
STATES = ("up", "down", "probing")
RECHECK_S = 0.05  # the shortest real wait between two looks at the injected clock while waiting for an event
TURNS_REMEMBERED = 64  # of the turns that got a 500 from one model


class _State:
    __slots__ = ("state", "failures", "open_s", "open_until", "opened_by", "trial", "trial_turn", "trials", "doubt", "last_error",
                 "hold", "held_until", "probe_at", "streak_429", "fives", "flying", "waiters", "word",
                 "counted", "transitions")  # fmt: skip

    def __init__(self, open_s: float):
        self.state = CLOSED
        self.failures = 0  # consecutive
        self.open_s = open_s  # the open time the next opening gets; doubles with every failed trial
        self.open_until = 0.0
        self.opened_by = ""  # the turn whose failure opened the breaker
        # A trial is in flight: the breaker's (then, and only then, the state is half_open; a hold that is set
        # meanwhile does not change that) or the probe of a `probe` hold.
        self.trial = False
        self.trial_turn = ""
        self.trials = 0  # trials claimed so far: the number of the one in flight, when there is one
        # A call of the trial's turn failed while another call of that turn was out on this model: it may
        # have been the trial. The verdict waits for the turn's last call.
        self.doubt = False
        self.last_error: str | None = None
        self.hold: str | None = None
        self.held_until: float | None = None
        self.probe_at = 0.0  # when the next trial of a `probe` hold may start
        self.streak_429 = 0
        self.fives: dict[str, float] = {}  # turn id -> when it last got a 500
        self.flying: dict[str, int] = {}  # turn id -> its calls that were admitted and have not reported yet
        self.waiters: list[_Waiter] = []  # calls without another model, in arrival order
        self.word = "up"  # what the page is told; a hold reads "down"
        self.counted = "up"  # the same without the hold: the breaker's own state, whose changes are counted
        self.transitions = {word: 0 for word in STATES}


class _Waiter:
    __slots__ = ("turn_id", "movable", "wake")

    def __init__(self, turn_id: str, movable: bool = False):
        self.turn_id = turn_id
        self.movable = movable  # it asks `may_leave`: another model's return is its business
        self.wake: asyncio.Future | None = None


class ModelHealth:
    """`index` gives `intermittent` and `first_byte_s` per model (None: no model has either). With
    `never_opens` the breaker counts and never opens: the default of a gateway that was given no health."""

    def __init__(self, index=None, clock: Callable[[], float] = time.monotonic, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, never_opens: bool = False):  # fmt: skip
        self._index = index
        self._clock, self._sleep = clock, sleep
        self._never_opens = never_opens
        self._failures = int(contracts.limit("BREAKER_FAILURES"))
        self._open_s = float(contracts.limit("BREAKER_OPEN_S"))
        self._open_max_s = float(contracts.limit("BREAKER_OPEN_MAX_S"))
        self._window_500_s = float(contracts.limit("BREAKER_500_WINDOW_S"))
        self._hold_max_s = float(contracts.limit("HOLD_MAX_S"))
        self._models: dict[str, _State] = {}
        self.unreachable = False  # the GATEWAY: true from a connection error until the next response of any kind

    # --- what the index says about a model ---------------------------------------------------------------
    def _model(self, model_id: str):
        return self._index.models.get(model_id) if self._index is not None else None

    def intermittent(self, model_id: str) -> bool:
        model = self._model(model_id)
        return bool(model is not None and model.intermittent)

    def first_byte_s(self, model_id: str) -> float:
        model = self._model(model_id)
        if model is not None and model.first_byte_s is not None:
            return float(model.first_byte_s)
        return float(contracts.limit("FIRST_BYTE_TIMEOUT_S"))

    # --- state -------------------------------------------------------------------------------------------
    def _get(self, model_id: str) -> _State:
        state = self._models.get(model_id)
        if state is None:
            state = self._models[model_id] = _State(self._open_s)
        if state.hold is not None and state.held_until is not None and self._clock() >= state.held_until:
            state.hold, state.held_until = None, None  # a hold whose time has passed is dropped
            state.trial = state.state == HALF_OPEN and state.trial
            self._wake(state)
        return state

    def _word(self, state: _State) -> str:
        return "down" if state.hold is not None else self._breaker_word(state)

    def _breaker_word(self, state: _State) -> str:
        if state.state == CLOSED:
            return "up"
        if state.state == HALF_OPEN or self._clock() >= state.open_until:
            return "probing"
        return "down"

    def _touch(self, state: _State) -> None:
        state.word = self._word(state)
        counted = self._breaker_word(state)
        if counted != state.counted:  # an admin's hold is no outage: it is `hold`, and never a transition
            state.counted = counted
            state.transitions[counted] += 1

    @staticmethod
    def _wake(state: _State) -> None:
        for waiter in state.waiters:
            if waiter.wake is not None and not waiter.wake.done():
                waiter.wake.set_result(None)

    def _preferred(self, state: _State) -> _Waiter | None:
        """Who is the trial: the oldest waiting call of a turn OTHER than the one whose failure opened the
        breaker, if there is one. A turn that keeps sending a poisoned request cannot re-arm it ahead of all."""
        for waiter in state.waiters:
            if waiter.turn_id != state.opened_by:
                return waiter
        return state.waiters[0] if state.waiters else None

    def _judge(self, state: _State, waiter: _Waiter | None, claim: bool, turn_id: str) -> str | None:
        now = self._clock()
        if state.hold == "down":
            return WHY_HELD
        if state.hold == "probe":
            if state.trial or now < state.probe_at:
                return WHY_HELD
            if claim:
                self._claim(state, turn_id)
                state.probe_at = now + self._open_max_s
            return None
        if state.state == CLOSED:
            return None
        if state.state == HALF_OPEN:
            return WHY_BUSY
        if now < state.open_until:
            return WHY_OPEN
        if claim:
            preferred = self._preferred(state)
            if preferred is not None and preferred is not waiter:
                return WHY_BUSY  # the trial belongs to a call that has waited for it
            state.state = HALF_OPEN
            self._claim(state, turn_id)
        return None

    @staticmethod
    def _claim(state: _State, turn_id: str) -> None:
        state.trial, state.trial_turn, state.doubt = True, turn_id, False
        state.trials += 1

    def admit(self, model_id: str, *, turn_id: str = "") -> str | None:
        """None: send the call (when the breaker was open and its time has passed, this call is the trial).
        Else why not: "breaker_open" | "half_open_busy" | "held"."""
        state = self._get(model_id)
        why = self._judge(state, None, True, turn_id)
        if why is None:
            state.flying[turn_id] = state.flying.get(turn_id, 0) + 1
        self._touch(state)
        return why

    def trial(self, model_id: str) -> int:
        """The number of the trial in flight on the model, 0 when there is none. Asked right after a call was
        admitted it is that call's own: no call is admitted beside a trial."""
        state = self._get(model_id)
        return state.trials if state.trial else 0

    def readmit(self, model_id: str, *, turn_id: str = "", trial: int = 0) -> str | None:
        """The answer of `admit` once more, for a call that was admitted, then queued for its slot, and is
        about to be sent. `trial`: what `trial()` said when it was admitted. None: send it (it is the trial
        when the breaker opened meanwhile and its time has passed). Else why not; the caller then gives the
        admission back with `record(ok=False, kind=None)`."""
        state = self._get(model_id)
        if trial and state.trial and state.trials == trial \
                and (state.hold is None or (state.hold == "probe" and state.state != HALF_OPEN)):
            return None  # its own trial, and no hold was set since
        why = self._judge(state, None, True, turn_id)
        self._touch(state)
        return why

    def usable(self, model_id: str) -> str | None:
        """The answer of `admit` without claiming the trial (for selection)."""
        state = self._get(model_id)
        self._touch(state)
        return self._judge(state, None, False, "")

    def usable_for_move(self, model_id: str) -> str | None:
        """The answer of `usable` for a run that would leave its model for this one (9.10 "Failover"). The free
        trial of a model that is expected to be off is no target: the run would spend its one failover there
        and could not come back. Such a model has to have answered."""
        why = self.usable(model_id)
        if why is None and self.intermittent(model_id):
            state = self._get(model_id)
            if self._word(state) != "up":
                return WHY_HELD if state.hold is not None else WHY_OPEN
        return why

    def retry_in(self, model_id: str) -> float | None:
        """Seconds until a trial may start; None when the model is up, or held `down`."""
        state = self._get(model_id)
        now = self._clock()
        if state.hold == "down":
            return None
        if state.hold == "probe":
            return max(0.0, state.probe_at - now)
        if state.state == CLOSED:
            return None
        if state.state == HALF_OPEN:
            return 0.0
        return max(0.0, state.open_until - now)

    def _next_change(self, but: str) -> float | None:
        """When the state of a model other than `but` next changes by the clock alone: a trial becomes free or
        a hold ends. None: only an answer or an admin can change one."""
        now = self._clock()
        times = []
        for model_id in list(self._models):
            if model_id == but:
                continue
            state = self._get(model_id)
            if state.hold is not None and state.held_until is not None:
                times.append(state.held_until)
            if state.hold == "probe":
                times.append(state.probe_at)
            elif state.hold is None and state.state == OPEN:
                times.append(state.open_until)
        return min((at for at in times if at > now), default=None)

    async def wait_trial(self, model_id: str, *, turn_id: str, deadline: float | None,
                         may_leave: Callable[[], str | bool] | None = None) -> None:  # fmt: skip
        """For a call with no other model: returns when `admit` answers None for it (it then IS admitted, and
        is the trial when the breaker was open). Calls queue in arrival order behind a trial in flight. Raises
        WallExceeded when the wait would pass the deadline, ModelDown("held") for a `down` hold.
        `may_leave`: can the run move to another model now (9.1). It is asked at the start and whenever the
        state of another model may have changed; ModelDown with `cut_short` when it can."""
        from .gateway import ModelDown, WallExceeded  # gateway.py imports this module

        state = self._get(model_id)
        waiter = _Waiter(turn_id, may_leave is not None)
        state.waiters.append(waiter)
        try:
            while True:
                state = self._get(model_id)
                why = self._judge(state, waiter, True, turn_id)
                self._touch(state)
                if why is None:
                    state.flying[turn_id] = state.flying.get(turn_id, 0) + 1
                    return
                if state.hold == "down":
                    raise ModelDown(WHY_HELD, None, model_id)
                if may_leave is not None and may_leave():
                    down = ModelDown(why, self.retry_in(model_id), model_id)
                    down.cut_short = True
                    raise down
                now = self._clock()
                if deadline is not None and now >= deadline:
                    raise WallExceeded()
                if state.hold == "probe":
                    wait = None if state.trial else state.probe_at - now
                elif state.state == OPEN and now < state.open_until:
                    wait = state.open_until - now
                else:
                    wait = None  # a trial is in flight, or it belongs to a call ahead: wait for its answer
                if wait is not None and deadline is not None and now + wait > deadline:
                    raise WallExceeded()
                look = self._next_change(model_id) if may_leave is not None else None
                if look is not None and (deadline is None or look < deadline):
                    wait = look - now if wait is None else min(wait, look - now)
                waiter.wake = asyncio.get_running_loop().create_future()
                if wait is not None:
                    # A wait that is expected to pass: on the injected sleep, never beyond the wall limit.
                    timer = asyncio.ensure_future(self._sleep(wait))
                    try:
                        await asyncio.wait({timer, waiter.wake}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        timer.cancel()
                        await asyncio.gather(timer, return_exceptions=True)
                else:
                    # A wait for somebody else's answer: woken by `record` and `hold`; the deadline is looked
                    # at on the injected clock, at the latest when it has passed in real time.
                    timeout = None if deadline is None else max(RECHECK_S, deadline - now)
                    await asyncio.wait({waiter.wake}, timeout=timeout)
        finally:
            if waiter in state.waiters:
                state.waiters.remove(waiter)
            self._wake(state)  # the next in line looks again (this one may have been the preferred trial)

    def _back(self, model_id: str) -> None:
        """The model changed: when a call may go to it now, the ones that wait for another model and could
        move look again."""
        if self.usable(model_id) is not None:
            return
        for other, state in self._models.items():
            for waiter in state.waiters if other != model_id else ():
                if waiter.movable and waiter.wake is not None and not waiter.wake.done():
                    waiter.wake.set_result(None)

    def tick(self) -> None:
        """Make every waiting call look at the clock again (a test that moved an injected clock)."""
        for state in self._models.values():
            self._wake(state)

    # --- reports -----------------------------------------------------------------------------------------
    def record(self, model_id: str, *, ok: bool, kind: str | None = None, turn_id: str = "") -> None:
        """One attempt ended. `ok`: answered with 200 by the model itself. Otherwise `kind` is one of
        contracts.FAILURE_KINDS, or None for an end that says nothing about the model (a 400, a 429 with
        Retry-After, a connection error, a breaker-fallback answer, a cancelled call): that only gives a claimed
        trial back."""
        state = self._get(model_id)
        left = state.flying.get(turn_id, 0) - 1  # the turn's other calls on this model that are still out
        if left > 0:
            state.flying[turn_id] = left
        else:
            state.flying.pop(turn_id, None)
        try:
            if ok:
                state.streak_429 = 0
                state.failures = 0
                state.open_s = self._open_s
                if state.hold == "probe" and state.state != HALF_OPEN:
                    # The first answer releases the hold by itself: the answer to the hold's OWN trial. A
                    # call that was sent before the hold was set says nothing about the model after it (the
                    # admin sets the hold just before the GPU goes away), and leaves a trial in flight alone.
                    if state.trial and state.trial_turn == turn_id:
                        state.hold, state.held_until = None, None
                        state.trial, state.trial_turn = False, ""
                else:
                    state.trial, state.trial_turn = False, ""  # the breaker's trial, if one was in flight
                state.state = CLOSED
                return
            counted = kind in contracts.FAILURE_KINDS
            if kind == "http_429":
                # pacing, not health; except for a model that is expected to be off: the second in a row
                state.streak_429 += 1
                counted = self.intermittent(model_id) and state.streak_429 >= 2
            else:
                state.streak_429 = 0
            if kind == "http_500":
                # only when ANOTHER turn also got a 500 from this model lately: one turn's bad request must
                # not take the model away from everybody
                now = self._clock()
                others = [t for t, at in state.fives.items() if t != turn_id and now - at <= self._window_500_s]
                state.fives[turn_id] = now
                while len(state.fives) > TURNS_REMEMBERED:
                    del state.fives[next(iter(state.fives))]
                counted = bool(others)
            # Whose call was it? `record` is told the turn, not the call: with a trial in flight, an end is
            # the trial's only when it is the last call of the trial's turn that is out on this model.
            mine = state.trial and state.trial_turn == turn_id
            if not counted and not (mine and left <= 0 and state.doubt):
                if left <= 0:
                    # Only when no other call of the trial's turn is out on this model: which of them ended is
                    # not known here, and a trial given back while it is in flight would admit a second one.
                    self._give_back(state, turn_id)
                return
            if counted:
                state.last_error = kind
                state.failures += 1
            now = self._clock()
            if state.trial:
                # A trial is in flight (the breaker's, or a probe hold's). The late failure of a call that was
                # admitted before it (it sat in the model's slot queue, or was sent before the hold) is not
                # its verdict: the trial stays the one call in flight, and no second one is admitted.
                if not mine:
                    return
                if left > 0:
                    state.doubt = True
                    return
            if state.state != HALF_OPEN:
                if state.hold == "probe":
                    state.trial, state.trial_turn = False, ""  # a failed probe changes nothing
                    return
                if self._never_opens or state.hold == "down":
                    return
            if state.state == HALF_OPEN:
                # The breaker's trial failed. Also under a hold that was set while it was in flight: the
                # state must not stay half_open with nothing in flight, or no call is admitted ever again
                # once the hold is gone.
                state.open_s = min(self._open_max_s, state.open_s * 2)
            elif state.state == CLOSED:
                if state.failures < (1 if self.intermittent(model_id) else self._failures):
                    return
                state.open_s = self._open_s
            else:
                return  # already open: the late answer of a call that was in flight
            state.state, state.open_until, state.opened_by = OPEN, now + state.open_s, turn_id
            state.trial, state.trial_turn = False, ""
        finally:
            self._touch(state)
            self._wake(state)
            self._back(model_id)

    def _give_back(self, state: _State, turn_id: str) -> None:
        if not state.trial or state.trial_turn != turn_id:
            return
        state.trial, state.trial_turn = False, ""
        if state.state == HALF_OPEN:  # also under a hold: half_open means the breaker's trial is in flight
            state.state, state.open_until = OPEN, self._clock()  # the trial is free again, at no extra wait
        elif state.hold == "probe":
            state.probe_at = self._clock()

    def gateway_unreachable(self, flag: bool) -> None:
        self.unreachable = bool(flag)

    # --- holds -------------------------------------------------------------------------------------------
    def hold(self, model_id: str, kind: str | None, until: float | None = None) -> None:
        """"down": no call and no trial until `until` (default now + HOLD_MAX_S) or a release. "probe": the
        model counts as down, one real call tries it every BREAKER_OPEN_MAX_S, and the first answer releases
        the hold. None: release. Raises ValueError for an unknown model or kind."""
        if kind is not None and kind not in contracts.HOLD_KINDS:
            raise ValueError(f"unknown hold {kind!r}")
        if self._index is not None and model_id not in self._index.models:
            raise ValueError(f"the model index does not list {model_id!r}")
        state = self._get(model_id)
        now = self._clock()
        if kind is not None and until is not None and until <= now:
            kind = None  # a stored hold whose time has passed
        if kind is None:
            state.hold, state.held_until = None, None
            state.trial = state.state == HALF_OPEN and state.trial
        else:
            state.hold = kind
            state.held_until = until if until is not None else (now + self._hold_max_s if kind == "down" else None)
            state.probe_at = now + self._open_max_s
            state.trial = state.state == HALF_OPEN and state.trial
        self._touch(state)
        self._wake(state)
        self._back(model_id)

    def holds(self) -> dict[str, dict]:
        """{model: {"kind", "until"}}: what the admin route stores in the setting `routing.holds`."""
        out = {}
        for model_id in list(self._models):
            state = self._get(model_id)
            if state.hold is not None:
                out[model_id] = {"kind": state.hold, "until": state.held_until}
        return out

    def snapshot(self, model_id: str) -> dict:
        state = self._get(model_id)
        self._touch(state)
        retry = self.retry_in(model_id)
        return {"state": state.word, "failures": state.failures,
                "retry_in_s": None if retry is None else int(math.ceil(retry)),
                "last_error": state.last_error, "hold": state.hold, "held_until": state.held_until,
                "transitions": dict(state.transitions)}  # fmt: skip
