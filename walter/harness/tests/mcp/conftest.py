"""Fixtures of the MCP server tests: a JSON-RPC caller over the Starlette test client, and fake upstreams
(the traces console, the telemetry app, Prometheus) as `httpx.MockTransport`s that record every request."""

from __future__ import annotations

import json
import re
import string
from urllib.parse import parse_qs

import httpx
import pytest
from starlette.testclient import TestClient

VERSION = "2026-07-28"
TOKEN = "test-token-" + string.hexdigits[:16]  # a made-up value
ALIAS = "web-harness"
NOW = 1_800_000_000


class Rpc:
    """A client of one MCP app. `post` sends one message with the right headers unless told otherwise."""

    def __init__(self, app, host: str, token: str = TOKEN) -> None:
        self.client = TestClient(app, base_url=f"http://{host}", raise_server_exceptions=False)
        self.token, self.next_id = token, 0

    def headers(self, method: str, name: str | None = None, **override) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
             "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION, "Mcp-Method": method}  # fmt: skip
        if name is not None:
            h["Mcp-Name"] = name
        for k, v in override.items():
            key = k.replace("_", "-")
            if v is None:
                h = {a: b for a, b in h.items() if a.lower() != key.lower()}
            else:
                h = {a: b for a, b in h.items() if a.lower() != key.lower()} | {key: v}
        return h

    def post(self, method: str, params: dict | None = None, **override) -> httpx.Response:
        self.next_id += 1
        body = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            body["params"] = params
        name = params.get("name") if method == "tools/call" and params else None
        return self.client.post("/mcp", content=json.dumps(body), headers=self.headers(method, name, **override))

    def call(self, tool: str, arguments: dict | None = None) -> tuple[bool, object, str]:
        """(is_error, the parsed JSON of the text item or None, the text)."""
        r = self.post("tools/call", {"name": tool, "arguments": arguments or {}})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/json")
        result = r.json()["result"]
        assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
        text = result["content"][0]["text"]
        assert len(text) <= 30_000
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not result["isError"]:
            assert text == json.dumps(data, separators=(",", ":"), ensure_ascii=False), "not compact JSON"
        return result["isError"], data, text

    def ok(self, tool: str, arguments: dict | None = None) -> dict:
        is_error, data, text = self.call(tool, arguments)
        assert not is_error, text
        assert isinstance(data, dict)
        return data

    def error(self, tool: str, arguments: dict | None = None) -> str:
        is_error, _, text = self.call(tool, arguments)
        assert is_error, text
        assert "\n" not in text and len(text) <= 300
        return text


@pytest.fixture
def rpc_class():
    return Rpc


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "mcp.token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    return str(path)


# --- the traces console ----------------------------------------------------------------------------------
def _call(i: int, alias: str, **extra) -> dict:
    doc = {
        "timestamp": f"2027-01-15T08:{i:02d}:00Z", "status": "success", "key_alias": alias, "key_kind": "user",
        "model_requested": "coder", "model_group": "coder", "route_class": "local", "provider": "openai",
        "frontier_fallback": False, "call_type": "acompletion", "request_route": "/v1/chat/completions", "stream": True,
        "finish_reason": "stop", "tools": ["terminal"], "tool_calls": [], "prompt_tokens": 100 + i,
        "completion_tokens": 20, "total_tokens": 120 + i, "cached_tokens": 0, "reasoning_tokens": 5, "cost_usd": 0.0,
        "duration_ms": 900.5, "ttft_ms": 120.0, "tokens_per_s": 41.5, "message_count": 3,
        "end_user": "alice", "user_agent": "test-agent/1.0 run r_0000000000000001", "api_base": "http://upstream.example.com:8080",
        "call_id": f"call-{i:04d}", "trace_id": f"trace-{i:04d}",
        "request_text": f"SECRET-PROMPT-{i} " + "p" * 390, "response_text": f"SECRET-ANSWER-{i}",
        "reasoning_text": "SECRET-REASONING", "error_message": "",
        "_id": f"call-{i:04d}",
    }  # fmt: skip
    doc.update(extra)
    return doc


def _event(i: int, **extra) -> dict:
    doc = {
        "timestamp": f"2027-01-15T09:{i % 60:02d}:00Z", "event_kind": "tool", "event": "post_tool_call", "profile": "default",
        "tool_name": "terminal", "status": "ok", "error_type": None, "model": "coder", "platform": "cli",
        "child_role": None, "duration_ms": 12.5, "session_id": "sess-0001", "host": "box.example.com", "cwd": "/work/project",
        "tool_input": f"SECRET-COMMAND-{i} " + "x" * 2_000, "summary": "SECRET-SUMMARY", "goal": "SECRET-GOAL",
        "task_id": "task-1", "turn_id": "turn-1", "tool_call_id": f"tc-{i}", "event_id": f"evt-{i:04d}", "_id": f"evt-{i:04d}",
    }  # fmt: skip
    doc.update(extra)
    return doc


class FakeConsole:
    """The console routes `mcp-traces` calls. It leaves the harness's calls out when the query asks for
    that (`honour`), as the real store would; with `honour` off it returns them anyway."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.honour = True
        self.calls = [_call(1, "hermes"), _call(2, ALIAS), _call(3, "claude-code", status="failure", error_code="429",
                                                               error_class="RateLimitError", error_message="SECRET-ERROR"),
                      _call(4, ALIAS), _call(5, "hermes")]  # fmt: skip
        self.events = [_event(i) for i in range(1, 4)]
        self.session_events = 3
        self.session_alias = "hermes"
        self.doc_override: dict | None = None
        self.fail: tuple[int, dict] | None = None
        self.transport = httpx.MockTransport(self.handle)

    @property
    def bodies(self) -> list[dict]:
        return [r["json"] for r in self.requests if r["json"] is not None]

    def _docs(self, index: str, query: str) -> list[dict]:
        docs = self.calls if index == "spark-llm-calls" else self.events
        if self.honour and f'NOT key_alias:"{ALIAS}"' in query:
            docs = [d for d in docs if d.get("key_alias") != ALIAS]
        return docs

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        body = json.loads(request.content) if request.content else None
        self.requests.append({"method": request.method, "path": path, "params": params, "json": body,
                              "content_type": request.headers.get("content-type")})  # fmt: skip
        if self.fail:
            return httpx.Response(self.fail[0], json=self.fail[1])
        if not path.startswith("/console/"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})
        path = path.removeprefix("/console")
        if path == "/api/v1/indexes":
            return httpx.Response(200, json={
                "indexes": [{"index": "spark-llm-calls", "ok": True, "docs": 1234, "min_timestamp": NOW - 86_400,
                             "max_timestamp": NOW, "about": "x", "fields": [{"name": "key_alias", "type": "keyword"}],
                             "facet_fields": ["key_alias"]},
                            {"index": "spark-agent-events", "ok": False, "error": "SECRET-UPSTREAM-ERROR"}],
                "console_alias": "traces-console", "ask": {"enabled": True, "model": "coder"},
            })  # fmt: skip
        if path == "/api/v1/search":
            docs = self._docs(body["index"], body["query"])
            return httpx.Response(200, json={
                "index": body["index"], "query": body["query"], "from": body.get("from", NOW - 86_400),
                "to": body.get("to", NOW), "limit": body.get("limit", 25), "offset": body.get("offset", 0),
                "sort": "timestamp:desc", "count": len(docs), "took_ms": 1.5, "hits": docs[: body.get("limit", 25)],
                "histogram": {"interval_s": 3600, "buckets": []},
            })  # fmt: skip
        if path == "/api/v1/facets":
            docs = self._docs(body["index"], body["query"])
            facets = {}
            for f in [*body["fields"], "key_alias"]:  # one more than asked for: it must not come through
                counts: dict = {}
                for d in docs:
                    v = d.get(f)
                    if isinstance(v, (str, bool)):
                        counts[v] = counts.get(v, 0) + 1
                facets[f] = {"buckets": [{"value": v, "count": c} for v, c in counts.items()]}
            return httpx.Response(200, json={"index": body["index"], "from": NOW - 86_400, "to": NOW, "facets": facets})
        if path == "/api/v1/doc":
            if self.doc_override is not None:
                return httpx.Response(200, json=self.doc_override)
            for d in self.calls + self.events:
                if d["_id"] == body["id"]:
                    return httpx.Response(200, json={"index": body["index"], "id": body["id"], "doc": d, "capped": []})
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "no such document"}})
        if path == "/api/v1/overview":
            row = lambda d: {k: d[k] for k in ("timestamp", "call_id", "status", "key_alias", "key_kind", "model_requested",  # noqa: E731
                                                 "duration_ms", "cost_usd")}  # fmt: skip
            usage = {"calls": 5, "failed": 1, "error_rate": 0.2, "tokens_in": 515, "tokens_out": 100, "cost_usd": 0.0,
                     "p50_ms": 900.5, "p95_ms": 900.5}  # fmt: skip
            return httpx.Response(200, json={
                "from": NOW - 86_400, "to": NOW, "console_included": False, "console_alias": "traces-console",
                "calls": {**usage, "frontier_fallbacks": 0,
                          "histogram": {"interval_s": 3600, "buckets": [{"t": NOW - 3600, "count": 5, "failed": 1}]},
                          "by_route": [{"value": "local", "count": 5}],
                          "by_model": [{"value": "coder", **usage}],
                          "by_key": [{"value": "hermes", **usage, "kind": "user"}, {"value": ALIAS, **usage, "kind": "harness"}],
                          "by_kind": [{"value": "user", **usage}]},
                "calls_error": None, "slowest": [row(d) for d in self.calls], "most_expensive": [],
                "recent_errors": [row(self.calls[2])],
                "agent": {"events": 3, "sessions": 1, "tool_calls": 3, "tool_failures": 0, "delegations": 0,
                          "kinds": [{"value": "tool", "count": 3}], "profiles": [{"value": "default", "count": 3}],
                          "tools": [{"value": "terminal", "count": 3, "failed": 0}]},
                "agent_error": "SECRET-UPSTREAM-ERROR",
            })  # fmt: skip
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={"from": NOW - 86_400, "to": NOW, "limit": int(params.get("limit", 50)), "total": 1,
                                             "sessions": [{"session_id": "sess-0001", "linkable": True, "profile": "default",
                                                           "host": "box.example.com", "start": NOW - 600.0, "end": NOW - 60.0,
                                                           "duration_s": 540.0, "events": 3, "tool_calls": 3,
                                                           "tool_failures": 0, "delegations": 0, "ended": True}]})  # fmt: skip
        m = re.fullmatch(r"/api/v1/sessions/([^/]+)", path)
        if m:
            alias = params.get("alias") or self.session_alias
            calls = [{k: d[k] for k in ("timestamp", "call_id", "status", "key_alias", "model_requested")}
                     for d in self.calls if d["key_alias"] == alias]  # fmt: skip
            return httpx.Response(200, json={
                "session_id": m.group(1), "profile": "default", "host": "box.example.com", "cwd": "/work/project",
                "start": NOW - 600.0, "end": NOW - 60.0, "duration_s": 540.0, "count": self.session_events,
                "truncated": False, "tool_calls": self.session_events, "tool_failures": 0, "delegations": 0,
                "events": [_event(i) for i in range(1, self.session_events + 1)], "window": {"from": NOW - 605, "to": NOW - 54},
                "llm": {"aliases": [{"value": "hermes", "count": 2}, {"value": ALIAS, "count": 2}], "alias": alias,
                        "count": len(calls), "calls": calls},
                "llm_error": None,
            })  # fmt: skip
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})


@pytest.fixture
def console():
    return FakeConsole()


@pytest.fixture
def traces(console, token_file, rpc_class):
    import spark_mcp.traces as module

    app = module.create_app({"BIND": "127.0.0.1:3510", "CONSOLE_URL": "http://console.example.com:3400/console",
                             "HARNESS_KEY_ALIAS": ALIAS, "TOKEN_FILE": token_file}, transport=console.transport)  # fmt: skip
    return rpc_class(app, "127.0.0.1:3510")


# --- the telemetry app and Prometheus -------------------------------------------------------------------
class FakeMetrics:
    """`/telemetry` is the telemetry app, `/prom` is Prometheus: one transport, as in the demo."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.vector: list[dict] = [
            {"metric": {"__name__": "litellm_proxy_total_requests_metric_total", "job": "litellm", "api_key_alias": "hermes",
                        "hashed_api_key": "0123abcd", "end_user": "alice", "user": "alice", "team": "t1", "team_alias": "core",
                        "user_email": "alice@example.com", "user_id": "u1", "api_key": "k", "model": "coder"},
             "value": [NOW, "42"]},
            {"metric": {"__name__": "up", "job": "node", "instance": "node.example.com:9100"}, "value": [NOW, "1"]},
        ]  # fmt: skip
        self.matrix: list[dict] | None = None
        self.scalar: list | None = None
        self.names = ["up", "node_load1", "node_cpu_seconds_total", "DCGM_FI_DEV_GPU_UTIL", "llamacpp:requests_processing",
                      "litellm_in_flight_requests", "litellm_proxy_total_requests_metric_total"]  # fmt: skip
        self.error: tuple[int, dict] | None = None
        self.snapshot = {
            "ts": NOW + 0.5, "seq": 7, "status": {"level": "ok", "reasons": []}, "sources": {"prometheus": {"ok": True}},
            "gpus": [{"index": 0, "name": "GPU", "util": 41, "models": ["coder"]}],
            "models": [{"id": "model-a", "alias": "coder", "state": "ready", "gpus": [0]}],
            "gateway": {"rpm": 3.5, "in_flight": 1, "requests_1h": 50,
                        "keys_today": [{"alias": "hermes", "requests": 40}, {"alias": "web-harness", "requests": 10}],
                        "today_since": "2027-01-15T00:00:00+00:00"},
            "host": {"cpu_pct": 12.5, "load1": 0.5, "user": "alice"},
            "services": [{"name": "gateway", "scope": "internal", "up": True, "latency_ms": 3.2, "status": 200, "cert_days": None}],
            "targets": {"up": 9, "total": 9, "down": []},
            "alerts": {"firing": [], "pending": []}, "backup": {"name": "nightly", "age_s": 3600},
            "hypervisor": {"up": False}, "spark": {"gpu0": 41, "rpm": 3.5, "tps": 20.0, "cpu": 12.5},
        }  # fmt: skip
        self.transport = httpx.MockTransport(self.handle)

    @property
    def paths(self) -> list[str]:
        return [r["path"] for r in self.requests]

    def last(self, suffix: str) -> dict:
        return next(r for r in reversed(self.requests) if r["path"].endswith(suffix))

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.requests.append({"method": request.method, "path": path, "params": params})
        if path == "/telemetry/api/v1/telemetry":
            return httpx.Response(200, json={"viewer": {"user": "alice", "email": "alice@example.com"},
                                             "history": {"gpu0": [[NOW, 1]] * 1000}, "snapshot": self.snapshot})  # fmt: skip
        if not path.startswith("/prom/"):
            return httpx.Response(404, text="not found")
        if self.error:
            return httpx.Response(self.error[0], json=self.error[1])
        ok = lambda data: httpx.Response(200, json={"status": "success", "data": data})  # noqa: E731
        if path == "/prom/api/v1/query":
            if self.scalar is not None:
                return ok({"resultType": "scalar", "result": self.scalar})
            if self.matrix is not None:
                return ok({"resultType": "matrix", "result": self.matrix})
            return ok({"resultType": "vector", "result": self.vector})
        if path == "/prom/api/v1/query_range":
            if self.matrix is not None:
                return ok({"resultType": "matrix", "result": self.matrix})
            start, end, step = int(params["start"]), int(params["end"]), int(params["step"])
            values = [[t, "1.5"] for t in range(start, end + 1, step)]
            return ok({"resultType": "matrix", "result": [{"metric": dict(v["metric"]), "values": values} for v in self.vector]})
        if path == "/prom/api/v1/label/__name__/values":
            return ok(self.names)
        if path == "/prom/api/v1/alerts":
            return ok({"alerts": [
                {"labels": {"alertname": "GPUTemperatureHigh", "severity": "warning", "gpu": "0", "api_key_alias": "hermes"},
                 "annotations": {"summary": "GPU 0 is hot " + "h" * 400}, "state": "firing", "activeAt": "2027-01-15T08:00:00Z",
                 "value": "9.1e+01"},
                {"labels": {"alertname": "DiskSpaceHigh", "severity": "warning"}, "annotations": {}, "state": "pending",
                 "activeAt": "2027-01-15T08:30:00Z", "value": "1"},
            ]})  # fmt: skip
        if path == "/prom/api/v1/rules":
            return ok({"groups": [{"name": "spark", "file": "/etc/prometheus/rules/spark-alerts.yml", "rules": [
                {"name": "GPUTemperatureHigh", "query": "DCGM_FI_DEV_GPU_TEMP > 85", "state": "firing", "health": "ok",
                 "type": "alerting", "alerts": [{"labels": {"user": "alice"}}], "lastError": ""},
                {"name": "job:up:sum", "query": "sum by (job) (up)" + " " * 5 + "x" * 500, "health": "ok", "type": "recording"},
            ]}]})  # fmt: skip
        if path == "/prom/api/v1/targets":
            return ok({"activeTargets": [
                {"labels": {"job": "node", "instance": "node.example.com:9100"}, "scrapePool": "node",
                 "scrapeUrl": "http://node.example.com:9100/metrics", "health": "up", "lastError": "",
                 "lastScrape": "2027-01-15T08:59:50Z"},
                {"labels": {"job": "litellm", "instance": "gateway.example.com:4000"}, "scrapePool": "litellm",
                 "scrapeUrl": "http://gateway.example.com:4000/metrics", "health": "down", "lastError": "e" * 900,
                 "lastScrape": "2027-01-15T08:59:55Z"},
            ], "droppedTargets": []})  # fmt: skip
        return httpx.Response(404, text="not found")


@pytest.fixture
def metrics():
    return FakeMetrics()


@pytest.fixture
def telemetry(metrics, token_file, rpc_class):
    import spark_mcp.telemetry as module

    app = module.create_app({"BIND": "127.0.0.1:3511", "TELEMETRY_URL": "http://upstream.example.com:3200/telemetry",
                             "PROM_URL": "http://upstream.example.com:9090/prom", "TOKEN_FILE": token_file},
                            transport=metrics.transport)  # fmt: skip
    return rpc_class(app, "127.0.0.1:3511")
