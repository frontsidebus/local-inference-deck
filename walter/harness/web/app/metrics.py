"""The metrics registry of the web harness (section 9.13): counters, gauges and fixed-bucket histograms
in plain dicts, rendered as Prometheus text exposition 0.0.4. Standard library only.

The label rule. Whatever Prometheus holds, every user's model can read, and so can a frontier provider:
a label is public. Every metric declares its label names and, per label, the closed set of values it
may take. `inc`, `observe` and `set` replace any other value by `other`, here and not at the call sites,
and count the replacement in `harness_metrics_overflow_total`. No metric has `data_class` as a label, no
label ever holds an id, a name a user or a model chose, a URL or an error text, and the product of a
metric's label sets stays under METRIC_SERIES_MAX (histogram buckets not counted).

The registry is fed by `on_event`, which the hub calls with every wire event after the store write, by
the direct calls of the core (`inc`), and at scrape time by the sources given to `gauges`. Nothing here
raises into a turn: an exception in `on_event` is counted and swallowed.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any, Callable, Sequence

from .contracts import (
    DECISIONS,
    ENGINE_TOOLS,
    ERROR_CODES,
    FAILOVER_REASONS,
    FILE_KINDS,
    LIMIT_NAMES,
    MODEL_STATES,
    NOTICE_CODES,
    RULES,
    RUN_STATUSES,
    SELECT_REASONS,
    SWARM_PATTERNS,
    SWARM_STATUSES,
    TOOL_STATUSES,
    TURN_MODES,
    TURN_STATUSES,
    USAGE_KEYS,
    limit,
)

log = logging.getLogger("web_harness.metrics")

PREFIX = "harness_"
OTHER = "other"
NO_TASK = "none"  # the task type of a run that has none (the root run)
MCP_TOOL = "mcp"  # every tool that has a server
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
SECONDS_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 900)
TPS_BUCKETS = (1, 2, 5, 10, 20, 40, 80, 160, 320)
TURNS_TRACKED_MAX = 64  # turns whose runs, tool calls and swarms are remembered between two of their events
COUNTER, GAUGE, HISTOGRAM = "counter", "gauge", "histogram"
# the label sets that depend on the deployment; when a metric would pass the series bound they are cut
DYNAMIC_SETS = ("model", "task_type")
# a label that would say what a user's data is, never what the system did: no metric may declare it
FORBIDDEN_LABELS = ("data_class", "class", "classes", "taint")

ROLES = ("root", "worker")
SCOPES = ("run", "turn")
TOKEN_KINDS = tuple(key.removesuffix("_tokens") for key in USAGE_KEYS)  # prompt, completion, cached, reasoning
APPROVAL_OUTCOMES = ("allow", "deny", "timeout")
WEB_TOOLS = ("web_search", "web_fetch")

# metric -> (type, help, ((label, set), ...)). The set names are the keys of `_sets`.
METRICS: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = {
    "build_info": (GAUGE, "The version of the running harness.", (("version", "version"),)),
    "turns_running": (GAUGE, "Turns that are running.", ()),
    "runs_running": (GAUGE, "Runs that are running.", (("role", "role"),)),
    "hub_turns_in_memory": (GAUGE, "Turns whose events are still held in memory.", ()),
    "sse_clients": (GAUGE, "Open event streams.", ()),
    "turns_started_total": (COUNTER, "Turns started.", (("mode", "mode"),)),
    "turn_refusals_total": (COUNTER, "Turns refused at the start.", (("code", "error_code"),)),
    "turns_completed_total": (COUNTER, "Turns ended.", (("mode", "mode"), ("status", "turn_status"))),
    "turn_duration_seconds": (HISTOGRAM, "Duration of a turn.", (("mode", "mode"),)),
    "runs_completed_total": (COUNTER, "Runs ended.", (("role", "role"), ("model", "model"), ("status", "run_status"))),
    "selections_total": (COUNTER, "Model selections.", (("task_type", "task_type"), ("reason", "select_reason"))),
    "model_calls_total": (COUNTER, "Gateway calls that were answered.", (("model", "model"),)),
    "model_ttft_seconds": (HISTOGRAM, "Time to the first chunk of a gateway call.", (("model", "model"),)),
    "model_call_seconds": (HISTOGRAM, "Duration of a gateway call.", (("model", "model"),)),
    "model_queue_wait_seconds": (HISTOGRAM, "Wait of a gateway call for its slot.", (("model", "model"),)),
    "model_completion_tokens_per_second": (HISTOGRAM, "Generation speed of a gateway call.", (("model", "model"),)),
    "tokens_total": (COUNTER, "Tokens of answered gateway calls.", (("model", "model"), ("kind", "token_kind"))),
    "cost_usd_total": (COUNTER, "Estimated cost of answered gateway calls.", (("model", "model"),)),
    "model_retries_total": (COUNTER, "Retries of a gateway call.", (("model", "model"),)),
    "model_failovers_total": (COUNTER, "Runs that moved to another model.",
                              (("from_model", "model"), ("to_model", "model"), ("reason", "failover_reason"))),
    "model_up": (GAUGE, "1 while a model's breaker is closed.", (("model", "model"),)),
    "model_held": (GAUGE, "1 while an admin holds a model.", (("model", "model"),)),
    "model_slots_in_use": (GAUGE, "Calls in flight per model.", (("model", "model"),)),
    "model_queue_depth": (GAUGE, "Calls waiting for a slot per model.", (("model", "model"),)),
    "model_runs": (GAUGE, "Runs at work per model.", (("model", "model"),)),
    "gateway_in_flight": (GAUGE, "Gateway calls in flight.", ()),
    "gateway_unreachable": (GAUGE, "1 while the gateway cannot be reached.", ()),
    "model_breaker_transitions_total": (COUNTER, "Changes of a model's breaker state.",
                                        (("model", "model"), ("to", "model_state"))),
    "tool_calls_total": (COUNTER, "Tool calls ended.",
                         (("tool", "tool"), ("decision", "decision"), ("status", "tool_status"))),
    "tool_exec_seconds": (HISTOGRAM, "Execution time of a tool call.", (("tool", "tool"),)),
    "policy_decisions_total": (COUNTER, "Policy decisions on tool calls.", (("rule", "rule"), ("decision", "decision"))),
    "approvals_total": (COUNTER, "Approval requests resolved.", (("outcome", "approval_outcome"),)),
    "limit_hits_total": (COUNTER, "Limits hit.", (("limit", "limit"), ("scope", "scope"))),
    "notices_total": (COUNTER, "Notices shown.", (("code", "notice_code"),)),
    "taint_entered_total": (COUNTER, "Data classes that entered a turn.", ()),
    "swarms_completed_total": (COUNTER, "Swarms ended.", (("pattern", "pattern"), ("status", "swarm_status"))),
    "swarm_runs_total": (COUNTER, "Runs started by swarms.", (("pattern", "pattern"),)),
    "uploads_total": (COUNTER, "Uploads, by outcome.", (("outcome", "upload_outcome"),)),
    "upload_bytes_total": (COUNTER, "Bytes of accepted uploads.", ()),
    "artifacts_written_total": (COUNTER, "Artifact versions written.", (("kind", "file_kind"), ("role", "role"))),
    "artifact_bytes_total": (COUNTER, "Bytes of artifact versions written.", ()),
    "artifact_urls_defanged_total": (COUNTER, "URLs made inert in artifacts.", ()),
    "journal_rows_dropped_total": (COUNTER, "Events the journal left out at its row cap.", ()),
    "metrics_overflow_total": (COUNTER, "Label values replaced by other.", ()),
    "metrics_errors_total": (COUNTER, "Exceptions swallowed by the metrics registry.", ()),
}  # fmt: skip
BUCKETS = {"model_completion_tokens_per_second": TPS_BUCKETS}
# what a source given to `gauges` may set: the gauges, and the one counter the breaker counts itself
SCRAPED = tuple(name for name, spec in METRICS.items() if spec[0] == GAUGE) + ("model_breaker_transitions_total",)


def _sets(version: str, models: Sequence[str], task_types: Sequence[str]) -> dict[str, tuple[str, ...]]:
    return {
        "version": (version,),
        "mode": TURN_MODES,
        "role": ROLES,
        "turn_status": TURN_STATUSES,
        "run_status": RUN_STATUSES,
        "tool_status": TOOL_STATUSES,
        "swarm_status": SWARM_STATUSES,
        "decision": DECISIONS,
        "rule": RULES,
        "limit": LIMIT_NAMES,
        "scope": SCOPES,
        "error_code": tuple(ERROR_CODES),
        "notice_code": NOTICE_CODES,
        "pattern": SWARM_PATTERNS,
        "file_kind": FILE_KINDS,
        "token_kind": TOKEN_KINDS,
        "select_reason": SELECT_REASONS,
        "failover_reason": FAILOVER_REASONS,
        "approval_outcome": APPROVAL_OUTCOMES,
        "upload_outcome": ("ok", *ERROR_CODES),
        "model": tuple(dict.fromkeys(m for m in models if isinstance(m, str) and m and m != OTHER)),
        "model_state": MODEL_STATES,
        "task_type": (*dict.fromkeys(t for t in task_types if isinstance(t, str) and t and t != OTHER), NO_TASK),
        "tool": (*ENGINE_TOOLS, *WEB_TOOLS, MCP_TOOL),
    }  # fmt: skip


def _number(value: Any) -> float | None:
    """A finite number, or None for anything else (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _format(value: float) -> str:
    if value == math.floor(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _series(name: str, labels: Sequence[tuple[str, str]], value: float) -> str:
    if not labels:
        return f"{name} {_format(value)}"
    inner = ",".join(f'{label}="{_escape(text)}"' for label, text in labels)
    return f"{name}{{{inner}}} {_format(value)}"


def _class_set(value: Any) -> set[str]:
    return {c for c in value if isinstance(c, str)} if isinstance(value, (list, tuple, set, frozenset)) else set()


class _TurnMemory:
    """What the registry must remember between two events of one turn. Ids are keys here and nowhere else."""

    def __init__(self) -> None:
        self.mode: Any = None
        self.runs: dict[str, list] = {}  # run_id -> [role, model]
        self.tools: dict[str, tuple[Any, Any]] = {}  # tool_call_id -> (tool, decision)
        self.swarms: dict[str, Any] = {}  # swarm_id -> pattern
        self.taint: set[str] = set()  # the classes the turn is known to hold: nothing in it is counted again
        self.exact = False  # was `taint` seeded with the conversation's own taint (the hub's state)
        self.attached: set[str] | None = None  # set by files.attached, until the next event


class Metrics:
    def __init__(self, *, version: str, models: Sequence[str], task_types: Sequence[str]):
        self._lock = threading.Lock()
        self._max = int(limit("METRIC_SERIES_MAX"))
        sets = _sets(str(version), list(models), list(task_types))
        self._labels: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {}
        for name, (_, _, labels) in METRICS.items():
            if any(label in FORBIDDEN_LABELS for label, _ in labels):
                raise ValueError(f"{name}: a metric never has a data class as a label")
            self._labels[name] = self._bounded(name, [(label, key, sets[key]) for label, key in labels])
        self._values: dict[str, dict[tuple[str, ...], float]] = {
            name: {} for name, spec in METRICS.items() if spec[0] != HISTOGRAM
        }
        # histogram: labels -> [count per bucket (not cumulative), ..., the count over the last bucket, the sum]
        self._histograms: dict[str, dict[tuple[str, ...], list[float]]] = {
            name: {} for name, spec in METRICS.items() if spec[0] == HISTOGRAM
        }
        self._sources: list[Callable[[], dict[str, list[tuple[dict, float]]]]] = []
        self._turns: dict[str, _TurnMemory] = {}
        self._values["build_info"][(str(version),)] = 1.0

    def _bounded(self, metric: str, labels: list[tuple[str, str, tuple[str, ...]]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The label sets of one metric, cut until their product (each set with `other`) fits the series
        bound. Only a set that depends on the deployment is cut: the last ids of a long model list count
        as `other` for this metric."""
        sizes = [list(values) for _, _, values in labels]
        cut = 0

        def product() -> int:
            return math.prod(len(values) + 1 for values in sizes)

        while product() > self._max:
            dynamic = [i for i, (_, key, _) in enumerate(labels) if key in DYNAMIC_SETS and sizes[i]]
            if not dynamic:
                raise ValueError(f"{metric}: the declared label sets pass the series bound")
            sizes[max(dynamic, key=lambda i: len(sizes[i]))].pop()
            cut += 1
        if cut:
            log.warning("metric %s: %d label value(s) count as other to stay under the series bound", metric, cut)
        return tuple((label, tuple(values)) for (label, _, _), values in zip(labels, sizes))

    # --- what is declared (for the tests of the label rule) --------------------------------------------
    def declared(self) -> dict[str, dict[str, tuple[str, ...]]]:
        """metric -> label -> the closed set of values (without `other`)."""
        return {name: dict(labels) for name, labels in self._labels.items()}

    def series_max(self, name: str) -> int:
        """The most label combinations a metric can ever have: the product of its sets, `other` included."""
        return math.prod(len(values) + 1 for _, values in self._labels[name])

    # --- writing ---------------------------------------------------------------------------------------
    def _key(self, name: str, labels: dict) -> tuple[str, ...]:
        """The label values in declared order, each one of its closed set or `other`. Called under the lock."""
        out = []
        replaced = 0
        for label, allowed in self._labels[name]:
            value = labels.get(label)
            if isinstance(value, str) and value in allowed:
                out.append(value)
            else:
                out.append(OTHER)
                replaced += 1
        replaced += sum(1 for label in labels if not any(label == known for known, _ in self._labels[name]))
        if replaced and name != "metrics_overflow_total":
            overflow = self._values["metrics_overflow_total"]
            overflow[()] = overflow.get((), 0.0) + replaced
        return tuple(out)

    def _failed(self) -> None:
        errors = self._values["metrics_errors_total"]
        errors[()] = errors.get((), 0.0) + 1

    def inc(self, name: str, value: float = 1, **labels: str) -> None:
        """Add to a counter. An unknown name, a histogram or a value that is no number >= 0 is counted
        as an error and changes nothing else; this never raises."""
        amount = _number(value)
        with self._lock:
            if METRICS.get(name, ("",))[0] != COUNTER or amount is None or amount < 0:
                self._failed()
                return
            key = self._key(name, labels)
            series = self._values[name]
            series[key] = series.get(key, 0.0) + amount

    def set(self, name: str, value: float, **labels: str) -> None:
        """Set a gauge."""
        amount = _number(value)
        with self._lock:
            if METRICS.get(name, ("",))[0] != GAUGE or amount is None:
                self._failed()
                return
            self._values[name][self._key(name, labels)] = amount

    def observe(self, name: str, seconds: float, **labels: str) -> None:
        """Add one observation to a histogram (seconds; tokens per second for the one speed histogram)."""
        amount = _number(seconds)
        with self._lock:
            if METRICS.get(name, ("",))[0] != HISTOGRAM or amount is None or amount < 0:
                self._failed()
                return
            buckets = BUCKETS.get(name, SECONDS_BUCKETS)
            series = self._histograms[name]
            key = self._key(name, labels)
            cells = series.get(key)
            if cells is None:
                cells = series[key] = [0.0] * (len(buckets) + 2)
            index = next((i for i, bound in enumerate(buckets) if amount <= bound), len(buckets))
            cells[index] += 1
            cells[-1] += amount

    def gauges(self, source: Callable[[], dict[str, list[tuple[dict, float]]]]) -> None:
        """Register a source that is read at scrape time: metric -> [(labels, value)]. Its label values go
        through the same closed sets; a name that is not a scraped metric is left out."""
        self._sources.append(source)

    # --- the hub's observer ----------------------------------------------------------------------------
    def on_event(self, event: dict, state) -> None:
        """Count one wire event. Deltas are not counted. Never raises."""
        try:
            self._on_event(event, state)
        except Exception as exc:  # noqa: BLE001 - instrumentation never fails a turn
            with self._lock:
                self._failed()
            log.error("counting an event raised %s", type(exc).__name__)

    def _memory(self, turn_id: str) -> _TurnMemory:
        memory = self._turns.get(turn_id)
        if memory is None:
            while len(self._turns) >= TURNS_TRACKED_MAX:
                del self._turns[next(iter(self._turns))]
            memory = self._turns[turn_id] = _TurnMemory()
        return memory

    def _ms(self, name: str, value: Any, **labels: Any) -> None:
        amount = _number(value)
        if amount is not None and amount >= 0:
            self.observe(name, amount / 1000.0, **labels)

    def _on_event(self, e: dict, state) -> None:
        kind = e.get("type")
        turn_id = e.get("turn_id") if isinstance(e.get("turn_id"), str) else ""
        if kind == "turn.started":
            self._turns.pop(turn_id, None)
            memory = self._memory(turn_id)
            memory.mode = getattr(state, "mode", None) or e.get("mode")
            # What the turn holds before anything enters it is the conversation's taint. `turn.started.taint`
            # is that joined with the classes of the attachments (8.3), and a class that comes in with an
            # upload is new to the turn: the engine says so with the `taint.changed` after `files.attached`.
            # The hub's state still holds the conversation's own taint at its first event.
            start = _class_set(e.get("taint"))
            own = getattr(state, "taint", None)
            memory.exact = isinstance(own, (list, tuple, set, frozenset))
            memory.taint = _class_set(own) if memory.exact else start
            return
        memory = self._memory(turn_id)
        if memory.attached is not None:
            # Without the hub's state the events alone say it: `taint.changed` follows `files.attached` at
            # once when, and only when, the attachments grew the set. Any other event: they added nothing.
            if kind != "taint.changed":
                memory.taint |= memory.attached
            memory.attached = None
        if kind == "files.attached" and not memory.exact:
            files = e.get("files") if isinstance(e.get("files"), list) else []
            memory.attached = set().union(*(_class_set(f.get("classes")) for f in files if isinstance(f, dict))) & memory.taint
            memory.taint -= memory.attached
        run = memory.runs.get(e.get("run_id") or "") or [None, None]
        if kind == "run.started":
            memory.runs[e["run_id"]] = [e.get("role"), e.get("model")]
            selection = e.get("selection")
            if isinstance(selection, dict):
                task = e.get("task_type")
                self.inc("selections_total", task_type=NO_TASK if task is None else task, reason=selection.get("reason"))
        elif kind == "model.failover":
            self.inc("model_failovers_total", from_model=e.get("from"), to_model=e.get("to"), reason=e.get("reason"))
            if e.get("run_id") in memory.runs:
                memory.runs[e["run_id"]][1] = e.get("to")
        elif kind == "run.waiting":
            if e.get("waiting_for") == "retry":
                self.inc("model_retries_total", model=e.get("model") or run[1])
        elif kind == "message.completed":
            if e.get("role") != "assistant" or e.get("synthetic"):
                return
            model = e.get("model") or run[1]
            self.inc("model_calls_total", model=model)
            usage = e.get("usage") if isinstance(e.get("usage"), dict) else {}
            for key, token_kind in zip(USAGE_KEYS, TOKEN_KINDS):
                count = _number(usage.get(key))
                if count is not None and count > 0:
                    self.inc("tokens_total", count, model=model, kind=token_kind)
            cost = _number(e.get("cost_usd"))
            if cost is not None and cost > 0:
                self.inc("cost_usd_total", cost, model=model)
            timing = e.get("timing")
            if isinstance(timing, dict):
                self._ms("model_ttft_seconds", timing.get("ttft_ms"), model=model)
                self._ms("model_call_seconds", timing.get("duration_ms"), model=model)
                self._ms("model_queue_wait_seconds", timing.get("queue_ms"), model=model)
                speed = _number(timing.get("completion_tps"))
                if speed is not None and speed >= 0:
                    self.observe("model_completion_tokens_per_second", speed, model=model)
        elif kind == "tool.started":
            tool = MCP_TOOL if e.get("server") else e.get("name")
            memory.tools[e["tool_call_id"]] = (tool, e.get("decision"))
            if e.get("rule") is not None:
                self.inc("policy_decisions_total", rule=e.get("rule"), decision=e.get("decision"))
        elif kind == "tool.completed":
            tool, decision = memory.tools.pop(e.get("tool_call_id") or "", (None, None))
            status = e.get("status")
            self.inc("tool_calls_total", tool=tool, decision=decision, status=status)
            if status in ("ok", "error", "timeout"):  # the call ran
                timing = e.get("timing")
                spent = timing.get("exec_ms") if isinstance(timing, dict) else e.get("duration_ms")
                self._ms("tool_exec_seconds", spent, tool=tool)
        elif kind == "approval.resolved":
            self.inc("approvals_total", outcome="timeout" if e.get("by") == "timeout" else e.get("decision"))
        elif kind == "limit.hit":
            self.inc("limit_hits_total", limit=e.get("limit"), scope=e.get("scope"))
        elif kind == "notice":
            self.inc("notices_total", code=e.get("code"))
        elif kind == "taint.changed":
            new = _class_set(e.get("taint")) - memory.taint
            memory.taint |= new
            if new:
                self.inc("taint_entered_total", len(new))
        elif kind == "swarm.started":
            memory.swarms[e["swarm_id"]] = e.get("pattern")
        elif kind == "swarm.completed":
            pattern = memory.swarms.pop(e.get("swarm_id") or "", None)
            self.inc("swarms_completed_total", pattern=pattern, status=e.get("status"))
            runs = _number(e.get("runs"))
            if runs is not None and runs > 0:
                self.inc("swarm_runs_total", runs, pattern=pattern)
        elif kind == "artifact.written":
            self.inc("artifacts_written_total", kind=e.get("kind"), role=run[0])
            size = _number(e.get("bytes"))
            if size is not None and size > 0:
                self.inc("artifact_bytes_total", size)
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            defanged = _number(meta.get("defanged"))
            if defanged is not None and defanged > 0:
                self.inc("artifact_urls_defanged_total", defanged)
        elif kind == "run.completed":
            role, model = memory.runs.pop(e.get("run_id") or "", (None, None))
            self.inc("runs_completed_total", role=role, model=e.get("model_answered") or model, status=e.get("status"))
        elif kind == "turn.completed":
            mode = memory.mode or getattr(state, "mode", None)
            self._turns.pop(turn_id, None)
            self.inc("turns_completed_total", mode=mode, status=e.get("status"))
            self._ms("turn_duration_seconds", e.get("duration_ms"), mode=mode)

    # --- reading ---------------------------------------------------------------------------------------
    def _scrape(self) -> dict[str, dict[tuple[str, ...], float]]:
        """What the sources say now. A source that raises is counted and left out."""
        out: dict[str, dict[tuple[str, ...], float]] = {}
        for source in self._sources:
            try:
                read = source()
                items = list(read.items())
            except Exception as exc:  # noqa: BLE001 - a scrape never fails on one source
                with self._lock:
                    self._failed()
                log.error("a gauge source raised %s", type(exc).__name__)
                continue
            with self._lock:
                for name, entries in items:
                    if name not in SCRAPED:
                        continue
                    series = out.setdefault(name, {})
                    for entry in entries or ():
                        try:
                            labels, value = entry
                            amount = _number(value)
                            if not isinstance(labels, dict) or amount is None:
                                raise ValueError
                        except (TypeError, ValueError):
                            self._failed()
                            continue
                        series[self._key(name, labels)] = amount
        return out

    def render(self) -> str:
        """The text exposition: every declared metric with its HELP and TYPE line, then its series."""
        scraped = self._scrape()
        lines: list[str] = []
        with self._lock:
            for name, (kind, text, _) in METRICS.items():
                full = PREFIX + name
                names = [label for label, _ in self._labels[name]]
                lines.append(f"# HELP {full} {text}")
                lines.append(f"# TYPE {full} {kind}")
                if kind == HISTOGRAM:
                    buckets = BUCKETS.get(name, SECONDS_BUCKETS)
                    for key in sorted(self._histograms[name]):
                        cells = self._histograms[name][key]
                        labels = list(zip(names, key))
                        seen = 0.0
                        for bound, count in zip(buckets, cells):
                            seen += count
                            lines.append(_series(full + "_bucket", [*labels, ("le", _format(float(bound)))], seen))
                        seen += cells[len(buckets)]
                        lines.append(_series(full + "_bucket", [*labels, ("le", "+Inf")], seen))
                        lines.append(_series(full + "_sum", labels, cells[-1]))
                        lines.append(_series(full + "_count", labels, seen))
                    continue
                series = {**self._values[name], **scraped.get(name, {})}
                if not series and not names and kind == COUNTER:
                    series = {(): 0.0}
                for key in sorted(series):
                    lines.append(_series(full, list(zip(names, key)), series[key]))
        return "\n".join(lines) + "\n"
