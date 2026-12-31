"""Shared contracts of the web harness: names, limits, exceptions and a few pure helpers.

Committed before the modules are built; the normative copy is appendix A of ARCHITECTURE.md, and the two
change together. Standard library only. Imported by core, engine and tools as `web_harness.contracts`.

Version 2 adds names and helpers and changes no required key of a version 1 event: what it adds to such
an event is in EVENT_OPTIONAL, so a version 1 stream is still valid (section 8.3).
"""

from __future__ import annotations

import json
import re
import secrets
import unicodedata
from urllib.parse import urlsplit, urlunsplit

VERSION = "0.2.0"

# --- ids ---------------------------------------------------------------------------------------------
ID_PREFIX = {"conversation": "c", "turn": "t", "run": "r", "message": "m", "tool_call": "k", "approval": "a",
             "swarm": "s", "file": "f"}  # fmt: skip
ID_RE = re.compile(r"^[ctrmkasf]_[0-9a-f]{16}$")
FILE_ID_RE = re.compile(r"^f_[0-9a-f]{16}$")
TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
USER_ID_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,96}\Z")


def new_id(kind: str) -> str:
    return f"{ID_PREFIX[kind]}_{secrets.token_hex(8)}"


# --- vocabulary --------------------------------------------------------------------------------------
INTERNAL, PRIVATE, HOSTILE, EXTERNAL = "internal", "private", "hostile", "external"
CONFIDENTIAL = "confidential"  # the user's own material, local models only; no setting opens it (11.2)
DATA_CLASSES = (CONFIDENTIAL, PRIVATE, HOSTILE, EXTERNAL, INTERNAL)  # most restrictive first
SENSITIVE_CLASSES = (CONFIDENTIAL, PRIVATE, HOSTILE)  # rules 4 and 5 of 11.2 (not "untrusted": see untrusted())
OUTSIDE_CLASSES = (CONFIDENTIAL, PRIVATE, HOSTILE, EXTERNAL)  # what a `trusted_input_only` model may not read (11.2)
UPLOAD_CLASSES = (EXTERNAL, CONFIDENTIAL, HOSTILE)  # what a user may mark an upload as

TURN_STATUSES = ("running", "completed", "failed", "cancelled", "limit", "interrupted")
RUN_STATUSES = ("running", "completed", "failed", "cancelled", "limit", "interrupted")
TOOL_STATUSES = ("running", "ok", "error", "denied", "timeout", "cancelled")
DECISIONS = ("run", "ask", "deny")
LIMIT_NAMES = ("steps", "wall", "tokens", "cost", "tool_calls", "delegations")
NOTICE_CODES = ("frontier_fallback", "tools_withheld", "server_down", "thinking_dropped", "rate_limited",
                "gateway_retry", "worker_model_fallback", "model_down", "swarm_partial", "upload_head_only",
                "file_refused")  # fmt: skip
WITHHELD_REASONS = ("admin_only", "frontier_private", "frontier_hostile", "tainted", "needs_approval",
                    "server_down", "disabled_by_user", "not_selected", "frontier_confidential",
                    "trusted_input_only", "log_reader_only")  # fmt: skip
SERVER_STATES = ("ok", "down", "unconfigured", "disabled", "auth_failed")

TURN_MODES = ("single", "orchestrator", "swarm")  # of a turn; a conversation's mode is one of the first two
ENGINE_TOOLS = ("delegate", "swarm", "ask_reader", "artifact_write", "file_list", "file_read", "file_search")
ROOT_ONLY_TOOLS = ("delegate", "swarm", "ask_reader")  # depth 1: never offered to, and denied for, a worker
RULES = ("not_offered", "admin_only", "frontier", "tainted", "exfiltration", "egress", "policy",
         "needs_approval", "none", "limit", "invalid_arguments", "model_unavailable", "denied",
         "internal", "trusted_input")  # fmt: skip  ("internal": a policy check raised; the call is denied)
WAITING_FOR = ("worker_slot", "model_slot", "retry", "hold")
MODEL_STATES = ("up", "down", "probing")
HOLD_KINDS = ("down", "probe")
# what counts against a MODEL (9.10). A connection error is the gateway's, and is not in this list.
FAILURE_KINDS = ("first_byte_timeout", "idle_timeout", "http_unavailable", "http_500", "http_429")
GATEWAY_FAILURE = "connect"
FAILOVER_REASONS = ("not_answering", "breaker_open", "held")
SELECT_REASONS = ("first_choice", "user_choice", "spill_busy", "fallback_down", "fallback_unavailable",
                  "fallback_capability", "fallback_taint", "fallback_trusted_input", "failover", "none")  # fmt: skip
SELECT_VERDICTS = ("chosen", "skipped", "not_tried")
SELECT_WHY = ("ok", "not_tried", "excluded", "wrong_role", "not_on_key", "no_price", "missing_capability",
              "taint_blocks_frontier", "trusted_input_only", "held", "breaker_open", "half_open_busy", "busy")  # fmt: skip
CAPABILITIES = ("tools", "reasoning", "json", "vision")  # plus any "x-..." and the derived local, long_context
SWARM_PATTERNS = ("fanout", "map", "panel", "refine", "pipeline")
SWARM_PHASES = ("spawn", "collect", "vote", "revise")
SWARM_STATUSES = ("running", "completed", "limit", "cancelled", "failed", "interrupted")
SWARM_STOP_REASONS = ("done", "approved", "no_change", "round_limit", "member_failed", "limit", "cancelled")
SWARM_QUORUMS = ("majority", "unanimous", "any")
TEAM_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}\Z")  # a team of the index, a member, a user's team as stored
USER_TEAM_PREFIX = "my."  # a user's team everywhere outside its table; an index name holds no dot
TEAM_WIRE_RE = re.compile(r"^(?:my\.|custom-)?[a-z][a-z0-9-]{0,23}\Z")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
VERDICTS = ("approve", "reject", "abstain")
VERDICT_RE = re.compile(r"^VERDICT:\s*(approve|reject|abstain)\s*$", re.IGNORECASE | re.MULTILINE)
FILE_ORIGINS = ("upload", "artifact")
FILE_KINDS = ("markdown", "text", "json", "csv", "code", "log")
INLINE_MODES = ("full", "head", "none")

# --- events: type -> keys every event of that type carries (a value may be None) ------------------------
EVENT_KEYS: dict[str, tuple[str, ...]] = {
    "turn.started": ("mode", "model", "limits"),
    "run.started": ("run_id", "parent_run_id", "role", "model", "task_type", "goal", "delegate_call_id"),
    "run.tools": ("run_id", "offered", "withheld"),
    "step.started": ("run_id", "step"),
    "model.info": ("run_id", "message_id", "requested", "answered", "fallback"),
    "reasoning.delta": ("run_id", "message_id", "text"),
    "text.delta": ("run_id", "message_id", "text"),
    "message.completed": ("run_id", "message_id", "role", "text", "reasoning", "tool_calls", "finish_reason",
                          "usage", "cost_usd", "model", "fallback_from", "synthetic", "replay"),
    "tool.started": ("run_id", "tool_call_id", "call_id", "name", "server", "arguments", "decision"),
    "approval.requested": ("approval_id", "run_id", "tool_call_id", "name", "server", "arguments", "reason",
                           "expires"),
    "approval.resolved": ("approval_id", "run_id", "tool_call_id", "decision", "by"),
    "tool.completed": ("run_id", "tool_call_id", "status", "preview", "result_chars", "truncated", "data_class",
                       "duration_ms", "error", "child_run_id"),
    "taint.changed": ("taint",),
    "limit.hit": ("scope", "run_id", "limit", "value", "max"),
    "notice": ("level", "code", "message", "run_id"),
    "run.completed": ("run_id", "status", "reason", "steps", "usage", "cost_usd", "model_answered", "fallback"),
    "turn.completed": ("status", "reason", "usage", "cost_usd", "cost_known", "fallback", "duration_ms", "taint"),
}  # fmt: skip
EVENT_KEYS.update({  # version 2: new types
    "run.waiting": ("run_id", "waiting_for", "model", "position", "wait_ms"),
    "model.failover": ("run_id", "from", "to", "reason", "selection"),
    "swarm.started": ("swarm_id", "run_id", "tool_call_id", "name", "pattern", "members", "rounds_max", "runs_max"),
    "swarm.progress": ("swarm_id", "run_id", "round", "phase", "done", "total"),
    "swarm.completed": ("swarm_id", "run_id", "status", "stop_reason", "rounds", "runs", "verdict", "tally",
                        "usage", "cost_usd", "duration_ms"),
    "files.attached": ("run_id", "files"),
    "artifact.written": ("run_id", "tool_call_id", "file_id", "name", "kind", "version", "bytes", "chars",
                         "lines", "sha256", "classes", "created", "meta"),
})  # fmt: skip
# version 2: keys a version 1 type MAY carry; a consumer reads a missing one as None (section 8.3)
EVENT_OPTIONAL: dict[str, tuple[str, ...]] = {
    "turn.started": ("trace_id", "taint", "swarm"),
    "run.started": ("selection", "max_steps", "taint", "swarm_id", "member", "round", "after"),
    "model.info": ("queue_ms", "attempts"),
    "message.completed": ("timing",),
    "tool.started": ("rule", "step"),
    "tool.completed": ("timing", "artifact"),
    "run.completed": ("timing", "taint"),
}
ENVELOPE_KEYS = ("type", "seq", "ts", "turn_id")
EVENT_TYPES = tuple(EVENT_KEYS)
DELTA_TYPES = ("reasoning.delta", "text.delta")
PRIVATE_KEY = "private"  # server-side payload: tool.completed {"result"}, artifact.written {"content", "origin"}
# The journal (9.13) is an allow-list: per event type, the keys it stores. A key that is not here is not stored.
# None of TEXT_KEYS may ever be listed; a contracts test holds both this and "every listed key is declared".
TEXT_KEYS = ("text", "reasoning", "preview", "arguments", "goal", "message", "private", "content", "title", "meta",
             "call_id")  # fmt: skip
JOURNAL_KEYS: dict[str, tuple[str, ...]] = {
    "turn.started": ("mode", "model", "limits", "trace_id", "taint", "swarm"),
    "run.started": ("run_id", "parent_run_id", "role", "model", "task_type", "delegate_call_id", "selection",
                    "max_steps", "taint", "swarm_id", "member", "round", "after"),
    "run.tools": ("run_id", "offered", "withheld"),
    "step.started": ("run_id", "step"),
    "model.info": ("run_id", "message_id", "requested", "answered", "fallback", "queue_ms", "attempts"),
    "message.completed": ("run_id", "message_id", "role", "tool_calls", "finish_reason", "usage", "cost_usd",
                          "model", "fallback_from", "synthetic", "replay", "timing"),
    "tool.started": ("run_id", "tool_call_id", "name", "server", "decision", "rule", "step"),
    "approval.requested": ("approval_id", "run_id", "tool_call_id", "name", "server", "expires"),
    "approval.resolved": ("approval_id", "run_id", "tool_call_id", "decision", "by"),
    "tool.completed": ("run_id", "tool_call_id", "status", "result_chars", "truncated", "data_class",
                       "duration_ms", "error", "child_run_id", "timing", "artifact"),
    "taint.changed": ("taint",),
    "limit.hit": ("scope", "run_id", "limit", "value", "max"),
    "notice": ("level", "code", "run_id"),
    "run.completed": ("run_id", "status", "steps", "usage", "cost_usd", "model_answered", "fallback", "timing",
                      "taint"),
    "turn.completed": ("status", "usage", "cost_usd", "cost_known", "fallback", "duration_ms", "taint"),
    "run.waiting": ("run_id", "waiting_for", "model", "position", "wait_ms"),
    "model.failover": ("run_id", "from", "to", "reason", "selection"),
    "swarm.started": ("swarm_id", "run_id", "tool_call_id", "name", "pattern", "members", "rounds_max", "runs_max"),
    "swarm.progress": ("swarm_id", "run_id", "round", "phase", "done", "total"),
    "swarm.completed": ("swarm_id", "run_id", "status", "stop_reason", "rounds", "runs", "verdict", "tally",
                        "usage", "cost_usd", "duration_ms"),
    "files.attached": ("run_id", "files"),
    "artifact.written": ("run_id", "tool_call_id", "file_id", "kind", "version", "bytes", "chars", "lines",
                         "sha256", "classes", "created"),
}  # fmt: skip
JOURNAL_FILE_KEYS = ("file_id", "version", "chars", "lines", "classes", "inline")  # of a file entry: never its name
JOURNAL_STRING_CHARS = 200
USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens")

# --- limits: name -> (default, hard maximum or None when it is not a setting) -------------------------
LIMITS: dict[str, tuple[float, float | None]] = {
    "LIMIT_STEPS": (12, 30),
    "LIMIT_TURN_COST_USD": (1.00, 10.00),
    "LIMIT_USER_DAILY_COST_USD": (5.00, 100.00),
    "LIMIT_DELEGATIONS": (8, 20),
    "LIMIT_WORKER_STEPS": (12, 30),
    "LIMIT_TURN_WALL_S": (900, None),
    "LIMIT_WORKER_WALL_S": (300, None),
    "LIMIT_TURN_TOKENS": (600_000, None),
    "LIMIT_TOOL_CALLS": (150, 400),
    "WORKERS_PARALLEL": (4, 8),
    "TOOL_PARALLEL": (4, None),
    "GATEWAY_PARALLEL": (3, None),
    "GATEWAY_CALLS_PER_MIN": (50, None),
    "GATEWAY_RETRIES": (6, None),
    "TOOL_TIMEOUT_S": (60, None),
    "APPROVAL_TIMEOUT_S": (120, None),
    "TOOL_RESULT_CHARS": (24_000, None),
    "TOOL_ARGS_CHARS": (16_000, None),
    "TOOL_PREVIEW_CHARS": (2_000, None),
    "WORKER_RESULT_CHARS": (16_000, None),
    "DELEGATE_GOAL_CHARS": (4_000, None),
    "DELEGATE_CONTEXT_CHARS": (12_000, None),
    "TURNS_PER_USER": (1, None),
    "TURNS_PER_PROCESS": (3, None),
    "TURNS_PER_USER_PER_MIN": (6, None),
    "USER_TEXT_CHARS": (32_000, None),
    "USER_TEXT_BYTES": (49_152, None),
    "BODY_BYTES": (65_536, None),
    "EVENTS_KEEP_S": (600, None),
    "HEARTBEAT_S": (15, None),
    "SERVER_TOOLS_MAX": (30, None),
    "FETCH_UNKNOWN_QUERY_CHARS": (200, None),
    # --- version 2: scheduling (9.10) ---
    "GATEWAY_RETRIES_FAILOVER": (2, None),
    "FAILOVERS_PER_RUN": (1, None),
    "BREAKER_FAILURES": (2, None),
    "BREAKER_OPEN_S": (30, None),
    "BREAKER_OPEN_MAX_S": (300, None),
    "BREAKER_500_WINDOW_S": (60, None),
    "FIRST_BYTE_TIMEOUT_S": (45, None),
    "HOLD_MAX_S": (43_200, None),
    "SLOTS_LOCAL": (1, None),
    "SLOTS_FRONTIER": (3, None),
    "SLOT_NOTICE_MS": (250, None),
    # --- swarms (9.11) ---
    "LIMIT_SWARM_ROUNDS": (2, 4),
    "SWARM_MEMBERS_MAX": (6, None),
    "SWARM_MAP_ITEMS": (12, None),
    "SWARM_ITEM_CHARS": (500, None),
    "SWARM_RESULT_CHARS": (24_000, None),
    "SWARM_HANDOFF_CHARS": (16_000, None),
    "SWARM_COST_SHARE": (0.8, None),
    "SWARM_SYNTH_RESERVE_S": (90, None),
    "SWARM_STAGE_MIN_S": (60, None),
    "SWARM_TOKEN_SHARE": (0.85, None),
    "TEAMS_PER_USER": (20, None),
    "TEAM_DESCRIPTION_CHARS": (200, None),
    "TEAM_LENS_CHARS": (80, None),
    # --- files (7.7, 9.12) ---
    "UPLOAD_BODY_BYTES": (2_097_152, None),
    "UPLOAD_BYTES": (1_048_576, None),
    "UPLOAD_CHARS": (400_000, None),
    "FILES_PER_CONVERSATION": (50, None),
    "FILES_PER_TURN": (8, None),
    "UPLOADS_PER_USER_PER_MIN": (20, None),
    "DELEGATE_FILES": (8, None),
    "USER_FILE_MB": (50, 1_000),
    "UPLOAD_INLINE_CHARS": (12_000, None),
    "UPLOAD_INLINE_TOTAL_CHARS": (24_000, None),
    "UPLOAD_HEAD_LINES": (40, None),
    "UPLOAD_HEAD_CHARS": (2_000, None),
    "FILE_READ_LINES": (400, None),
    "FILE_READ_CHARS": (16_000, None),
    "FILE_LINE_CHARS": (2_000, None),
    "FILE_SEARCH_HITS": (50, None),
    "FILE_QUERY_CHARS": (200, None),
    "ARTIFACT_CHARS": (200_000, None),
    "ARTIFACT_ARGS_CHARS": (220_000, None),
    "ARTIFACT_WRITES_PER_TURN": (20, None),
    "ARTIFACT_VERSIONS_KEPT": (10, None),
    "FILE_PREVIEW_CHARS": (50_000, None),
    # --- instrumentation and views (9.13, 16.3) ---
    "JOURNAL_EVENTS_PER_TURN": (4_000, None),
    "JOURNAL_DAYS": (30, 365),
    "MAP_NODES_MAX": (64, None),
    "METRIC_SERIES_MAX": (1_000, None),
}
SETTING_LIMITS = {  # admin setting -> the limit it sets, between its minimum and the hard maximum
    "limits.steps": "LIMIT_STEPS",
    "limits.turn_cost_usd": "LIMIT_TURN_COST_USD",
    "limits.user_daily_cost_usd": "LIMIT_USER_DAILY_COST_USD",
    "limits.delegations": "LIMIT_DELEGATIONS",
    "limits.worker_steps": "LIMIT_WORKER_STEPS",
    "limits.tool_calls": "LIMIT_TOOL_CALLS",
    "limits.workers_parallel": "WORKERS_PARALLEL",
    "limits.swarm_rounds": "LIMIT_SWARM_ROUNDS",
    "files.user_quota_mb": "USER_FILE_MB",
    "retention.journal_days": "JOURNAL_DAYS",
}


def limit(name: str) -> float:
    return LIMITS[name][0]


# --- errors ------------------------------------------------------------------------------------------
ERROR_CODES: dict[str, int] = {
    "no_edge_auth": 401, "no_identity": 401, "bad_identity": 401, "not_admin": 403, "cross_site": 403,
    "not_found": 404, "bad_content_type": 415, "too_large": 413, "bad_request": 400, "bad_setting": 400,
    "turn_running": 409, "too_many_turns": 429, "turn_rate": 429, "daily_cost_cap": 429,
    "context_full": 409, "model_unavailable": 409, "taint_blocks_model": 409,
    "already_resolved": 409, "expired": 410, "events_gone": 410,
    "url_not_allowed": 400, "bad_header": 400, "bad_server": 400, "builtin_server": 400,
    "too_many_tools": 409, "tool_changed": 409, "probe_failed": 502, "no_secret": 400, "internal": 500,
    "unsupported_file": 415, "bad_file_name": 400, "too_many_files": 409, "file_quota": 409,
    "files_disabled": 409, "swarm_unavailable": 409, "bad_team": 400, "too_many_teams": 409,
}  # fmt: skip


class HarnessError(Exception):
    """An error with a code of ERROR_CODES. `message` is safe to show to a user."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
        self.status = status if status is not None else ERROR_CODES.get(code, 500)


class EngineRefusal(HarnessError):
    """Engine.check_turn: the turn may not start (context_full, model_unavailable, taint_blocks_model,
    swarm_unavailable)."""


class ToolAdminError(HarnessError):
    """Toolbox admin methods: the request was refused."""


class EgressDenied(HarnessError):
    """netguard.vet: the URL may not be contacted. The code is always url_not_allowed."""

    def __init__(self, message: str):
        super().__init__("url_not_allowed", message)


# --- helpers -----------------------------------------------------------------------------------------
def check_event(event: dict) -> None:
    """Raise ValueError unless the event has a known type and every key of that type."""
    kind = event.get("type")
    if kind not in EVENT_KEYS:
        raise ValueError(f"unknown event type {kind!r}")
    missing = [k for k in EVENT_KEYS[kind] if k not in event]
    if missing:
        raise ValueError(f"{kind}: missing {', '.join(missing)}")


def check_event_strict(event: dict) -> None:
    """check_event, and no key outside the type's required and optional keys (and the envelope)."""
    check_event(event)
    kind = event["type"]
    known = set(EVENT_KEYS[kind]) | set(EVENT_OPTIONAL.get(kind, ())) | set(ENVELOPE_KEYS) | {PRIVATE_KEY}
    extra = sorted(k for k in event if k not in known)
    if extra:
        raise ValueError(f"{kind}: unknown {', '.join(extra)}")


def to_wire(event: dict, *, seq: int, ts: float, turn_id: str) -> dict:
    """The event as the browser gets it: the envelope added, the private payload removed."""
    wire = {"seq": seq, "ts": ts, "turn_id": turn_id}
    wire.update((k, v) for k, v in event.items() if k != PRIVATE_KEY)
    return wire


def closing_message(reason: str) -> dict:
    """The synthetic assistant message that closes a turn which ended without an answer."""
    return {"role": "assistant", "content": f"[the turn ended before an answer: {reason}]"}


def worst_class(classes) -> str | None:
    """The most restrictive data class of a set, or None."""
    return next((c for c in DATA_CLASSES if c in classes), None)


_URL_RE = re.compile(r"https?://[^\s<>\"'`\\^{}|]+", re.IGNORECASE)


def norm_url(url: str) -> str | None:
    """Scheme and host lower-cased, fragment dropped; None when it is not an absolute http(s) URL."""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))
    except ValueError:
        return None


def extract_urls(text: str) -> set[str]:
    """The normalised URLs written in a text. Trailing punctuation is not part of a URL."""
    found = (norm_url(m.group(0).rstrip(".,;:!?)]}")) for m in _URL_RE.finditer(text or ""))
    return {u for u in found if u}


def shape(events: list[dict]) -> dict[str, list[str]]:
    """The order of event types per run: {"turn": [...], "root": [...], "worker1": [...], "worker2.1": [...]}.

    Events without a run_id belong to "turn". The calls that start workers (delegate and swarm) are numbered
    together in the order of their tool.started: the worker of delegate call n is "worker<n>", and the k-th
    member run of swarm call n, in the order of its run.started, is "worker<n>.<k>". A worker whose call is
    not in the stream is "worker0". Consecutive deltas of one type count once. Two streams with the same
    shape are the same for the purposes of sections 8.2 and 8.3, however parallel workers interleaved.
    """
    spawners = {e["tool_call_id"]: (n, e["name"])
                for n, e in enumerate((e for e in events if e["type"] == "tool.started"
                                       and e["name"] in ROOT_ONLY_TOOLS), start=1)}  # fmt: skip
    members: dict[str, int] = {}
    alias: dict[str, str] = {}
    for e in events:
        if e["type"] == "run.started":
            if e["role"] == "root":
                alias[e["run_id"]] = "root"
                continue
            number, name = spawners.get(e["delegate_call_id"], (0, "delegate"))
            if name == "swarm":
                members[e["delegate_call_id"]] = members.get(e["delegate_call_id"], 0) + 1
                alias[e["run_id"]] = f"worker{number}.{members[e['delegate_call_id']]}"
            else:
                alias[e["run_id"]] = f"worker{number}"
    out: dict[str, list[str]] = {"turn": []}
    for e in events:
        key = alias.get(e.get("run_id") or "", "turn")
        seen = out.setdefault(key, [])
        if e["type"] in DELTA_TYPES and seen and seen[-1] == e["type"]:
            continue
        seen.append(e["type"])
    return out


# --- version 2: files ----------------------------------------------------------------------------------
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
ARTIFACT_EXTENSIONS = {".md": "markdown", ".txt": "text", ".json": "json", ".csv": "csv"}
UPLOAD_EXTENSIONS = {
    **ARTIFACT_EXTENSIONS, ".log": "log", ".tsv": "csv",
    **dict.fromkeys((".yaml", ".yml", ".toml", ".ini", ".py", ".js", ".ts", ".sh", ".sql", ".xml", ".html",
                     ".css", ".go", ".rs", ".c", ".h", ".java"), "code"),
}  # fmt: skip
DOWNLOAD_CSP = "default-src 'none'; sandbox"
ARTIFACT_LABEL_CHARS = 120  # of the name, the mode and the title of an artifact_write call that events keep
PROVENANCE_MARK = "[harness"  # the provenance line of a download starts with it (9.12)
# openers of lines that only the engine may write; escape_frames puts a backslash in front of an imitation
FRAME_OPENERS = ("[harness", "[swarm", "[report", "[worker:", "[file", "[tool output", "[context:")


def _char_class(codes) -> str:
    """Code points in ascending order as the inside of a regular expression's character class."""
    spans: list[list[int]] = []
    for code in codes:
        if spans and spans[-1][1] == code - 1:
            spans[-1][1] = code
        else:
            spans.append([code, code])
    return "".join(f"\\U{first:08x}-\\U{last:08x}" for first, last in spans)


# The one definition of a character that does not show, by Unicode property: a control, format, surrogate,
# private-use or unassigned code point, a line or paragraph separator, or one that Unicode calls
# default-ignorable though its category says letter or mark (the ranges here; every other default-ignorable
# one has a category of the list). Not tab and newline, and not the format characters that are drawn: the
# Arabic, Syriac and Kaithi signs around a number (Prepended_Concatenation_Mark).
_IGNORABLE = frozenset((0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x3164,
                        *range(0xFE00, 0xFE10), 0xFFA0, *range(0xE0100, 0xE01F0)))  # fmt: skip
_DRAWN = frozenset((0x09, 0x0A, *range(0x0600, 0x0606), 0x06DD, 0x070F, 0x0890, 0x0891, 0x08E2, 0x110BD, 0x110CD))
_HIDDEN_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))


def _hidden(code: int) -> bool:
    return code in _IGNORABLE or (code not in _DRAWN and unicodedata.category(chr(code)) in _HIDDEN_CATEGORIES)


_HIDDEN_CODES = [code for code in range(0x110000) if _hidden(code)]
_HIDDEN = _char_class(_HIDDEN_CODES)
# Two of them are part of how an emoji is written and stay there only: U+FE0F directly behind an emoji (or
# between a digit and the keycap), U+200D between two emoji.
_EMOJI = _char_class(
    code for first, last in ((0xA9, 0xA9), (0xAE, 0xAE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122),
                             (0x2139, 0x2139), (0x2190, 0x21FF), (0x2300, 0x27BF), (0x2934, 0x2935), (0x2B00, 0x2BFF),
                             (0x3030, 0x3030), (0x303D, 0x303D), (0x3297, 0x3299), (0x1F000, 0x1FAFF))
    for code in range(first, last + 1) if not _hidden(code)
)  # fmt: skip
_INVISIBLE_RE = re.compile(
    rf"(?!(?<=[{_EMOJI}])\ufe0f|(?<=[0-9#*])\ufe0f\u20e3|(?:(?<=[{_EMOJI}])|(?<=[{_EMOJI}]\ufe0f))\u200d[{_EMOJI}])"
    rf"[{_HIDDEN}]"
)
# What may stand in front of an opener, or between its letters, without showing: the same characters (model
# output is not always through strip_invisible), blanks and combining marks; not what ends a line.
_LINE_ENDS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
_BLANKS = [code for code in range(0x3001) if unicodedata.category(chr(code)) == "Zs"]
_UNSEEN = _char_class(sorted(
    {0x09, 0x2800, *_BLANKS, *range(0x0300, 0x0370), *_HIDDEN_CODES} - set(map(ord, _LINE_ENDS))
))  # fmt: skip
_BRACKETS = r"\[\uff3b\u3010\u3014\u3016\u3018\u301a\u27e6\u27ec\u2045\u2772\u298b\u298d\u298f\u300c\u300e\uff62\ufe47"
# a line's start, what markdown may put in front of its text (a quote, a list item, emphasis, a heading, a
# table cell, code), a bracket or a look-alike, and the first characters behind it that show
_FRAME_RE = re.compile(
    rf"(?:^|(?<=[{_LINE_ENDS}]))((?:[{_UNSEEN}]|(?P<mark>[>*_+#~|`\u2022-]|[0-9]{{1,9}}[.)]))*)"
    rf"(?=[{_BRACKETS}]((?:[{_UNSEEN}]*[^{_UNSEEN}{_LINE_ENDS}]){{1,20}}))",
    re.MULTILINE,
)
_UNSEEN_RE = re.compile(f"[{_UNSEEN}]+")
# letters of other scripts that look like the Latin ones of an opener, and other colons (NFKD does the rest)
_LOOKALIKES = str.maketrans(
    "\u0430\u0441\u0501\u0435\u04bb\u0456\u043a\u04cf\u043c\u043d\u043e\u0440\u0455\u0442\u0443\u051d\u0445\u0433"
    "\u03b1\u03b5\u03b9\u03ba\u03bd\u03bf\u03c1\u03c4\u03c5\u03c7\u03c9\u0131\u0261\u2236\ua789\u05c3\u02d0",
    "acdehiklmhopstywxr" "aeiknoptuxwig" "::::",
)  # fmt: skip
# the openers without their blanks; behind a mark of markdown only those of the lines that carry no code
_OPENER_RE = re.compile(r"harness|swarm|report|file|tooloutput|context:|worker(?::|endedearly)")
_UNCODED_RE = re.compile(r"harness(?::|provenance)|tooloutput:|context:|worker(?::|endedearly)")
# A reference as a parser reads it, not only as it is usually written: a scheme wherever it stands (behind "-",
# "." or a digit too), a backslash in front of the colon or of a slash (markdown's escape, JSON's "\/"), a
# backslash in place of a slash (a browser reads "https:\\host" as "https://host").
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,15})\\?:((?:\\?[/\\])*)")
_SLASH_RE = re.compile(r"\\?[/\\]")
# An http(s) URL that may stay is compared whole, up to where the most generous reader ends it: ASCII white space
# or "<". ">" ends it too where it closes a "<", and in markdown (the URL is written back in brackets of its own
# there); a double quote does where it is the format's own: in JSON, and in CSV around a cell that is the URL.
_KEEP_START_RE = re.compile(r"(?<![A-Za-z0-9])https?://", re.IGNORECASE)
_KEEP_TAIL_RE = {more: re.compile("[^ \t\n\r\f\v<" + more + "]*") for more in ("", ">", '"', '>"')}
_URL_TRAILING = ".,;:!?)]}'\"`*_~|"  # punctuation of the sentence around a URL
_FRAGMENT_RE = re.compile(r"[A-Za-z0-9._~%/?=&+:@!$*-]*\Z")
_HOST_START_RE = re.compile(r"[\w\[%@~.-]")  # what a host, or what stands for one, may start with
# "//host.name", with a backslash for a slash too, which a browser reads the same ("/\host.name"); two
# backslashes alone are a Windows share path and stay
_PROTO_REL_RE = re.compile(r"(?:^|(?<=[\s(\[<=\"']))(?=\\*/)[/\\]{2,}(?=[A-Za-z0-9-]+\.[A-Za-z0-9])", re.MULTILINE)
# other spellings of the characters a reference is made of: JSON's string escapes, markdown's character references
_JSON_ESCAPE_RE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|(.))", re.DOTALL)
_ENTITY_RE = re.compile(r"&(?:#([0-9]{1,7});?|#[xX]([0-9A-Fa-f]{1,6});?|(colon|sol|bsol|period|Tab|NewLine);)")
_ENTITY_NAMES = {"colon": ":", "sol": "/", "bsol": "\\", "period": ".", "Tab": "\t", "NewLine": "\n"}
_URL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:/.+-")
# What opens a tag, a comment or an autolink. A blank behind the "<" ends that in every reader. A backslash in
# front of it does not: a bare link that ends at the "<" takes the backslash with it, and the tag is live.
_HTML_OPEN_RE = re.compile(r"<(?=[A-Za-z/!?])")
# The two places where markdown joins a text to a destination: "](" of an inline link or image, and "]:" of a
# link definition (which every reference link needs). A destination may stay when it is a kept URL (its mark, see
# `defang`) or an anchor of the document itself.
_LINK_JOIN_RE = re.compile(r"\]\((?:(\x00\d+\x00|#[A-Za-z0-9_-]*)\))?")
_LINK_DEF_RE = re.compile(r"\]:")
# a host name written without a scheme, which a viewer links all the same ("www.host"), whatever stands before
# it: viewers do not agree on where such a link may start
_WWW_RE = re.compile(r"(www)\.(?=[^\s.])", re.IGNORECASE)


def file_kind(name: str, extensions: dict[str, str] = UPLOAD_EXTENSIONS) -> str | None:
    """The kind the name's last extension stands for, or None when it is not on the list."""
    dot = name.rfind(".")
    return extensions.get(name[dot:].lower()) if dot > 0 else None


def clean_file_name(name: str) -> str | None:
    """A user's file name as it is stored, shown and given to models, or None when nothing usable is left.

    The base name, NFC, every character outside [A-Za-z0-9._-] replaced by "_", no leading dot, dash or
    underscore, at most 80 characters (the extension is kept). A stem of which nothing is left becomes
    "file" in front of its extension. The result matches FILE_NAME_RE.
    """
    base = unicodedata.normalize("NFC", str(name)).replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9._-]", "_", base))
    dot = base.rfind(".")
    if dot > 0 and not base[:dot].strip("._-") and re.fullmatch(r"[A-Za-z0-9]{1,9}", base[dot + 1 :]):
        base = "file" + base[dot:]  # a stem in another script: the name is lost, the type is not
    base = base.lstrip("._-")
    if len(base) > 80:
        dot = base.rfind(".")
        ext = base[dot:] if 0 < dot and len(base) - dot <= 10 else ""
        base = base[: 80 - len(ext)] + ext
    return base if FILE_NAME_RE.match(base) else None


def storable(value):
    """The value with every string in it, however deep, as UTF-8 can hold it: a lone surrogate, which is no
    character (a model's JSON may escape one), becomes a question mark. Lengths do not change."""
    if isinstance(value, str):
        return value if value.isascii() else value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {storable(k): storable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(storable(v) for v in value)
    return value


def strip_invisible(text: str) -> tuple[str, int]:
    """(the text with line ends as LF and without the characters that do not show (`_hidden`: controls, bidi and
    zero-width characters, tags, variation selectors, fillers, private use, …), how many were removed). Tab and
    newline stay, and so do the variation selector and the joiner inside an emoji."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _INVISIBLE_RE.subn("", text)


def untrusted(classes) -> bool:
    """May the text hold somebody else's words? True for ANY class, external and internal included. The one
    test behind defanging on write (9.12) and formula neutralising on download (7.7)."""
    return any(c in DATA_CLASSES for c in classes or ())


def outside(classes) -> bool:
    """Does the text hold words from outside: a web page, a file, a log, a trace? A model with
    `trusted_input_only` may not read it, because it follows instructions planted there (11.2)."""
    return any(c in OUTSIDE_CLASSES for c in classes or ())


# The control markers of chat models: every token of the form <|name|> (also with the full-width bar) and the
# tags some models have as single tokens. A server may turn them into the real token wherever they stand.
_MARKER_RE = re.compile(r"<(?=[|\uff5c][^\s<>|\uff5c]{1,64}[|\uff5c]>"
                        r"|/?(?:think|tool_call|tool_response|start_of_turn|end_of_turn|tts_[a-z_]{1,32})>)")  # fmt: skip


def break_markers(text: str) -> str:
    """A space behind the "<" of every control marker, so that text cannot end its message and begin another."""
    return _MARKER_RE.sub("< ", text)


def _marker_free(value):
    if isinstance(value, str):
        return break_markers(value)
    if isinstance(value, dict):
        return {break_markers(k) if isinstance(k, str) else k: _marker_free(v) for k, v in value.items()}
    return [_marker_free(v) for v in value] if isinstance(value, list) else value


def _marker_free_arguments(raw):
    """A server decodes the arguments of a call, so an escaped "\\u003c" counts as "<": the values are cleaned."""
    if not isinstance(raw, str):
        return _marker_free(raw)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return break_markers(raw)
    clean = _marker_free(value)
    return raw if clean == value else json.dumps(clean, ensure_ascii=False)


def marker_free_body(body: dict) -> dict:
    """A chat request without control markers in what others may have written: the text of every message, the
    arguments of every call and the definitions of the tools. Everything else (images, signed thinking) stays."""
    out = dict(body)
    messages = []
    for message in body.get("messages") or []:
        message = dict(message)
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = break_markers(content)
        elif isinstance(content, list):
            message["content"] = [{**part, "text": break_markers(part["text"])}
                                  if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
                                  else part for part in content]  # fmt: skip
        if message.get("tool_calls"):
            message["tool_calls"] = [
                {**call, "function": {**call["function"], "arguments": _marker_free_arguments(call["function"].get("arguments"))}}
                if isinstance(call, dict) and isinstance(call.get("function"), dict) else call
                for call in message["tool_calls"]]  # fmt: skip
        messages.append(message)
    if "messages" in body:
        out["messages"] = messages
    if body.get("tools"):
        out["tools"] = _marker_free(body["tools"])
    return out


def escape_frames(text: str) -> str:
    """A backslash in front of every line that starts like a line only the engine may write (FRAME_OPENERS),
    also in look-alike letters or brackets, and, for the openers of lines without a code, behind a mark of
    markdown. A list of imitations is never complete: what a line's place or code proves does not rest on it."""

    def escape(match: re.Match) -> str:
        head = unicodedata.normalize("NFKD", _UNSEEN_RE.sub("", match.group(3))).casefold().translate(_LOOKALIKES)
        openers = _UNCODED_RE if match.group("mark") else _OPENER_RE
        return match.group(1) + "\\" if openers.match(_UNSEEN_RE.sub("", head)) else match.group(0)

    return _FRAME_RE.sub(escape, text)


def _plain_json(match: re.Match) -> str:
    """A JSON string escape of a character a reference is made of ("\\/", "\\u003a"), as that character: the
    same JSON value, written the way `defang` reads it."""
    char = "/" if match.group(2) == "/" else chr(int(match.group(1), 16)) if match.group(1) else ""
    return char if char in _URL_CHARS else match.group(0)


def _plain_entity(match: re.Match) -> str:
    """A character reference of markdown or HTML to a character a reference is made of, as that character; one
    to a tab or a line break (which a browser drops inside a URL) as a space."""
    number, hexa, name = match.groups()
    char = _ENTITY_NAMES[name] if name else chr(min(int(number or hexa, 16 if hexa else 10), 0x10FFFF))
    return char if char in _URL_CHARS or char == "\\" else " " if char in "\t\n\r" else match.group(0)


def _plainly(pattern: re.Pattern, plain, text: str, rest=None) -> str:
    """Every match written plain. What one pass writes may spell another match ("&#4&#55;;" becomes "&#47;"),
    which honest text never does: after four passes whatever still matches is made a literal by `rest`."""
    for _ in range(4):
        out = pattern.sub(plain, text)
        if out == text:
            return out
        text = out
    return pattern.sub(rest, text) if rest else text


def _known_at(candidate: str, known: set[str], longest: int, trailing: int) -> tuple[str, str, bool] | None:
    """(the known URL a candidate is, the punctuation behind it, was a fragment dropped), or None. The whole
    candidate counts: the URL, then at most `trailing` characters of punctuation, and nothing else."""
    base, mark, fragment = candidate.partition("#")
    if mark:
        body = fragment.rstrip(_URL_TRAILING)
        behind = fragment[len(body) :]
        if len(behind) > trailing or not _FRAGMENT_RE.match(body):
            return None
        cores = [(base, behind)]
    else:
        most = min(trailing, len(base) - len(base.rstrip(_URL_TRAILING)))
        cores = [(base[: len(base) - n], base[len(base) - n :]) for n in range(most + 1)]
    for core, behind in cores:
        if len(core) > longest or "\\" in core or core[-1:] == "?" or core != core.strip():
            continue
        url = norm_url(core)
        if url in known:
            return url, behind, bool(mark)
    return None


def _keep_known(text: str, known: set[str], kind: str) -> tuple[str, list[str], int]:
    """(the text with a mark, NUL number NUL, for every known URL in it, what each mark stands for, how many
    fragments were dropped). What stands for a URL is written from the known set, never as the writer spelt it."""
    marks: list[str] = []
    if not known:
        return text, marks, 0
    markdown = kind == "markdown"
    longest = max(map(len, known))
    out, done, pos, dropped = [], 0, 0, 0
    while match := _KEEP_START_RE.search(text, pos):
        start = match.start()
        before = text[start - 1 : start]
        opened = before == "<"
        quoted = kind == "json" or (kind == "csv" and before == '"')
        ends = (">" if markdown or opened else "") + ('"' if quoted else "")
        pos = end = _KEEP_TAIL_RE[ends].match(text, match.end()).end()
        if kind == "csv" and quoted and text[end : end + 2] == '""':
            continue  # an escaped quote: the cell goes on
        closed = opened and text[end : end + 1] == ">"
        if markdown:
            if end > start and text[end - 1] == "\\" and text[end : end + 1] == "<":
                end -= 1  # an escaped "<" is no part of any URL: "https://known\\<b>"
            slashes = start - opened
            while text[slashes - 1 : slashes] == "\\":
                slashes -= 1
            if (start - opened - slashes) % 2:
                continue  # behind an odd number of backslashes no "<" opens an autolink
        found = _known_at(text[start:end], known, longest, 0 if closed else 8 if markdown else 4)
        if found is None:
            continue
        url, behind, cut = found
        written = url
        if markdown:
            written = f"<{url}>"  # brackets of its own, so nothing behind it can join it, link destination or not
            if closed:
                start, end = start - 1, end + 1
        out += (text[done:start], f"\x00{len(marks)}\x00", behind)
        marks.append(written)
        done = end
        dropped += cut
    out.append(text[done:])
    return "".join(out), marks, dropped


def defang(text: str, known_urls, kind: str = "markdown") -> tuple[str, int]:
    """(the text with every reference that could load or lead somewhere made inert, how many places changed).

    The known URLs are an allow-list of complete strings. An http(s) URL stays only when all of it, up to ASCII
    white space or "<" (or the bracket or quote that closes it), is a known URL and at most a little punctuation;
    it is then written back from the known set, in its normalised form and without a fragment, which the page
    behind it could read. In markdown it is always written `<URL>`, as the destination of an inline link too: a
    viewer that sees no link there ends the bare link at the bracket.

    Every kind: a URL with a scheme that is not a kept one, in any spelling a parser or a browser reads as one:
    http -> hxxp, https -> hxxps, any other scheme `x://` -> `x[:]//`. The scheme may stand behind any
    character, a backslash may stand in front of the colon and of a slash or in place of a slash, and http and
    https need no slash at all (`https:host`, which a browser resolves to `https://host`). A host written
    without a scheme, `www.host`, becomes `www[.]host`. JSON: the string escapes of URL characters (`\\/`,
    `\\u003a`) are written plain first, which is the same JSON value.

    Markdown, where a viewer makes a link of what the text says: the constructs are neutralised, not the
    spellings of a URL. Character references to URL characters (`&#47;`, `&colon;`) are written plain first.
    Then every "](" becomes "]\\(" (no inline link and no image can exist) unless what follows is exactly
    `destination)` and the destination is a kept URL or an anchor `#name`; every "]:" becomes "]\\:" (no link
    definition, so no reference link resolves); "![" -> "!\\["; a tag or autolink opener "<" -> "< " (no reader
    takes "<" and a blank for one, whatever stands in front), except the one written around a kept URL; a
    protocol-relative "//host.name" -> "hxxps://host.name".

    Every other kind has no link syntax, so a program that links what it reads goes by the scheme: `word:`
    directly followed by anything but a blank, a digit (a port, a time) or a second colon becomes `word[:]`
    (`javascript:`, `data:`, `mailto:`, `ms-x:/`); a single letter (`C:\\dir`) is no scheme.
    JSON stays JSON. Section 9.12."""
    known = {u for u in (norm_url(k) for k in known_urls) if u}
    changed = 0
    markdown = kind == "markdown"

    def opaque(match: re.Match) -> str:
        """`word:` with less than two slashes behind it: a reference without an authority, or a word."""
        nonlocal changed
        raw, scheme, slashes = match.group(0), match.group(1), match.group(2)
        if markdown or len(scheme) < 2:
            return raw
        after = match.string[match.end() : match.end() + 1]
        if not slashes and (not after or after.isspace() or after.isdigit() or after == ":"):
            return raw  # "Note: text", "localhost:8080", "std::move"
        changed += 1
        return scheme + "[:]" + slashes

    def swap(match: re.Match) -> str:
        nonlocal changed
        raw, scheme, slashes = match.group(0), match.group(1), match.group(2)
        low, count = scheme.lower(), len(_SLASH_RE.findall(slashes))
        if low.endswith(("hxxp", "hxxps")):
            return raw
        if low.endswith(("http", "https")):
            if count < 2 and not (low in ("http", "https") and _HOST_START_RE.match(match.string, match.end())):
                return opaque(match)  # "the scheme http: is" and, in markdown, "xmlhttp:x" are words
            changed += 1
            cut = len(scheme) - (5 if low.endswith("s") else 4)
            return raw[:cut] + "hxxp" + raw[cut + 4 :]
        if count < 2:
            return opaque(match)
        changed += 1
        return scheme + "[:]" + slashes

    def join(match: re.Match) -> str:
        nonlocal changed
        if match.group(1) is not None:
            return match.group(0)
        changed += 1
        return "]\\("

    text = text.replace("\x00", "\ufffd")  # as markdown reads it; NUL marks a kept URL below
    plain = text
    if kind == "json":
        plain = _plainly(_JSON_ESCAPE_RE, _plain_json, text)
    elif markdown:
        plain = _plainly(_ENTITY_RE, _plain_entity, text, lambda m: "&amp;" + m.group(0)[1:])
    if plain != text:
        plain = escape_frames(plain)  # a reference written plain must not complete an engine line's opener
    plain, marks, dropped = _keep_known(plain, known, kind)
    changed += dropped
    out = _SCHEME_RE.sub(swap, plain)
    out, n = _WWW_RE.subn(r"\1[.]", out)
    changed += n
    if markdown:
        out, n = _PROTO_REL_RE.subn("hxxps://", out)
        changed += n
        out, n = _HTML_OPEN_RE.subn("< ", out)
        changed += n
        changed += out.count("![")
        out = out.replace("![", "!\\[")
        out = _LINK_JOIN_RE.sub(join, out)
        out, n = _LINK_DEF_RE.subn(r"]\\:", out)
        changed += n
    if marks:
        out = re.sub(r"\x00(\d+)\x00", lambda m: marks[int(m.group(1))], out)
    if markdown and changed:
        # A backslash written here can make a scheme of what was none ("https:/<b>"). Until a pass changes
        # nothing: what is stored is what a second write of it would store.
        out, n = defang(out, known, kind)
        changed += n
    return out, changed


def artifact_text(content: str, *, kind: str, classes, known_urls=()) -> tuple[str, dict]:
    """What is stored for an artifact, and its meta counts. The one write path of artifact_write and of
    "save as file": invisible characters out, engine-line imitations escaped, and, when the classes say the
    text may hold somebody else's words, every unknown reference defanged."""
    text, hidden = strip_invisible(content)
    text = escape_frames(text)
    defanged = 0
    if untrusted(classes):
        text, defanged = defang(text, known_urls, kind)
    return text, {"hidden_chars": hidden, "defanged": defanged}


def completion_tps(completion_tokens: int, duration_ms: int, ttft_ms: int) -> float | None:
    """Generation speed of one call in tokens per second, one decimal; None when it cannot be told."""
    span = duration_ms - ttft_ms
    if not completion_tokens or span < 50:
        return None
    return round(completion_tokens * 1000 / span, 1)


def args_cap(name: str) -> int:
    """How long the argument text of a call of this tool may be."""
    return int(limit("ARTIFACT_ARGS_CHARS" if name == "artifact_write" else "TOOL_ARGS_CHARS"))


def display_arguments(name: str, arg_text: str) -> str:
    """The argument text as events and the store hold it. Of artifact_write only what this function writes: the
    file name, the mode, the title and the size of the content; of a text that is no JSON object only its
    length. A malformed call can hold a whole report, and deleting the file does not reach this row."""
    cap = int(limit("TOOL_ARGS_CHARS"))
    if name != "artifact_write":
        return arg_text[:cap]
    try:
        args = json.loads(arg_text)
    except (ValueError, RecursionError):
        args = None
    if not isinstance(args, dict):
        return json.dumps({"unreadable": f"<{len(arg_text):,} chars>"})
    shown = {}
    for key, value in args.items():
        if key == "content":
            shown[key] = f"<{len(value):,} chars>" if isinstance(value, str) else "<not a text>"
        elif key in ("name", "mode", "title") and isinstance(value, str):
            shown[key] = value[:ARTIFACT_LABEL_CHARS]
    return json.dumps(shown, ensure_ascii=False)


# --- version 2: the journal ----------------------------------------------------------------------------
def _short(value):
    if isinstance(value, str):
        return value[:JOURNAL_STRING_CHARS]
    if isinstance(value, list):
        return [_short(v) for v in value]
    if isinstance(value, dict):
        return {k: _short(v) for k, v in value.items() if k not in TEXT_KEYS}
    return value


def _journal_tool(name, offered) -> str:
    """A tool name as the journal may hold it: one the run was offered, or an engine tool; else "other"."""
    if isinstance(name, str) and TOOL_NAME_RE.match(name) and (name in ENGINE_TOOLS or name in (offered or ())):
        return name
    return "other"


def _journal_swarm(option) -> dict | None:
    """The swarm option of a turn without the user's text: names that match their patterns, counts, no items."""
    if not isinstance(option, dict):
        return None
    out: dict = {}
    if isinstance(option.get("team"), str):
        out["team"] = option["team"] if TEAM_WIRE_RE.match(option["team"]) else "other"
    if option.get("pattern") in SWARM_PATTERNS:
        out["pattern"] = option["pattern"]
    if isinstance(option.get("roles"), list):
        out["roles"] = [r if isinstance(r, str) and TOOL_NAME_RE.match(r) else "other" for r in option["roles"][:6]]
    for key in ("count", "rounds"):
        if isinstance(option.get(key), int):
            out[key] = option[key]
    if isinstance(option.get("items"), list):
        out["items"] = len(option["items"])
    return out


def journal_body(event: dict, offered=None) -> dict:
    """What the journal stores of an event (section 9.13): the keys JOURNAL_KEYS allows for its type, reduced.
    No text, no arguments, no result, no name a model chose. `offered`: the tool names of the event's run
    (from its run.tools). `type` and the envelope are columns of their own."""
    kind = event.get("type")
    body = {}
    for key in JOURNAL_KEYS.get(kind, ()):
        if key not in event:
            continue
        value = event[key]
        if key == "error":
            value = {"code": value.get("code")} if isinstance(value, dict) else None
        elif key == "tool_calls":
            value = [_journal_tool(c.get("name"), offered) for c in value if isinstance(c, dict)]
        elif key == "name" and kind in ("tool.started", "approval.requested"):
            value = _journal_tool(value, offered)
        elif key == "name" and kind == "swarm.started":
            value = value if isinstance(value, str) and TEAM_WIRE_RE.match(value) else "other"
        elif key == "swarm":
            value = _journal_swarm(value)
        elif key == "files":
            value = [{k: f.get(k) for k in JOURNAL_FILE_KEYS} for f in value if isinstance(f, dict)]
        elif key == "artifact":
            value = {"file_id": value.get("file_id"), "version": value.get("version")} if isinstance(value, dict) else None
        elif key == "by":
            value = "timeout" if value == "timeout" else "user"  # never a user id: that is the row's own column
        elif key == "members":
            value = [{"name": m.get("name"), "role": m.get("role"), "count": m.get("count")}
                     for m in value if isinstance(m, dict)]  # fmt: skip
        body[key] = _short(value)
    return body
