"""Admin settings (section 13): the schema, validation, and the view the engine and the toolbox read.

Values live in the `settings` table as JSON. `Settings.get` always returns a valid value: the stored one
when it still passes the schema, else the default. Secrets are not settings.
"""

from __future__ import annotations

import re
from typing import Any, Callable
from urllib.parse import urlsplit

from .contracts import LIMITS, SETTING_LIMITS, HarnessError

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
URL_MAX_CHARS = 2048
BLOCKED_DOMAINS_MAX = 200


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
}


def _bad(key: str, why: str) -> HarnessError:
    return HarnessError("bad_setting", f"{key}: {why}")


def validate(key: str, value: Any) -> Any:
    """The value as it is stored, or HarnessError bad_setting that names the key."""
    spec = SCHEMA.get(key)
    if spec is None:
        raise _bad(str(key)[:64], "unknown setting")
    kind = spec["type"]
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
            value = int(value)
        else:
            value = float(value)
        if value != value or not spec["min"] <= value <= spec["max"]:
            raise _bad(key, f"must be between {spec['min']} and {spec['max']}")
        return value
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
        for key, value in store.load_settings().items():
            try:
                self._values[key] = validate(key, value)
            except HarnessError:
                continue

    def get(self, key: str) -> Any:
        if key in self._values:
            return _copy(self._values[key])
        return _copy(self._defaults[key] if key in self._defaults else SCHEMA[key]["default"])

    def all(self) -> dict[str, Any]:
        return {key: self.get(key) for key in SCHEMA}

    def check(self, body: dict) -> dict[str, Any]:
        """Validate a partial update; the first invalid key raises."""
        return {key: validate(key, value) for key, value in body.items()}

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
    return list(value) if isinstance(value, list) else value
