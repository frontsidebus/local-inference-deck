"""The cost ledger of one turn (ARCHITECTURE.md, section 9.8).

Every frontier call reserves its worst case under the lock before it is made, so parallel workers cannot each
pass the check against the same balance.
"""

from __future__ import annotations

import asyncio
import json
import math


def estimate_tokens(chars: int) -> int:
    """A third of the characters, rounded up."""
    return math.ceil(max(0, chars) / 3)


def request_chars(body: dict) -> int:
    """The characters of a gateway request that count as its prompt: the messages and the tool list."""
    return len(json.dumps([body.get("messages"), body.get("tools")], ensure_ascii=False, separators=(",", ":")))


def worst_case(body: dict, price: dict) -> float:
    """What the call costs at most: the estimated prompt at the input price, max_tokens at the output price."""
    return (estimate_tokens(request_chars(body)) * price["input"]
            + int(body.get("max_tokens") or 0) * price["output"])  # fmt: skip


class Ledger:
    def __init__(self, ceiling_usd: float):
        self.ceiling = float(ceiling_usd)
        self.spent = 0.0
        self.reserved = 0.0
        self.known = True  # false once a call's cost had to be estimated
        self._lock = asyncio.Lock()

    async def reserve(self, worst: float, cap: float | None = None) -> bool:
        """True, and the amount is reserved; or False, and the call must not be made. `cap` is a lower
        ceiling for this caller (the member runs of a swarm reserve against a share of the turn's, so that
        the root's synthesis step can still be paid); it never raises the turn's own."""
        limit = self.ceiling if cap is None else min(self.ceiling, float(cap))
        async with self._lock:
            if self.spent + self.reserved + worst > limit:
                return False
            self.reserved += worst
            return True

    async def settle(self, worst: float, actual: float, *, known: bool = True) -> None:
        async with self._lock:
            self.reserved = max(0.0, self.reserved - worst)
            self.spent += max(0.0, actual)
            if not known:
                self.known = False

    def would_be(self, worst: float) -> float:
        return self.spent + self.reserved + worst

    def remaining(self) -> float:
        """ceiling - spent - reserved: what a call could still reserve."""
        return self.ceiling - self.spent - self.reserved
