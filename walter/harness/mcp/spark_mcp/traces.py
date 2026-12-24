"""`mcp-traces`: the trace store as MCP tools, through the traces console's JSON API.

Two kinds of tools. Metadata tools take structured filters, build the query themselves and return only an
allow-list of fields: no content, no identifier. Content tools take a free query and return text; the
harness offers them to admins on local models only. On `spark-llm-calls` every search and facet call leaves
the harness's own calls out, and nothing can turn that off.

Run: `python -m spark_mcp.traces` (BIND, CONSOLE_URL, HARNESS_KEY_ALIAS, TOKEN_FILE).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Mapping

import httpx
from starlette.applications import Starlette

from . import __version__, bounds
from .bounds import AGENT_EVENTS, INDEXES, LLM_CALLS, ToolError, bad
from .kit import Tool, create_mcp_app, hosts_for, read_token, serve

NAME = "spark-traces"
INSTRUCTIONS = (
    "Read-only access to the trace store: one document per gateway call (spark-llm-calls) and per agent event "
    "(spark-agent-events). Times are Unix seconds; without a range a call covers the last 24 hours, and a range "
    "is at most 92 days. traces_indexes lists the filter fields. The calls of this harness itself are never "
    "returned."
)
URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/-]*)?$")
_CODE_RE = re.compile(r"^[a-z_]{1,40}$")

# What the console's refusals mean, in our words. Its own message is never passed on.
_REFUSALS = {
    "bad_range": "the time range is not valid: from before to, not in the future, at most 92 days",
    "bad_query": "the trace store refused the query",
    "bad_sort": "this index cannot be sorted that way",
    "bad_index": "unknown index",
    "bad_id": "the id is not valid",
    "bad_alias": "the alias is not valid",
    "bad_field": "a field name is not valid",
    "quickwit_error": "the trace store refused the request",
}


# --- the console ---------------------------------------------------------------------------------------
class Console:
    """The only code that talks to the traces console: one method per route, no generic request."""

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(bounds.CONSOLE_TIMEOUT_S, connect=bounds.CONNECT_TIMEOUT_S),
            follow_redirects=False, trust_env=False, headers={"Content-Type": "application/json"},
        )  # fmt: skip
        self._slots = asyncio.Semaphore(bounds.CONSOLE_CONCURRENCY)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                    body: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        query = {k: str(v) for k, v in (params or {}).items() if v is not None}
        content = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode() if body is not None else None
        try:
            async with self._slots:
                async with self._client.stream(method, self._base + path, params=query, content=content) as r:
                    raw = b""
                    async for chunk in r.aiter_bytes():
                        raw += chunk
                        if len(raw) > bounds.CONSOLE_MAX_RESPONSE_BYTES:
                            raise ToolError("upstream", "the traces console answered with too much data; ask for less")
                    status = r.status_code
        except httpx.TimeoutException:
            raise ToolError("upstream", "the traces console did not answer in time") from None
        except httpx.HTTPError:
            raise ToolError("upstream", "the traces console cannot be reached") from None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = None
        if status == 200 and isinstance(data, dict):
            return data
        code = ""
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            got = data["error"].get("code")
            code = got if isinstance(got, str) and _CODE_RE.match(got) else ""
        if status == 404:
            raise ToolError("not_found", "not found (or past its retention)")
        if status == 400:
            raise ToolError(code or "bad_request", _REFUSALS.get(code, "the traces console refused the request"))
        raise ToolError("upstream", f"the traces console answered {status}")

    async def indexes(self) -> dict[str, Any]:
        return await self._send("GET", "/api/v1/indexes")

    async def overview(self, start: int | None, end: int | None) -> dict[str, Any]:
        return await self._send("GET", "/api/v1/overview", params={"from": start, "to": end})

    async def sessions(self, start: int | None, end: int | None, limit: int) -> dict[str, Any]:
        return await self._send("GET", "/api/v1/sessions", params={"from": start, "to": end, "limit": limit})

    async def session(self, sid: str, start: int | None, end: int | None, alias: str | None) -> dict[str, Any]:
        if not bounds.DOC_ID_RE.match(sid):  # the id becomes a path segment
            raise bad("invalid session id", "bad_id")
        return await self._send("GET", f"/api/v1/sessions/{sid}", params={"from": start, "to": end, "alias": alias})

    async def search(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", "/api/v1/search", body=body)

    async def facets(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", "/api/v1/facets", body=body)

    async def doc(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", "/api/v1/doc", body=body)


# --- shaping -------------------------------------------------------------------------------------------
def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _num(v: Any) -> Any:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _range(args: dict[str, Any]) -> tuple[int | None, int | None]:
    start, end = bounds.unix_time(args.get("from"), "from"), bounds.unix_time(args.get("to"), "to")
    if start is not None and end is not None and start >= end:
        raise bad("from must be before to", "bad_range")
    return start, end


def _with_range(body: dict[str, Any], start: int | None, end: int | None) -> dict[str, Any]:
    if start is not None:
        body["from"] = start
    if end is not None:
        body["to"] = end
    return body


def _sort(v: Any, index: str) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or not bounds.SORT_RE.match(v) or (":" in v and v.split(":")[0] not in bounds.SORTABLE[index]):
        raise bad("sort must be desc, asc or <field>:desc|asc with one of: " + ", ".join(bounds.SORTABLE[index]), "bad_sort")
    return v


def _echo(d: dict[str, Any]) -> dict[str, Any]:
    """The numbers the console says a page covers."""
    return {k: _num(d.get(k)) for k in ("from", "to", "count", "limit", "offset") if k in d}


_USAGE = ("calls", "failed", "error_rate", "tokens_in", "tokens_out", "cost_usd", "p50_ms", "p95_ms")
_TERM_CHARS = bounds.META_VALUE_CHARS


def _terms(rows: Any, extra: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    out = []
    for r in _list(rows)[:50]:
        if isinstance(r, dict):
            row = {"value": bounds.meta_value(r.get("value")) if not isinstance(r.get("value"), list) else None}
            row.update({k: _num(r.get(k)) for k in ("count", *extra) if k in r})
            out.append(row)
    return out


def _histogram(v: Any) -> dict[str, Any]:
    h = _dict(v)
    rows = [{k: _num(b.get(k)) for k in ("t", "count", "failed") if k in b} for b in _list(h.get("buckets"))[:130] if isinstance(b, dict)]
    return {"interval_s": _num(h.get("interval_s")), "buckets": rows}


# --- the tools -----------------------------------------------------------------------------------------
_TIME = {"type": "integer", "minimum": 0, "maximum": bounds.TIME_MAX}
_INDEX = {"type": "string", "enum": list(INDEXES)}
_FILTERS = {
    "type": "object",
    "description": "Exact-match filters, joined by AND. Keys: the filter fields of the index (see traces_indexes).",
    "additionalProperties": {"type": ["string", "number", "boolean"], "maxLength": bounds.FILTER_VALUE_CHARS},
    "maxProperties": bounds.FILTERS_MAX,
}
_SORT = {"type": "string", "maxLength": 48, "description": "desc, asc (by time) or <field>:desc|asc"}
_ALL_FILTER_FIELDS = sorted({f for fs in bounds.FILTER_FIELDS.values() for f in fs})


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


def build_tools(console: Console, alias: str) -> list[Tool]:
    def scoped(index: str, query: str) -> str:
        """The harness's own calls are left out of every query on the call index."""
        return bounds.exclude_alias(query, alias) if index == LLM_CALLS else query

    def own(doc: Any) -> bool:
        return isinstance(doc, dict) and doc.get("key_alias") == alias

    # ---------------------------------------------------------------- metadata tools (class internal)
    async def traces_indexes(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ())
        d = await console.indexes()
        live = {i.get("index"): i for i in _list(d.get("indexes")) if isinstance(i, dict)}
        out = []
        for index in INDEXES:
            i = _dict(live.get(index))
            out.append({
                "index": index,
                "ok": i.get("ok") is True,
                "docs": _num(i.get("docs")),
                "min_timestamp": _num(i.get("min_timestamp")), "max_timestamp": _num(i.get("max_timestamp")),
                "filter_fields": [{"name": f, "values": list(v)} for f, v in bounds.FILTER_FIELDS[index].items()],
                "output_fields": list(bounds.OUTPUT_FIELDS[index]),
                "sortable": list(bounds.SORTABLE[index]),
            })  # fmt: skip
        return {"indexes": out, "limits": {"max_range_s": 92 * 86_400, "default_range_s": 86_400,
                                           "meta_limit_max": bounds.META_LIMIT_MAX, "offset_max": bounds.OFFSET_MAX,
                                           "facet_fields_max": bounds.FACET_FIELDS_MAX, "facet_size_max": bounds.FACET_SIZE_MAX}}  # fmt: skip

    async def traces_overview(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("from", "to"))
        start, end = _range(args)
        d = await console.overview(start, end)
        calls, agent = d.get("calls"), d.get("agent")
        out: dict[str, Any] = {
            "from": _num(d.get("from")), "to": _num(d.get("to")),
            "scope": "totals and breakdowns count the calls of every key, this harness's included; the call rows "
                     "leave this harness's calls out",
            "calls": None, "calls_available": isinstance(calls, dict),
            "agent": None, "agent_available": isinstance(agent, dict),
        }  # fmt: skip
        if isinstance(calls, dict):
            out["calls"] = {
                **{k: _num(calls.get(k)) for k in (*_USAGE, "frontier_fallbacks")},
                "histogram": _histogram(calls.get("histogram")),
                "by_route": _terms(calls.get("by_route")),
                "by_model": _terms(calls.get("by_model"), _USAGE),
                "by_kind": _terms(calls.get("by_kind"), _USAGE),
            }
        for name in ("slowest", "most_expensive", "recent_errors"):
            out[name] = [bounds.meta_row(LLM_CALLS, h) for h in _list(d.get(name))[:20] if not own(h)]
        if isinstance(agent, dict):
            out["agent"] = {
                **{k: _num(agent.get(k)) for k in ("events", "sessions", "tool_calls", "tool_failures", "delegations")},
                "kinds": _terms(agent.get("kinds")), "profiles": _terms(agent.get("profiles")),
                "tools": _terms(agent.get("tools"), ("failed",)),
            }
        out = bounds.scrub(out, bounds.TRACE_DROP_KEYS)
        if isinstance(out.get("calls"), dict) and len(bounds.compact(out)) > bounds.RESULT_MAX_CHARS:
            out["calls"]["histogram"] = {"interval_s": out["calls"]["histogram"]["interval_s"], "buckets": []}
            out["truncated"] = True
        return out

    async def traces_facets(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("index", "filters", "from", "to", "fields", "size"))
        index = bounds.choice(args.get("index"), "index", INDEXES, "bad_index")
        query = scoped(index, bounds.filters_query(index, args.get("filters")))
        start, end = _range(args)
        allowed = tuple(bounds.FILTER_FIELDS[index])
        names = bounds.choices(args.get("fields"), "fields", allowed, bounds.FACET_FIELDS_MAX, "bad_field")
        names = names or list(bounds.DEFAULT_FACETS[index])
        size = bounds.integer(args.get("size"), "size", 1, bounds.FACET_SIZE_MAX, default=bounds.FACET_SIZE_DEFAULT)
        d = await console.facets(_with_range({"index": index, "query": query, "fields": names, "size": size}, start, end))
        got = _dict(d.get("facets"))
        facets: dict[str, Any] = {}
        for f in names:  # only the fields that were asked for, whatever came back
            node = _dict(got.get(f))
            facets[f] = {"buckets": _terms(node.get("buckets"))[: bounds.FACET_SIZE_MAX]}
            if "error" in node:
                facets[f]["available"] = False
        return {"index": index, "from": _num(d.get("from")), "to": _num(d.get("to")), "facets": facets}

    async def traces_search_meta(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("index", "filters", "from", "to", "limit", "offset", "sort"))
        index = bounds.choice(args.get("index"), "index", INDEXES, "bad_index")
        query = scoped(index, bounds.filters_query(index, args.get("filters")))
        start, end = _range(args)
        body: dict[str, Any] = {
            "index": index, "query": query,
            "limit": bounds.integer(args.get("limit"), "limit", 1, bounds.META_LIMIT_MAX, default=bounds.META_LIMIT_DEFAULT),
            "offset": bounds.integer(args.get("offset"), "offset", 0, bounds.OFFSET_MAX, default=0),
        }  # fmt: skip
        sort = _sort(args.get("sort"), index)
        if sort:
            body["sort"] = sort
        d = await console.search(_with_range(body, start, end))
        hits = [bounds.meta_row(index, h) for h in _list(d.get("hits"))[: body["limit"]] if isinstance(h, dict) and not own(h)]
        return bounds.fit_rows({"index": index, **_echo(d), "hits": hits}, "hits")

    # ---------------------------------------------------------------- content tools (class private)
    async def traces_sessions(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("from", "to", "limit"))
        start, end = _range(args)
        limit = bounds.integer(args.get("limit"), "limit", 1, bounds.SESSIONS_LIMIT_MAX, default=bounds.SESSIONS_LIMIT_DEFAULT)
        d = await console.sessions(start, end, limit)
        keep = ("session_id", "profile", "host", "start", "end", "duration_s", "events", "tool_calls", "tool_failures",
                "delegations", "ended")  # fmt: skip
        rows = [{k: bounds.clip(r.get(k), 200) for k in keep if k in r} for r in _list(d.get("sessions"))[:limit] if isinstance(r, dict)]
        return bounds.fit_rows({"from": _num(d.get("from")), "to": _num(d.get("to")), "total": _num(d.get("total")),
                                "sessions": rows}, "sessions")  # fmt: skip

    async def traces_search(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("index", "query", "from", "to", "limit", "offset", "sort"))
        index = bounds.choice(args.get("index"), "index", INDEXES, "bad_index")
        query = scoped(index, bounds.free_query(args.get("query")))
        if len(query) > bounds.CONSOLE_QUERY_MAX:
            raise bad("the query is too long", "bad_query")
        start, end = _range(args)
        body: dict[str, Any] = {
            "index": index, "query": query,
            "limit": bounds.integer(args.get("limit"), "limit", 1, bounds.SEARCH_LIMIT_MAX, default=bounds.SEARCH_LIMIT_DEFAULT),
            "offset": bounds.integer(args.get("offset"), "offset", 0, bounds.OFFSET_MAX, default=0),
        }  # fmt: skip
        sort = _sort(args.get("sort"), index)
        if sort:
            body["sort"] = sort
        d = await console.search(_with_range(body, start, end))
        hits = []
        for h in _list(d.get("hits"))[: body["limit"]]:
            if not isinstance(h, dict) or own(h):
                continue
            hits.append({k: bounds.clip_deep(v, bounds.HIT_TEXT_CHARS) for k, v in h.items() if k not in bounds.RAW_FIELDS})
        return bounds.fit_rows({"index": index, **_echo(d), "hits": hits}, "hits")

    async def traces_session(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("sid", "from", "to", "alias"))
        sid = bounds.string(args.get("sid"), "sid", 128, required=True, code="bad_id")
        if not sid or not bounds.DOC_ID_RE.match(sid):
            raise bad("invalid session id", "bad_id")
        want = bounds.string(args.get("alias"), "alias", 64, code="bad_alias")
        if want is not None and not bounds.SESSION_ALIAS_RE.match(want):
            raise bad("invalid key alias", "bad_alias")
        if want == alias:
            raise bad("the calls of this harness's own key are not available here", "bad_alias")
        start, end = _range(args)
        d = await console.session(sid, start, end, want)
        events = _list(d.get("events"))
        cut = len(events) > bounds.SESSION_EVENTS_MAX or d.get("truncated") is True
        events = [bounds.clip_deep(e, bounds.SESSION_TEXT_CHARS) for e in events[: bounds.SESSION_EVENTS_MAX] if isinstance(e, dict)]
        llm = d.get("llm")
        if isinstance(llm, dict):
            if llm.get("alias") == alias:  # the console picked the harness's key by itself: its calls stay out
                llm = {"alias": None, "count": 0, "calls": []}
            else:
                llm = {"alias": bounds.clip(llm.get("alias"), 64), "count": _num(llm.get("count")),
                       "calls": [bounds.clip_deep(c, 200) for c in _list(llm.get("calls"))[:100]
                                 if isinstance(c, dict) and not own(c)]}  # fmt: skip
        else:
            llm = None
        out: dict[str, Any] = {k: bounds.clip(d.get(k), 400) for k in (
            "session_id", "profile", "host", "cwd", "start", "end", "duration_s", "count", "tool_calls", "tool_failures",
            "delegations") if k in d}  # fmt: skip
        out.update({"events": events, "llm": llm})
        if cut:
            out["truncated"] = True
        if len(bounds.compact(out)) > bounds.RESULT_MAX_CHARS and llm:
            out["llm"] = {**llm, "calls": llm["calls"][:20]}
            out["truncated"] = True
        return bounds.fit_rows(out, "events")

    async def traces_get_document(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("index", "id", "at", "raw"))
        index = bounds.choice(args.get("index"), "index", INDEXES, "bad_index")
        ident = bounds.string(args.get("id"), "id", 128, required=True, code="bad_id")
        if not ident or not bounds.DOC_ID_RE.match(ident):
            raise bad("invalid id", "bad_id")
        at = bounds.unix_time(args.get("at"), "at")
        raw = bounds.boolean(args.get("raw"), "raw")
        body: dict[str, Any] = {"index": index, "id": ident}
        if at is not None:
            body["at"] = at
        d = await console.doc(body)
        doc = d.get("doc")
        if not isinstance(doc, dict) or own(doc):  # a document of the harness's own key does not exist here
            raise ToolError("not_found", "not found (or past its retention)")
        upstream_capped = [k for k in _list(d.get("capped")) if isinstance(k, str) and k in doc]
        omitted = sorted(k for k in doc if k in bounds.RAW_FIELDS) if not raw else []
        kept = {k: v for k, v in doc.items() if raw or k not in bounds.RAW_FIELDS}

        def build(chars: int) -> dict[str, Any]:
            capped = list(upstream_capped)
            out_doc: dict[str, Any] = {}
            for k, v in kept.items():
                if not isinstance(v, str):
                    v = bounds.clip_deep(v, chars)
                elif len(v) > chars:
                    v = bounds.clip(v, chars)
                    if k not in capped:
                        capped.append(k)
                out_doc[k] = v
            out = {"index": index, "id": ident, "doc": out_doc, "capped": [k for k in capped if k in out_doc]}
            if omitted:
                out["omitted"] = omitted
            if chars < bounds.DOC_TEXT_CHARS:
                out["truncated"] = True
            return out

        steps = [bounds.DOC_TEXT_CHARS]
        while steps[-1] > bounds.DOC_TEXT_FLOOR:
            steps.append(max(bounds.DOC_TEXT_FLOOR, steps[-1] // 2))
        out = bounds.fit(build, steps)
        if len(bounds.compact(out)) > bounds.RESULT_MAX_CHARS:
            raise ToolError("too_large", "the document has too many fields to return within the result budget")
        return out

    return [
        Tool("traces_indexes", "Trace indexes",
             "The two trace indexes: document counts, time span, the filter fields of the metadata tools with their "
             "known values, the fields a metadata result carries, and what can be sorted on.",
             _schema({}), traces_indexes),
        Tool("traces_overview", "Trace overview",
             "Totals for a time range: calls, failures, tokens, cost and latency, by route, model and key class; the "
             "slowest, most expensive and failed calls as metadata; agent sessions, tool calls and failures. No content.",
             _schema({"from": _TIME, "to": _TIME}), traces_overview),
        Tool("traces_facets", "Trace facets",
             "Counts per value of metadata fields, for the documents that match the filters in a time range.",
             _schema({"index": _INDEX, "filters": _FILTERS, "from": _TIME, "to": _TIME,
                      "fields": {"type": "array", "items": {"type": "string", "enum": _ALL_FILTER_FIELDS},
                                 "minItems": 1, "maxItems": bounds.FACET_FIELDS_MAX},
                      "size": {"type": "integer", "minimum": 1, "maximum": bounds.FACET_SIZE_MAX}}, ("index",)),
             traces_facets),
        Tool("traces_search_meta", "Search trace metadata",
             "Documents that match the filters in a time range, as metadata only: status, model, route, tokens, cost, "
             "latency, tool names. No prompts, no responses, no identifiers.",
             _schema({"index": _INDEX, "filters": _FILTERS, "from": _TIME, "to": _TIME,
                      "limit": {"type": "integer", "minimum": 1, "maximum": bounds.META_LIMIT_MAX},
                      "offset": {"type": "integer", "minimum": 0, "maximum": bounds.OFFSET_MAX},
                      "sort": _SORT}, ("index",)),
             traces_search_meta),
        Tool("traces_sessions", "Agent sessions",
             "Agent sessions in a time range, newest first: id, profile, host, duration, events, tool calls and failures.",
             _schema({"from": _TIME, "to": _TIME,
                      "limit": {"type": "integer", "minimum": 1, "maximum": bounds.SESSIONS_LIMIT_MAX}}),
             traces_sessions),
        Tool("traces_search", "Search trace content",
             "Full-text search of one index with the trace store's query language (field:value, quoted phrases, AND, "
             "OR, NOT, parentheses). Returns documents with their text fields cut to their first 400 characters; "
             "traces_get_document returns one in full.",
             _schema({"index": _INDEX, "query": {"type": "string", "maxLength": bounds.QUERY_MAX_CHARS},
                      "from": _TIME, "to": _TIME,
                      "limit": {"type": "integer", "minimum": 1, "maximum": bounds.SEARCH_LIMIT_MAX},
                      "offset": {"type": "integer", "minimum": 0, "maximum": bounds.OFFSET_MAX},
                      "sort": _SORT}, ("index",)),
             traces_search),
        Tool("traces_session", "One agent session",
             "The events of one agent session in order (at most 100, texts cut at 1,000 characters) and the gateway "
             "calls one key made while it ran.",
             _schema({"sid": {"type": "string", "maxLength": 128}, "from": _TIME, "to": _TIME,
                      "alias": {"type": "string", "maxLength": 64}}, ("sid",)),
             traces_session),
        Tool("traces_get_document", "One trace document",
             "One whole document by its id (`_id` of a search hit); `at` (its time, Unix seconds) makes the lookup "
             "faster. Text fields are cut at 20,000 characters and named in `capped`. The stored request and response "
             "JSON come only with raw: true.",
             _schema({"index": _INDEX, "id": {"type": "string", "maxLength": 128}, "at": _TIME,
                      "raw": {"type": "boolean"}}, ("index", "id")),
             traces_get_document),
    ]  # fmt: skip


# --- the app -------------------------------------------------------------------------------------------
def create_app(environ: Mapping[str, str] | None = None, transport: httpx.AsyncBaseTransport | None = None,
               clock: Callable[[], float] = time.time) -> Starlette:  # fmt: skip
    """`clock` is part of the common signature; this server leaves every default time range to the console."""
    env = os.environ if environ is None else environ
    alias = env.get("HARNESS_KEY_ALIAS", "").strip()
    if not bounds.ALIAS_RE.match(alias):
        raise ValueError("HARNESS_KEY_ALIAS must be set to the harness's key alias (letters, digits, _ . -; at most 64)")
    url = env.get("CONSOLE_URL", "http://127.0.0.1:3400").strip().rstrip("/")
    if not URL_RE.match(url):
        raise ValueError("CONSOLE_URL must be http://host[:port] with an optional path prefix")
    bind = env.get("BIND", "127.0.0.1:3510")
    console = Console(url, transport=transport)
    app = create_mcp_app(
        name=NAME, version=__version__, instructions=INSTRUCTIONS, tools=build_tools(console, alias),
        token=read_token(env.get("TOKEN_FILE", "")), allowed_hosts=hosts_for(bind, env.get("ALLOWED_HOSTS", "")),
    )  # fmt: skip

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await console.aclose()

    app.router.lifespan_context = lifespan
    app.state.bind = bind
    return app


def main() -> None:
    app = create_app()
    serve(app, app.state.bind)


if __name__ == "__main__":
    main()
