"""`mcp-telemetry`: the six Prometheus paths and the snapshot, identifier labels, series and point caps."""

from __future__ import annotations

import json

import pytest

NOW = 1_800_000_000
DROP = ("api_key_alias", "hashed_api_key", "api_key", "end_user", "user", "user_id", "user_email", "team", "team_alias")
PROM_PATHS = {"/prom/api/v1/query", "/prom/api/v1/query_range", "/prom/api/v1/label/__name__/values", "/prom/api/v1/rules",
              "/prom/api/v1/alerts", "/prom/api/v1/targets"}  # fmt: skip


@pytest.fixture
def bounds():
    import spark_mcp.bounds as module

    return module


def _keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_tool_list_and_schemas(telemetry):
    tools = telemetry.post("tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["telemetry_snapshot", "metrics_catalogue", "metrics_query", "metrics_query_range",
                                          "alerts", "targets", "log_sources"]  # fmt: skip
    by = {t["name"]: t["inputSchema"] for t in tools}
    assert all(s["type"] == "object" and s["additionalProperties"] is False for s in by.values())
    assert by["metrics_query"]["required"] == ["promql"] and by["metrics_query"]["properties"]["promql"]["maxLength"] == 1_000
    assert by["metrics_query_range"]["required"] == ["promql", "from", "to"]
    assert by["telemetry_snapshot"]["properties"]["sections"]["items"]["enum"] == [
        "status", "alerts", "gateway", "gpus", "host", "hypervisor", "models", "services", "sources", "targets", "backup", "spark"]
    assert by["alerts"]["properties"] == {} and by["targets"]["properties"] == {} and by["log_sources"]["properties"] == {}


def test_drop_labels_are_the_documented_ones(bounds):
    assert bounds.DROP_LABELS == frozenset(DROP)


# --- the upstream paths ----------------------------------------------------------------------------------
def test_the_allow_listed_paths_are_the_only_ones_requested(telemetry, metrics):
    telemetry.ok("telemetry_snapshot")
    telemetry.ok("metrics_catalogue")
    telemetry.ok("metrics_catalogue", {"prefix": "node"})
    telemetry.ok("metrics_query", {"promql": "up"})
    telemetry.ok("metrics_query_range", {"promql": "up", "from": NOW - 3600, "to": NOW})
    telemetry.ok("alerts")
    telemetry.ok("targets")
    telemetry.ok("log_sources")
    assert set(metrics.paths) == PROM_PATHS | {"/telemetry/api/v1/telemetry"}
    assert all(r["method"] == "GET" for r in metrics.requests)
    assert not any("/-/" in p or "admin" in p for p in metrics.paths)


def test_the_prometheus_client_has_one_method_per_endpoint_and_no_other_path():
    import asyncio

    import httpx

    import spark_mcp.telemetry as module

    assert module.Prometheus.PATHS == {p.removeprefix("/prom") for p in PROM_PATHS}
    public = sorted(n for n in vars(module.Prometheus) if not n.startswith("_") and n != "PATHS")
    assert public == ["alerts", "metric_names", "query", "query_range", "rules", "targets"]
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"status": "success", "data": {}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            prom = module.Prometheus("http://prom.example.com:9090", client, asyncio.Semaphore(2))
            for path in ("/-/reload", "/-/quit", "/api/v1/admin/tsdb/delete_series", "/api/v1/query/../../-/quit",
                         "/api/v1/status/config", "/api/v1/series"):  # fmt: skip
                with pytest.raises(RuntimeError):
                    await prom._get(path, {})

    asyncio.run(run())
    assert seen == []


def test_every_query_carries_the_timeout(telemetry, metrics):
    telemetry.ok("metrics_query", {"promql": "up", "time": NOW - 60})
    assert metrics.last("/query")["params"] == {"query": "up", "timeout": "10s", "time": str(NOW - 60)}
    telemetry.ok("metrics_query", {"promql": "  sum(up)  "})
    assert metrics.last("/query")["params"] == {"query": "sum(up)", "timeout": "10s"}
    telemetry.ok("metrics_query_range", {"promql": "up", "from": NOW - 600, "to": NOW, "step": 60})
    assert metrics.last("/query_range")["params"] == {"query": "up", "start": str(NOW - 600), "end": str(NOW), "step": "60",
                                                      "timeout": "10s"}  # fmt: skip


# --- identifier labels -----------------------------------------------------------------------------------
def test_identifier_labels_are_removed_from_instant_results(telemetry, metrics):
    is_error, out, text = telemetry.call("metrics_query", {"promql": "litellm_proxy_total_requests_metric_total"})
    assert not is_error and out["type"] == "vector"
    assert out["series"][0] == {"labels": {"__name__": "litellm_proxy_total_requests_metric_total", "job": "litellm",
                                           "model": "coder"}, "time": NOW, "value": 42}  # fmt: skip
    assert out["series"][1]["labels"] == {"__name__": "up", "job": "node", "instance": "node.example.com:9100"}
    assert not _keys(out) & set(DROP)
    for value in ("hermes", "0123abcd", "alice", "core"):
        assert value not in text


def test_identifier_labels_are_removed_from_range_results(telemetry, metrics):
    is_error, out, text = telemetry.call("metrics_query_range", {"promql": "rate(x[5m])", "from": NOW - 600, "to": NOW, "step": 60})
    assert not is_error and not _keys(out) & set(DROP)
    assert out["series"][0]["labels"] == {"__name__": "litellm_proxy_total_requests_metric_total", "job": "litellm", "model": "coder"}
    assert out["series"][0]["points"][0] == [NOW - 600, 1.5] and len(out["series"][0]["points"]) == 11
    assert "hermes" not in text and "alice" not in text


def test_identifier_labels_are_removed_from_alerts_and_the_snapshot(telemetry, metrics):
    is_error, out, text = telemetry.call("alerts")
    assert not is_error and not _keys(out) & set(DROP) and "hermes" not in text and "alice" not in text
    is_error, out, text = telemetry.call("telemetry_snapshot", {"sections": ["gateway", "host", "status"]})
    assert not is_error and not _keys(out) & set(DROP)
    assert "keys_today" not in out["gateway"] and out["gateway"]["rpm"] == 3.5
    assert out["host"] == {"cpu_pct": 12.5, "load1": 0.5}
    assert "hermes" not in text and "alice" not in text and "web-harness" not in text


@pytest.mark.parametrize("promql", [
    "sum by (api_key_alias) (litellm_proxy_total_requests_metric_total)",
    'litellm_input_tokens_metric_total{hashed_api_key="x"}',
    "count by(end_user)(m)",
    "sum without (job) (m) * on (user) group_left m2",
    'label_replace(m, "who", "$1", "api_key_alias", "(.*)")',
    'label_join(m, "who", "-", "team", "team_alias")',
    'm{user_email=~".+"}',
    "m{ user_id != '' }",
    "sum by (\napi_key\n) (m)",
    'node_cpu_seconds_total{mode="user"}',  # the name as a value: refused too (the rule is textual)
    "topk(5, sum by (team) (m))",
])  # fmt: skip
def test_promql_that_names_an_identifier_label_is_refused(telemetry, metrics, promql):
    for tool, extra in (("metrics_query", {}), ("metrics_query_range", {"from": NOW - 60, "to": NOW})):
        text = telemetry.error(tool, {"promql": promql, **extra})
        assert text.startswith("label_not_available: labels that identify keys or users")
        assert "not available here" in text
    assert metrics.requests == []


@pytest.mark.parametrize("promql", [
    "up", "sum by (job) (up)", "rate(node_cpu_seconds_total[5m])", "users_total", "team_size", "my_user_count",
    "litellm_proxy_total_requests_metric_total", 'DCGM_FI_DEV_GPU_UTIL{gpu="0"}', "llamacpp:requests_processing",
])  # fmt: skip
def test_promql_with_similar_names_passes(telemetry, metrics, promql):
    telemetry.ok("metrics_query", {"promql": promql})
    assert metrics.last("/query")["params"]["query"] == promql


# A quoted PromQL string follows Go's escaping, and Prometheus resolves the escapes before it reads a label
# name out of the string: the name does not have to be spelled to be used.
@pytest.mark.parametrize("promql", [
    r'label_replace(litellm_proxy_total_requests_metric_total, "who", "$1", "api_key_\x61lias", "(.*)")',  # \xNN
    r'label_join(litellm_spend_metric_total, "who", ",", "end_\u0075ser", "model")',  # \uNNNN
    r'count by (who) (label_replace(m, "who", "$1", "user_em\141il", "(.*)"))',  # octal
    r'label_replace(m, "who", "$1", "\U00000074eam", "(.*)")',  # \UNNNNNNNN
    r'label_join(m, "who", ",", "model", "hashed_\x61pi_key")',  # not the first source label
    r'label_replace(m, "who", "$1", "\165\163\145\162", "(.*)")',  # every character escaped
    r"label_replace(m, 'who', '$1', 'user_\x69d', '(.*)')",  # single quotes take the same escapes
    r'm{"api_key_\x61lias"="alice-laptop"}',  # a quoted label name in a matcher: a value oracle
    r'sum by ("te\x61m_alias") (m)',  # a quoted label name in a grouping
    r'label_replace(m, "who", "$1", "\x61pi_key", "(.*)") # ' + "it's a comment",  # a quote in a comment hides nothing
    'up # "\n + ' + r'label_replace(m, "who", "$1", "te\x61m", "(.*)")',  # nor does one that looks unclosed
    '`a` + ' + r'label_replace(m, "who", "$1", "\x75ser", "(.*)")',  # after a raw string
])  # fmt: skip
def test_promql_that_names_an_identifier_label_through_a_string_escape_is_refused(telemetry, metrics, bounds, promql):
    assert not bounds.DROP_LABEL_RE.search(promql), "the case must not spell the name"
    for tool, extra in (("metrics_query", {}), ("metrics_query_range", {"from": NOW - 60, "to": NOW})):
        text = telemetry.error(tool, {"promql": promql, **extra})
        assert text.startswith("label_not_available: labels that identify keys or users")
    assert metrics.requests == []


def test_each_layer_of_the_escape_check_refuses_alone(bounds, monkeypatch):
    """The name is looked for in the text with every numeric escape resolved, and in each decoded string
    literal. Either one is enough for the three escape forms."""
    queries = [
        r'label_replace(m, "who", "$1", "api_key_\x61lias", "(.*)")',
        r'label_replace(m, "who", "$1", "end_\u0075ser", "(.*)")',
        r'label_replace(m, "who", "$1", "user_em\141il", "(.*)")',
    ]
    for q in queries:
        assert [s for s in bounds.promql_strings(q) if s in bounds.DROP_LABELS], q  # the lexer alone
        assert bounds.DROP_LABEL_RE.search(bounds.PROMQL_NUMERIC_ESCAPE_RE.sub(bounds._promql_escape, q)), q
    monkeypatch.setattr(bounds, "promql_strings", lambda q: [])  # without the lexer
    for q in queries:
        with pytest.raises(bounds.ToolError) as refused:
            bounds.promql(q)
        assert refused.value.code == "label_not_available"
    monkeypatch.undo()
    monkeypatch.setattr(bounds, "PROMQL_NUMERIC_ESCAPE_RE", bounds.re.compile(r"(?!)"))  # without the text pass
    for q in queries:
        with pytest.raises(bounds.ToolError) as refused:
            bounds.promql(q)
        assert refused.value.code == "label_not_available"


def test_promql_strings_are_decoded_as_prometheus_decodes_them(bounds):
    q = r'''a{b="x\x41\\x41\n", c='\'\u00e9', d=`\x41 'raw' "`, e="\101\U0001F600"} # "not a string'''
    assert bounds.promql_strings(q) == ["xA\\x41\n", "'\u00e9", "\\x41 'raw' \"", "A\U0001f600"]
    assert bounds.promql_strings("up") == [] and bounds.promql_strings('""') == [""]


@pytest.mark.parametrize("promql", [
    r'node_filesystem_avail_bytes{mountpoint=~"/mnt/.*"}',
    r'up{instance=~"gpu\\.example\\.com:9\\d+"}',  # a literal backslash is written twice
    r'm{a="say \"hi\"\t", b="\u00e9"}',
    "m{a='it\\'s'}",
    'm{a=`C:\\dir\\x61`}',  # a raw string has no escapes: this is not the letter a
    r'label_replace(up, "host", "$1", "instance", "([^:]+):\\d+")',
    "up # it's a comment with \"quotes\n+ up",
    r'm{a="api_key_\\x61lias"}',  # a backslash and the text x61, not an escape: no label has that name
])  # fmt: skip
def test_promql_with_harmless_strings_passes_unchanged(telemetry, metrics, promql):
    telemetry.ok("metrics_query", {"promql": promql})
    assert metrics.last("/query")["params"]["query"] == promql


@pytest.mark.parametrize("promql", [
    r'm{a="\."}', r'm{a="\x6"}', r'm{a="\u00e"}', r'm{a="\400"}', r'm{a="\U00110000"}', r'm{a="\8"}',  # not escapes of PromQL
    'm{a="x', "m{a='x\n'}", "m{a=`x", 'm{a="x\\',  # not closed
])  # fmt: skip
def test_promql_with_a_string_prometheus_would_not_read_is_refused(telemetry, metrics, promql):
    assert telemetry.error("metrics_query", {"promql": promql}).startswith("bad_promql: the query has ")
    assert metrics.requests == []


@pytest.mark.parametrize("args", [
    {}, {"promql": ""}, {"promql": "   "}, {"promql": "x" * 1_001}, {"promql": 5}, {"promql": "up\x00"}, {"promql": None},
    {"promql": "up", "time": -1}, {"promql": "up", "time": "now"}, {"promql": "up", "time": 1.5}, {"promql": "up", "at": 1},
    {"promql": "up", "timeout": "1h"},
])  # fmt: skip
def test_query_arguments(telemetry, metrics, args):
    telemetry.error("metrics_query", args)
    assert metrics.requests == []


def test_promql_of_exactly_1000_characters_passes(telemetry, metrics):
    telemetry.ok("metrics_query", {"promql": "u" * 1_000})


# --- series and point caps -------------------------------------------------------------------------------
def test_instant_query_is_at_most_200_series(telemetry, metrics):
    metrics.vector = [{"metric": {"__name__": "m", "i": str(i)}, "value": [NOW, "1"]} for i in range(200)]
    out = telemetry.ok("metrics_query", {"promql": "m"})
    assert len(out["series"]) == 200 and "truncated" not in out
    metrics.vector.append({"metric": {"__name__": "m", "i": "200"}, "value": [NOW, "1"]})
    text = telemetry.error("metrics_query", {"promql": "m"})
    assert text.startswith("too_many_series: the query returns 201 series and at most 200") and "aggregate" in text


def test_instant_query_fits_the_budget_by_dropping_series(telemetry, metrics):
    metrics.vector = [{"metric": {"__name__": "m", "i": str(i), "pad": "p" * 300}, "value": [NOW, "1"]} for i in range(200)]
    is_error, out, text = telemetry.call("metrics_query", {"promql": "m"})
    assert not is_error and len(text) <= 30_000
    assert out["truncated"] is True and 0 < len(out["series"]) < 200
    assert out["series"][0]["labels"]["pad"] == "p" * 200 + "…"


def test_instant_query_with_a_range_selector_caps_points(telemetry, metrics):
    metrics.matrix = [{"metric": {"__name__": "m"}, "values": [[NOW - i, "1"] for i in range(1_000, 0, -1)]}]
    out = telemetry.ok("metrics_query", {"promql": "m[1h]"})
    assert out["type"] == "matrix" and len(out["series"][0]["points"]) == 300 and out["truncated"] is True
    assert out["series"][0]["points"][-1] == [NOW - 1, 1]


def test_scalar_and_special_values(telemetry, metrics):
    metrics.vector = [{"metric": {}, "value": [NOW + 0.25, v]} for v in ("NaN", "+Inf", "0.000123456789", "3", "1e+20")]
    out = telemetry.ok("metrics_query", {"promql": "m"})
    assert [s["value"] for s in out["series"]] == ["NaN", "+Inf", 0.000123457, 3, 1e20]
    assert out["series"][0]["time"] == NOW + 0.25
    metrics.scalar = [NOW, "7"]
    assert telemetry.ok("metrics_query", {"promql": "scalar(m)"}) == {"type": "scalar", "time": NOW, "value": 7}


def test_range_query_is_at_most_50_series(telemetry, metrics):
    metrics.matrix = [{"metric": {"i": str(i)}, "values": [[NOW, "1"]]} for i in range(51)]
    text = telemetry.error("metrics_query_range", {"promql": "m", "from": NOW - 60, "to": NOW})
    assert text.startswith("too_many_series: the query returns 51 series and at most 50")
    metrics.matrix.pop()
    assert len(telemetry.ok("metrics_query_range", {"promql": "m", "from": NOW - 60, "to": NOW})["series"]) == 50


@pytest.mark.parametrize("span, asked, expected", [
    (600, 60, 60),            # 11 points: kept
    (600, None, 3),           # no step given: the smallest that keeps 300 points
    (600, 1, 3),              # 601 points asked for: raised
    (299, 1, 1),              # exactly 300 points
    (300, 1, 2),
    (86_400, 15, 289),
    (86_400, 3_600, 3_600),
    (30 * 86_400, 60, 8_669),
    (1, None, 1),
])  # fmt: skip
def test_the_step_rule(telemetry, metrics, span, asked, expected):
    import spark_mcp.telemetry as module

    assert module.range_step(NOW - span, NOW, asked) == expected
    assert span // expected + 1 <= 300
    args = {"promql": "up", "from": NOW - span, "to": NOW}
    if asked is not None:
        args["step"] = asked
    out = telemetry.ok("metrics_query_range", args)
    assert metrics.last("/query_range")["params"]["step"] == str(expected)
    assert all(len(s["points"]) <= 300 for s in out["series"])
    assert out["step"] % expected == 0 and out["from"] == NOW - span and out["to"] == NOW
    if asked is not None and asked != expected:
        assert out["step_asked"] == asked


def test_range_points_are_capped_whatever_the_upstream_returns(telemetry, metrics):
    metrics.matrix = [{"metric": {"job": "a"}, "values": [[NOW - i, "1"] for i in range(5_000, 0, -1)]}]
    out = telemetry.ok("metrics_query_range", {"promql": "m", "from": NOW - 5_000, "to": NOW})
    assert len(out["series"][0]["points"]) <= 300 and out["truncated"] is True


def test_range_result_fits_the_budget_with_a_coarser_step(telemetry, metrics):
    metrics.matrix = None
    metrics.vector = [{"metric": {"__name__": "m", "i": str(i)}, "value": [NOW, "1"]} for i in range(40)]
    is_error, out, text = telemetry.call("metrics_query_range", {"promql": "m", "from": NOW - 2_990, "to": NOW, "step": 10})
    assert not is_error and len(text) <= 30_000
    assert out["truncated"] is True and len(out["series"]) == 40
    assert out["step"] > 10 and out["step"] % 10 == 0
    points = out["series"][0]["points"]
    assert 1 < len(points) < 300 and points[1][0] - points[0][0] == out["step"]


@pytest.mark.parametrize("args", [
    {"to": NOW}, {"from": NOW - 60}, {"from": NOW, "to": NOW}, {"from": NOW, "to": NOW - 1},
    {"from": NOW - 30 * 86_400 - 1, "to": NOW}, {"from": NOW - 60, "to": NOW, "step": 0},
    {"from": NOW - 60, "to": NOW, "step": "15s"}, {"from": NOW - 60, "to": NOW, "step": 1.5},
    {"from": NOW - 60, "to": NOW, "extra": 1}, {"from": "a", "to": NOW},
])  # fmt: skip
def test_range_arguments(telemetry, metrics, args):
    telemetry.error("metrics_query_range", {"promql": "up", **args})
    assert metrics.requests == []


def test_range_of_exactly_30_days_passes(telemetry, metrics):
    telemetry.ok("metrics_query_range", {"promql": "up", "from": NOW - 30 * 86_400, "to": NOW})


# --- catalogue -------------------------------------------------------------------------------------------
def test_catalogue_without_a_prefix_counts_name_prefixes(telemetry, metrics):
    out = telemetry.ok("metrics_catalogue")
    assert out == {"total": 7, "prefixes": [{"prefix": "DCGM", "count": 1}, {"prefix": "litellm", "count": 2},
                                            {"prefix": "llamacpp:requests", "count": 1}, {"prefix": "node", "count": 2},
                                            {"prefix": "up", "count": 1}]}  # fmt: skip


def test_catalogue_with_a_prefix_is_at_most_500_names(telemetry, metrics):
    assert telemetry.ok("metrics_catalogue", {"prefix": "node_"}) == {"prefix": "node_", "total": 2,
                                                                      "names": ["node_cpu_seconds_total", "node_load1"]}  # fmt: skip
    metrics.names = [f"m_{i:04d}" for i in range(650)] + ["other", 7, "bad name", None]
    out = telemetry.ok("metrics_catalogue", {"prefix": "m_"})
    assert out["total"] == 650 and len(out["names"]) == 500 and out["truncated"] is True
    assert out["names"][0] == "m_0000" and out["names"][-1] == "m_0499"


@pytest.mark.parametrize("prefix", ["", "9abc", "a b", "a-b", 'a"', "x" * 65, "a.b", 5, "a{", ".*"])
def test_catalogue_prefix_pattern(telemetry, metrics, prefix):
    assert telemetry.error("metrics_catalogue", {"prefix": prefix}).startswith("bad_prefix:")
    assert metrics.requests == []


# --- snapshot, alerts, targets, log sources --------------------------------------------------------------
def test_snapshot_default_sections_and_no_history(telemetry, metrics):
    is_error, out, text = telemetry.call("telemetry_snapshot")
    assert not is_error
    assert set(out) == {"ts", "status", "alerts", "gpus", "models", "services"}
    assert out["ts"] == NOW + 0.5 and out["gpus"][0]["util"] == 41 and out["status"] == {"level": "ok", "reasons": []}
    assert "history" not in text and "viewer" not in text and "alice" not in text


def test_snapshot_sections_are_a_subset_of_the_list(telemetry, metrics):
    out = telemetry.ok("telemetry_snapshot", {"sections": ["spark", "backup", "targets", "sources", "hypervisor"]})
    assert set(out) == {"ts", "spark", "backup", "targets", "sources", "hypervisor"}
    for bad in (["history"], ["viewer"], ["status", "nope"], [], "status", [1], ["status"] * 13):
        telemetry.error("telemetry_snapshot", {"sections": bad})
    telemetry.error("telemetry_snapshot", {"history": True})
    assert len(metrics.requests) == 1


def test_snapshot_fits_the_budget_by_dropping_sections(telemetry, metrics):
    metrics.snapshot["services"] = [{"name": f"svc-{i}", "note": "n" * 400} for i in range(100)]
    is_error, out, text = telemetry.call("telemetry_snapshot")
    assert not is_error and len(text) <= 30_000
    assert out["truncated"] is True and out["omitted_sections"] == ["services"]
    assert "models" in out and "services" not in out


def test_snapshot_when_the_app_has_none(telemetry, metrics):
    metrics.snapshot = None
    assert telemetry.error("telemetry_snapshot") == "upstream: the telemetry app has no snapshot yet"


def test_alerts_and_rule_groups(telemetry, metrics):
    out = telemetry.ok("alerts")
    assert out["firing"] == [{"name": "GPUTemperatureHigh", "state": "firing", "severity": "warning",
                              "summary": "GPU 0 is hot " + "h" * 187 + "…", "since": "2027-01-15T08:00:00Z",
                              "labels": {"gpu": "0"}}]  # fmt: skip
    assert [a["name"] for a in out["pending"]] == ["DiskSpaceHigh"]
    rules = out["groups"][0]["rules"]
    assert out["groups"][0]["name"] == "spark" and set(out["groups"][0]) == {"name", "rules"}
    assert rules[0] == {"name": "GPUTemperatureHigh", "type": "alerting", "expression": "DCGM_FI_DEV_GPU_TEMP > 85",
                        "state": "firing", "health": "ok"}  # fmt: skip
    assert rules[1]["type"] == "recording" and rules[1]["state"] is None and len(rules[1]["expression"]) == 301
    assert set(metrics.paths) == {"/prom/api/v1/alerts", "/prom/api/v1/rules"}


def test_targets(telemetry, metrics):
    out = telemetry.ok("targets")
    assert out["total"] == 2 and out["up"] == 1
    down, up = out["targets"]
    assert down == {"job": "litellm", "instance": "gateway.example.com:4000", "health": "down",
                    "last_error": "e" * 300 + "…", "last_scrape": "2027-01-15T08:59:55Z"}  # fmt: skip
    assert up["job"] == "node" and up["last_error"] == ""
    assert "scrapeUrl" not in json.dumps(out) and "/metrics" not in json.dumps(out)
    assert metrics.last("/targets")["params"] == {"state": "active"}


def test_log_sources_is_the_table_as_data(telemetry, metrics):
    out = telemetry.ok("log_sources")
    assert [s["system"] for s in out["sources"]] == ["traces", "telemetry", "external connection"]
    for s in out["sources"]:
        assert set(s) == {"system", "queryable_here", "through", "what", "not_available"}
    assert [s["queryable_here"] for s in out["sources"]] == [False, True, False]
    assert "no log store" in out["sources"][1]["not_available"] and "journald" in out["sources"][1]["not_available"]
    assert metrics.requests == []
    for tool in ("log_sources", "alerts", "targets"):
        assert telemetry.error(tool, {"x": 1}).startswith("bad_request: unknown parameter")


# --- Prometheus as an upstream ---------------------------------------------------------------------------
@pytest.mark.parametrize("status, body, expected", [
    (400, {"status": "error", "errorType": "bad_data", "error": 'invalid parameter "query": 1:4: parse error: unexpected end'},
     "bad_promql: Prometheus could not parse the query: invalid parameter"),
    (422, {"status": "error", "errorType": "execution", "error": 'many-to-many matching: {api_key_alias="hermes"} SECRET'},
     "bad_promql: Prometheus refused the query (execution)"),
    (400, {"status": "error", "errorType": "bad_data", "error": '1:1: parse error near api_key_alias="hermes"'},
     "bad_promql: Prometheus refused the query (bad_data)"),
    (503, {"status": "error", "errorType": "timeout", "error": "SECRET"}, "upstream: the query took longer than 10 seconds"),
    (500, {"status": "error", "errorType": "SECRET TYPE", "error": "SECRET"}, "upstream: Prometheus refused the query (error)"),
    (502, {"message": "SECRET"}, "upstream: Prometheus answered 502"),
    (200, {"status": "weird", "data": "SECRET"}, "upstream: Prometheus answered 200"),
])  # fmt: skip
def test_prometheus_errors_are_restated(telemetry, metrics, status, body, expected):
    metrics.error = (status, body)
    text = telemetry.error("metrics_query", {"promql": "up"})
    assert text.startswith(expected) and "SECRET" not in text and "hermes" not in text


def test_unreachable_upstreams_are_tool_errors(token_file, rpc_class):
    import httpx

    import spark_mcp.telemetry as module

    def handler(request):
        if "telemetry" in request.url.path:
            raise httpx.ConnectError("SECRET-DETAIL")
        raise httpx.ReadTimeout("SECRET-DETAIL")

    app = module.create_app({"TOKEN_FILE": token_file}, transport=httpx.MockTransport(handler))
    rpc = rpc_class(app, "127.0.0.1:3511")
    assert rpc.error("telemetry_snapshot") == "upstream: the telemetry app cannot be reached"
    assert rpc.error("metrics_query", {"promql": "up"}) == "upstream: Prometheus did not answer in time"
    assert rpc.error("alerts") == "upstream: Prometheus did not answer in time"


def test_an_oversized_answer_is_refused(telemetry, metrics, bounds, monkeypatch):
    assert bounds.PROM_MAX_RESPONSE_BYTES == 8 * 1024 * 1024
    monkeypatch.setattr(bounds, "PROM_MAX_RESPONSE_BYTES", 100)
    assert telemetry.error("metrics_query", {"promql": "up"}).startswith("upstream: Prometheus answered with too much data")
    assert telemetry.error("telemetry_snapshot").startswith("upstream: the telemetry app answered with too much data")


@pytest.mark.parametrize("key, url", [("PROM_URL", "http://prom.example.com:9090/-/quit?x=1"), ("PROM_URL", "prom.example.com"),
                                      ("TELEMETRY_URL", "file:///etc/passwd"), ("TELEMETRY_URL", "http://u:p@t.example.com")])  # fmt: skip
def test_upstream_urls_are_checked(key, url, token_file):
    import spark_mcp.telemetry as module

    with pytest.raises(ValueError):
        module.create_app({"TOKEN_FILE": token_file, key: url})


def test_the_golden_snapshot_call(telemetry):
    """The arguments of the orchestrator transcript's telemetry call."""
    out = telemetry.ok("telemetry_snapshot", {"sections": ["status", "alerts", "gpus", "models"]})
    assert set(out) == {"ts", "status", "alerts", "gpus", "models"}
