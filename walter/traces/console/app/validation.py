"""Input validation. Everything a client sends passes through here before it reaches Quickwit."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from . import config, fields


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.detail = status, code, message, detail or {}


def bad(message: str, code: str = "bad_request") -> ApiError:
    return ApiError(400, code, message)


def index_name(v: Any) -> str:
    if not isinstance(v, str) or v not in config.INDEXES:
        raise bad("index must be one of: " + ", ".join(config.INDEXES), "bad_index")
    return v


def integer(v: Any, name: str, lo: int, hi: int, default: int | None = None) -> int:
    if v is None or v == "":
        if default is None:
            raise bad(f"{name} is required")
        return default
    if isinstance(v, bool):
        raise bad(f"{name} must be an integer")
    if isinstance(v, str):
        if not re.fullmatch(r"-?\d{1,15}", v):
            raise bad(f"{name} must be an integer")
        v = int(v)
    if isinstance(v, float):
        if not math.isfinite(v) or v != int(v):
            raise bad(f"{name} must be an integer")
        v = int(v)
    if not isinstance(v, int):
        raise bad(f"{name} must be an integer")
    if not lo <= v <= hi:
        raise bad(f"{name} must be between {lo} and {hi}")
    return v


def time_range(frm: Any, to: Any, now: float, default_s: int = config.DEFAULT_RANGE_S) -> tuple[int, int]:
    """Unix seconds, start inclusive and end exclusive. Missing values default to the last `default_s`."""
    ceiling = int(now) + config.FUTURE_SLACK_S
    end = integer(to, "to", 1, 4_102_444_800, default=int(now) + 1)
    start = integer(frm, "from", 0, 4_102_444_800, default=end - default_s)
    if end > ceiling:
        raise bad("to is in the future", "bad_range")
    if start >= end:
        raise bad("from must be before to", "bad_range")
    if end - start > config.MAX_RANGE_S:
        raise bad(f"time range is limited to {config.MAX_RANGE_S // 86_400} days", "bad_range")
    return start, end


def query_string(v: Any, limit: int = config.MAX_QUERY_LEN) -> str:
    if v is None:
        return "*"
    if not isinstance(v, str):
        raise bad("query must be a string", "bad_query")
    q = v.strip()
    if len(q) > limit:
        raise bad(f"query is limited to {limit} characters", "bad_query")
    if any(ord(c) < 32 and c not in "\t\n\r" for c in q):
        raise bad("query contains control characters", "bad_query")
    return q or "*"


def field_name(v: Any) -> str:
    if not isinstance(v, str) or not config.FIELD_RE.match(v):
        raise bad("invalid field name", "bad_field")
    return v


def field_list(v: Any, name: str = "fields", limit: int = config.MAX_FACET_FIELDS) -> list[str]:
    if not isinstance(v, list) or not v:
        raise bad(f"{name} must be a non-empty list")
    if len(v) > limit:
        raise bad(f"{name} is limited to {limit} entries")
    return list(dict.fromkeys(field_name(f) for f in v))


def sort_spec(v: Any, index: str) -> tuple[str, str]:
    """(field, order). `desc` / `asc` sort by time; `<field>:desc|asc` sorts by one of the index's
    sortable fields (fields.SORTABLE). Nothing else reaches Quickwit's `sort_by`."""
    if v in (None, "", "desc", "-timestamp", "timestamp:desc"):
        return "timestamp", "desc"
    if v in ("asc", "timestamp", "+timestamp", "timestamp:asc"):
        return "timestamp", "asc"
    if isinstance(v, str) and v.count(":") == 1:
        name, order = v.split(":")
        if name in fields.SORTABLE[index] and order in ("asc", "desc"):
            return name, order
    raise bad("sort must be desc, asc or <field>:desc|asc with one of: " + ", ".join(fields.SORTABLE[index]), "bad_sort")


def flag(v: Any, name: str) -> bool:
    if v in (None, "", "0", 0, False, "false"):
        return False
    if v in ("1", 1, True, "true"):
        return True
    raise bad(f"{name} must be 0 or 1")


def doc_id(v: Any, name: str = "id") -> str:
    """A call id, event id or session id. Exactly these characters, so the value can be quoted into a query."""
    if not isinstance(v, str) or not config.DOC_ID_RE.match(v):
        raise bad(f"invalid {name}", "bad_id")
    return v


def key_alias(v: Any) -> str | None:
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not config.ALIAS_RE.match(v):
        raise bad("invalid key alias", "bad_alias")
    return v


def question(v: Any) -> str:
    if not isinstance(v, str) or not config.ASK_TEXT_MIN <= len(v.strip()) <= config.ASK_TEXT_MAX:
        raise bad(f"text must be {config.ASK_TEXT_MIN} to {config.ASK_TEXT_MAX} characters", "bad_question")
    if any(ord(c) < 32 and c not in "\t\n\r" for c in v):
        raise bad("text contains control characters", "bad_question")
    return v.strip()


def json_object(raw: bytes, limit: int = config.MAX_BODY_BYTES) -> dict[str, Any]:
    if len(raw) > limit:
        raise ApiError(413, "too_large", "request body too large")
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, RecursionError):
        raise bad("body must be JSON") from None
    if not isinstance(body, dict):
        raise bad("body must be a JSON object")
    return body


def only_keys(body: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(str(k) for k in set(body) - allowed)
    if extra:
        raise bad("unknown parameter: " + ", ".join(k[:40] for k in extra[:5]))


def quote(value: str) -> str:
    """A Quickwit phrase literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
