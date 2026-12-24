"""Web search providers and the paid-call counter (ARCHITECTURE.md 11.5).

A further provider is one class with `name`, `paid` and `search`, and one row in the settings enum.
The request and response shapes of both providers are unverified against live services (section 22).

SearXNG, as remembered from its source and documentation (not fetched, not run): `/search` takes `q`,
`format`, `time_range` (day, month, year), `safesearch`, `pageno`, `language`, `categories`, `engines` as
GET or POST; `format=json` answers 403 unless `json` is in the instance's `search.formats`; the answer is
`{"query", "number_of_results", "results": [...], "answers", "corrections", "infoboxes", "suggestions",
"unresponsive_engines": [[engine, reason], ...]}` and a result carries `url`, `title`, `content`, `engine`,
`engines`, `score`, `category`, and `publishedDate` (an ISO string or null). A search in which every engine
failed is still a 200 with no results.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlencode, urlsplit

import httpx

from ..contracts import VERSION, norm_url
from . import netguard
from .schema import clean_text

TAVILY_URL = "https://api.tavily.com/search"
SEARCH_TIMEOUT_S = 15.0
SEARCH_BODY_MAX_BYTES = 2 * 1024 * 1024
SNIPPET_MAX = 500
TITLE_MAX = 200
RESULTS_MAX = 10
TIME_RANGES = ("day", "month", "year")
PROVIDERS = ("searxng", "tavily")
PAID_PROVIDERS = ("tavily",)
USER_AGENT = f"spark-web-harness/{VERSION}"


class SearchError(Exception):
    """A search that failed. `message` is safe to show; upstream bodies are never in it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class SearchProvider(Protocol):
    name: str
    paid: bool

    async def search(self, query: str, *, max_results: int, time_range: str | None) -> list[dict]: ...


def _hit(title, url, snippet, published, source) -> dict | None:
    if not isinstance(url, str) or norm_url(url) is None or len(url) > 2000:
        return None
    return {"title": clean_text(title, TITLE_MAX).strip() or url,
            "url": url.strip(),
            "snippet": " ".join(clean_text(snippet, 4 * SNIPPET_MAX).split())[:SNIPPET_MAX],
            "published": clean_text(published, 40).strip() or None if isinstance(published, str) else None,
            "source": clean_text(source, 40).strip() if isinstance(source, str) else ""}  # fmt: skip


class _HttpProvider:
    def __init__(self, *, http: httpx.AsyncClient, allow_private: frozenset[str],
                 resolver: netguard.Resolver | None = None, timeout_s: float = SEARCH_TIMEOUT_S):  # fmt: skip
        self._http, self._allow_private, self._resolver, self._timeout_s = http, allow_private, resolver, timeout_s

    async def _json(self, method: str, url: str, headers: dict[str, str], content: bytes | None = None) -> dict:
        send = {"Accept": "application/json", "User-Agent": USER_AGENT}
        send.update(headers)
        try:
            response, body, more = await netguard.request(
                self._http, method, url, allow_private=self._allow_private, resolver=self._resolver,
                headers=send, content=content, max_bytes=SEARCH_BODY_MAX_BYTES, timeout_s=self._timeout_s)  # fmt: skip
        except (TimeoutError, httpx.TimeoutException):
            raise SearchError("timeout", "the search provider did not answer in time") from None
        except httpx.HTTPError:
            raise SearchError("search_failed", "the search provider could not be reached") from None
        if response.status_code != 200:
            raise SearchError("search_failed", f"the search provider answered {response.status_code}")
        if more:
            raise SearchError("search_failed", "the search provider's answer was too large")
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise SearchError("search_failed", "the search provider did not answer with results")
        return data


class SearxngProvider(_HttpProvider):
    """`GET <searxng_url>/search?q=&format=json[&time_range=]`. The instance must allow `format=json`."""

    name = "searxng"
    paid = False

    def __init__(self, base_url: str, **kwargs):
        super().__init__(**kwargs)
        self._base = base_url.strip().rstrip("/")

    async def search(self, query: str, *, max_results: int, time_range: str | None) -> list[dict]:
        if not self._base:
            raise SearchError("not_configured", "no SearXNG URL is configured")
        params = {"q": query, "format": "json"}
        if time_range:
            params["time_range"] = time_range
        data = await self._json("GET", f"{self._base}/search?{urlencode(params)}", {})
        if not data["results"] and data.get("unresponsive_engines"):
            # every engine failing is a 200 with no results: say so, or it reads as "nothing found"
            raise SearchError("search_failed", "the SearXNG instance has no results: its engines did not answer")
        hits = (_hit(r.get("title"), r.get("url"), r.get("content"), r.get("publishedDate"), r.get("engine"))
                for r in data["results"] if isinstance(r, dict))  # fmt: skip
        return [h for h in hits if h][:max_results]


class TavilyProvider(_HttpProvider):
    """`POST https://api.tavily.com/search` with a bearer key. Paid: counted against `search.daily_calls`."""

    name = "tavily"
    paid = True

    def __init__(self, key: str, **kwargs):
        super().__init__(**kwargs)
        self._key = key

    async def search(self, query: str, *, max_results: int, time_range: str | None) -> list[dict]:
        if not self._key:
            raise SearchError("no_secret", "no key is stored for the search provider tavily")
        content = json.dumps({"query": query, "max_results": max_results}).encode("utf-8")
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        data = await self._json("POST", TAVILY_URL, headers, content)
        hits = (_hit(r.get("title"), r.get("url"), r.get("content"), r.get("published_date"), "tavily")
                for r in data["results"] if isinstance(r, dict))  # fmt: skip
        return [h for h in hits if h][:max_results]


class UsageCounter:
    """Paid search calls per UTC day for the whole app, in `state/tools/search-usage.json` (0600)."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._path, self._clock = path, clock

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def used(self) -> int:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(data, dict) or data.get("day") != self._today():
            return 0
        calls = data.get("calls")
        return calls if isinstance(calls, int) and not isinstance(calls, bool) and calls >= 0 else 0

    def take(self, cap: int) -> bool:
        """Count one call unless the day's cap is reached. The call is counted before it is made."""
        used = self.used()
        if used >= cap:
            return False
        write_private(self._path, json.dumps({"day": self._today(), "calls": used + 1}) + "\n")
        return True


def write_private(path: Path, text: str) -> None:
    """Write a file with mode 0600, atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def hostport(url: str) -> str | None:
    """`host:port` of an http(s) URL as `netguard.vet` spells it for its allow-list, or None."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower().rstrip("."), parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    return f"{host}:{port or (443 if parts.scheme == 'https' else 80)}"


def blocked(url: str, domains) -> bool:
    """Whether the URL's host is one of the blocked domains or below one."""
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    for domain in domains or ():
        domain = str(domain).lower().strip().strip(".")
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def hits_to_text(query: str, hits: list[dict]) -> str:
    if not hits:
        return "No results."
    lines: list[str] = []
    for n, hit in enumerate(hits, 1):
        lines.append(f"{n}. {hit['title']}")
        lines.append(f"   {hit['url']}")
        if hit["snippet"]:
            lines.append(f"   {hit['snippet']}")
        if hit["published"]:
            lines.append(f"   published: {hit['published']}")
    return "\n".join(lines)
