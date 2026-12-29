"""The gateway client (ARCHITECTURE.md, sections 9.1 and 9.10): one streaming endpoint, scheduled, paced and
retried.

A call asks the model's circuit breaker, takes a slot of its model and of the process from the scheduler,
then a token of the bucket (GATEWAY_CALLS_PER_MIN), asks the breaker again (the model may have gone down while
the call queued), and is sent. Every attempt reports to the breaker before it leaves its slot. What a
failed attempt leads to depends on one question, which the caller answers with `may_fail_over`: does the run
still have another eligible model? Only a run that can move is cut short; one that cannot keeps the full
ladder of version 1 and waits for an open breaker instead of failing. Nothing is retried after the first
chunk. The clock, `sleep` and the random source are injected.

Every new parameter has a default with which the version 1 call (`stream(body, user_agent=…, deadline=…)`)
keeps working: without a scheduler the gateway makes one that has only the process limit, without a health
one that never opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping

import httpx

from .. import contracts
from .health import ModelHealth
from .scheduler import Scheduler

log = logging.getLogger("web_harness.engine")

FALLBACK_HEADER = "x-spark-frontier-fallback"
CONNECT_TIMEOUT_S = 5.0
IDLE_TIMEOUT_S = 120.0  # between chunks; there is no total timeout
BUCKET_BURST = 10
RETRY_BASE_S = 2.0
RETRY_CAP_S = 30.0
RETRY_AFTER_MAX_S = 60.0
INFO_TIMEOUT_S = 10.0
ERROR_BODY_BYTES = 65_536
FIRST_BYTE_GRACE_S = 0.05  # real time a request gets to answer at once, before its first-byte timer is started
RECHECK_S = 0.05  # the shortest real wait between two looks at the injected clock
UNAVAILABLE = (502, 503, 504)  # the gateway could not get an answer from the model
CONNECT = contracts.GATEWAY_FAILURE  # the kind of an attempt that never reached the gateway: nobody's model

ROLES = ("root", "worker")
RUN_ID_RE = re.compile(r"^r_[0-9a-f]{16}$")
TURN_ID_RE = re.compile(r"^t_[0-9a-f]{16}$")
SWARM_ID_RE = re.compile(r"^s_[0-9a-f]{16}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z.+-]{1,32}$")
ATTEMPT_RE = re.compile(r"; attempt=\d+")
RESERVED_HEADERS = frozenset({"authorization", "user-agent", "accept", "host", "content-type", "content-length"})


class GatewayError(Exception):
    """The call failed and will not be retried. `message` is safe to show: it never holds a response body.
    `kind`: the failure kind of the last attempt (contracts.FAILURE_KINDS or "connect"), None when the failure
    says nothing of that sort (a client error, a stream that broke). `cut_short`: the call was given up
    early only because the run could move to another model at that moment (9.1); a caller that then finds
    no model to move to calls again, and gets the full ladder."""

    def __init__(self, message: str, status: int | None = None, kind: str | None = None):
        super().__init__(message)
        self.message, self.status, self.kind = message, status, kind
        self.cut_short = False


class GatewayBadRequest(GatewayError):
    """HTTP 400. The loop may retry once without the thinking fields (9.3)."""


class ModelDown(GatewayError):
    """The model's breaker is open or an admin holds it: no request was sent. `why`: "breaker_open" |
    "half_open_busy" | "held"; `retry_in_s`: seconds until a trial may start, None for a `down` hold."""

    def __init__(self, why: str, retry_in_s: float | None = None, model: str = ""):
        name = model or "the model"
        message = f"{name} is switched off by an admin" if why == "held" else f"{name} is not answering"
        super().__init__(message, None, None)
        self.why, self.retry_in_s, self.model = why, retry_in_s, model


class WallExceeded(Exception):
    """Waiting any longer would pass the caller's wall-clock deadline."""


class _FirstByte(Exception):
    """No response header within the first-byte bound."""


def user_agent(version: str, *, turn_id: str, run_id: str, role: str, step: int | None = None,
               attempt: int | None = None, trace_id: str | None = None, swarm_id: str | None = None,
               round: int | None = None) -> str:  # fmt: skip
    """`spark-web-harness/<version> (turn=…; run=…; role=…; step=…; attempt=…; trace=…; swarm=…; round=…)`.
    Ids, numbers and the role only: anything else raises ValueError, so no goal, file name, title or user id
    can reach a header. `Gateway.stream` rewrites `attempt` for every attempt it makes."""
    if not VERSION_RE.match(str(version)):
        raise ValueError("user agent: bad version")
    if not TURN_ID_RE.match(str(turn_id)) or not RUN_ID_RE.match(str(run_id)):
        raise ValueError("user agent: turn and run must be ids")
    if role not in ROLES:
        raise ValueError("user agent: role must be root or worker")
    parts = [f"turn={turn_id}", f"run={run_id}", f"role={role}"]
    for name, number in (("step", step), ("attempt", attempt)):
        if number is not None:
            if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number < 100_000:
                raise ValueError(f"user agent: {name} must be a small number")
            parts.append(f"{name}={number}")
    if trace_id is not None:
        if not contracts.TRACE_ID_RE.match(str(trace_id)):
            raise ValueError("user agent: trace must be a trace id")
        parts.append(f"trace={trace_id}")
    if swarm_id is not None:
        if not SWARM_ID_RE.match(str(swarm_id)):
            raise ValueError("user agent: swarm must be a swarm id")
        parts.append(f"swarm={swarm_id}")
        if round is not None:
            if isinstance(round, bool) or not isinstance(round, int) or not 0 <= round < 1000:
                raise ValueError("user agent: round must be a small number")
            parts.append(f"round={round}")
    return f"spark-web-harness/{version} ({'; '.join(parts)})"


def traceparent(trace_id: str, run_id: str) -> str:
    """`00-<trace_id>-<the 16 hex of the run id>-01` (9.13)."""
    if not contracts.TRACE_ID_RE.match(str(trace_id)) or not RUN_ID_RE.match(str(run_id)):
        raise ValueError("traceparent: a trace id and a run id are needed")
    return f"00-{trace_id}-{run_id[2:]}-01"


class TokenBucket:
    def __init__(self, *, per_min: float, burst: float, clock: Callable[[], float],
                 sleep: Callable[[float], Awaitable[None]]):  # fmt: skip
        self._rate = per_min / 60.0
        self._burst = float(burst)
        self._tokens = float(burst)
        self._clock, self._sleep = clock, sleep
        self._stamp = clock()

    async def take(self, deadline: float | None = None) -> None:
        while True:
            now = self._clock()
            if now > self._stamp:
                self._tokens = min(self._burst, self._tokens + (now - self._stamp) * self._rate)
            self._stamp = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            wait = (1.0 - self._tokens) / self._rate
            if deadline is not None and now + wait > deadline:
                raise WallExceeded()
            await self._sleep(wait)


def retry_wait(attempt: int, rng: Callable[[], float], retry_after: float | None = None) -> float:
    """Seconds to wait after failed attempt `attempt` (1-based): min(30, 2 x 2^(n-1)) x uniform(0.5, 1.5).
    A Retry-After replaces the computed wait; above 60 s it is capped at 60 s."""
    if retry_after is not None and retry_after >= 0:
        return min(retry_after, RETRY_AFTER_MAX_S)
    return min(RETRY_CAP_S, RETRY_BASE_S * 2 ** (attempt - 1)) * (0.5 + rng())


def _retry_after(response: httpx.Response) -> float | None:
    try:
        value = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return value if value == value and value >= 0 else None  # not NaN, not negative


class Gateway:
    def __init__(self, url: str, key: str, *, scheduler: Scheduler | None = None, health: ModelHealth | None = None,
                 per_min: float = 50, retries: int = 6, retries_failover: int = 2,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 rng: Callable[[], float] = random.random, parallel: int | None = None):  # fmt: skip
        """`parallel` is the process limit of the scheduler the gateway makes for itself when it is given none
        (version 1's argument; default GATEWAY_PARALLEL)."""
        self.url = url.rstrip("/")
        self.root_url = self.url[: -len("/v1")] if self.url.endswith("/v1") else self.url
        self._auth = {"Authorization": f"Bearer {key}"}
        self._clock, self._sleep, self._rng = clock, sleep, rng
        self._retries = int(retries)
        self._retries_failover = int(retries_failover)
        self.scheduler = scheduler if scheduler is not None else Scheduler(
            None, total=int(parallel if parallel is not None else contracts.limit("GATEWAY_PARALLEL")), clock=clock)
        self.health = health if health is not None else ModelHealth(None, clock, sleep=sleep, never_opens=True)
        self._bucket = TokenBucket(per_min=per_min, burst=BUCKET_BURST, clock=clock, sleep=sleep)
        self._client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=IDLE_TIMEOUT_S, write=IDLE_TIMEOUT_S, pool=None))  # fmt: skip

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_json(self, url: str) -> Any:
        response = await self._client.get(url, headers=self._auth, timeout=INFO_TIMEOUT_S)
        if response.status_code != 200:
            raise GatewayError(f"the gateway answered HTTP {response.status_code}", response.status_code)
        return response.json()

    # --- waiting for the response, bounded -----------------------------------------------------------------
    def _remaining(self, deadline: float | None) -> float | None:
        """Seconds until the deadline on the injected clock (None: no deadline). Raises WallExceeded at it."""
        if deadline is None:
            return None
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise WallExceeded()
        return remaining

    async def _response(self, request: httpx.Request, bound: float | None, deadline: float | None) -> httpx.Response:
        """Send, and return the response once its headers are there. Raises _FirstByte when `bound` seconds of
        the injected `sleep` pass first, WallExceeded when the deadline does."""
        if bound is None:
            remaining = self._remaining(deadline)
            try:
                return await asyncio.wait_for(self._client.send(request, stream=True), remaining)
            except TimeoutError:
                raise WallExceeded() from None
        self._remaining(deadline)
        send = asyncio.ensure_future(self._client.send(request, stream=True))
        timer = None
        handed_over = False
        try:
            # A request that is answered at once never starts the timer, so an injected `sleep` that returns
            # at once (a test clock) cannot outrun an answer that is already on its way.
            await asyncio.wait({send}, timeout=FIRST_BYTE_GRACE_S)
            if not send.done():
                timer = asyncio.ensure_future(self._sleep(bound))
            while not send.done():
                remaining = self._remaining(deadline)
                waiting = {send} if timer is None else {send, timer}
                await asyncio.wait(waiting, timeout=None if remaining is None else max(RECHECK_S, remaining),
                                   return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
                if not send.done() and timer is not None and timer.done():
                    timer.result()  # an injected sleep that raised says so
                    raise _FirstByte()
            response = send.result()
            handed_over = True
            return response
        finally:
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
            if not handed_over:
                send.cancel()
                late = (await asyncio.gather(send, return_exceptions=True))[0]
                if isinstance(late, httpx.Response):
                    await late.aclose()  # answered in the very moment this wait was given up

    async def _lines(self, response: httpx.Response, deadline: float | None) -> AsyncIterator[str]:
        """The lines of the body. With a deadline: WallExceeded when it passes between two of them, also for
        a stream that never idles."""
        lines = response.aiter_lines()
        async with contextlib.aclosing(lines):
            if deadline is None:
                async for line in lines:
                    yield line
                return
            while True:
                remaining = self._remaining(deadline)
                try:
                    line = await asyncio.wait_for(lines.__anext__(), remaining)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    raise WallExceeded() from None
                yield line

    # --- one chat completion -------------------------------------------------------------------------------
    async def stream(self, body: dict, *, model: str | None = None, turn_id: str = "", role: str = "root",
                     user_agent: str, headers: Mapping[str, str] | None = None, deadline: float | None = None,
                     may_fail_over: bool | Callable[[], str | bool] = False, first_byte_s: float | None = None,
                     on_wait: Callable[[int], Awaitable[None]] | None = None,
                     on_slot: Callable[[int], None] | None = None) -> AsyncIterator[tuple[str, Any]]:  # fmt: skip
        """One chat completion on `model` (default: the body's). Yields

        - ("retry", {"wait_s", "attempt", "kind", …}) before each wait: after a failed attempt (`kind` is its
          failure kind or "connect") and before waiting for a breaker's trial (`kind` is "breaker_open",
          "half_open_busy" or "held"; `attempt` is the attempt that failed, 0 when none was made yet). The
          version 1 keys stay: "wait", "why" and "status" (the HTTP status that is retried, else None);
        - ("headers", {"fallback": bool, "queue_ms": int, "attempts": int}) when a call is answered (again
          after a retry: an attempt that got its headers and then no chunk within the idle time-out failed
          before any chunk, and is retried or given up like one that got no headers);
        - ("chunk", <chunk>) for each chunk.

        `may_fail_over`: the run has another eligible model (9.10). Then an open breaker raises ModelDown at
        once, a first-byte or idle time-out is not retried, and a 5xx at most GATEWAY_RETRIES_FAILOVER times.
        Such an error has `cut_short` set. A callable is asked anew at every such decision, so that a run
        whose other model went down while this call was under way is not given up for a move it can no
        longer make; a bool is the answer for the whole call. It may answer with the id of the model the run
        would move to. While the call waits for a breaker's trial it is asked again whenever another model
        may have come back (`ModelHealth.wait_trial`), and the wait ends in ModelDown when the run can go.
        `first_byte_s` replaces the model's bound; the bound applies when the run can move or the model is
        intermittent. `headers` are sent with the request (`traceparent`). `on_wait(position)` is called once
        when the call has waited SLOT_NOTICE_MS for its slot. `on_slot(queue_ms)` is called whenever an
        attempt has its slot and its token, with the queue time of the call so far: a caller learns it also
        for a call that is never answered.

        Raises GatewayBadRequest (400), ModelDown, GatewayError (any other final failure, a broken or
        incomplete stream) or WallExceeded (the deadline passed while it waited or between two chunks). The
        caller closes the generator (`aclose`) when it stops reading early.
        """
        model = model if model is not None else str(body.get("model") or "")
        body = contracts.marker_free_body(body)  # the one place every request passes (9.3)
        health, clock = self.health, self._clock
        extra = {k: v for k, v in (headers or {}).items() if k.lower() not in RESERVED_HEADERS}
        base = {**extra, **self._auth, "User-Agent": user_agent, "Accept": "text/event-stream"}
        can_move = may_fail_over if callable(may_fail_over) else (lambda: bool(may_fail_over))
        attempt = 0
        queue_ms = 0
        while True:
            # 1. the breaker. A run that can move does so at no cost; one that cannot waits for the trial.
            why_not = health.admit(model, turn_id=turn_id)
            if why_not is not None:
                retry_in = health.retry_in(model)
                moving = bool(can_move())
                if moving or (why_not == "held" and retry_in is None):
                    down = ModelDown(why_not, retry_in, model)
                    down.cut_short = moving
                    raise down
                wait = float(retry_in or 0.0)
                if deadline is not None and clock() + wait > deadline:
                    raise WallExceeded()
                yield "retry", {"wait_s": wait, "attempt": attempt, "kind": why_not,
                                "wait": wait, "why": ModelDown(why_not, retry_in, model).message, "status": None}  # fmt: skip
                await health.wait_trial(model, turn_id=turn_id, deadline=deadline, may_leave=can_move)
                # admitted when it returns
            trial = health.trial(model)  # its own, when this call is the breaker's trial
            attempt += 1
            bound = None
            if health.intermittent(model) or can_move():
                bound = float(first_byte_s) if first_byte_s is not None else health.first_byte_s(model)
            reported = False  # this attempt's verdict reached the breaker
            got_chunk = False
            fallback = False  # the budget breaker answered this attempt
            kind = why = ""
            failed_status: int | None = None
            retry_after: float | None = None
            response: httpx.Response | None = None
            # The verdict is given and the response closed before the slot is free: the call that is granted
            # it next must find the breaker as this attempt left it.
            async with contextlib.AsyncExitStack() as held:
                try:
                    # 2. the slot, 3. the bucket token, 4. the request
                    ticket = await held.enter_async_context(self.scheduler.slot(
                        model, turn_id=turn_id, role=role, deadline=deadline, on_wait=on_wait))  # fmt: skip
                    queue_ms += ticket.wait_ms
                    before = clock()
                    await self._bucket.take(deadline)
                    queue_ms += max(0, int(round((clock() - before) * 1000)))
                    if on_slot is not None:
                        on_slot(queue_ms)
                    # The wait can have been long: a model that is down or held by now gets no request.
                    if health.readmit(model, turn_id=turn_id, trial=trial) is not None:
                        attempt -= 1
                        continue  # back to step 1, which moves, waits or gives up; `finally` ends the admission
                    sent = dict(base)
                    sent["User-Agent"] = ATTEMPT_RE.sub(f"; attempt={attempt}", user_agent)
                    request = self._client.build_request("POST", self.url + "/chat/completions",
                                                         json=contracts.storable(body), headers=sent)  # fmt: skip
                    try:
                        response = await self._response(request, bound, deadline)
                    except _FirstByte:
                        kind, why = "first_byte_timeout", f"no answer within {bound:g} s"
                    if response is not None:
                        health.gateway_unreachable(False)
                        status = response.status_code
                        if status == 200:
                            # The breaker hears of the success with the first chunk, not here: an attempt
                            # that gets its headers and then nothing ends as `idle_timeout` (9.10), and an
                            # attempt has one verdict. The budget breaker's answer says nothing about this
                            # model in either case.
                            fallback = FALLBACK_HEADER in response.headers
                            if fallback:  # known now: a trial is free again, not when the stream has ended
                                health.record(model, ok=False, kind=None, turn_id=turn_id)
                                reported = True
                            yield "headers", {"fallback": fallback, "queue_ms": queue_ms, "attempts": attempt}
                            done = finished = False
                            async with contextlib.aclosing(self._lines(response, deadline)) as lines:
                                async for line in lines:
                                    if not line.startswith("data:"):
                                        continue
                                    data = line[5:].strip()
                                    if data == "[DONE]":
                                        done = True
                                        if not reported:  # an answer without a chunk
                                            health.record(model, ok=True, turn_id=turn_id)
                                            reported = True
                                        break
                                    try:
                                        chunk = json.loads(data)
                                    except ValueError:
                                        raise GatewayError("the gateway sent a chunk that is not JSON") from None
                                    if not isinstance(chunk, dict):
                                        continue
                                    got_chunk = True
                                    if "error" in chunk and not chunk.get("choices"):
                                        raise GatewayError("the gateway reported an error inside the stream")
                                    if not reported:
                                        health.record(model, ok=True, turn_id=turn_id)
                                        reported = True
                                    choices = chunk.get("choices")
                                    if isinstance(choices, list) and choices and isinstance(choices[0], dict) \
                                            and choices[0].get("finish_reason"):
                                        finished = True
                                    yield "chunk", chunk
                            if not done and not finished:
                                raise httpx.RemoteProtocolError("the stream ended early")
                            return
                        if status == 400:
                            raise GatewayBadRequest("the gateway refused the request (HTTP 400)", 400)
                        if status == 429:
                            kind, retry_after = "http_429", _retry_after(response)
                        elif status in UNAVAILABLE:
                            kind, retry_after = "http_unavailable", _retry_after(response)
                        elif status >= 500:
                            kind, retry_after = "http_500", _retry_after(response)
                        else:
                            raise GatewayError(f"the gateway answered HTTP {status}", status)
                        why, failed_status = f"HTTP {status}", status
                except httpx.TransportError as exc:
                    if got_chunk:
                        raise GatewayError("the stream from the gateway broke") from None
                    if isinstance(exc, httpx.ReadTimeout):
                        # the gateway is there and the model says nothing: the model's failure
                        kind, why = "idle_timeout", f"no data for {IDLE_TIMEOUT_S:g} s"
                    else:
                        # every model is behind the one gateway: this marks no model
                        kind, why = CONNECT, f"connection error ({exc.__class__.__name__})"
                        if response is None:
                            health.gateway_unreachable(True)
                finally:
                    if not reported:
                        # An end that says nothing about the model (a 400, a stop, the wall limit, a connection
                        # error, a paced 429) only makes a trial this call had claimed free again.
                        silent = not kind or kind == CONNECT or (kind == "http_429" and retry_after is not None)
                        health.record(model, ok=False, kind=None if silent else kind, turn_id=turn_id)
                    if response is not None:
                        await response.aclose()

            # 5. the attempt failed before any chunk: retry, wait or give up (9.1)
            opened = health.usable(model) is not None
            give_up = False
            if kind != CONNECT and not fallback and can_move():
                if kind in ("first_byte_timeout", "idle_timeout"):
                    give_up = True  # never retried on this model
                elif kind == "http_429":
                    give_up = opened  # pacing, unless it just counted against an intermittent model
                else:
                    give_up = opened or attempt >= self._retries_failover
            if give_up or attempt >= self._retries:
                error = GatewayError(f"the gateway did not answer after {attempt} attempt{'s' if attempt != 1 else ''}: {why}",
                                     failed_status, kind)  # fmt: skip
                error.cut_short = give_up
                raise error
            if opened and kind != CONNECT:
                continue  # the breaker is open now: the wait for its trial (step 1) replaces the ladder's
            wait = retry_wait(attempt, self._rng, retry_after)
            if deadline is not None and clock() + wait > deadline:
                raise WallExceeded()
            log.info("gateway: attempt %d failed (%s), waiting %.1f s", attempt, kind, wait)
            yield "retry", {"wait_s": wait, "attempt": attempt, "kind": kind,
                            "wait": wait, "why": why, "status": failed_status}  # fmt: skip
            await self._sleep(wait)
