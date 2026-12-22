#!/usr/bin/env python3
"""Generate provisioning/dashboards/json/spark-traces.json (the trace store's starter dashboard).

    python3 walter/monitoring/grafana/build_spark_traces.py            # rewrite the JSON
    python3 walter/monitoring/grafana/build_spark_traces.py --check    # exit 1 if the committed JSON is stale

Every panel queries Quickwit through the two data sources of provisioning/datasources/quickwit.yaml
(index spark-llm-calls and spark-agent-events), with the Elasticsearch-style query model the Quickwit
plugin uses. Nothing here is site-specific, so the output is committed and copied verbatim.
walter/deploy.sh installs it only when SPARK_TRACES_HOST is set.
"""
import json
import sys
from pathlib import Path

OUT = Path(__file__).parent / "provisioning/dashboards/json/spark-traces.json"
CALLS = {"type": "quickwit-quickwit-datasource", "uid": "quickwit-llm-calls"}
EVENTS = {"type": "quickwit-quickwit-datasource", "uid": "quickwit-agent-events"}

_next_id = [0]


def panel(kind, title, x, y, w, h, ds, targets, **extra):
    _next_id[0] += 1
    p = {"id": _next_id[0], "type": kind, "title": title, "datasource": ds,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets}
    p.update(extra)
    return p


def row(title, y):
    _next_id[0] += 1
    return {"id": _next_id[0], "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def histogram():
    return {"id": "9", "type": "date_histogram", "field": "timestamp",
            "settings": {"interval": "auto", "min_doc_count": "0"}}


def terms(field, size=10, order_by="_count"):
    return {"id": "8", "type": "terms", "field": field,
            "settings": {"size": str(size), "order": "desc", "orderBy": order_by, "min_doc_count": "1"}}


def target(ds, metric, buckets, query="*", ref="A", alias=""):
    return {"refId": ref, "datasource": ds, "query": query, "alias": alias, "metrics": [metric], "bucketAggs": buckets}


COUNT = {"id": "1", "type": "count"}


def metric(kind, field, **settings):
    m = {"id": "1", "type": kind, "field": field}
    if settings:
        m["settings"] = settings
    return m


def series(title, x, y, w, ds, targets, unit="short", stack=True, kind="bars", h=8):
    custom = {"drawStyle": kind, "fillOpacity": 20 if stack or kind == "bars" else 5, "lineWidth": 1,
              "showPoints": "never", "stacking": {"mode": "normal" if stack else "none"}}
    return panel("timeseries", title, x, y, w, h, ds, targets,
                 fieldConfig={"defaults": {"unit": unit, "min": 0, "custom": custom}, "overrides": []},
                 options={"legend": {"displayMode": "list", "placement": "bottom"},
                          "tooltip": {"mode": "multi", "sort": "desc"}})


def stat(title, x, y, w, ds, targets, unit="short", color="green"):
    return panel("stat", title, x, y, w, 4, ds, targets,
                 fieldConfig={"defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": [
                     {"color": color, "value": None}]}}, "overrides": []},
                 options={"reduceOptions": {"calcs": ["sum"], "fields": "", "values": False},
                          "colorMode": "value", "graphMode": "area", "textMode": "auto"})


def logs(title, x, y, w, h, ds, query, limit=50):
    return panel("logs", title, x, y, w, h, ds,
                 [{"refId": "A", "datasource": ds, "query": query, "alias": "",
                   "metrics": [{"id": "1", "type": "logs", "settings": {"limit": str(limit), "sortDirection": "desc"}}],
                   "bucketAggs": []}],
                 options={"showTime": True, "wrapLogMessage": False, "prettifyLogMessage": False,
                          "enableLogDetails": True, "sortOrder": "Descending", "dedupStrategy": "none"})


def build():
    _next_id[0] = 0
    total = [histogram()]
    panels = [
        row("LLM calls (gateway)", 0),
        stat("Calls", 0, 1, 4, CALLS, [target(CALLS, COUNT, total)]),
        stat("Failed calls", 4, 1, 4, CALLS, [target(CALLS, COUNT, total, query="status:failure")], color="red"),
        stat("Frontier fallbacks", 8, 1, 4, CALLS,
             [target(CALLS, COUNT, total, query="frontier_fallback:true")], color="orange"),
        stat("Cost", 12, 1, 4, CALLS, [target(CALLS, metric("sum", "cost_usd"), total)], unit="currencyUSD"),
        stat("Tokens", 16, 1, 4, CALLS, [target(CALLS, metric("sum", "total_tokens"), total)]),
        stat("Truncated documents", 20, 1, 4, CALLS, [target(CALLS, COUNT, total, query="truncated:true")],
             color="orange"),
        series("Calls by model requested", 0, 5, 12, CALLS,
               [target(CALLS, COUNT, [terms("model_requested"), histogram()])]),
        series("Calls by key", 12, 5, 12, CALLS, [target(CALLS, COUNT, [terms("key_alias"), histogram()])]),
        series("Cost by key (USD)", 0, 13, 12, CALLS,
               [target(CALLS, metric("sum", "cost_usd"), [terms("key_alias", order_by="1"), histogram()])],
               unit="currencyUSD"),
        series("Tokens by key", 12, 13, 12, CALLS,
               [target(CALLS, metric("sum", "total_tokens"), [terms("key_alias", order_by="1"), histogram()])]),
        series("Calls by status (error rate)", 0, 21, 8, CALLS,
               [target(CALLS, COUNT, [terms("status"), histogram()])]),
        series("Failures by error class", 8, 21, 8, CALLS,
               [target(CALLS, COUNT, [terms("error_class"), histogram()], query="status:failure")]),
        series("Frontier fallbacks by requested model", 16, 21, 8, CALLS,
               [target(CALLS, COUNT, [terms("frontier_fallback_from"), histogram()], query="frontier_fallback:true")]),
        series("Slowest call per interval, by model (ms)", 0, 29, 12, CALLS,
               [target(CALLS, metric("max", "duration_ms"), [terms("model_group", order_by="1"), histogram()])],
               unit="ms", stack=False, kind="line"),
        series("Average duration by model (ms)", 12, 29, 12, CALLS,
               [target(CALLS, metric("avg", "duration_ms"), [terms("model_group", order_by="1"), histogram()])],
               unit="ms", stack=False, kind="line"),
        logs("Slow calls (60 s and longer)", 0, 37, 12, 10, CALLS, "duration_ms:>=60000"),
        logs("Failed calls", 12, 37, 12, 10, CALLS, "status:failure"),
        row("Agent events (Hermes)", 47),
        series("Events by kind", 0, 48, 8, EVENTS, [target(EVENTS, COUNT, [terms("event_kind"), histogram()])]),
        series("Tool calls by tool", 8, 48, 8, EVENTS,
               [target(EVENTS, COUNT, [terms("tool_name"), histogram()], query="event:post_tool_call")]),
        series("Tool errors by tool", 16, 48, 8, EVENTS,
               [target(EVENTS, COUNT, [terms("tool_name"), histogram()],
                       query="event:post_tool_call AND NOT status:ok")]),
        logs("Recent agent events", 0, 56, 24, 12, EVENTS, "*", limit=100),
    ]
    return {"uid": "spark-traces", "title": "Spark traces", "tags": ["spark", "traces"],
            "timezone": "browser", "editable": False, "graphTooltip": 1, "schemaVersion": 39, "version": 1,
            "refresh": "1m", "time": {"from": "now-24h", "to": "now"}, "templating": {"list": []},
            "annotations": {"list": []}, "links": [], "panels": panels}


def main():
    text = json.dumps(build(), indent=2, sort_keys=True) + "\n"
    if "--check" in sys.argv[1:]:
        if not OUT.exists() or OUT.read_text() != text:
            print("stale: run python3 walter/monitoring/grafana/build_spark_traces.py", file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
