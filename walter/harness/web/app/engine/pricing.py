"""Prices and the key's budget, read from the gateway (ARCHITECTURE.md, section 9.8).

`GET <LITELLM_URL>/model/info` gives the models the key holds and the prices its budget is charged with;
`GET <gateway>/key/info` the key's spend and soft budget. Both are cached; neither ever raises.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from .model_index import Model

log = logging.getLogger("web_harness.engine")

PRICES_TTL_S = 600
BUDGET_TTL_S = 60
PRICES_RETRY_S = 30  # after a failed read, do not ask again on every request


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class Pricing:
    def __init__(self, gateway, *, clock: Callable[[], float]):
        self._gateway = gateway
        self._clock = clock
        self._prices: dict[str, dict] = {}
        self._held: set[str] | None = None  # None: the list was never read
        self._listed: tuple[str, ...] = ()  # the model names of the last read, in the gateway's order
        self._read_at: float | None = None  # when the list was last read
        self._next_try: float | None = None
        self._budget: dict = {"spend_usd": None, "soft_usd": None, "known": False}
        self._budget_at: float | None = None
        self._lock = asyncio.Lock()
        self.attempted = False

    @property
    def loaded(self) -> bool:
        return self._held is not None

    async def refresh(self, *, force: bool = False) -> None:
        """Read the model list when it is older than ten minutes. Keeps the old one when the read fails."""
        async with self._lock:
            now = self._clock()
            if not force and self._next_try is not None and now < self._next_try:
                return
            self.attempted = True
            self._next_try = now + PRICES_RETRY_S
            try:
                body = await self._gateway.get_json(self._gateway.url + "/model/info")
                rows = body["data"]
                if not isinstance(rows, list):
                    raise ValueError("data is not a list")
            except Exception as exc:  # noqa: BLE001 - the catalogue says "unknown" instead of failing
                log.warning("pricing: model info not readable (%s)", exc.__class__.__name__)
                return
            held: set[str] = set()
            prices: dict[str, dict] = {}
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("model_name"), str):
                    continue
                name = row["model_name"]
                held.add(name)
                info = row.get("model_info") if isinstance(row.get("model_info"), dict) else {}
                cost_in = _number(info.get("input_cost_per_token"))
                cost_out = _number(info.get("output_cost_per_token"))
                if name in prices or cost_in is None or cost_out is None or cost_in <= 0 or cost_out <= 0:
                    continue
                cache = _number(info.get("cache_read_input_token_cost"))
                prices[name] = {"input": cost_in, "output": cost_out,
                                "cache_read": cache if cache is not None and cache >= 0 else cost_in}  # fmt: skip
            self._held, self._prices = held, prices
            self._listed = tuple(dict.fromkeys(row["model_name"] for row in rows
                                               if isinstance(row, dict) and isinstance(row.get("model_name"), str)))  # fmt: skip
            self._read_at = now
            self._next_try = now + PRICES_TTL_S

    def age_s(self) -> float | None:
        """Seconds since the model list was last read; None when it never was (`routing().gateway.prices_age_s`)."""
        return None if self._read_at is None else max(0.0, self._clock() - self._read_at)

    def listed(self) -> tuple[str, ...]:
        """The models the gateway listed at the last read: the routing view warns of one the index lacks."""
        return self._listed

    def unlisted(self, index) -> list[str]:
        """The warnings of 7.2 for every model of the last read that the index does not name."""
        return [f"the gateway lists {name}, which the index does not name"
                for name in self._listed if name not in index.models]  # fmt: skip

    def price(self, model_id: str) -> dict | None:
        return self._prices.get(model_id)

    def unavailable(self, model: Model) -> str | None:
        """`not_on_key`, `no_price`, or None when the model may be called."""
        if self._held is not None and model.id not in self._held:
            return "not_on_key"
        if model.frontier and model.id not in self._prices:
            return "no_price"  # its ceiling could not be enforced
        return None

    def cost(self, model_id: str, usage: dict) -> float | None:
        """(prompt - cached) x input + cached x cache_read + completion x output, or None without a price."""
        price = self._prices.get(model_id)
        if price is None:
            return None
        cached = min(usage.get("cached_tokens", 0), usage.get("prompt_tokens", 0))
        return ((usage.get("prompt_tokens", 0) - cached) * price["input"] + cached * price["cache_read"]
                + usage.get("completion_tokens", 0) * price["output"])  # fmt: skip

    async def budget(self) -> dict:
        """{"spend_usd", "soft_usd", "known"} of the harness key, at most a minute old."""
        async with self._lock:
            now = self._clock()
            if self._budget_at is not None and now - self._budget_at < BUDGET_TTL_S:
                return dict(self._budget)
            self._budget_at = now
            try:
                body = await self._gateway.get_json(self._gateway.root_url + "/key/info")
                info = body["info"]
                spend = _number(info.get("spend"))
                if spend is None:
                    raise ValueError("no spend")
                metadata = info.get("metadata") if isinstance(info.get("metadata"), dict) else {}
                self._budget = {"spend_usd": round(spend, 6), "soft_usd": _number(metadata.get("frontier_budget_usd")),
                                "known": True}  # fmt: skip
            except Exception as exc:  # noqa: BLE001
                log.warning("pricing: key info not readable (%s)", exc.__class__.__name__)
                self._budget = {"spend_usd": None, "soft_usd": None, "known": False}
            return dict(self._budget)
