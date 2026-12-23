"""Endpoint logic: turns validated requests into bounded Quickwit searches and shapes the answers.

Every query string sent to Quickwit here is one of: the user's own (search, facets); one a model wrote
from the user's question (`ask`: checked like a typed one, and run here only to see that it parses and
how much it matches); or built from constants plus values that passed `validation` (ids and key
aliases are matched against a fixed character set and quoted). Every search has a time range, a hit
limit and bounded aggregations.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any, Awaitable, Callable

from . import config, fields, translate
from .config import AGENT_EVENTS, INDEXES, LLM_CALLS, Settings
from .quickwit import Quickwit, buckets, metric, percentile
from .translate import Translator
from .validation import (ApiError, doc_id, field_list, flag, index_name, integer, key_alias, only_keys, query_string,
                         question, quote, sort_spec, time_range)  # fmt: skip

log = logging.getLogger("console.service")

TOOL_CALLS = "event:post_tool_call"
TOOL_FAILURES = "event:post_tool_call AND NOT status:ok"
# What a row of the Overview's and the session page's call lists carries: never the content.
CALL_ROW = ("timestamp", "call_id", "status", "key_alias", "key_kind", "model_requested", "model_group", "route_class",
            "frontier_fallback", "duration_ms", "ttft_ms", "prompt_tokens", "completion_tokens", "total_tokens", "cost_usd",
            "finish_reason", "error_class", "error_code", "tool_calls")  # fmt: skip


def pick_interval(range_s: int) -> tuple[int, str]:
    for step, name in config.INTERVALS:
        if range_s / step <= config.MAX_HISTOGRAM_BUCKETS:
            return step, name
    return config.INTERVALS[-1]


def epoch(v: Any) -> float | None:
    """Seconds since 1970 from what Quickwit returns for a time: an RFC 3339 string in a hit, milliseconds as a
    date_histogram key, nanoseconds (or micro-, milliseconds) as a min/max over a datetime field."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        for scale in (1e9, 1e6, 1e3):
            if abs(x) >= 1e9 * scale / 10:
                return x / scale
        return x
    if isinstance(v, str):
        try:
            return datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _histogram(aggs: dict[str, Any], name: str, split: str | None = None) -> list[dict[str, Any]]:
    out = []
    for b in buckets(aggs, name)[: config.MAX_HISTOGRAM_BUCKETS + 2]:
        t = epoch(b.get("key"))
        if t is None:
            continue
        row = {"t": int(t), "count": int(b.get("doc_count") or 0)}
        if split:
            row["failed"] = sum(int(s.get("doc_count") or 0) for s in buckets(b, split) if s.get("key") == "failure")
        out.append(row)
    return out


def _key(b: dict[str, Any]) -> Any:
    return b.get("key_as_string", b.get("key"))


def _terms(aggs: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [{"value": _key(b), "count": int(b.get("doc_count") or 0)} for b in buckets(aggs, name)]


def _count(aggs: dict[str, Any], name: str, value: str) -> int:
    return sum(int(b.get("doc_count") or 0) for b in buckets(aggs, name) if str(_key(b)) == value)


def _usage_aggs() -> dict[str, Any]:
    return {
        "tokens_in": {"sum": {"field": "prompt_tokens"}},
        "tokens_out": {"sum": {"field": "completion_tokens"}},
        "cost": {"sum": {"field": "cost_usd"}},
        "latency": {"percentiles": {"field": "duration_ms", "percents": [50, 95]}},
        "status": {"terms": {"field": "status", "size": 2}},
    }


def _usage(node: dict[str, Any], calls: int) -> dict[str, Any]:
    failed = _count(node, "status", "failure")
    return {
        "calls": calls, "failed": failed, "error_rate": (failed / calls) if calls else None,
        "tokens_in": int(metric(node, "tokens_in") or 0), "tokens_out": int(metric(node, "tokens_out") or 0),
        "cost_usd": round(metric(node, "cost") or 0.0, 6),
        "p50_ms": percentile(node, "latency", "50.0"), "p95_ms": percentile(node, "latency", "95.0"),
    }  # fmt: skip


def _clip(v: Any, limit: int) -> tuple[Any, int | None]:
    """(value, full length when it was cut)."""
    if isinstance(v, str) and len(v) > limit:
        return v[:limit].rstrip() + "…", len(v)
    return v, None


def shape_hit(index: str, hit: dict[str, Any]) -> dict[str, Any]:
    """A document as a result page carries it: long text cut to its beginning, the stored JSON left out.
    `_id` is what `doc` fetches the whole document by; `_clipped` maps each shortened field to its length."""
    out: dict[str, Any] = {}
    clipped: dict[str, int] = {}
    for k, v in hit.items():
        if k in config.HIT_OMIT_FIELDS:
            if isinstance(v, str):
                clipped[k] = len(v)
            continue
        if k in fields.LONG_FIELDS:
            v, full = _clip(v, config.HIT_TEXT_CHARS)
            if full is not None:
                clipped[k] = full
        out[k] = v
    ident = hit.get(fields.ID_FIELD[index])
    out["_id"] = ident if isinstance(ident, str) and config.DOC_ID_RE.match(ident) else None
    if clipped:
        out["_clipped"] = clipped
    return out


def call_row(hit: dict[str, Any]) -> dict[str, Any]:
    return {k: hit[k] for k in CALL_ROW if k in hit}


class Service:
    def __init__(self, qw: Quickwit, settings: Settings, translator: Translator, clock: Callable[[], float] = time.time) -> None:
        self.qw, self.settings, self.translator, self.clock = qw, settings, translator, clock

    async def _part(self, call: Awaitable[Any]) -> tuple[Any, str | None]:
        """One part of a page that is built from several searches: its answer, or why it has none."""
        try:
            return await call, None
        except ApiError as e:
            return None, e.message

    # ------------------------------------------------------------------ catalogue
    async def indexes(self) -> dict[str, Any]:
        async def one(index: str) -> dict[str, Any]:
            base = {
                "index": index, "about": fields.ABOUT[index],
                "fields": [{"name": f.name, "type": f.kind, "about": f.about} for f in fields.CATALOGUE[index]],
                "default_columns": list(fields.DEFAULT_COLUMNS[index]), "facet_fields": list(fields.FACET_FIELDS[index]),
                "sortable": list(fields.SORTABLE[index]), "page_max": config.PAGE_MAX[index],
            }  # fmt: skip
            desc, err = await self._part(self.qw.describe(index))
            if desc is None:
                return {**base, "ok": False, "error": err}
            return {**base, "ok": True, "docs": desc.get("num_published_docs"), "size_bytes": desc.get("size_published_splits"),
                    "min_timestamp": desc.get("min_timestamp"), "max_timestamp": desc.get("max_timestamp")}  # fmt: skip

        t = self.translator
        return {
            "indexes": list(await asyncio.gather(*(one(i) for i in INDEXES))),
            "limits": {"max_offset": config.MAX_OFFSET, "max_range_s": config.MAX_RANGE_S, "max_query_len": config.MAX_QUERY_LEN,
                       "max_question_len": config.ASK_TEXT_MAX, "page_default": config.PAGE_DEFAULT},
            "ask": {"enabled": t.enabled, "model": t.model or None, "problem": t.problem or None},
            "console_alias": self.settings.console_alias,
        }  # fmt: skip

    # ------------------------------------------------------------------ search
    async def search(self, body: dict[str, Any]) -> dict[str, Any]:
        only_keys(body, {"index", "query", "from", "to", "limit", "offset", "sort"})
        index, query = index_name(body.get("index")), query_string(body.get("query"))
        start, end = time_range(body.get("from"), body.get("to"), self.clock())
        limit = integer(body.get("limit"), "limit", 0, config.PAGE_MAX[index], default=config.PAGE_DEFAULT)
        offset = integer(body.get("offset"), "offset", 0, config.MAX_OFFSET, default=0)
        sort = sort_spec(body.get("sort"), index)
        step, interval = pick_interval(end - start)
        aggs = {"over_time": {"date_histogram": {"field": "timestamp", "fixed_interval": interval}}}
        d = await self.qw.search(index, query=query, start=start, end=end, max_hits=limit, offset=offset, sort=sort, aggs=aggs)
        took = d.get("elapsed_time_micros")
        return {
            "index": index, "query": query, "from": start, "to": end, "limit": limit, "offset": offset,
            "sort": f"{sort[0]}:{sort[1]}", "count": d["num_hits"],
            "took_ms": round(took / 1000, 2) if isinstance(took, (int, float)) else None,
            "hits": [shape_hit(index, h) for h in d["hits"]],
            "histogram": {"interval_s": step, "buckets": _histogram(d["aggregations"], "over_time")},
        }  # fmt: skip

    async def facets(self, body: dict[str, Any]) -> dict[str, Any]:
        only_keys(body, {"index", "query", "from", "to", "fields", "size"})
        index, query = index_name(body.get("index")), query_string(body.get("query"))
        start, end = time_range(body.get("from"), body.get("to"), self.clock())
        names = field_list(body.get("fields"))
        size = integer(body.get("size"), "size", 1, config.MAX_FACET_SIZE, default=8)

        async def run(subset: list[str]) -> dict[str, Any]:
            aggs = {f"f{i}": {"terms": {"field": f, "size": size}} for i, f in enumerate(subset)}
            d = await self.qw.search(index, query=query, start=start, end=end, aggs=aggs)
            return {f: {"buckets": _terms(d["aggregations"], f"f{i}")} for i, f in enumerate(subset)}

        try:
            facets = await run(names)
        except ApiError as e:
            if e.status != 400 or len(names) == 1:
                raise
            # One field that is not a fast field fails the whole request: isolate it.
            res = await asyncio.gather(*(run([f]) for f in names), return_exceptions=True)
            facets = {}
            for f, r in zip(names, res):
                if isinstance(r, ApiError):
                    facets[f] = {"buckets": [], "error": r.message}
                elif isinstance(r, BaseException):
                    raise r
                else:
                    facets.update(r)
        return {"index": index, "from": start, "to": end, "facets": facets}

    async def doc(self, body: dict[str, Any]) -> dict[str, Any]:
        """One whole document, by its own id. A text longer than DOC_TEXT_CHARS is cut and named in `capped`."""
        only_keys(body, {"index", "id", "at"})
        index, ident = index_name(body.get("index")), doc_id(body.get("id"))
        at = body.get("at")
        start = end = None
        if at not in (None, ""):
            t = integer(at, "at", 0, 4_102_444_800)
            start, end = t - 2, t + 3
        d = await self.qw.search(index, query=f"{fields.ID_FIELD[index]}:{quote(ident)}", start=start, end=end, max_hits=1)
        if not d["hits"]:
            raise ApiError(404, "not_found", "no such document (it may have passed its retention)")
        out, capped = {}, []
        for k, v in d["hits"][0].items():
            v, full = _clip(v, config.DOC_TEXT_CHARS)
            if full is not None:
                capped.append(k)
            out[k] = v
        return {"index": index, "id": ident, "doc": out, "capped": capped}

    # ------------------------------------------------------------------ a query from a question
    async def ask(self, body: dict[str, Any]) -> dict[str, Any]:
        """A query for the user's question, written by the model (translate.py). Nothing read from the store is
        part of the request. The query is run once here, without hits: one that Quickwit refuses goes back to the
        model with the reason, once; the user is shown the query, the explanation and how much it matches."""
        only_keys(body, {"index", "text", "from", "to"})
        t = self.translator
        if not t.enabled:
            raise ApiError(409, "ask_off", t.problem or "natural-language search is off")
        index, text = index_name(body.get("index")), question(body.get("text"))
        now = self.clock()
        start, end = time_range(body.get("from"), body.get("to"), now)
        messages = translate.build_request(text, index, start, end, now)
        began = time.monotonic()
        proposed: dict[str, Any] = {}

        async def check(content: str) -> dict[str, Any]:
            proposed.clear()
            raw = translate.proposed_query(content)
            if raw:
                proposed.update({"index": index, "query": raw})      # shown with the reason if the reply is refused
            got = translate.parse_reply(content, now)
            lo, hi = got["range"] or (start, end)
            proposed.clear()
            proposed.update({"index": got["index"], "query": got["query"], "explanation": got["explanation"]})
            try:
                d = await self.qw.search(got["index"], query=got["query"], start=lo, end=hi, sort=got["sort"])
            except ApiError as e:
                if e.status != 400:
                    raise
                proposed["quickwit_error"] = e.message
                raise translate.ReplyError("Quickwit refused the query: " + translate.clean(e.message, 200)) from None
            preset = next((n for n, s in config.RANGE_PRESETS.items() if got["period"] == "last" and hi - lo == s), None)
            return {"index": got["index"], "query": got["query"], "sort": f"{got['sort'][0]}:{got['sort'][1]}",
                    "from": lo, "to": hi, "range": preset, "period": got["period"], "range_limited": got["range_limited"],
                    "explanation": got["explanation"], "count": d["num_hits"]}  # fmt: skip

        try:
            got, calls = await t.ask(messages, check)
        except translate.BusyError as e:
            raise ApiError(429, "ask_busy", str(e)) from None
        except translate.ReplyError as e:
            raise ApiError(422, "ask_rejected", "the model did not produce a usable query: " + str(e),
                           {"proposed": dict(proposed)} if proposed else None) from None  # fmt: skip
        except translate.TranslateError as e:
            raise ApiError(502, "ask_failed", str(e)) from None
        return {**got, "model": t.model, "model_calls": calls, "duration_s": round(time.monotonic() - began, 1)}

    # ------------------------------------------------------------------ overview
    def _scope(self, include_console: bool, clause: str = "") -> str:
        """`clause` (or everything), without the console's own translation calls unless they were asked for."""
        if include_console:
            return clause or "*"
        return f"({clause or '*'}) AND NOT key_alias:{quote(self.settings.console_alias)}"

    async def overview(self, frm: Any, to: Any, console: Any) -> dict[str, Any]:
        start, end = time_range(frm, to, self.clock())
        include = flag(console, "console")
        step, interval = pick_interval(end - start)
        n = config.OVERVIEW_TOP_TERMS

        async def calls() -> dict[str, Any]:
            per = _usage_aggs()
            aggs = {
                **per,
                "over_time": {"date_histogram": {"field": "timestamp", "fixed_interval": interval},
                              "aggs": {"status": {"terms": {"field": "status", "size": 2}}}},
                "fallback": {"terms": {"field": "frontier_fallback", "size": 2}},
                "by_route": {"terms": {"field": "route_class", "size": 6}},
                "by_model": {"terms": {"field": "model_requested", "size": n}, "aggs": per},
                "by_key": {"terms": {"field": "key_alias", "size": n},
                           "aggs": {**per, "kind": {"terms": {"field": "key_kind", "size": 1}}}},
                "by_kind": {"terms": {"field": "key_kind", "size": n}, "aggs": per},
            }  # fmt: skip
            d = await self.qw.search(LLM_CALLS, query=self._scope(include), start=start, end=end, aggs=aggs)
            a = d["aggregations"]

            def rows(name: str) -> list[dict[str, Any]]:
                out = []
                for b in buckets(a, name):
                    row = {"value": _key(b), **_usage(b, int(b.get("doc_count") or 0))}
                    kind = buckets(b, "kind")
                    if kind:
                        row["kind"] = _key(kind[0])
                    out.append(row)
                return out

            return {**_usage(a, d["num_hits"]), "frontier_fallbacks": _count(a, "fallback", "true"),
                    "histogram": {"interval_s": step, "buckets": _histogram(a, "over_time", "status")},
                    "by_route": _terms(a, "by_route"), "by_model": rows("by_model"), "by_key": rows("by_key"),
                    "by_kind": rows("by_kind")}  # fmt: skip

        async def top(clause: str, sort: tuple[str, str]) -> list[dict[str, Any]]:
            d = await self.qw.search(LLM_CALLS, query=self._scope(include, clause), start=start, end=end,
                                     max_hits=config.OVERVIEW_TOP_CALLS, sort=sort)  # fmt: skip
            return [call_row(h) for h in d["hits"]]

        async def agent() -> dict[str, Any]:
            every, tools, failed = await asyncio.gather(
                self.qw.search(AGENT_EVENTS, start=start, end=end, aggs={
                    "sessions": {"cardinality": {"field": "session_id"}},
                    "kinds": {"terms": {"field": "event_kind", "size": 8}},
                    "profiles": {"terms": {"field": "profile", "size": n}},
                    "events": {"terms": {"field": "event", "size": 30}},
                }),
                self.qw.search(AGENT_EVENTS, query=TOOL_CALLS, start=start, end=end,
                               aggs={"tools": {"terms": {"field": "tool_name", "size": n}}}),
                self.qw.search(AGENT_EVENTS, query=TOOL_FAILURES, start=start, end=end,
                               aggs={"tools": {"terms": {"field": "tool_name", "size": n}}}),
            )  # fmt: skip
            a = every["aggregations"]
            bad_by_tool = {r["value"]: r["count"] for r in _terms(failed["aggregations"], "tools")}
            return {
                "events": every["num_hits"], "sessions": int(metric(a, "sessions") or 0),
                "tool_calls": tools["num_hits"], "tool_failures": failed["num_hits"],
                "delegations": _count(a, "events", "subagent_start"),
                "kinds": _terms(a, "kinds"), "profiles": _terms(a, "profiles"),
                "tools": [{**r, "failed": bad_by_tool.get(r["value"], 0)} for r in _terms(tools["aggregations"], "tools")],
            }  # fmt: skip

        (c, c_err), (slow, _), (costly, _), (errors, _), (ag, ag_err) = await asyncio.gather(
            self._part(calls()),
            self._part(top("duration_ms:>0", ("duration_ms", "desc"))),
            self._part(top("cost_usd:>0", ("cost_usd", "desc"))),
            self._part(top("status:failure", ("timestamp", "desc"))),
            self._part(agent()),
        )
        return {"from": start, "to": end, "console_included": include, "console_alias": self.settings.console_alias,
                "calls": c, "calls_error": c_err, "slowest": slow or [], "most_expensive": costly or [],
                "recent_errors": errors or [], "agent": ag, "agent_error": ag_err}  # fmt: skip

    # ------------------------------------------------------------------ agent sessions
    async def sessions(self, frm: Any, to: Any, limit: Any) -> dict[str, Any]:
        start, end = time_range(frm, to, self.clock())
        n = integer(limit, "limit", 1, config.MAX_SESSIONS, default=config.DEFAULT_SESSIONS)
        aggs = {
            "total": {"cardinality": {"field": "session_id"}},
            "sessions": {
                "terms": {"field": "session_id", "size": n, "order": {"last": "desc"}},
                "aggs": {
                    "first": {"min": {"field": "timestamp"}}, "last": {"max": {"field": "timestamp"}},
                    "events": {"terms": {"field": "event", "size": 20}},
                    "profile": {"terms": {"field": "profile", "size": 1}},
                    "host": {"terms": {"field": "host", "size": 1}},
                },
            },
        }  # fmt: skip
        listed, failed = await asyncio.gather(
            self.qw.search(AGENT_EVENTS, query="session_id:*", start=start, end=end, aggs=aggs),
            self.qw.search(AGENT_EVENTS, query=TOOL_FAILURES, start=start, end=end,
                           aggs={"s": {"terms": {"field": "session_id", "size": config.MAX_SESSIONS}}}),
        )  # fmt: skip
        fa = failed["aggregations"]
        bad_by = {r["value"]: r["count"] for r in _terms(fa, "s")}
        # sessions beyond the failure buckets: zero only when the buckets hold every failure
        complete = int((fa.get("s") or {}).get("sum_other_doc_count") or 0) == 0
        rows = []
        for b in buckets(listed["aggregations"], "sessions"):
            sid = _key(b)
            first, last = epoch((b.get("first") or {}).get("value")), epoch((b.get("last") or {}).get("value"))
            profile, host = buckets(b, "profile"), buckets(b, "host")
            rows.append({
                "session_id": sid, "linkable": isinstance(sid, str) and bool(config.DOC_ID_RE.match(sid)),
                "profile": _key(profile[0]) if profile else None, "host": _key(host[0]) if host else None,
                "start": first, "end": last, "duration_s": (last - first) if first is not None and last is not None else None,
                "events": int(b.get("doc_count") or 0), "tool_calls": _count(b, "events", "post_tool_call"),
                "tool_failures": bad_by.get(sid, 0 if complete else None),
                "delegations": _count(b, "events", "subagent_start"),
                "ended": bool(_count(b, "events", "on_session_end") or _count(b, "events", "on_session_finalize")),
            })  # fmt: skip
        rows.sort(key=lambda r: r["end"] or 0, reverse=True)
        return {"from": start, "to": end, "limit": n, "total": int(metric(listed["aggregations"], "total") or 0), "sessions": rows}

    async def session(self, ident: Any, frm: Any, to: Any, alias: Any) -> dict[str, Any]:
        """One session's events in order, and the LLM calls one key made while it ran. The two indexes share no
        session id: the calls are those of a key alias inside the session's time window, a correlation by time."""
        sid, want = doc_id(ident, "session id"), key_alias(alias)
        start, end = time_range(frm, to, self.clock(), default_s=config.MAX_RANGE_S)
        d = await self.qw.search(
            AGENT_EVENTS, query=f"session_id:{quote(sid)}", start=start, end=end, max_hits=config.SESSION_EVENTS_MAX,
            sort=("timestamp", "asc"),
            aggs={"first": {"min": {"field": "timestamp"}}, "last": {"max": {"field": "timestamp"}},
                  "events": {"terms": {"field": "event", "size": 30}}},
        )  # fmt: skip
        if not d["hits"]:
            raise ApiError(404, "not_found", "no events of this session in the range")
        a = d["aggregations"]
        first, last = epoch((a.get("first") or {}).get("value")), epoch((a.get("last") or {}).get("value"))
        if first is None or last is None:
            raise ApiError(502, "quickwit_error", "the session's time span could not be read")
        events = [{k: _clip(v, config.EVENT_TEXT_CHARS)[0] for k, v in h.items()} for h in d["hits"]]
        head = d["hits"][0]
        profile = next((h["profile"] for h in d["hits"] if isinstance(h.get("profile"), str)), None)
        failures = sum(1 for h in d["hits"] if h.get("event") == "post_tool_call" and h.get("status") != "ok")
        lo, hi = int(first) - config.SESSION_WINDOW_SLACK_S, int(last) + config.SESSION_WINDOW_SLACK_S + 1

        async def correlated() -> dict[str, Any]:
            by = await self.qw.search(LLM_CALLS, start=lo, end=hi,
                                      aggs={"aliases": {"terms": {"field": "key_alias", "size": config.SESSION_ALIASES_MAX}}})  # fmt: skip
            aliases = _terms(by["aggregations"], "aliases")
            names = [r["value"] for r in aliases]
            # the key the agent most likely used: one named like the profile, else `hermes`, else the busiest
            # (never the console's own, unless it is asked for)
            others = [x for x in names if x != self.settings.console_alias]
            chosen = want or next((x for x in (profile, "hermes") if x in others), others[0] if others else None)
            if chosen is None or not isinstance(chosen, str) or not config.ALIAS_RE.match(chosen):
                return {"aliases": aliases, "alias": None, "count": 0, "calls": []}
            c = await self.qw.search(LLM_CALLS, query=f"key_alias:{quote(chosen)}", start=lo, end=hi,
                                     max_hits=config.SESSION_CALLS_MAX, sort=("timestamp", "asc"))  # fmt: skip
            return {"aliases": aliases, "alias": chosen, "count": c["num_hits"], "calls": [call_row(h) for h in c["hits"]]}

        calls, calls_err = await self._part(correlated())
        return {
            "session_id": sid, "profile": profile, "host": head.get("host"), "cwd": head.get("cwd"),
            "start": first, "end": last, "duration_s": last - first,
            "count": d["num_hits"], "truncated": d["num_hits"] > len(events),
            "tool_calls": _count(a, "events", "post_tool_call"), "tool_failures": failures,
            "delegations": _count(a, "events", "subagent_start"), "events": events,
            "window": {"from": lo, "to": hi}, "llm": calls, "llm_error": calls_err,
        }  # fmt: skip
