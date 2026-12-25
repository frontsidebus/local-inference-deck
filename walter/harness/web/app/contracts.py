"""Shared contracts of the web harness: names, limits, exceptions and a few pure helpers.

Committed before the modules are built; the normative copy is appendix A of ARCHITECTURE.md, and the two
change together. Standard library only. Imported by core, engine and tools as `web_harness.contracts`.
"""

from __future__ import annotations

import re
import secrets
from urllib.parse import urlsplit, urlunsplit

VERSION = "0.1.0"

# --- ids ---------------------------------------------------------------------------------------------
ID_PREFIX = {"conversation": "c", "turn": "t", "run": "r", "message": "m", "tool_call": "k", "approval": "a"}
ID_RE = re.compile(r"^[ctrmka]_[0-9a-f]{16}$")
USER_ID_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,96}$")


def new_id(kind: str) -> str:
    return f"{ID_PREFIX[kind]}_{secrets.token_hex(8)}"


# --- vocabulary --------------------------------------------------------------------------------------
INTERNAL, PRIVATE, HOSTILE, EXTERNAL = "internal", "private", "hostile", "external"
DATA_CLASSES = (PRIVATE, HOSTILE, EXTERNAL, INTERNAL)  # most restrictive first

TURN_STATUSES = ("running", "completed", "failed", "cancelled", "limit", "interrupted")
RUN_STATUSES = ("running", "completed", "failed", "cancelled", "limit", "interrupted")
TOOL_STATUSES = ("running", "ok", "error", "denied", "timeout", "cancelled")
DECISIONS = ("run", "ask", "deny")
LIMIT_NAMES = ("steps", "wall", "tokens", "cost", "tool_calls", "delegations")
NOTICE_CODES = ("frontier_fallback", "tools_withheld", "server_down", "thinking_dropped", "rate_limited",
                "gateway_retry", "worker_model_fallback")  # fmt: skip
WITHHELD_REASONS = ("admin_only", "frontier_private", "frontier_hostile", "tainted", "needs_approval",
                    "server_down", "disabled_by_user", "not_selected")  # fmt: skip
SERVER_STATES = ("ok", "down", "unconfigured", "disabled", "auth_failed")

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
EVENT_TYPES = tuple(EVENT_KEYS)
DELTA_TYPES = ("reasoning.delta", "text.delta")
PRIVATE_KEY = "private"  # server-side payload of tool.completed ({"result": str}); never on the wire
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
    "WORKERS_PARALLEL": (2, None),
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
}
SETTING_LIMITS = {  # admin setting -> the limit it sets, between its minimum and the hard maximum
    "limits.steps": "LIMIT_STEPS",
    "limits.turn_cost_usd": "LIMIT_TURN_COST_USD",
    "limits.user_daily_cost_usd": "LIMIT_USER_DAILY_COST_USD",
    "limits.delegations": "LIMIT_DELEGATIONS",
    "limits.worker_steps": "LIMIT_WORKER_STEPS",
    "limits.tool_calls": "LIMIT_TOOL_CALLS",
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
}  # fmt: skip


class HarnessError(Exception):
    """An error with a code of ERROR_CODES. `message` is safe to show to a user."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
        self.status = status if status is not None else ERROR_CODES.get(code, 500)


class EngineRefusal(HarnessError):
    """Engine.check_turn: the turn may not start (context_full, model_unavailable, taint_blocks_model)."""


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
    """The order of event types per run: {"turn": [...], "root": [...], "worker1": [...], ...}.

    Events without a run_id belong to "turn". Workers are numbered in the order of the delegate calls that
    started them. Consecutive deltas of one type count once. Two streams with the same shape are the same
    for the purposes of section 8.2, however parallel workers interleaved.
    """
    delegate_order = [e["tool_call_id"] for e in events if e["type"] == "tool.started" and e["name"] == "delegate"]
    alias: dict[str, str] = {}
    for e in events:
        if e["type"] == "run.started":
            if e["role"] == "root":
                alias[e["run_id"]] = "root"
            else:
                alias[e["run_id"]] = f"worker{delegate_order.index(e['delegate_call_id']) + 1}"
    out: dict[str, list[str]] = {"turn": []}
    for e in events:
        key = alias.get(e.get("run_id") or "", "turn")
        seen = out.setdefault(key, [])
        if e["type"] in DELTA_TYPES and seen and seen[-1] == e["type"]:
            continue
        seen.append(e["type"])
    return out
