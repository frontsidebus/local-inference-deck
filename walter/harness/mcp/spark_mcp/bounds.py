"""Bounds of the first-party MCP servers: every cap as a named constant, the keys that never leave,
argument validation, and the helpers that cut a result to its budget without cutting JSON in half.

Standard library only. The values are those of ARCHITECTURE.md, sections 12.1 to 12.3.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Callable, Iterable

# --- wire (12.1) ---------------------------------------------------------------------------------------
PROTOCOL_VERSION = "2026-07-28"
BODY_MAX_BYTES = 64 * 1024
RESULT_MAX_CHARS = 30_000
TOOLS_TTL_MS = 300_000
ERROR_TEXT_CHARS = 300  # a tool error is one line, at most this long

# --- time ----------------------------------------------------------------------------------------------
TIME_MAX = 4_102_444_800  # Unix seconds; the console's own ceiling

# --- traces (12.2) -------------------------------------------------------------------------------------
LLM_CALLS = "spark-llm-calls"
AGENT_EVENTS = "spark-agent-events"
INDEXES: tuple[str, ...] = (LLM_CALLS, AGENT_EVENTS)

CONSOLE_CONCURRENCY = 4
CONSOLE_TIMEOUT_S = 30.0
CONNECT_TIMEOUT_S = 5.0
CONSOLE_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

ALIAS_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")  # HARNESS_KEY_ALIAS, checked when the server starts
SESSION_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")  # the console's pattern for a key alias
DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")  # the console's pattern for call, event, session ids
SORT_RE = re.compile(r"^(?:desc|asc|[a-z_]{1,40}:(?:desc|asc))$")

CONSOLE_QUERY_MAX = 2_000  # what the console accepts; the wrapped query must fit
QUERY_MAX_CHARS = 1_900  # a content tool's own query, before it is wrapped
FILTER_VALUE_CHARS = 100
FILTERS_MAX = 15
FACET_FIELDS_MAX = 8
FACET_SIZE_MAX = 20
FACET_SIZE_DEFAULT = 8
META_LIMIT_MAX = 50
META_LIMIT_DEFAULT = 20
OFFSET_MAX = 10_000
SESSIONS_LIMIT_MAX = 50
SESSIONS_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 20
SEARCH_LIMIT_DEFAULT = 10
HIT_TEXT_CHARS = 400  # the console's clip of a text field in a result page
SESSION_EVENTS_MAX = 100
SESSION_TEXT_CHARS = 1_000
DOC_TEXT_CHARS = 20_000
DOC_TEXT_FLOOR = 250  # the smallest cut of a document's text fields when the budget forces a smaller one
META_VALUE_CHARS = 100
META_LIST_ITEMS = 50
RAW_FIELDS: frozenset[str] = frozenset({"request_json", "response_json"})

# Filter fields of the metadata tools, with the values that are constants of this repository.
FILTER_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    LLM_CALLS: {
        "status": ("success", "failure"),
        "key_kind": ("user", "harness", "orchestrator", "lab-sandbox"),
        "model_requested": ("coder", "coder-fast", "vision", "frontier/<name>"),
        "model_group": ("coder", "coder-fast", "vision"),
        "route_class": ("local", "frontier", "lab", "host", "other"),
        "provider": (),
        "frontier_fallback": ("true", "false"),
        "call_type": ("acompletion", "anthropic_messages", "aresponses"),
        "request_route": ("/v1/chat/completions", "/v1/messages", "/v1/responses"),
        "stream": ("true", "false"),
        "finish_reason": ("stop", "length", "tool_calls"),
        "error_code": ("400", "401", "429", "500", "503"),
        "error_class": ("RateLimitError", "Timeout", "BadRequestError", "APIConnectionError", "InternalServerError"),
        "tools": (),
        "tool_calls": (),
    },
    AGENT_EVENTS: {
        "event_kind": ("session", "tool", "llm", "delegation", "kanban", "other"),
        "event": ("on_session_start", "on_session_end", "on_session_finalize", "post_tool_call", "post_api_request",
                  "api_request_error", "subagent_start", "subagent_stop", "kanban_task_claimed",
                  "kanban_task_completed", "kanban_task_blocked"),
        "profile": ("default", "orchestrator"),
        "tool_name": ("terminal", "read_file", "write_file", "patch"),
        "status": ("ok", "error", "start", "end", "completed", "failed", "interrupted", "finalized", "blocked"),
        "error_type": (),
        "model": (),
        "platform": (),
        "child_role": (),
    },
}  # fmt: skip

# What a metadata result may carry: an allow-list. Nothing else of a document is ever copied.
OUTPUT_FIELDS: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("timestamp", *FILTER_FIELDS[LLM_CALLS], "frontier_fallback_from", "prompt_tokens", "completion_tokens",
                "cached_tokens", "reasoning_tokens", "cost_usd", "duration_ms", "ttft_ms", "tokens_per_s",
                "message_count"),
    AGENT_EVENTS: ("timestamp", *FILTER_FIELDS[AGENT_EVENTS], "duration_ms"),
}  # fmt: skip

SORTABLE: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("timestamp", "duration_ms", "cost_usd", "total_tokens", "prompt_tokens", "completion_tokens",
                "ttft_ms", "tokens_per_s"),
    AGENT_EVENTS: ("timestamp", "duration_ms"),
}  # fmt: skip

DEFAULT_FACETS: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("status", "model_requested", "model_group", "route_class", "key_kind", "finish_reason", "error_class",
                "frontier_fallback"),
    AGENT_EVENTS: ("event_kind", "event", "profile", "tool_name", "status", "error_type", "model", "platform"),
}  # fmt: skip

# Never in a metadata result, whatever the console returns: who made a call, session and task ids, where an
# agent ran, and every text field.
TRACE_DROP_KEYS: frozenset[str] = frozenset({
    "key_alias", "end_user", "user_agent", "console_alias", "alias", "aliases", "by_key",
    "session_id", "parent_session_id", "child_session_id", "task_id", "turn_id", "tool_call_id", "run_id",
    "event_id", "board", "assignee",
    "host", "cwd", "api_base", "call_id", "trace_id", "_id",
    "request_text", "response_text", "reasoning_text", "error_message", "request_json", "response_json",
    "tool_input", "tool_result", "summary", "goal", "reason",
})  # fmt: skip

# --- telemetry (12.3) ----------------------------------------------------------------------------------
PROM_CONCURRENCY = 2
PROM_QUERY_TIMEOUT = "10s"  # sent with every query
PROM_HTTP_TIMEOUT_S = 20.0
PROM_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

DROP_LABELS: frozenset[str] = frozenset({
    "api_key_alias", "hashed_api_key", "api_key", "end_user", "user", "user_id", "user_email", "team", "team_alias",
})  # fmt: skip
DROP_LABEL_RE = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(sorted(DROP_LABELS, key=len, reverse=True)) + r")(?![A-Za-z0-9_])")
# A quoted PromQL string follows Go's escaping, so a label can be named without being spelled
# ("api_key_\x61lias"). Only the numeric forms can produce a character of a label name.
PROMQL_NUMERIC_ESCAPE_RE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|([0-7]{3}))")
PROMQL_SIMPLE_ESCAPES: dict[str, str] = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
                                         "\\": "\\", "'": "'", '"': '"'}  # fmt: skip
PROMQL_DIGIT_ESCAPES: dict[str, tuple[int, int]] = {"x": (2, 16), "u": (4, 16), "U": (8, 16)}  # letter: digits, base

SNAPSHOT_SECTIONS: tuple[str, ...] = ("status", "alerts", "gateway", "gpus", "host", "hypervisor", "models", "services",
                                      "sources", "targets", "backup", "spark")  # fmt: skip
SNAPSHOT_DEFAULT: tuple[str, ...] = ("status", "alerts", "gpus", "models", "services")
# Parts of the snapshot that name gateway keys under a key that is not a label name.
SNAPSHOT_DROP_KEYS: frozenset[str] = frozenset({"keys_today"})

METRIC_PREFIX_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]{0,63}$")
CATALOGUE_MAX_NAMES = 500
PROMQL_MAX_CHARS = 1_000
QUERY_MAX_SERIES = 200
RANGE_MAX_SERIES = 50
RANGE_MAX_POINTS = 300
RANGE_MAX_S = 30 * 86_400
STEP_MAX_S = RANGE_MAX_S
LABEL_VALUE_CHARS = 200
TARGET_ERROR_CHARS = 300
ALERT_SUMMARY_CHARS = 200
RULE_EXPR_CHARS = 300
ALERTS_MAX = 100
RULES_MAX = 200
TARGETS_MAX = 200

# The table of 12.5, as data.
LOG_SOURCES: tuple[dict[str, Any], ...] = (
    {"system": "traces", "queryable_here": False, "through": "the traces server of this harness (tools traces_*)",
     "what": "Every gateway call and every shipped agent event for the retention period (default 90 days). "
             "Everyone: metadata by structured filters, facets, the overview. Admins on local models: full text, "
             "by bounded search, sessions and single documents.",
     "not_available": "The harness's own calls (other users' chats) are never returned. Content never goes to a "
                      "frontier model by default."},
    {"system": "telemetry", "queryable_here": True,
     "through": "telemetry_snapshot, metrics_catalogue, metrics_query, metrics_query_range, alerts, targets",
     "what": "Every Prometheus metric for its retention (30 days) by PromQL, alert rules and their state, scrape "
             "targets, the live snapshot.",
     "not_available": "There is no log store: no container logs, no journald, no /var/log. Nothing in this "
                      "prototype reads them."},
    {"system": "external connection", "queryable_here": False, "through": "its own server, when one is configured",
     "what": "Whatever its server exposes.",
     "not_available": "Not reachable until that server exists and a token is installed."},
)  # fmt: skip


# --- errors --------------------------------------------------------------------------------------------
class ToolError(Exception):
    """A failure the caller can fix or should know about. The kit answers it as `isError: true` with the
    one line `<code>: <message>`. The message is ours: never an upstream body."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def bad(message: str, code: str = "bad_request") -> ToolError:
    return ToolError(code, message)


# --- validation (the pattern of the console's validation.py) --------------------------------------------
def only_keys(args: dict[str, Any], allowed: Iterable[str]) -> None:
    extra = sorted(str(k) for k in set(args) - set(allowed))
    if extra:
        raise bad("unknown parameter: " + ", ".join(k[:40] for k in extra[:5]))


def integer(v: Any, name: str, lo: int, hi: int, default: int | None = None, required: bool = False) -> int | None:
    if v is None:
        if required:
            raise bad(f"{name} is required")
        return default
    if isinstance(v, bool):
        raise bad(f"{name} must be an integer")
    if isinstance(v, float):
        if not math.isfinite(v) or v != int(v):
            raise bad(f"{name} must be an integer")
        v = int(v)
    if not isinstance(v, int):
        raise bad(f"{name} must be an integer")
    if not lo <= v <= hi:
        raise bad(f"{name} must be between {lo} and {hi}")
    return v


def string(v: Any, name: str, limit: int, required: bool = False, code: str = "bad_request") -> str | None:
    if v is None:
        if required:
            raise bad(f"{name} is required", code)
        return None
    if not isinstance(v, str):
        raise bad(f"{name} must be a string", code)
    if len(v) > limit:
        raise bad(f"{name} is limited to {limit} characters", code)
    if any(ord(c) < 32 and c not in "\t\n\r" for c in v) or "\x7f" in v:
        raise bad(f"{name} contains control characters", code)
    return v


def boolean(v: Any, name: str) -> bool:
    if v is None:
        return False
    if not isinstance(v, bool):
        raise bad(f"{name} must be true or false")
    return v


def choice(v: Any, name: str, allowed: tuple[str, ...], code: str = "bad_request") -> str:
    if not isinstance(v, str) or v not in allowed:
        raise bad(f"{name} must be one of: " + ", ".join(allowed), code)
    return v


def choices(v: Any, name: str, allowed: tuple[str, ...], limit: int, code: str = "bad_request") -> list[str] | None:
    """A non-empty list of distinct members of `allowed`, or None when the parameter is absent."""
    if v is None:
        return None
    if not isinstance(v, list) or not v:
        raise bad(f"{name} must be a non-empty list", code)
    if len(v) > limit:
        raise bad(f"{name} is limited to {limit} entries", code)
    out: list[str] = []
    for item in v:
        if not isinstance(item, str) or item not in allowed:
            raise bad(f"{name} may only hold: " + ", ".join(allowed), code)
        if item not in out:
            out.append(item)
    return out


def unix_time(v: Any, name: str, required: bool = False) -> int | None:
    return integer(v, name, 0, TIME_MAX, required=required)


# --- queries -------------------------------------------------------------------------------------------
def quote(value: str) -> str:
    """A phrase literal of the trace store: `\\` and `"` escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def filters_query(index: str, filters: Any) -> str:
    """The query text of a metadata tool: `field:"value"` terms joined by AND, or `*`. Only the caller's
    values enter it, quoted; the field names are ours."""
    if filters is None:
        return "*"
    if not isinstance(filters, dict):
        raise bad("filters must be an object", "bad_filter")
    if len(filters) > FILTERS_MAX:
        raise bad(f"filters is limited to {FILTERS_MAX} fields", "bad_filter")
    allowed = FILTER_FIELDS[index]
    terms = []
    for name in sorted(filters, key=str):
        if not isinstance(name, str) or name not in allowed:
            raise bad("filters may only use: " + ", ".join(allowed), "bad_filter")
        v = filters[name]
        if isinstance(v, bool):
            text = "true" if v else "false"
        elif isinstance(v, int):
            text = str(v)
        elif isinstance(v, float):
            if not math.isfinite(v):
                raise bad(f"filters.{name} is not a finite number", "bad_filter")
            text = str(int(v)) if v == int(v) else repr(v)
        elif isinstance(v, str):
            text = v
        else:
            raise bad(f"filters.{name} must be a string, a number or a boolean", "bad_filter")
        if not text or len(text) > FILTER_VALUE_CHARS:
            raise bad(f"filters.{name} must be 1 to {FILTER_VALUE_CHARS} characters", "bad_filter")
        if any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise bad(f"filters.{name} contains control characters", "bad_filter")
        terms.append(f"{name}:{quote(text)}")
    return " AND ".join(terms) if terms else "*"


def check_balanced(query: str) -> None:
    """Refuse a free query that could close the parenthesis it is about to be wrapped in.

    Scanning left to right with `\\` as the escape character: every `"` is closed, the parenthesis depth
    never drops below zero and ends at zero. Stricter than that, so that the scan cannot disagree with the
    store's parser about what is quoted: an escape must have a character after it, and outside a quoted
    phrase a `'` anywhere and a `/` at the start of a word are refused (other parsers of this family read
    them as the start of a phrase or of a pattern).
    """
    depth, quoted, i, n = 0, False, 0, len(query)
    word_start = True
    while i < n:
        c = query[i]
        if c == "\\":
            if i + 1 >= n:
                raise bad("the query ends in the middle of an escape", "bad_query")
            i += 2
            word_start = False
            continue
        if quoted:
            if c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "'":
            raise bad("put text that contains an apostrophe inside double quotes", "bad_query")
        elif c == "/" and word_start:
            raise bad("put a value that starts with / inside double quotes", "bad_query")
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                raise bad("the query has an unbalanced parenthesis", "bad_query")
        word_start = not quoted and (c.isspace() or c in "(:+-!")
        i += 1
    if quoted:
        raise bad("the query has an unclosed quote", "bad_query")
    if depth != 0:
        raise bad("the query has an unbalanced parenthesis", "bad_query")


def free_query(v: Any) -> str:
    """A content tool's query: bounded, without control characters, balanced. `*` when absent or blank."""
    q = string(v, "query", QUERY_MAX_CHARS, code="bad_query")
    q = (q or "").strip()
    if not q:
        return "*"
    check_balanced(q)
    return q


def exclude_alias(query: str, alias: str) -> str:
    """The query with the harness's own calls left out. `query` is ours or passed `check_balanced`."""
    return f"({query}) AND NOT key_alias:{quote(alias)}"


def _promql_escape(match: re.Match[str]) -> str:
    """The character of one numeric escape; the escape itself when it names none (an octal one over
    `\\377`, a `\\U` beyond Unicode), which Prometheus refuses."""
    hex2, hex4, hex8, octal = match.groups()
    code = int(octal, 8) if octal is not None else int(hex2 or hex4 or hex8, 16)
    return chr(code) if code <= (0o377 if octal is not None else 0x10FFFF) else match.group(0)


def promql_strings(q: str) -> list[str]:
    """The string literals of a PromQL text, decoded as Prometheus decodes them.

    `"…"` and `'…'` take Go's escapes (`\\xNN`, `\\uNNNN`, `\\UNNNNNNNN`, three octal digits, and the
    one-letter ones) and end at the line's end; `` `…` `` is taken as written; `#` starts a comment outside a
    string. A string that is not closed, or an escape PromQL does not have, is refused: Prometheus would
    refuse it too, and this scan must not read a query differently from the server it guards.
    """
    out: list[str] = []
    i, n = 0, len(q)
    while i < n:
        c = q[i]
        if c == "#":
            end = q.find("\n", i)
            i = n if end < 0 else end + 1
        elif c == "`":
            end = q.find("`", i + 1)
            if end < 0:
                raise bad("the query has an unclosed quote", "bad_promql")
            out.append(q[i + 1 : end])
            i = end + 1
        elif c in "\"'":
            parts: list[str] = []
            i += 1
            while True:
                if i >= n or q[i] == "\n":
                    raise bad("the query has an unclosed quote", "bad_promql")
                d = q[i]
                if d == c:
                    i += 1
                    break
                if d != "\\":
                    parts.append(d)
                    i += 1
                    continue
                e = q[i + 1] if i + 1 < n else ""
                if e in PROMQL_SIMPLE_ESCAPES:
                    parts.append(PROMQL_SIMPLE_ESCAPES[e])
                    i += 2
                    continue
                if e in PROMQL_DIGIT_ESCAPES:
                    (width, base), start = PROMQL_DIGIT_ESCAPES[e], i + 2
                else:  # three octal digits, or nothing PromQL knows
                    width, base, start = 3, 8, i + 1
                digits = q[start : start + width]
                valid = "01234567" if base == 8 else "0123456789abcdefABCDEF"
                code = int(digits, base) if len(digits) == width and all(ch in valid for ch in digits) else -1
                if not 0 <= code <= (0o377 if base == 8 else 0x10FFFF):
                    raise bad("the query has a string with an escape that PromQL does not have; "
                              "a backslash inside quotes is written twice", "bad_promql")  # fmt: skip
                parts.append(chr(code))
                i = start + width
            out.append("".join(parts))
        else:
            i += 1
    return out


def promql(v: Any) -> str:
    """A PromQL text that names no identifier label (12.3), unchanged.

    The name is looked for three times, because Prometheus resolves string escapes before it reads a label
    name out of `label_replace`, `label_join`, a quoted matcher or a quoted grouping: in the text as written;
    in the text with every numeric escape resolved wherever it stands; and in each string literal decoded
    the way Prometheus decodes it.
    """
    q = string(v, "promql", PROMQL_MAX_CHARS, required=True, code="bad_promql")
    assert q is not None
    q = q.strip()
    if not q:
        raise bad("promql is required", "bad_promql")
    named = DROP_LABEL_RE.search(q) or DROP_LABEL_RE.search(PROMQL_NUMERIC_ESCAPE_RE.sub(_promql_escape, q))
    if not named:
        named = any(DROP_LABEL_RE.search(literal) for literal in promql_strings(q))
    if named:
        raise bad("labels that identify keys or users (" + ", ".join(sorted(DROP_LABELS)) + ") are not available here",
                  "label_not_available")  # fmt: skip
    return q


# --- results -------------------------------------------------------------------------------------------
def compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=str)


def clip(v: Any, limit: int) -> Any:
    """A string cut to `limit` characters (plus the ellipsis that says so); anything else unchanged."""
    if isinstance(v, str) and len(v) > limit:
        return v[:limit].rstrip() + "…"
    return v


def clip_deep(value: Any, limit: int) -> Any:
    if isinstance(value, dict):
        return {k: clip_deep(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [clip_deep(v, limit) for v in value]
    return clip(value, limit)


def scrub(value: Any, keys: frozenset[str] = DROP_LABELS) -> Any:
    """A copy without the given keys, at any depth."""
    if isinstance(value, dict):
        return {k: scrub(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [scrub(v, keys) for v in value]
    return value


def meta_value(v: Any) -> Any:
    """A metadata value: a number, a boolean, a short string, or a short list of short strings."""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, str):
        return clip(v, META_VALUE_CHARS)
    if isinstance(v, list):
        return [clip(x, META_VALUE_CHARS) for x in v[:META_LIST_ITEMS] if isinstance(x, str)]
    return None


def meta_row(index: str, hit: Any) -> dict[str, Any]:
    """A document reduced to the output fields of its index."""
    if not isinstance(hit, dict):
        return {}
    return {k: meta_value(hit[k]) for k in OUTPUT_FIELDS[index] if k in hit}


def fit_rows(result: dict[str, Any], key: str, limit: int = RESULT_MAX_CHARS) -> dict[str, Any]:
    """`result` with as many leading items of the list `result[key]` as fit the budget; a cut sets
    `truncated`. Never cuts inside an item."""
    if len(compact(result)) <= limit:
        return result
    rows = result.get(key) or []
    out = {**result, "truncated": True}
    lo, hi = 0, len(rows)
    while lo < hi:  # the largest count that fits
        mid = (lo + hi + 1) // 2
        out[key] = rows[:mid]
        if len(compact(out)) <= limit:
            lo = mid
        else:
            hi = mid - 1
    out[key] = rows[:lo]
    return out


def fit(build: Callable[[int], dict[str, Any]], steps: Iterable[int], limit: int = RESULT_MAX_CHARS) -> dict[str, Any]:
    """The first `build(step)` that fits the budget, else the last one. `build` marks its own cuts."""
    last: dict[str, Any] = {}
    for step in steps:
        last = build(step)
        if len(compact(last)) <= limit:
            return last
    return last
