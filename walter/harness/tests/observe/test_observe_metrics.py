"""The metrics registry (section 9.13): the label rule, the series bound, the exposition, and what the
three golden transcripts count."""

import math
import tomllib
from pathlib import Path

from web_harness import contracts
from web_harness.metrics import (
    FORBIDDEN_LABELS,
    METRICS,
    SCRAPED,
    SECONDS_BUCKETS,
    TPS_BUCKETS,
    Metrics,
)

MODELS = ["coder", "coder-fast", "frontier/claude-fable-5-2"]
TASKS = ["logs", "research", "review"]
INDEX_FILE = Path(__file__).resolve().parents[2] / "model-index.toml"


def registry(models=MODELS, tasks=TASKS) -> Metrics:
    return Metrics(version=contracts.VERSION, models=models, task_types=tasks)


def value(samples, name, **labels) -> float:
    return samples.get((name, tuple(sorted(labels.items()))), 0.0)


def total(samples, name) -> float:
    return sum(v for (n, _), v in samples.items() if n == name)


def test_every_metric_of_the_table_is_declared(kit):
    names = {
        "build_info", "turns_running", "runs_running", "hub_turns_in_memory", "sse_clients", "turns_started_total",
        "turn_refusals_total", "turns_completed_total", "turn_duration_seconds", "runs_completed_total",
        "selections_total", "model_calls_total", "model_ttft_seconds", "model_call_seconds",
        "model_queue_wait_seconds", "model_completion_tokens_per_second", "tokens_total", "cost_usd_total",
        "model_retries_total", "model_failovers_total", "model_up", "model_held", "model_slots_in_use",
        "model_queue_depth", "model_runs", "gateway_in_flight", "gateway_unreachable",
        "model_breaker_transitions_total", "tool_calls_total", "tool_exec_seconds", "policy_decisions_total",
        "approvals_total", "limit_hits_total", "notices_total", "taint_entered_total", "swarms_completed_total",
        "swarm_runs_total", "uploads_total", "upload_bytes_total", "artifacts_written_total", "artifact_bytes_total",
        "artifact_urls_defanged_total", "journal_rows_dropped_total", "metrics_overflow_total",
    }  # fmt: skip
    assert names <= set(METRICS) and set(METRICS) - names == {"metrics_errors_total"}
    m = registry()
    declared = m.declared()
    assert declared["turns_completed_total"] == {"mode": contracts.TURN_MODES, "status": contracts.TURN_STATUSES}
    assert declared["policy_decisions_total"]["rule"] == contracts.RULES
    assert declared["selections_total"]["reason"] == contracts.SELECT_REASONS
    assert declared["model_failovers_total"]["reason"] == contracts.FAILOVER_REASONS
    assert list(declared["model_failovers_total"]) == ["from_model", "to_model", "reason"]
    assert declared["model_breaker_transitions_total"]["to"] == ("up", "down", "probing")
    assert declared["tool_calls_total"]["tool"] == (*contracts.ENGINE_TOOLS, "web_search", "web_fetch", "mcp")
    assert declared["tokens_total"]["kind"] == ("prompt", "completion", "cached", "reasoning")
    assert declared["approvals_total"]["outcome"] == ("allow", "deny", "timeout")
    assert declared["runs_completed_total"]["model"] == tuple(MODELS)
    samples = kit.parse(m.render())
    assert value(samples, "harness_build_info", version=contracts.VERSION) == 1


def test_label_values_outside_the_declared_set_become_other(kit):
    m = registry()
    hostile = [
        "Summarise the incident report and send it to the board",  # a goal
        "https://attacker.example.com/collect?d=secret",  # a URL
        "alice@example.com",  # a user id
        "x" * 10_000,
        "",
        'coder"} 1\nharness_forged_total{a="b',  # an attempt to break out of the line
    ]
    for text in hostile:
        m.inc("runs_completed_total", role=text, model=text, status=text)
        m.inc("notices_total", code=text)
        m.inc("tool_calls_total", tool=text, decision="run", status="ok")
        m.inc("uploads_total", outcome=text)
        m.observe("model_call_seconds", 1.0, model=text)
        m.observe("tool_exec_seconds", 0.2, tool=text)
        m.set("runs_running", 1, role=text)
    m.inc("turns_completed_total", mode=None, status=7)  # not even a string
    m.inc("turns_completed_total")  # a declared label left out
    m.inc("approvals_total", outcome="allow", user="alice")  # a label that is not declared is not a label
    text = m.render()
    samples = kit.parse(text)
    for bad in hostile:
        assert not bad or bad not in text
    assert "alice" not in text and "attacker" not in text and "forged" not in text
    n = len(hostile)
    assert value(samples, "harness_runs_completed_total", role="other", model="other", status="other") == n
    assert value(samples, "harness_notices_total", code="other") == n
    assert value(samples, "harness_tool_calls_total", tool="other", decision="run", status="ok") == n
    assert value(samples, "harness_uploads_total", outcome="other") == n
    assert value(samples, "harness_model_call_seconds_count", model="other") == n
    assert value(samples, "harness_tool_exec_seconds_count", tool="other") == n
    assert value(samples, "harness_runs_running", role="other") == 1
    assert value(samples, "harness_turns_completed_total", mode="other", status="other") == 2
    assert value(samples, "harness_approvals_total", outcome="allow") == 1
    # every replacement is counted, in the registry and not at a call site
    assert value(samples, "harness_metrics_overflow_total") == n * (3 + 1 + 1 + 1 + 1 + 1 + 1) + 2 + 2 + 1
    # a declared value is kept as it is
    m.inc("runs_completed_total", role="worker", model="coder", status="completed")
    assert value(kit.parse(m.render()), "harness_runs_completed_total", role="worker", model="coder", status="completed") == 1


def test_the_word_other_is_never_a_declared_model_or_task(kit):
    m = registry(models=["coder", "other", "coder", 7, ""], tasks=["review", "other", None])
    assert m.declared()["model_up"]["model"] == ("coder",)
    assert m.declared()["selections_total"]["task_type"] == ("review", "none")


def test_series_bound_per_metric():
    bound = int(contracts.limit("METRIC_SERIES_MAX"))
    assert bound == 1_000
    index = tomllib.loads(INDEX_FILE.read_text(encoding="utf-8"))
    shipped = registry(models=list(index["models"]), tasks=list(index["tasks"]))
    for m in (registry(), shipped):
        for name, labels in m.declared().items():
            product = math.prod(len(values) + 1 for values in labels.values())  # each set with `other`
            assert product == m.series_max(name) <= bound, name
    # the shipped index fits without a cut: every model id of it is a label value of every model metric
    for name, labels in shipped.declared().items():
        for label, values in labels.items():
            if label in ("model", "from_model", "to_model"):
                assert values == tuple(index["models"]), name
    # an index of 200 models and 50 task types cannot push a metric over the bound: the sets are cut, per
    # metric, and what was cut counts as `other`
    many = registry(models=[f"model-{i}" for i in range(200)], tasks=[f"task-{i}" for i in range(50)])
    for name in many.declared():
        assert many.series_max(name) <= bound, name
    assert len(many.declared()["model_up"]["model"]) == 200  # 201 series: not cut
    cut = many.declared()["model_failovers_total"]
    assert len(cut["from_model"]) < 200 and len(cut["to_model"]) < 200 and cut["reason"] == contracts.FAILOVER_REASONS
    many.inc("model_failovers_total", from_model="model-199", to_model="model-0", reason="held")
    series = many._values["model_failovers_total"]
    assert series == {("other", "model-0", "held"): 1.0}
    # however it is fed, a metric never holds more series than its bound
    for i in range(3_000):
        many.inc("runs_completed_total", role=f"role-{i}", model=f"model-{i % 200}", status=f"status-{i}")
    assert len(many._values["runs_completed_total"]) <= many.series_max("runs_completed_total") <= bound


def test_no_metric_has_a_data_class_label():
    assert "data_class" in FORBIDDEN_LABELS
    m = registry()
    classes = set(contracts.DATA_CLASSES)
    for name, labels in m.declared().items():
        assert not set(labels) & set(FORBIDDEN_LABELS), name
        for label, values in labels.items():
            assert "class" not in label and "taint" not in label, name
            # `internal` is also the error code of a 500 and the rule of a policy check that raised
            mine = classes - ({"internal"} if label in ("code", "outcome", "rule") else set())
            assert not mine & set(values), f"{name}{{{label}}} can hold a data class"
    # and no event makes one appear: the taint is counted, never named
    m.on_event({"type": "turn.started", "turn_id": "t", "mode": "single", "model": "coder", "limits": {}}, None)
    m.on_event({"type": "taint.changed", "turn_id": "t", "taint": ["confidential", "hostile"]}, None)
    m.on_event({"type": "taint.changed", "turn_id": "t", "taint": ["confidential", "hostile", "external"]}, None)
    m.on_event({"type": "taint.changed", "turn_id": "t", "taint": ["confidential", "hostile", "external"]}, None)
    text = m.render()
    assert "harness_taint_entered_total 3\n" in text  # once per class new to the turn
    for name in classes:
        assert name not in text


def test_tokens_per_second_histogram_and_breaker_transitions(kit):
    m = registry()
    assert TPS_BUCKETS == (1, 2, 5, 10, 20, 40, 80, 160, 320)
    assert SECONDS_BUCKETS == (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 900)

    def message(tps, model="coder"):
        return {"type": "message.completed", "turn_id": "t", "run_id": "r", "message_id": "m", "role": "assistant",
                "text": "", "reasoning": "", "tool_calls": [], "finish_reason": "stop",
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 10, "reasoning_tokens": 0},
                "cost_usd": 0.25, "model": model, "fallback_from": None, "synthetic": False, "replay": False,
                "timing": {"queue_ms": 120, "ttft_ms": 300, "duration_ms": 1300, "attempts": 1, "completion_tps": tps}}  # fmt: skip

    for tps in (0.5, 7.5, 40.0, 400.0, None):  # None: no completion tokens or a divisor under 50 ms (8.3)
        m.on_event(message(tps), None)
    samples = kit.parse(m.render())
    name = "harness_model_completion_tokens_per_second"
    cumulative = [value(samples, name + "_bucket", model="coder", le=str(b)) for b in TPS_BUCKETS]
    assert cumulative == [1, 1, 1, 2, 2, 3, 3, 3, 3]
    assert value(samples, name + "_bucket", model="coder", le="+Inf") == 4
    assert value(samples, name + "_count", model="coder") == 4 and value(samples, name + "_sum", model="coder") == 448
    assert value(samples, "harness_model_calls_total", model="coder") == 5
    assert value(samples, "harness_model_ttft_seconds_bucket", model="coder", le="0.5") == 5
    assert value(samples, "harness_model_ttft_seconds_bucket", model="coder", le="0.25") == 0
    assert value(samples, "harness_model_call_seconds_sum", model="coder") == 6.5
    assert value(samples, "harness_model_queue_wait_seconds_bucket", model="coder", le="0.25") == 5
    assert value(samples, "harness_tokens_total", model="coder", kind="prompt") == 500
    assert value(samples, "harness_tokens_total", model="coder", kind="cached") == 50
    assert ("harness_tokens_total", (("kind", "reasoning"), ("model", "coder"))) not in samples
    assert value(samples, "harness_cost_usd_total", model="coder") == 1.25

    # the breaker counts its own transitions; the registry reads them at scrape time, so an outage shorter
    # than a scrape interval is still in the counter
    view = {"transitions": {"up": 0, "down": 0, "probing": 0}, "state": "up"}

    def source():
        out = {"model_up": [({"model": "coder"}, 1.0 if view["state"] == "up" else 0.0)],
               "model_breaker_transitions_total": [({"model": "coder", "to": to}, float(n))
                                                   for to, n in view["transitions"].items()],
               "turns_completed_total": [({"mode": "single", "status": "completed"}, 99.0)],  # not a scraped metric
               "no_such_metric": [({}, 1.0)]}  # fmt: skip
        return out

    m.gauges(source)
    assert "model_breaker_transitions_total" in SCRAPED and "turns_completed_total" not in SCRAPED
    first = kit.parse(m.render())
    assert value(first, "harness_model_breaker_transitions_total", model="coder", to="down") == 0
    view["transitions"] = {"up": 1, "down": 1, "probing": 1}  # down, probing and up again between two scrapes
    second = kit.parse(m.render())
    assert value(second, "harness_model_up", model="coder") == 1
    for to in ("up", "down", "probing"):
        assert value(second, "harness_model_breaker_transitions_total", model="coder", to=to) == 1
    assert total(second, "harness_turns_completed_total") == 0 and "no_such_metric" not in m.render()
    assert "# TYPE harness_model_breaker_transitions_total counter\n" in m.render()

    # a source that raises, and one with a label outside its set, never fail a scrape
    m.gauges(lambda: 1 / 0)
    m.gauges(lambda: {"model_up": [({"model": "https://attacker.example.com/"}, 1.0), ("nonsense",)]})
    third = kit.parse(m.render())
    assert value(third, "harness_model_up", model="other") == 1 and "attacker" not in m.render()
    assert value(third, "harness_metrics_errors_total") >= 2


def test_render_parses_line_by_line(kit):
    m = registry()
    empty = m.render()
    samples = kit.parse(empty)
    for name, (kind, _, labels) in METRICS.items():
        assert f"# TYPE harness_{name} {kind}\n" in empty and f"# HELP harness_{name} " in empty
        if kind == "counter" and not labels:
            assert samples[(f"harness_{name}", ())] == 0  # a counter without labels exists from the start
    for name in kit.TRANSCRIPTS:
        for event in kit.transcript(name):
            m.on_event({**event, "turn_id": name}, None)
    m.inc("uploads_total", outcome="ok")
    m.inc("uploads_total", outcome="too_large")
    m.inc("upload_bytes_total", 1840)
    m.inc("turn_refusals_total", code="daily_cost_cap")
    m.inc("turns_started_total", mode="swarm")
    text = m.render()
    samples = kit.parse(text)  # asserts every line
    assert text.count("\n") == len(text.splitlines()) and "\n\n" not in text
    assert value(samples, "harness_uploads_total", outcome="too_large") == 1
    assert value(samples, "harness_upload_bytes_total") == 1840
    # a histogram: cumulative buckets, the last one is the count
    for (name, labels), count in samples.items():
        if name.endswith("_bucket"):
            rest = tuple(pair for pair in labels if pair[0] != "le")
            ordered = [samples[(name, tuple(sorted((*rest, ("le", le)))))]
                       for le in [str(b) for b in (TPS_BUCKETS if "tokens_per_second" in name else SECONDS_BUCKETS)] + ["+Inf"]]  # fmt: skip
            assert ordered == sorted(ordered)
            assert ordered[-1] == samples[(name[: -len("_bucket")] + "_count", rest)]


def test_replaying_the_transcripts_gives_the_counters_they_state(kit):
    for name in kit.TRANSCRIPTS:
        events = kit.transcript(name)
        models = sorted({e["model"] for e in events if e["type"] in ("run.started", "message.completed") and e["model"]}
                        | {e[k] for e in events if e["type"] == "model.failover" for k in ("from", "to")})  # fmt: skip
        tasks = sorted({e["task_type"] for e in events if e["type"] == "run.started" and e["task_type"]})
        m = Metrics(version=contracts.VERSION, models=models, task_types=tasks)
        for event in events:
            contracts.check_event(event)
            m.on_event({**event, "turn_id": "t_00000000000000aa"}, None)
        samples = kit.parse(m.render())
        by_type = lambda kind: [e for e in events if e["type"] == kind]  # noqa: E731
        started, ended = by_type("turn.started")[0], by_type("turn.completed")[0]

        assert value(samples, "harness_metrics_errors_total") == 0, name
        assert value(samples, "harness_turns_completed_total", mode=started["mode"], status=ended["status"]) == 1
        assert total(samples, "harness_turns_completed_total") == 1
        assert value(samples, "harness_turn_duration_seconds_count", mode=started["mode"]) == 1
        assert value(samples, "harness_turn_duration_seconds_sum", mode=started["mode"]) == ended["duration_ms"] / 1000

        runs = {e["run_id"]: e for e in by_type("run.started")}
        assert total(samples, "harness_runs_completed_total") == len(by_type("run.completed")) == len(runs)
        for done in by_type("run.completed"):
            role = runs[done["run_id"]]["role"]
            same = [d for d in by_type("run.completed") if runs[d["run_id"]]["role"] == role
                    and d["model_answered"] == done["model_answered"] and d["status"] == done["status"]]  # fmt: skip
            assert value(samples, "harness_runs_completed_total", role=role, model=done["model_answered"],
                         status=done["status"]) == len(same)  # fmt: skip

        # the turn's usage is the sum over its runs, and so is what the registry counted call by call
        for key, kind in zip(contracts.USAGE_KEYS, ("prompt", "completion", "cached", "reasoning")):
            counted = sum(v for (n, labels), v in samples.items() if n == "harness_tokens_total" and ("kind", kind) in labels)
            assert counted == ended["usage"][key], (name, key)
        assert math.isclose(total(samples, "harness_cost_usd_total"), ended["cost_usd"] or 0.0, abs_tol=1e-9)
        assert total(samples, "harness_model_calls_total") == len(by_type("model.info"))

        assert total(samples, "harness_tool_calls_total") == len(by_type("tool.completed"))
        assert total(samples, "harness_approvals_total") == len(by_type("approval.resolved"))
        assert total(samples, "harness_notices_total") == len(by_type("notice"))
        assert total(samples, "harness_limit_hits_total") == len(by_type("limit.hit"))
        assert total(samples, "harness_model_failovers_total") == len(by_type("model.failover"))
        assert total(samples, "harness_swarms_completed_total") == len(by_type("swarm.completed"))
        assert total(samples, "harness_artifacts_written_total") == len(by_type("artifact.written"))
        assert total(samples, "harness_selections_total") == sum(1 for e in runs.values() if e.get("selection"))
        assert total(samples, "harness_policy_decisions_total") == sum(1 for e in by_type("tool.started") if e.get("rule"))
        # nothing of a golden transcript is outside a declared set
        assert value(samples, "harness_metrics_overflow_total") == 0, name
        assert not [key for key in samples if ("other" in dict(key[1]).values())], name

        if name == "turn-single":
            assert value(samples, "harness_approvals_total", outcome="allow") == 1
            assert value(samples, "harness_tool_calls_total", tool="mcp", decision="ask", status="ok") == 1
            assert value(samples, "harness_taint_entered_total") == len(by_type("taint.changed")[0]["taint"])
            assert total(samples, "harness_model_ttft_seconds_count") == 0  # a version 1 stream has no timing
        if name == "turn-orchestrator":
            assert value(samples, "harness_tool_calls_total", tool="delegate", decision="run", status="ok") == 2
            assert total(samples, "harness_runs_completed_total") == 3
        if name == "turn-swarm":
            assert value(samples, "harness_turns_completed_total", mode="swarm", status="completed") == 1
            assert value(samples, "harness_model_failovers_total", from_model="coder-fast", to_model="coder",
                         reason="not_answering") == 1  # fmt: skip
            assert value(samples, "harness_notices_total", code="model_down") == 1
            assert value(samples, "harness_swarms_completed_total", pattern="panel", status="completed") == 1
            assert value(samples, "harness_swarm_runs_total", pattern="panel") == 3
            assert value(samples, "harness_artifacts_written_total", kind="markdown", role="root") == 1
            assert value(samples, "harness_artifact_bytes_total") == 103
            assert value(samples, "harness_artifact_urls_defanged_total") == 0
            assert value(samples, "harness_tool_calls_total", tool="swarm", decision="run", status="ok") == 1
            assert value(samples, "harness_tool_calls_total", tool="file_read", decision="run", status="ok") == 1
            assert value(samples, "harness_tool_calls_total", tool="artifact_write", decision="run", status="ok") == 1
            assert value(samples, "harness_tool_exec_seconds_sum", tool="swarm") == 4.12
            assert value(samples, "harness_policy_decisions_total", rule="none", decision="run") == 3
            assert value(samples, "harness_selections_total", task_type="none", reason="user_choice") == 1
            assert value(samples, "harness_selections_total", task_type="review", reason="first_choice") == 3
            assert value(samples, "harness_runs_completed_total", role="worker", model="coder", status="completed") == 3
            # the class came in with the attached file: `taint.changed` follows `files.attached` (8.3)
            assert value(samples, "harness_taint_entered_total") == 1
            assert value(samples, "harness_model_retries_total", model="coder") == 0  # its two waits are for a slot
            timed = [e for e in by_type("message.completed") if e.get("timing")]
            assert total(samples, "harness_model_call_seconds_count") == len(timed) == 6
            assert total(samples, "harness_model_completion_tokens_per_second_count") == sum(
                1 for e in timed if e["timing"].get("completion_tps") is not None)  # fmt: skip


def test_events_the_transcripts_lack_are_counted_too(kit):
    m = registry()

    def emit(event):
        m.on_event({**event, "turn_id": "t_00000000000000ab"}, None)

    emit({"type": "turn.started", "mode": "orchestrator", "model": "coder", "limits": {}})
    emit({"type": "run.started", "run_id": "r1", "parent_run_id": None, "role": "root", "model": "coder-fast",
          "task_type": None, "goal": None, "delegate_call_id": None})  # fmt: skip
    emit({"type": "run.waiting", "run_id": "r1", "waiting_for": "retry", "model": None, "position": 1, "wait_ms": 500})
    emit({"type": "run.waiting", "run_id": "r1", "waiting_for": "model_slot", "model": "coder-fast", "position": 1,
          "wait_ms": None})  # fmt: skip
    emit({"type": "run.waiting", "run_id": "r1", "waiting_for": "hold", "model": "coder-fast", "position": 0,
          "wait_ms": 300_000})  # fmt: skip  (an admin's hold is no retry)
    emit({"type": "limit.hit", "scope": "run", "run_id": "r1", "limit": "steps", "value": 12, "max": 12})
    emit({"type": "approval.resolved", "approval_id": "a1", "run_id": "r1", "tool_call_id": "k1", "decision": "deny",
          "by": "timeout"})  # fmt: skip
    emit({"type": "approval.resolved", "approval_id": "a2", "run_id": "r1", "tool_call_id": "k2", "decision": "deny",
          "by": "alice"})  # fmt: skip
    emit({"type": "tool.started", "run_id": "r1", "tool_call_id": "k3", "call_id": "c", "name": "web_fetch",
          "server": None, "arguments": "{}", "decision": "deny", "rule": "tainted", "step": 1})  # fmt: skip
    emit({"type": "tool.completed", "run_id": "r1", "tool_call_id": "k3", "status": "denied", "preview": "",
          "result_chars": 0, "truncated": False, "data_class": None, "duration_ms": 4, "error": None,
          "child_run_id": None})  # fmt: skip
    emit({"type": "run.completed", "run_id": "r1", "status": "limit", "reason": None, "steps": 12, "usage": {},
          "cost_usd": None, "model_answered": None, "fallback": False})  # fmt: skip
    samples = kit.parse(m.render())
    assert value(samples, "harness_model_retries_total", model="coder-fast") == 1  # the run's model when the event names none
    assert value(samples, "harness_limit_hits_total", limit="steps", scope="run") == 1
    assert value(samples, "harness_approvals_total", outcome="timeout") == 1
    assert value(samples, "harness_approvals_total", outcome="deny") == 1
    assert value(samples, "harness_policy_decisions_total", rule="tainted", decision="deny") == 1
    assert value(samples, "harness_tool_calls_total", tool="web_fetch", decision="deny", status="denied") == 1
    assert total(samples, "harness_tool_exec_seconds_count") == 0  # a denied call did not run
    assert value(samples, "harness_runs_completed_total", role="root", model="coder-fast", status="limit") == 1
    assert "alice" not in m.render()


def test_on_event_never_raises_and_counts_what_it_swallowed(kit):
    m = registry()
    for broken in (None, [], "turn.started", {"type": "run.started"}, {"type": "tool.started", "turn_id": 7},
                   {"type": "swarm.started"}, {"type": "message.completed", "role": "assistant", "usage": "x",
                                               "timing": {"ttft_ms": "soon", "completion_tps": float("nan")}}):  # fmt: skip
        m.on_event(broken, None)
    m.inc("no_such_metric")
    m.inc("turn_duration_seconds", 1.0)  # a histogram is not a counter
    m.inc("upload_bytes_total", -5)
    m.inc("upload_bytes_total", float("inf"))
    m.observe("turns_completed_total", 1.0)
    m.observe("model_call_seconds", "fast", model="coder")
    m.set("uploads_total", 3)
    samples = kit.parse(m.render())
    assert value(samples, "harness_metrics_errors_total") >= 10
    assert value(samples, "harness_upload_bytes_total") == 0
    # deltas are not counted one by one, and the registry forgets a turn when it ends
    before = m.render()
    m.on_event({"type": "text.delta", "turn_id": "t", "run_id": "r", "message_id": "m", "text": "word"}, None)
    m.on_event({"type": "reasoning.delta", "turn_id": "t", "run_id": "r", "message_id": "m", "text": "word"}, None)
    assert m.render() == before
    for i in range(500):
        m.on_event({"type": "turn.started", "turn_id": f"t{i}", "mode": "single", "model": "coder", "limits": {}}, None)
    assert len(m._turns) <= 64
    m.on_event({"type": "turn.completed", "turn_id": "t499", "status": "completed", "duration_ms": 10}, None)
    assert "t499" not in m._turns


def test_exposition_holds_no_canary(kit):
    """A marker in the prompt, the user id, a file name, file content, a goal and a tool result, and in
    every other text of a turn: none is in the exposition, fed directly or through the app."""
    script, markers = kit.marked(kit.transcript("turn-swarm"))
    m = registry()

    class State:
        mode = "swarm"
        user_id = "CANARYUSER-alice"
        conversation_id = "CANARYCONVERSATION"
        trace_id = "CANARYTRACE"

    for event in script:
        m.on_event({**event, "seq": 1, "ts": kit.T0, "turn_id": "t_CANARYTURN"}, State())
    text = m.render()
    kit.parse(text)
    for marker in markers + ["CANARY", "attacker"]:
        assert marker not in text, marker
    for event in script:  # and no id of the turn
        for key in ("run_id", "tool_call_id", "message_id", "swarm_id", "file_id", "approval_id"):
            if isinstance(event.get(key), str):
                assert event[key] not in text

    h = kit.harness()
    user = "canary-user-7f3a"
    script, markers = kit.marked_script("turn-swarm")
    cid = h.conversation(user)
    tid, events = h.run(cid, script, user, text=markers[0],
                        swarm={"pattern": "map", "roles": ["review"], "items": ["CANARYITEM one", "CANARYITEM two"]})  # fmt: skip
    r = h.scrape()
    assert r.status_code == 200
    samples = kit.parse(r.text)
    assert value(samples, "harness_turns_completed_total", mode="swarm", status="completed") == 1
    assert value(samples, "harness_turns_started_total", mode="swarm") == 1
    trace_id = h.get(f"/api/v1/turns/{tid}", user).json()["trace_id"]
    assert contracts.TRACE_ID_RE.match(trace_id)
    for marker in markers + ["CANARY", user, cid, tid, trace_id, kit.EDGE_SECRET, kit.METRICS_TOKEN]:
        assert marker not in r.text, marker
    for event in events:
        for key in ("run_id", "tool_call_id", "message_id", "swarm_id", "file_id"):
            if isinstance(event.get(key), str):
                assert event[key] not in r.text


def test_a_class_that_enters_through_an_attachment_is_counted(kit):
    """9.13: once per class new to the turn. `turn.started.taint` already holds the attachments' classes
    (8.3), so the registry starts from the conversation's own taint, which the hub's state holds."""
    from types import SimpleNamespace

    from web_harness import contracts
    from web_harness.metrics import Metrics

    def entered(events, own):
        m = Metrics(version=contracts.VERSION, models=["coder"], task_types=[])
        state = None if own is None else SimpleNamespace(mode="single", taint=list(own))
        for event in events:
            m.on_event({**event, "turn_id": "t_00000000000000aa"}, state)
            if state is not None and event["type"] == "taint.changed":  # as the hub tracks it
                state.taint = sorted(set(state.taint) | set(event["taint"]))
        samples = kit.parse(m.render())
        assert value(samples, "harness_metrics_errors_total") == 0
        return value(samples, "harness_taint_entered_total")

    started = lambda taint: {"type": "turn.started", "mode": "single", "model": "coder", "limits": {}, "taint": taint}  # noqa: E731
    attached = lambda *classes: {"type": "files.attached", "run_id": "r_1", "files": [  # noqa: E731
        {"file_id": "f_00000000000000a1", "name": "notes.txt", "version": 1, "chars": 9, "lines": 1,
         "classes": list(classes), "inline": "full"}]}  # fmt: skip
    changed = lambda *taint: {"type": "taint.changed", "taint": sorted(taint)}  # noqa: E731
    step = {"type": "step.started", "run_id": "r_1", "step": 1}

    for own in ([], None):  # with the hub's state, and from the events alone
        # a fresh conversation, an upload of class external, then a tool that reads internal data: two classes
        events = [started(["external"]), attached("external"), changed("external"), step, changed("external", "internal")]
        assert entered(events, own) == 2
        # a turn whose runs only read the attached file: the one class of the file
        assert entered([started(["external"]), attached("external"), changed("external"), step], own) == 1
    for own in (["external"], None):
        # the conversation held the class already: the attachment grew nothing, and the engine says nothing
        assert entered([started(["external"]), attached("external"), step], own) == 0
        assert entered([started(["external"]), attached("external"), step, changed("external", "hostile")], own) == 1
        # no attachment: what the conversation brought is not new to the turn
        assert entered([started(["external"]), step, changed("external", "internal")], own) == 1
    # one class of the file is new and one is the conversation's: exact with the hub's state
    events = [started(["confidential", "external"]), attached("confidential", "external"), changed("confidential", "external")]
    assert entered(events, ["external"]) == 1
