"""The toolbox: what a run may call, whether it may, and the call itself (ARCHITECTURE.md 11, 16.3).

`build_toolbox` is the only entry point the core uses; the engine sees the `Toolbox` methods.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from ..contracts import INTERNAL, EgressDenied, ToolAdminError, limit
from . import builtin as catalog
from . import netguard, policy, webfetch, websearch
from .mcp_client import CONNECT_TIMEOUT_S
from .registry import BUILTIN, EXTERNAL_SERVER, ONBOARDED, Registry
from .schema import DESCRIPTION_MODEL_MAX, clean_text, reduce_schema

log = logging.getLogger("web_harness.tools")

RUNS_KEPT = 512  # tool lists of the most recent runs, for `decide` and `call`
SEARCH_KEY_MAX = 4096
TEST_RESULTS_MAX = 3

__all__ = ["Toolbox", "build_toolbox"]


class Toolbox:
    def __init__(self, *, state_dir: Path, secrets_dir: Path, builtin: list[dict],
                 egress_private_allow: frozenset[str], settings, audit: Callable[[str, str, dict], None],
                 transport: httpx.AsyncBaseTransport | None = None,
                 resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
                 clock: Callable[[], float] = time.time, searxng_url: str = ""):  # fmt: skip
        self._state_dir, self._secrets_dir = Path(state_dir), Path(secrets_dir)
        # The deployment's own SearXNG instance (SEARXNG_URL). Its address is private, and only the search
        # provider may use it: it is in no allow-list that web_fetch, an MCP server or a UI-entered URL sees.
        self._searxng_url = searxng_url.strip().rstrip("/")
        self._searxng_allow = frozenset(filter(None, [websearch.hostport(self._searxng_url)]))
        self._settings, self._audit, self._resolver, self._clock = settings, audit, resolver, clock
        self._allow_private = frozenset(a.lower() for a in egress_private_allow)
        timeout = httpx.Timeout(limit("TOOL_TIMEOUT_S"), connect=CONNECT_TIMEOUT_S)
        # Two clients (11.6). Everything that goes through the egress guard is pinned to an address, and a
        # pinned request must never ride a connection that was opened for another host on that address:
        # web_fetch, the search providers, external and onboarded MCP servers use `_http`, which keeps no
        # connection. The built-in servers are named by the deployment, are not pinned, and keep theirs.
        self._http = netguard.pinned_client(transport=transport, timeout=timeout)
        self._local = httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False, timeout=timeout)
        self._registry = Registry(
            state_dir=self._state_dir, secrets_dir=self._secrets_dir, builtin=builtin,
            egress_private_allow=self._allow_private, audit=audit, http=self._http, local_http=self._local,
            resolver=resolver, clock=clock)  # fmt: skip
        self._usage = websearch.UsageCounter(self._state_dir / "tools" / "search-usage.json", clock)
        self._runs: OrderedDict[str, dict[str, dict]] = OrderedDict()
        self._log_server: str | None = None  # the connection the log reader reads (9.14)

    # ---- settings -----------------------------------------------------------------------------------
    def _privacy(self) -> dict:
        return policy.privacy_of(self._settings)

    def _search_provider_name(self) -> str:
        name = self._settings.get("search.provider")
        return name if name in websearch.PROVIDERS else "off"

    def _fetch_enabled(self) -> bool:
        return self._settings.get("search.fetch_enabled") is True

    def _search_key(self, provider: str) -> str:
        try:
            return (self._secrets_dir / f"search-{provider}.key").read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return ""

    def _provider(self) -> "websearch.SearchProvider | None":
        name = self._search_provider_name()
        common = {"http": self._http, "allow_private": self._allow_private, "resolver": self._resolver}
        if name == "searxng":
            entered = str(self._settings.get("search.searxng_url") or "").strip()
            if entered:  # a URL from the admin UI: guarded like every other one
                return websearch.SearxngProvider(entered, **common)
            common["allow_private"] = self._allow_private | self._searxng_allow
            return websearch.SearxngProvider(self._searxng_url, **common)
        if name == "tavily":
            return websearch.TavilyProvider(self._search_key("tavily"), **common)
        return None

    def web_status(self) -> dict:
        return {"provider": self._search_provider_name(), "fetch": self._fetch_enabled()}

    # ---- the log connection (9.14) ------------------------------------------------------------------
    def reserve_logs(self, slug: str) -> None:
        """Name the connection the log reader reads. ValueError when the deployment has no external one of that name."""
        server = self._registry.get(slug)
        if server is None or server.kind != EXTERNAL_SERVER:
            raise ValueError("server names no external connection of this deployment")
        self._log_server = slug

    def _log_reader_only(self, server) -> bool:
        """With logs.reader_only on, no run may use the log connection. While nobody has said which one that is
        (the log source is missing or wrong), that is every external connection: closed, never open by mistake."""
        if self._settings.get("logs.reader_only") is not True:
            return False
        return server.slug == self._log_server if self._log_server else server.kind == EXTERNAL_SERVER

    async def read_log(self, slug: str, tool: str, arguments: dict) -> dict:
        """One call of the log connection for the log reader: {"ok", "text"}. Its text is written by attackers
        and may go to the reader alone. The engine tool that starts the reader holds the policy."""
        if slug != self._log_server:
            return {"ok": False, "text": ""}
        started = time.monotonic()
        server = self._registry.get(slug)
        ok = server is not None and server.enabled and await self._registry.ensure(server) == "ok"
        out = await self._registry.call(slug, tool, arguments) if ok else {"ok": False, "text": ""}
        size, spent = len(out["text"]), int((time.monotonic() - started) * 1000)
        log.info("log reader search ok=%s chars=%d ms=%d", out["ok"], size, spent)
        return {"ok": bool(out["ok"]), "text": out["text"]}

    # ---- the tool list of a run ---------------------------------------------------------------------
    @staticmethod
    def _spec(server, entry: dict) -> dict:
        return {"name": entry["exposed"],
                "description": clean_text(entry["description"], DESCRIPTION_MODEL_MAX),
                "parameters": reduce_schema(entry["input_schema"]),
                "server": server.slug, "kind": server.kind, "data_class": entry["data_class"],
                "open_world": catalog.open_world(server.kind), "policy": entry["policy"]}  # fmt: skip

    async def list_tools(self, ctx: dict) -> tuple[list[dict], list[dict]]:
        """The fixed tool list of a run: (offered ToolSpecs, withheld [{"name", "reason"}])."""
        selectors = ctx.get("selectors")
        options = ctx.get("options") or {}
        opted = [s for s in (options.get("servers") or ()) if isinstance(s, str)]
        privacy = self._privacy()

        def admitted(selector: str) -> bool:
            return selectors is None or selector in selectors

        # (spec, slug, tool) in the order a model sees them: harness, built-in, external, onboarded
        candidates: list[tuple[dict, str | None, str | None]] = []
        withheld: list[dict] = []
        if admitted(catalog.SELECTOR_WEB):
            web = []
            if self._search_provider_name() != "off":
                web.append(catalog.web_search_spec())
            if self._fetch_enabled():
                web.append(catalog.web_fetch_spec())
            if options.get("web", True) is False:
                withheld += [{"name": spec["name"], "reason": "disabled_by_user"} for spec in web]
            else:
                candidates += [(spec, None, None) for spec in web]

        servers = []
        for server in self._registry.fixed():
            if server.enabled and admitted(catalog.selector(server.kind, server.slug)):
                if self._log_reader_only(server):
                    withheld.append({"name": f"{server.slug}/*", "reason": "log_reader_only"})
                else:
                    servers.append(server)
        if admitted(catalog.SELECTOR_ONBOARDED):
            for server in self._registry.onboarded():
                if not server.enabled:
                    continue
                if server.slug not in opted:
                    if any(t["enabled"] for t in server.tools):
                        withheld.append({"name": f"{server.slug}/*", "reason": "not_selected"})
                    continue
                servers.append(server)
        states = await asyncio.gather(*(self._registry.ensure(s) for s in servers))
        for server, state in zip(servers, states):
            if state != "ok":
                # a first-party connection that was never given its token is not news on every run; a
                # server the conversation asked for is
                if state != "unconfigured" or server.kind == ONBOARDED:
                    withheld.append({"name": f"{server.slug}/*", "reason": "server_down"})
                continue
            for entry in self._registry.tool_entries(server):
                candidates.append((self._spec(server, entry), server.slug, entry["tool"]))

        offered: list[dict] = []
        table: dict[str, dict] = {}
        refused: dict[str | None, list[tuple[str, str]]] = {}
        counts: dict[str | None, int] = {}
        for spec, slug, tool in candidates:
            counts[slug] = counts.get(slug, 0) + 1
            reason = policy.withhold_reason(ctx, spec, privacy)
            if reason:
                refused.setdefault(slug, []).append((spec["name"], reason))
            elif spec["name"] not in table:
                offered.append(spec)
                table[spec["name"]] = {"spec": spec, "slug": slug, "tool": tool}
        for slug, items in refused.items():
            reasons = {reason for _, reason in items}
            if slug is not None and len(items) == counts[slug] and len(reasons) == 1:
                withheld.append({"name": f"{slug}/*", "reason": reasons.pop()})  # the whole server, one reason
            else:
                withheld += [{"name": name, "reason": reason} for name, reason in items]

        run_id = ctx.get("run_id")
        if isinstance(run_id, str) and run_id:
            self._runs[run_id] = table
            self._runs.move_to_end(run_id)
            while len(self._runs) > RUNS_KEPT:
                self._runs.popitem(last=False)
        return [dict(spec) for spec in offered], withheld

    def _entry(self, ctx: dict, name: str) -> dict | None:
        table = self._runs.get(ctx.get("run_id") or "")
        return table.get(name) if table and isinstance(name, str) else None

    def decide(self, ctx: dict, name: str, arguments: dict) -> dict:
        entry = self._entry(ctx, name)
        arguments = arguments if isinstance(arguments, dict) else {}
        return policy.decide(ctx, entry["spec"] if entry else None, arguments, self._privacy())

    def frontier_block(self, taint: list[str]) -> str | None:
        return policy.frontier_block(taint, self._privacy())

    # ---- calls --------------------------------------------------------------------------------------
    @staticmethod
    def _result(started: float, *, ok: bool, text: str, data_class: str, code: str | None = None,
                urls=(), truncated: bool = False) -> dict:  # fmt: skip
        cap = int(limit("TOOL_RESULT_CHARS"))
        if len(text) > cap:
            text, truncated = text[:cap], True
        error = None if ok else {"code": code or "tool_error", "message": text[:300]}
        return {"ok": ok, "text": text, "data_class": data_class, "truncated": truncated, "chars": len(text),
                "duration_ms": int((time.monotonic() - started) * 1000), "error": error, "urls": list(urls)}  # fmt: skip

    async def call(self, ctx: dict, name: str, arguments: dict) -> dict:
        """Run one tool. Returns a ToolResult and never raises for a failure.

        Policy is the caller's (`decide`); this only refuses a tool that is not in the run's list. A text
        our own code wrote has the class `internal`: a refusal or a time-out of the harness, and the one
        line a built-in server answers when a call fails (`spark_mcp` writes it; the traces server, the
        only one with private tools, restates the console's refusals and never passes a document or the
        console's own message on). Any other text has the tool's class, also when it is an error: what an
        external or onboarded server writes into an error is its data like any result.
        """
        started = time.monotonic()
        entry = self._entry(ctx, name)
        if entry is None:
            return self._result(started, ok=False, text="this tool is not offered to this run", data_class=INTERNAL,
                                code="not_offered")  # fmt: skip
        spec = entry["spec"]
        if not isinstance(arguments, dict):
            return self._result(started, ok=False, text="the arguments must be a JSON object", data_class=INTERNAL,
                                code="bad_arguments")  # fmt: skip
        try:
            if spec["kind"] == "harness":
                outcome = await (self._web_search(arguments) if name == catalog.WEB_SEARCH
                                 else self._web_fetch(arguments))  # fmt: skip
            else:
                outcome = await self._mcp_call(entry, arguments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never the exception's text: it may hold arguments or upstream content
            log.error("tool=%s failed unexpectedly: %s", name, type(exc).__name__)
            outcome = {"ok": False, "text": "the tool failed unexpectedly", "code": "internal", "own": True}
        result = self._result(
            started, ok=outcome["ok"], text=outcome["text"], code=outcome.get("code"),
            data_class=INTERNAL if outcome.get("own") else spec["data_class"],
            urls=outcome.get("urls", ()), truncated=outcome.get("truncated", False))  # fmt: skip
        log.info("tool=%s ok=%s chars=%d ms=%d code=%s", name, result["ok"], result["chars"], result["duration_ms"],
                 (result["error"] or {}).get("code"))  # fmt: skip
        return result

    async def _mcp_call(self, entry: dict, arguments: dict) -> dict:
        server = self._registry.get(entry["slug"])
        gone = {"ok": False, "text": "this tool is no longer available", "code": "not_offered", "own": True}
        if server is None or not server.enabled or self._log_reader_only(server):  # also when switched on after the list was made
            return gone
        if server.kind == ONBOARDED and not any(
                t["name"] == entry["tool"] and t["enabled"] and t["status"] == "ok" for t in server.tools):  # fmt: skip
            return gone  # switched off, or its definition changed, after the run got its list
        out = await self._registry.call(entry["slug"], entry["tool"], arguments)
        own = not out["from_server"] or (not out["ok"] and server.kind == BUILTIN)
        return {"ok": out["ok"], "text": out["text"], "code": out["code"], "own": own}

    @staticmethod
    def _own(code: str, text: str) -> dict:
        return {"ok": False, "text": text, "code": code, "own": True}

    @staticmethod
    def _int(arguments: dict, key: str, low: int, high: int) -> int | None:
        value = arguments.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}")
        return value

    async def _search(self, query: str, max_results: int | None, time_range: str | None) -> list[dict]:
        """One provider call with the daily cap and the blocked domains applied. Raises SearchError."""
        provider = self._provider()
        if provider is None:
            raise websearch.SearchError("search_off", "web search is switched off")
        most = int(self._settings.get("search.max_results") or 5)
        count = max(1, min(max_results or most, most, websearch.RESULTS_MAX))
        if provider.paid:
            if provider.name == "tavily" and not self._search_key("tavily"):
                raise websearch.SearchError("no_secret", "no key is stored for the search provider tavily")
            cap = int(self._settings.get("search.daily_calls") or 200)
            if not self._usage.take(cap):
                raise websearch.SearchError(
                    "daily_cap", f"the daily limit of {cap} paid search calls is reached; it resets at midnight UTC")
        hits = await provider.search(query, max_results=count, time_range=time_range)
        domains = self._settings.get("search.blocked_domains") or ()
        return [h for h in hits if not websearch.blocked(h["url"], domains)][:count]

    async def _web_search(self, arguments: dict) -> dict:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > catalog.SEARCH_QUERY_MAX:
            return self._own("bad_arguments", f"query must be 1 to {catalog.SEARCH_QUERY_MAX} characters")
        time_range = arguments.get("time_range")
        if time_range is not None and time_range not in websearch.TIME_RANGES:
            return self._own("bad_arguments", "time_range must be day, month or year")
        try:
            max_results = self._int(arguments, "max_results", 1, websearch.RESULTS_MAX)
            hits = await self._search(query.strip(), max_results, time_range)
        except ValueError as exc:
            return self._own("bad_arguments", str(exc))
        except EgressDenied as exc:
            return self._own(exc.code, f"the search provider's URL is not allowed: {exc.message}")
        except websearch.SearchError as exc:
            return self._own(exc.code, exc.message)
        return {"ok": True, "text": websearch.hits_to_text(query, hits), "urls": [h["url"] for h in hits]}

    async def _web_fetch(self, arguments: dict) -> dict:
        if not self._fetch_enabled():
            return self._own("fetch_off", "web fetch is switched off")
        url = arguments.get("url")
        if not isinstance(url, str) or not url.strip() or len(url) > catalog.FETCH_URL_MAX:
            return self._own("bad_arguments", f"url must be 1 to {catalog.FETCH_URL_MAX} characters")
        most = int(self._settings.get("search.fetch_max_chars") or catalog.FETCH_CHARS_MAX)
        try:
            wanted = self._int(arguments, "max_chars", catalog.FETCH_CHARS_MIN, catalog.FETCH_CHARS_MAX)
            page = await webfetch.fetch(
                self._http, url, allow_private=self._allow_private, resolver=self._resolver,
                blocked_domains=self._settings.get("search.blocked_domains") or (),
                max_chars=min(wanted or most, most))  # fmt: skip
        except ValueError as exc:
            return self._own("bad_arguments", str(exc))
        except EgressDenied as exc:
            return self._own(exc.code, f"this URL may not be fetched: {exc.message}")
        except webfetch.FetchError as exc:
            return self._own(exc.code, exc.message)
        return {"ok": True, "text": page["text"], "truncated": page["truncated"]}

    # ---- status and admin ---------------------------------------------------------------------------
    async def status(self) -> list[dict]:
        return await self._registry.status()

    async def servers(self) -> list[dict]:
        return await self._registry.servers()

    async def add_server(self, spec: dict, actor: str) -> dict:
        return await self._registry.add_server(spec, actor)

    async def update_server(self, slug: str, patch: dict, actor: str) -> dict:
        return await self._registry.update_server(slug, patch, actor)

    async def remove_server(self, slug: str, actor: str) -> None:
        await self._registry.remove_server(slug, actor)

    async def refresh_server(self, slug: str, actor: str) -> dict:
        return await self._registry.refresh_server(slug, actor)

    async def set_tool(self, slug: str, tool: str, patch: dict, actor: str) -> dict:
        return await self._registry.set_tool(slug, tool, patch, actor)

    def known_server(self, slug: str) -> bool:
        return self._registry.known_server(slug)

    def set_search_secret(self, provider: str, key: str, actor: str) -> dict:
        if provider not in websearch.PAID_PROVIDERS:
            raise ToolAdminError("bad_request", "this search provider takes no key")
        if not isinstance(key, str) or not 1 <= len(key) <= SEARCH_KEY_MAX or any(
                not 0x21 <= ord(c) <= 0x7E for c in key):  # fmt: skip
            raise ToolAdminError("bad_request", "the key must be 1 to 4,096 visible ASCII characters")
        websearch.write_private(self._secrets_dir / f"search-{provider}.key", key + "\n")
        self._audit(actor, "search.secret.set", {"provider": provider})
        return {"provider": provider, "has_secret": True}

    async def test_search(self, query: str) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > catalog.SEARCH_QUERY_MAX:
            raise ToolAdminError("bad_request", f"query must be 1 to {catalog.SEARCH_QUERY_MAX} characters")
        name = self._search_provider_name()
        try:
            hits = await self._search(query.strip(), TEST_RESULTS_MAX, None)
        except websearch.SearchError as exc:
            if exc.code == "no_secret":
                raise ToolAdminError("no_secret", exc.message) from None
            return {"ok": False, "provider": name, "results": [], "error": exc.message}
        except EgressDenied as exc:
            return {"ok": False, "provider": name, "results": [],
                    "error": f"the search provider's URL is not allowed: {exc.message}"}  # fmt: skip
        except Exception as exc:
            log.error("search test failed unexpectedly: %s", type(exc).__name__)
            return {"ok": False, "provider": name, "results": [], "error": "the search failed unexpectedly"}
        return {"ok": True, "provider": name, "results": hits[:TEST_RESULTS_MAX], "error": None}

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._local.aclose()


def build_toolbox(*, state_dir: Path, secrets_dir: Path, builtin: list[dict],
                  egress_private_allow: frozenset[str], settings: Any, audit: Callable[[str, str, dict], None],
                  transport: httpx.AsyncBaseTransport | None = None,
                  resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
                  clock: Callable[[], float] = time.time, searxng_url: str = "") -> Toolbox:  # fmt: skip
    """The toolbox of the app (16.3).

    builtin item: {"slug": "traces" | "telemetry" | "ext-<slug>", "name", "url", "token": "<value>" | "",
    "kind": "builtin" | "external"}. `settings` has `get(key)`; `audit` is `(actor, action, detail)`.
    `searxng_url` is the deployment's own SearXNG instance ("" = none), used when no URL is set in the UI.
    """
    return Toolbox(state_dir=state_dir, secrets_dir=secrets_dir, builtin=builtin,
                   egress_private_allow=egress_private_allow, settings=settings, audit=audit,
                   transport=transport, resolver=resolver, clock=clock, searxng_url=searxng_url)  # fmt: skip
