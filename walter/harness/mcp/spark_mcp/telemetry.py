"""`mcp-telemetry`: the telemetry snapshot and Prometheus as MCP tools.

Prometheus has no authentication and its lifecycle API is on, so the client below can request six fixed
paths and nothing else. Labels that name gateway keys or users are removed from every result, and a query
that names one is refused.

Run: `python -m spark_mcp.telemetry` (BIND, TELEMETRY_URL, PROM_URL, TOKEN_FILE).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Mapping

import httpx
from starlette.applications import Starlette

from . import __version__, bounds
from .bounds import ToolError, bad
from .kit import Tool, create_mcp_app, hosts_for, read_token, serve

NAME = "spark-telemetry"
INSTRUCTIONS = (
    "Read-only telemetry of the inference stack: the live snapshot (status, alerts, GPUs, models, services), "
    "Prometheus metrics by PromQL (30 days of retention), alert rules and scrape targets. Times are Unix seconds. "
    "Labels that identify gateway keys or users are not available. There is no log store: log_sources says what "
    "exists."
)
URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/-]*)?$")
_ERROR_TYPE_RE = re.compile(r"^[a-z_]{1,32}$")


async def _read_json(client: httpx.AsyncClient, slots: asyncio.Semaphore, url: str, params: dict[str, str],
                     what: str) -> tuple[int, Any]:  # fmt: skip
    """(status, parsed body or None) of one GET, read up to the response cap."""
    try:
        async with slots:
            async with client.stream("GET", url, params=params) as r:
                raw = b""
                async for chunk in r.aiter_bytes():
                    raw += chunk
                    if len(raw) > bounds.PROM_MAX_RESPONSE_BYTES:
                        raise ToolError("upstream", f"{what} answered with too much data; narrow the request")
                status = r.status_code
    except httpx.TimeoutException:
        raise ToolError("upstream", f"{what} did not answer in time") from None
    except httpx.HTTPError:
        raise ToolError("upstream", f"{what} cannot be reached") from None
    try:
        return status, json.loads(raw)
    except (ValueError, RecursionError):
        return status, None


class Prometheus:
    """One method per endpoint and no generic request: `/-/reload`, `/-/quit` and the admin API are on the
    same port and must stay unreachable from here."""

    PATHS: frozenset[str] = frozenset({
        "/api/v1/query", "/api/v1/query_range", "/api/v1/label/__name__/values", "/api/v1/rules", "/api/v1/alerts",
        "/api/v1/targets",
    })  # fmt: skip

    def __init__(self, base_url: str, client: httpx.AsyncClient, slots: asyncio.Semaphore) -> None:
        self._base, self._client, self._slots = base_url.rstrip("/"), client, slots

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        if path not in self.PATHS:
            raise RuntimeError("not a Prometheus path of this client")
        status, body = await _read_json(self._client, self._slots, self._base + path, params, "Prometheus")
        if isinstance(body, dict) and body.get("status") == "success" and status == 200:
            return body.get("data")
        if isinstance(body, dict) and body.get("status") == "error":
            kind = body.get("errorType")
            kind = kind if isinstance(kind, str) and _ERROR_TYPE_RE.match(kind) else "error"
            text = body.get("error")
            # A parse error only describes the caller's own text. Other errors can quote series and their labels.
            if isinstance(text, str) and "parse error" in text and not bounds.DROP_LABEL_RE.search(text):
                raise ToolError("bad_promql", "Prometheus could not parse the query: " + text[:200])
            if kind in ("timeout", "canceled"):
                raise ToolError("upstream", "the query took longer than 10 seconds; make it cheaper")
            raise ToolError("bad_promql" if status in (400, 422) else "upstream", f"Prometheus refused the query ({kind})")
        raise ToolError("upstream", f"Prometheus answered {status}")

    async def query(self, promql: str, at: int | None) -> Any:
        params = {"query": promql, "timeout": bounds.PROM_QUERY_TIMEOUT}
        if at is not None:
            params["time"] = str(at)
        return await self._get("/api/v1/query", params)

    async def query_range(self, promql: str, start: int, end: int, step: int) -> Any:
        return await self._get("/api/v1/query_range", {"query": promql, "start": str(start), "end": str(end),
                                                       "step": str(step), "timeout": bounds.PROM_QUERY_TIMEOUT})  # fmt: skip

    async def metric_names(self) -> Any:
        return await self._get("/api/v1/label/__name__/values", {})

    async def rules(self) -> Any:
        return await self._get("/api/v1/rules", {})

    async def alerts(self) -> Any:
        return await self._get("/api/v1/alerts", {})

    async def targets(self) -> Any:
        return await self._get("/api/v1/targets", {"state": "active"})


class TelemetryApp:
    """The telemetry app: its snapshot route and nothing else."""

    def __init__(self, base_url: str, client: httpx.AsyncClient, slots: asyncio.Semaphore) -> None:
        self._base, self._client, self._slots = base_url.rstrip("/"), client, slots

    async def snapshot(self) -> dict[str, Any]:
        status, body = await _read_json(self._client, self._slots, self._base + "/api/v1/telemetry", {}, "the telemetry app")
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("snapshot"), dict):
            raise ToolError("upstream", f"the telemetry app answered {status}" if status != 200
                            else "the telemetry app has no snapshot yet")  # fmt: skip
        return body["snapshot"]


# --- shaping -------------------------------------------------------------------------------------------
def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _labels(v: Any) -> dict[str, Any]:
    """A label set without the identifier labels, values clipped."""
    return {str(k): bounds.clip(str(x), bounds.LABEL_VALUE_CHARS) for k, x in _dict(v).items() if k not in bounds.DROP_LABELS}


def _value(v: Any) -> Any:
    """A sample value: a number when it is finite, else Prometheus's own text (NaN, +Inf, -Inf)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return str(v)[:8]
    return int(x) if x == int(x) and abs(x) < 1e15 else float(f"{x:.6g}")


def _point(p: Any) -> list[Any] | None:
    if isinstance(p, list) and len(p) == 2 and isinstance(p[0], (int, float)) and not isinstance(p[0], bool):
        return [round(p[0], 3) if p[0] != int(p[0]) else int(p[0]), _value(p[1])]
    return None


def _series(row: Any) -> dict[str, Any]:
    row = _dict(row)
    out: dict[str, Any] = {"labels": _labels(row.get("metric"))}
    if "values" in row:
        out["points"] = [p for p in map(_point, _list(row.get("values"))) if p]
    else:
        p = _point(row.get("value"))
        out["time"], out["value"] = (p[0], p[1]) if p else (None, None)
    return out


def _too_many(count: int, limit: int) -> ToolError:
    return ToolError("too_many_series", f"the query returns {count} series and at most {limit} are returned here: "
                     "aggregate (sum by, avg by, topk) or add label matchers")  # fmt: skip


def range_step(start: int, end: int, step: int | None) -> int:
    """The step of a range query: the caller's, raised so that no series has more than RANGE_MAX_POINTS points."""
    floor = max(1, math.ceil((end - start) / (bounds.RANGE_MAX_POINTS - 1)))
    return max(step or 0, floor)


# --- the tools -----------------------------------------------------------------------------------------
_TIME = {"type": "integer", "minimum": 0, "maximum": bounds.TIME_MAX}
_PROMQL = {"type": "string", "maxLength": bounds.PROMQL_MAX_CHARS}


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


def build_tools(prom: Prometheus, app: TelemetryApp) -> list[Tool]:
    async def telemetry_snapshot(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("sections",))
        wanted = bounds.choices(args.get("sections"), "sections", bounds.SNAPSHOT_SECTIONS, len(bounds.SNAPSHOT_SECTIONS))
        wanted = wanted or list(bounds.SNAPSHOT_DEFAULT)
        snap = await app.snapshot()
        drop = bounds.DROP_LABELS | bounds.SNAPSHOT_DROP_KEYS
        ts = snap.get("ts")
        base: dict[str, Any] = {"ts": ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None}
        parts = {s: bounds.clip_deep(bounds.scrub(snap.get(s), drop), 500) for s in wanted}

        def build(count: int) -> dict[str, Any]:
            out = {**base, **{s: parts[s] for s in wanted[:count]}}
            if count < len(wanted):
                out["truncated"] = True
                out["omitted_sections"] = wanted[count:]
            return out

        return bounds.fit(build, range(len(wanted), -1, -1))

    async def metrics_catalogue(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("prefix",))
        prefix = args.get("prefix")
        if prefix is not None and (not isinstance(prefix, str) or not bounds.METRIC_PREFIX_RE.match(prefix)):
            raise bad("prefix must be the start of a metric name (letters, digits, _ and :; at most 64)", "bad_prefix")
        names = sorted({n for n in _list(await prom.metric_names()) if isinstance(n, str) and bounds.METRIC_PREFIX_RE.match(n[:64])})
        if prefix is None:
            counts: dict[str, int] = {}
            for n in names:
                head = n.split("_", 1)[0]
                counts[head] = counts.get(head, 0) + 1
            rows = [{"prefix": p, "count": c} for p, c in sorted(counts.items())]
            out: dict[str, Any] = {"total": len(names), "prefixes": rows[: bounds.CATALOGUE_MAX_NAMES]}
            if len(rows) > bounds.CATALOGUE_MAX_NAMES:
                out["truncated"] = True
            return bounds.fit_rows(out, "prefixes")
        match = [bounds.clip(n, 200) for n in names if n.startswith(prefix)]
        out = {"prefix": prefix, "total": len(match), "names": match[: bounds.CATALOGUE_MAX_NAMES]}
        if len(match) > bounds.CATALOGUE_MAX_NAMES:
            out["truncated"] = True
        return bounds.fit_rows(out, "names")

    async def metrics_query(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("promql", "time"))
        q = bounds.promql(args.get("promql"))
        at = bounds.unix_time(args.get("time"), "time")
        data = _dict(await prom.query(q, at))
        kind, result = data.get("resultType"), data.get("result")
        if kind in ("scalar", "string"):
            p = result if isinstance(result, list) and len(result) == 2 else [None, None]
            value = _value(p[1]) if kind == "scalar" else bounds.clip(str(p[1]), bounds.LABEL_VALUE_CHARS)
            return {"type": kind, "time": p[0] if isinstance(p[0], (int, float)) else None, "value": value}
        if kind not in ("vector", "matrix"):
            raise ToolError("upstream", "Prometheus answered with an unknown result type")
        rows = _list(result)
        if len(rows) > bounds.QUERY_MAX_SERIES:
            raise _too_many(len(rows), bounds.QUERY_MAX_SERIES)
        series = [_series(r) for r in rows]
        out: dict[str, Any] = {"type": kind, "series": series}
        for s in series:  # a range selector in an instant query: the newest points of each series
            if len(s.get("points") or []) > bounds.RANGE_MAX_POINTS:
                s["points"] = s["points"][-bounds.RANGE_MAX_POINTS :]
                out["truncated"] = True
        return bounds.fit_rows(out, "series")

    async def metrics_query_range(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ("promql", "from", "to", "step"))
        q = bounds.promql(args.get("promql"))
        start = bounds.unix_time(args.get("from"), "from", required=True)
        end = bounds.unix_time(args.get("to"), "to", required=True)
        asked = bounds.integer(args.get("step"), "step", 1, bounds.STEP_MAX_S)
        assert start is not None and end is not None
        if start >= end:
            raise bad("from must be before to", "bad_range")
        if end - start > bounds.RANGE_MAX_S:
            raise bad(f"the range is limited to {bounds.RANGE_MAX_S // 86_400} days", "bad_range")
        step = range_step(start, end, asked)
        data = _dict(await prom.query_range(q, start, end, step))
        if data.get("resultType") != "matrix":
            raise ToolError("upstream", "Prometheus answered with an unknown result type")
        rows = _list(data.get("result"))
        if len(rows) > bounds.RANGE_MAX_SERIES:
            raise _too_many(len(rows), bounds.RANGE_MAX_SERIES)
        series = [_series(r) for r in rows]
        cut = False
        for s in series:  # whatever the upstream did with the step: never more than the cap
            if len(s["points"]) > bounds.RANGE_MAX_POINTS:
                s["points"], cut = s["points"][-bounds.RANGE_MAX_POINTS :], True

        def build(every: int) -> dict[str, Any]:
            """Every `every`-th point of each series: a coarser step, as if it had been asked for."""
            thin = [{"labels": s["labels"], "points": s["points"][::every]} for s in series]
            out: dict[str, Any] = {"from": start, "to": end, "step": step * every, "series": thin}
            if asked is not None and asked != step:
                out["step_asked"] = asked
            if cut or every > 1:
                out["truncated"] = True
            return out

        return bounds.fit_rows(bounds.fit(build, (1, 2, 4, 8, 16, 32, 64, 128, 300)), "series")

    async def alerts(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ())
        live, rules = await asyncio.gather(prom.alerts(), prom.rules())
        firing, pending = [], []
        for a in _list(_dict(live).get("alerts")):
            a = _dict(a)
            labels, notes = _dict(a.get("labels")), _dict(a.get("annotations"))
            row = {
                "name": bounds.clip(str(labels.get("alertname", "?")), 100), "state": a.get("state"),
                "severity": bounds.clip(str(labels.get("severity", "none")), 40),
                "summary": bounds.clip(str(notes.get("summary") or ""), bounds.ALERT_SUMMARY_CHARS),
                "since": bounds.clip(a.get("activeAt"), 40) if isinstance(a.get("activeAt"), str) else None,
                "labels": {k: v for k, v in _labels(labels).items() if k not in ("alertname", "severity")},
            }  # fmt: skip
            if row["state"] == "firing":
                firing.append(row)
            elif row["state"] == "pending":
                pending.append(row)
        groups, count = [], 0
        for g in _list(_dict(rules).get("groups")):
            g = _dict(g)
            rows = []
            for r in _list(g.get("rules")):
                r = _dict(r)
                if count >= bounds.RULES_MAX:
                    break
                count += 1
                rows.append({
                    "name": bounds.clip(str(r.get("name", "?")), 100),
                    "type": r.get("type") if r.get("type") in ("alerting", "recording") else None,
                    "expression": bounds.clip(str(r.get("query") or ""), bounds.RULE_EXPR_CHARS),
                    "state": r.get("state") if r.get("state") in ("firing", "pending", "inactive") else None,
                    "health": r.get("health") if r.get("health") in ("ok", "err", "unknown") else None,
                })  # fmt: skip
            groups.append({"name": bounds.clip(str(g.get("name", "?")), 100), "rules": rows})
        out: dict[str, Any] = {"firing": firing[: bounds.ALERTS_MAX], "pending": pending[: bounds.ALERTS_MAX], "groups": groups}
        if len(firing) > bounds.ALERTS_MAX or len(pending) > bounds.ALERTS_MAX or count >= bounds.RULES_MAX:
            out["truncated"] = True
        for key in ("groups", "pending", "firing"):  # the rule list gives way first, the firing alerts last
            out = bounds.fit_rows(out, key)
        return out

    async def targets(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ())
        data = _dict(await prom.targets())
        rows = []
        for t in _list(data.get("activeTargets")):
            t = _dict(t)
            labels = _dict(t.get("labels"))
            rows.append({
                "job": bounds.clip(str(labels.get("job") or t.get("scrapePool") or "?"), 100),
                "instance": bounds.clip(str(labels.get("instance") or "?"), 200),
                "health": t.get("health") if t.get("health") in ("up", "down", "unknown") else None,
                "last_error": bounds.clip(str(t.get("lastError") or ""), bounds.TARGET_ERROR_CHARS),
                "last_scrape": bounds.clip(t.get("lastScrape"), 40) if isinstance(t.get("lastScrape"), str) else None,
            })  # fmt: skip
        rows.sort(key=lambda r: (r["health"] == "up", r["job"], r["instance"]))  # what is down comes first
        out: dict[str, Any] = {"total": len(rows), "up": sum(1 for r in rows if r["health"] == "up"),
                               "targets": rows[: bounds.TARGETS_MAX]}  # fmt: skip
        if len(rows) > bounds.TARGETS_MAX:
            out["truncated"] = True
        return bounds.fit_rows(out, "targets")

    async def log_sources(args: dict[str, Any]) -> dict[str, Any]:
        bounds.only_keys(args, ())
        return {"sources": [dict(s) for s in bounds.LOG_SOURCES]}

    sections = {"type": "array", "items": {"type": "string", "enum": list(bounds.SNAPSHOT_SECTIONS)},
                "minItems": 1, "maxItems": len(bounds.SNAPSHOT_SECTIONS)}  # fmt: skip
    return [
        Tool("telemetry_snapshot", "Live snapshot",
             "The live state of the stack. Sections: status, alerts, gateway, gpus, host, hypervisor, models, services, "
             "sources, targets, backup, spark. Without `sections`: status, alerts, gpus, models, services.",
             _schema({"sections": sections}), telemetry_snapshot),
        Tool("metrics_catalogue", "Metric names",
             "Metric names in Prometheus. With `prefix`: the names that start with it (at most 500). Without: how many "
             "names each name prefix has.",
             _schema({"prefix": {"type": "string", "maxLength": 64}}), metrics_catalogue),
        Tool("metrics_query", "Instant PromQL query",
             "Evaluate a PromQL expression at one time (default: now). At most 200 series: aggregate when there are more.",
             _schema({"promql": _PROMQL, "time": _TIME}, ("promql",)), metrics_query),
        Tool("metrics_query_range", "Range PromQL query",
             "Evaluate a PromQL expression over a time range of at most 30 days. The step (seconds) is raised so that no "
             "series has more than 300 points. At most 50 series.",
             _schema({"promql": _PROMQL, "from": _TIME, "to": _TIME,
                      "step": {"type": "integer", "minimum": 1, "maximum": bounds.STEP_MAX_S}}, ("promql", "from", "to")),
             metrics_query_range),
        Tool("alerts", "Alerts and rules",
             "Firing and pending alerts, and the rule groups with each rule's expression, state and health.",
             _schema({}), alerts),
        Tool("targets", "Scrape targets", "Prometheus scrape targets: job, instance, health, last error, last scrape.",
             _schema({}), targets),
        Tool("log_sources", "Log sources",
             "What logs and traces exist in this stack, which of them can be queried and through what, and what does "
             "not exist.",
             _schema({}), log_sources),
    ]  # fmt: skip


# --- the app -------------------------------------------------------------------------------------------
def create_app(environ: Mapping[str, str] | None = None, transport: httpx.AsyncBaseTransport | None = None,
               clock: Callable[[], float] = time.time) -> Starlette:  # fmt: skip
    """`clock` is part of the common signature; no tool of this server reads the time (an absent `time` is
    Prometheus's own "now")."""
    env = os.environ if environ is None else environ
    urls = {}
    for key, default in (("TELEMETRY_URL", "http://127.0.0.1:3200"), ("PROM_URL", "http://127.0.0.1:9090")):
        urls[key] = env.get(key, default).strip().rstrip("/")
        if not URL_RE.match(urls[key]):
            raise ValueError(f"{key} must be http://host[:port] with an optional path prefix")
    bind = env.get("BIND", "127.0.0.1:3511")
    client = httpx.AsyncClient(
        transport=transport, timeout=httpx.Timeout(bounds.PROM_HTTP_TIMEOUT_S, connect=bounds.CONNECT_TIMEOUT_S),
        follow_redirects=False, trust_env=False,
    )  # fmt: skip
    slots = asyncio.Semaphore(bounds.PROM_CONCURRENCY)
    tools = build_tools(Prometheus(urls["PROM_URL"], client, slots), TelemetryApp(urls["TELEMETRY_URL"], client, slots))
    app = create_mcp_app(
        name=NAME, version=__version__, instructions=INSTRUCTIONS, tools=tools,
        token=read_token(env.get("TOKEN_FILE", "")), allowed_hosts=hosts_for(bind, env.get("ALLOWED_HOSTS", "")),
    )  # fmt: skip

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await client.aclose()

    app.router.lifespan_context = lifespan
    app.state.bind = bind
    return app


def main() -> None:
    app = create_app()
    serve(app, app.state.bind)


if __name__ == "__main__":
    main()
