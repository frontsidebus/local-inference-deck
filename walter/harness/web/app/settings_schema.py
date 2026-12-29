"""Admin settings (section 13): the schema, validation, and the view the engine and the toolbox read.

Values live in the `settings` table as JSON. `Settings.get` always returns a valid value: the stored one
when it still passes the schema, else the default. Secrets are not settings.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from .contracts import HOLD_KINDS, LIMITS, SETTING_LIMITS, HarnessError

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}\Z")
HOST_RE = re.compile(r"^(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\Z")
URL_MAX_CHARS = 2048
BLOCKED_DOMAINS_MAX = 200
HOLDS_MAX = 64  # models that can be held at once: more than any index names
ROUTING_HOLDS = "routing.holds"
SERVER_ACTOR = "(server)"  # the audit actor of a change no user made; no user id has this shape


def _spec(kind: str, default: Any, help_: str, *, lo: float | None = None, hi: float | None = None,
          enum: tuple[str, ...] | None = None) -> dict:  # fmt: skip
    return {"type": kind, "min": lo, "max": hi, "enum": list(enum) if enum else None, "default": default, "help": help_}


def _limit(key: str, kind: str, lo: float, help_: str) -> dict:
    default, hard = LIMITS[SETTING_LIMITS[key]]
    cast = int if kind == "int" else float
    return _spec(kind, cast(default), help_, lo=lo, hi=cast(hard))


SCHEMA: dict[str, dict] = {
    "defaults.mode": _spec("enum", "single", "Mode of a new conversation.", enum=("single", "orchestrator")),
    "defaults.model": _spec("model", "coder", "Model of a new conversation: a model id of the index."),
    "orchestrator.allow_local": _spec("bool", False, "Allow a local model as the orchestrator."),
    "limits.steps": _limit("limits.steps", "int", 1, "Model calls of a root run."),
    "limits.delegations": _limit("limits.delegations", "int", 1, "Delegated tasks per turn."),
    "limits.tool_calls": _limit("limits.tool_calls", "int", 1, "Tool calls of one turn, all runs together."),
    "limits.worker_steps": _limit("limits.worker_steps", "int", 2, "Model calls of one worker run."),
    "limits.turn_cost_usd": _limit("limits.turn_cost_usd", "float", 0.01, "Estimated cost ceiling of one turn, in USD."),
    "limits.user_daily_cost_usd": _limit(
        "limits.user_daily_cost_usd", "float", 0.01, "Estimated cost a user may cause in 24 hours, in USD."
    ),
    "privacy.private_tools": _spec(
        "enum", "admins", "Who is offered tools that return trace content.", enum=("admins", "everyone")
    ),
    "privacy.private_to_frontier": _spec("bool", False, "Let private data reach frontier models."),
    "privacy.hostile_to_frontier": _spec("bool", False, "Let content of the external connection reach frontier models."),
    "search.provider": _spec("enum", "off", "Web search provider.", enum=("off", "searxng", "tavily")),
    "search.searxng_url": _spec(
        "url", "", "Base URL of another SearXNG instance. Empty = the deployment's own instance, when it has one."
    ),
    "search.max_results": _spec("int", 5, "Results per search.", lo=1, hi=10),
    "search.daily_calls": _spec("int", 200, "Paid search calls per UTC day.", lo=1, hi=10_000),
    "search.fetch_enabled": _spec("bool", False, "Offer web_fetch."),
    "search.fetch_max_chars": _spec("int", 20_000, "Characters web_fetch returns at most.", lo=500, hi=20_000),
    "search.blocked_domains": _spec("hosts", [], f"Host names web tools never contact (at most {BLOCKED_DOMAINS_MAX})."),
    "limits.workers_parallel": _limit("limits.workers_parallel", "int", 1, "Worker runs of one turn at the same time."),
    "limits.swarm_rounds": _limit("limits.swarm_rounds", "int", 1, "Rounds of one swarm."),
    "files.user_quota_mb": _limit("files.user_quota_mb", "int", 10, "Megabytes of files one user may keep."),
    "retention.journal_days": _limit("retention.journal_days", "int", 1, "Days the journal of a turn is kept."),
    "logs.reader_only": _spec(
        "bool", False, "Let only the log reader read the log connection. Chats then get its checked report (ask_reader)."
    ),
    "swarm.allow_local_root": _spec("bool", True, "Let a local model with the role single be the root of a swarm turn."),
    "files.enabled": _spec("bool", True, "Uploads, artifacts and the file tools."),
    "uploads.default_class": _spec(
        "enum", "external", "The class of an upload that names none.", enum=("external", "confidential")
    ),
}
# Settings that are stored like the others but are not in the settings form: no admin writes them through
# PUT /admin/settings. `routing.holds` is set only by POST /admin/routing/hold and read by the engine
# when it starts (9.10); the server itself only ever takes an entry out, when the engine no longer holds
# that model (`Settings.release_holds`).
HIDDEN: dict[str, dict] = {
    ROUTING_HOLDS: _spec("holds", {}, "Models an admin holds off: model id -> {kind, until}."),
}


def _bad(key: str, why: str) -> HarnessError:
    return HarnessError("bad_setting", f"{key}: {why}")


def validate(key: str, value: Any) -> Any:
    """The value as it is stored, or HarnessError bad_setting that names the key."""
    spec = SCHEMA.get(key) or HIDDEN.get(key)
    if spec is None:
        raise _bad(str(key)[:64], "unknown setting")
    kind = spec["type"]
    if kind == "holds":
        if not isinstance(value, dict) or len(value) > HOLDS_MAX:
            raise _bad(key, "must be an object of held models")
        holds: dict[str, dict] = {}
        for model, hold in value.items():
            if not isinstance(model, str) or not MODEL_ID_RE.match(model) or not isinstance(hold, dict):
                raise _bad(key, "holds something that is not a model's hold")
            until = hold.get("until")
            if (set(hold) - {"kind", "until"} or hold.get("kind") not in HOLD_KINDS or isinstance(until, bool)
                    or not (until is None or (isinstance(until, (int, float)) and until == until))):  # fmt: skip
                raise _bad(key, "a hold is {kind: down or probe, until: a time or null}")
            holds[model] = {"kind": hold["kind"], "until": None if until is None else float(until)}
        return holds
    if kind == "bool":
        if not isinstance(value, bool):
            raise _bad(key, "must be true or false")
        return value
    if kind == "enum":
        if not isinstance(value, str) or value not in spec["enum"]:
            raise _bad(key, "must be one of " + ", ".join(spec["enum"]))
        return value
    if kind in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _bad(key, "must be a number")
        if kind == "int":
            if isinstance(value, float) and not value.is_integer():
                raise _bad(key, "must be a whole number")
        # the range first: an integer of JSON has no bound, and one beyond it cannot be made a float
        if value != value or not spec["min"] <= value <= spec["max"]:
            raise _bad(key, f"must be between {spec['min']} and {spec['max']}")
        return int(value) if kind == "int" else float(value)
    if kind == "model":
        if not isinstance(value, str) or not MODEL_ID_RE.match(value):
            raise _bad(key, "must be a model id")
        return value
    if kind == "url":
        if not isinstance(value, str):
            raise _bad(key, "must be a URL or empty")
        value = value.strip()
        if not value:
            return ""
        try:
            parts = urlsplit(value)
            host = parts.hostname
            _port = parts.port
        except ValueError:
            raise _bad(key, "must be a URL or empty") from None
        if (len(value) > URL_MAX_CHARS or parts.scheme not in ("http", "https") or not host
                or parts.username is not None or parts.password is not None or parts.fragment):  # fmt: skip
            raise _bad(key, "must be an http(s) URL without credentials, or empty")
        return value
    if kind == "hosts":
        if not isinstance(value, list) or len(value) > BLOCKED_DOMAINS_MAX:
            raise _bad(key, f"must be a list of at most {BLOCKED_DOMAINS_MAX} host names")
        out: list[str] = []
        for item in value:
            host = item.strip().lower().rstrip(".") if isinstance(item, str) else ""
            if not HOST_RE.match(host):
                raise _bad(key, "holds something that is not a host name")
            if host not in out:
                out.append(host)
        return out
    raise _bad(key, "unknown type")


class Settings:
    """The SettingsView of section 16.3, plus the admin side."""

    def __init__(self, store, clock: Callable[[], float], defaults: dict[str, Any] | None = None):
        """`defaults` replaces schema defaults for this deployment (a stored value still wins): with its own
        SearXNG instance (SEARXNG_URL) the core starts with `search.provider` = `searxng`."""
        self._store = store
        self._clock = clock
        self._defaults = {key: validate(key, value) for key, value in (defaults or {}).items()}
        self._values: dict[str, Any] = {}
        # One writer of `routing.holds` at a time: the admin route holds it around the engine's change and
        # its own write, the server around its look at the engine and the entries it takes out.
        self.holds_lock = asyncio.Lock()
        for key, value in store.load_settings().items():
            try:
                self._values[key] = validate(key, value)
            except HarnessError:
                continue

    def get(self, key: str) -> Any:
        if key in self._values:
            return _copy(self._values[key])
        if key in self._defaults:
            return _copy(self._defaults[key])
        return _copy((SCHEMA.get(key) or HIDDEN[key])["default"])

    def all(self) -> dict[str, Any]:
        return {key: self.get(key) for key in SCHEMA}

    def check(self, body: dict) -> dict[str, Any]:
        """Validate a partial update of the settings form; the first invalid key raises. A hidden setting
        is not in the form: its own route writes it."""
        for key in body:
            if key in HIDDEN:
                raise _bad(key, "is not set here")
        return {key: validate(key, value) for key, value in body.items()}

    async def put_holds(self, holds: dict, actor: str) -> None:
        """Store the engine's holds (POST /admin/routing/hold), so that a restart keeps them."""
        await self.put({ROUTING_HOLDS: validate(ROUTING_HOLDS, holds)}, actor)

    async def release_holds(self, routing: Callable[[], dict]) -> None:
        """Take out of the stored holds every model the engine no longer holds (9.10): a `probe` hold that
        the first answer released, a `down` hold whose time has passed. The breaker changes only memory and
        the engine writes no setting, so without this the next start would apply a hold again that nobody
        has to switch off. `routing` is `Engine.routing`; a stored hold for a model its view does not list
        is left alone. Nothing is ever added here, and nothing is read from the engine while no hold is
        stored."""
        if not self.get(ROUTING_HOLDS):
            return
        async with self.holds_lock:
            stored = self.get(ROUTING_HOLDS)
            view = routing()
            held: dict[str, bool] = {}
            for model in (view.get("models") if isinstance(view, dict) else None) or []:
                if isinstance(model, dict) and isinstance(model.get("id"), str):
                    health = model.get("health")
                    held[model["id"]] = bool(isinstance(health, dict) and health.get("hold"))
            kept = {model: hold for model, hold in stored.items() if held.get(model, True)}
            if kept != stored:
                await self.put({ROUTING_HOLDS: validate(ROUTING_HOLDS, kept)}, SERVER_ACTOR)

    async def put(self, values: dict[str, Any], actor: str) -> None:
        """Store values that `check` returned. Every change is audited (key, old, new, actor)."""
        changes = {key: (self.get(key), new) for key, new in values.items() if self.get(key) != new}
        if not changes:
            return
        await self._store.a.put_settings(changes, actor, self._clock())
        for key, (_old, new) in changes.items():
            self._values[key] = new

    def describe(self) -> dict:
        schema = {key: dict(spec) for key, spec in SCHEMA.items()}
        for key, value in self._defaults.items():
            schema[key]["default"] = _copy(value)
        return {"settings": self.all(), "schema": schema}


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    return list(value) if isinstance(value, list) else value
