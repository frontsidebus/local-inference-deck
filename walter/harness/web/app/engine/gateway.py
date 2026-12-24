"""The gateway client (ARCHITECTURE.md, section 9.1): one streaming endpoint, paced and retried.

Pacing is for the whole process: a semaphore of GATEWAY_PARALLEL and a token bucket of GATEWAY_CALLS_PER_MIN.
A 429, a 5xx or a connection error before the first chunk is retried with backoff; nothing is retried after
the first chunk. The clock, `sleep` and the random source are injected.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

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


class GatewayError(Exception):
    """The call failed and will not be retried. `message` is safe to show: it never holds a response body."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message, self.status = message, status


class GatewayBadRequest(GatewayError):
    """HTTP 400. The loop may retry once without the thinking fields (9.3)."""


class WallExceeded(Exception):
    """Waiting any longer would pass the caller's wall-clock deadline."""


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
    A Retry-After of at most 60 s replaces the computed wait."""
    if retry_after is not None and 0 <= retry_after <= RETRY_AFTER_MAX_S:
        return retry_after
    return min(RETRY_CAP_S, RETRY_BASE_S * 2 ** (attempt - 1)) * (0.5 + rng())


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return None


class Gateway:
    def __init__(self, url: str, key: str, *, parallel: int, per_min: float, retries: int,
                 transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float], sleep: Callable[[float], Awaitable[None]],
                 rng: Callable[[], float]):  # fmt: skip
        self.url = url.rstrip("/")
        self.root_url = self.url[: -len("/v1")] if self.url.endswith("/v1") else self.url
        self._auth = {"Authorization": f"Bearer {key}"}
        self._clock, self._sleep, self._rng = clock, sleep, rng
        self._retries = int(retries)
        self._semaphore = asyncio.Semaphore(int(parallel))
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

    async def stream(self, body: dict, *, user_agent: str,
                     deadline: float | None = None) -> AsyncIterator[tuple[str, dict]]:  # fmt: skip
        """One chat completion. Yields ("retry", {"attempt", "wait", "why", "status"}) before each wait
        (`status` is the HTTP status that is retried, None for a connection error),
        ("headers", {"fallback": bool}) when a call is answered, then ("chunk", <chunk>) for each chunk.

        Raises GatewayBadRequest (400), GatewayError (any other final failure, a broken or incomplete
        stream) or WallExceeded. The caller closes the generator (`aclose`) when it stops reading early.
        """
        headers = {**self._auth, "User-Agent": user_agent, "Accept": "text/event-stream"}
        attempt = 0
        while True:
            attempt += 1
            await self._bucket.take(deadline)
            got_chunk = False
            why, retry_after, failed_status = "", None, None
            await self._semaphore.acquire()
            try:
                async with self._client.stream("POST", self.url + "/chat/completions", json=body,
                                               headers=headers) as response:  # fmt: skip
                    status = response.status_code
                    if status == 200:
                        yield "headers", {"fallback": FALLBACK_HEADER in response.headers}
                        done = finished = False
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                done = True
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
                    if status == 429 or status >= 500:
                        why, retry_after, failed_status = f"HTTP {status}", _retry_after(response), status
                    else:
                        raise GatewayError(f"the gateway answered HTTP {status}", status)
            except httpx.TransportError as exc:
                if got_chunk:
                    raise GatewayError("the stream from the gateway broke") from None
                why = f"connection error ({exc.__class__.__name__})"
            finally:
                self._semaphore.release()
            if attempt >= self._retries:
                raise GatewayError(f"the gateway did not answer after {attempt} attempts: {why}")
            wait = retry_wait(attempt, self._rng, retry_after)
            if deadline is not None and self._clock() + wait > deadline:
                raise WallExceeded()
            log.info("gateway: attempt %d failed (%s), waiting %.1f s", attempt, why, wait)
            yield "retry", {"attempt": attempt, "wait": wait, "why": why, "status": failed_status}
            await self._sleep(wait)
