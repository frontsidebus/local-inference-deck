"""Environment and hard limits. Every cap the API enforces is a named constant here."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

LLM_CALLS = "spark-llm-calls"
AGENT_EVENTS = "spark-agent-events"
# The only indexes the console will ever name in a Quickwit URL path.
INDEXES: tuple[str, ...] = (LLM_CALLS, AGENT_EVENTS)

MAX_HITS = 500  # the most documents any one Quickwit request asks for
# Rows per result page. An LLM-call document carries a whole prompt and response and can be megabytes.
PAGE_MAX: dict[str, int] = {LLM_CALLS: 100, AGENT_EVENTS: 500}
PAGE_DEFAULT = 25
MAX_OFFSET = 10_000  # deepest page start
MAX_QUERY_LEN = 2_000
MAX_RANGE_S = 92 * 86_400  # widest time range any endpoint accepts (the default retention is 90 days)
DEFAULT_RANGE_S = 86_400
FUTURE_SLACK_S = 300  # tolerated clock skew for `to`
MAX_HISTOGRAM_BUCKETS = 120
MAX_FACET_FIELDS = 12
MAX_FACET_SIZE = 20
MAX_BODY_BYTES = 16 * 1024  # request bodies are small JSON objects
QW_CONCURRENCY = 8
QW_TIMEOUT_S = 20.0
QW_CONNECT_TIMEOUT_S = 2.0
# A page of LLM calls carries every hit's full prompt and response from Quickwit to the console (its
# search API cannot leave fields out). The answer is read up to this size; a page that is larger is
# refused with a message that says to ask for fewer rows.
QW_MAX_RESPONSE_BYTES = 96 * 1024 * 1024

# What a hit keeps of a long text field in a result page; the whole document is one request away.
HIT_TEXT_CHARS = 400
# Never sent in a result page (the exact request and response as JSON strings): only with the document.
HIT_OMIT_FIELDS: frozenset[str] = frozenset({"request_json", "response_json"})
# The longest a single text field of a whole document is sent to the browser.
DOC_TEXT_CHARS = 600_000

# Overview
OVERVIEW_TOP_TERMS = 12  # models, key aliases and tools listed
OVERVIEW_TOP_CALLS = 8  # slowest, most expensive, recent errors

# Sessions
MAX_SESSIONS = 200
DEFAULT_SESSIONS = 50
SESSION_EVENTS_MAX = 500  # events of one session shown in its timeline
SESSION_CALLS_MAX = 100  # LLM calls listed for the session's time window
SESSION_WINDOW_SLACK_S = 5  # the window is widened by this on both sides
SESSION_ALIASES_MAX = 12
EVENT_TEXT_CHARS = 8_000  # the shipper already cuts every text at 8,000 characters

# Natural-language question -> query (translate.py)
ASK_TEXT_MIN = 3
ASK_TEXT_MAX = 300  # characters of the question
ASK_QUERY_MAX = 600  # characters of a query the model may write
ASK_MAX_TOKENS = 600  # the answer: a short JSON object
ASK_REASONING_TOKENS = 2_048  # added on top for a model that cannot turn reasoning off
ASK_TIMEOUT_S = 60.0  # per attempt, of at most two; the edge allows this request 150 s
ASK_EXPLANATION_CHARS = 240
ASK_CONCURRENCY = 2  # questions waiting on the model at once; one more is refused
ASK_UNITS: dict[str, int] = {"minutes": 60, "hours": 3_600, "days": 86_400}
ASK_MAX_AMOUNT = 10_000
ASK_PERIODS: tuple[str, ...] = ("keep", "last", "today", "yesterday")
RANGE_PRESETS: dict[str, int] = {"15m": 900, "1h": 3_600, "6h": 21_600, "24h": 86_400, "7d": 604_800, "30d": 2_592_000}

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}$")  # an alias; never a `frontier/` or other routed name
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@\-]{0,63}$")
FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,95}$")
DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")  # call ids, event ids, session ids
URL_RE = re.compile(r"^http://[A-Za-z0-9.\-\[\]:]+(/v1)?$")

# Histogram interval ladder: (seconds, Quickwit fixed_interval).
INTERVALS: tuple[tuple[int, str], ...] = (
    (10, "10s"), (30, "30s"), (60, "1m"), (300, "5m"), (900, "15m"), (1800, "30m"),
    (3600, "1h"), (10_800, "3h"), (21_600, "6h"), (43_200, "12h"), (86_400, "1d"),
)  # fmt: skip


def read_key(path: Path) -> tuple[str, str]:
    """(key, problem). No file is the documented way to run without the model: no problem to report.
    A problem names the file, never its content."""
    try:
        raw = path.read_text(encoding="utf-8", errors="strict").strip()
    except FileNotFoundError:
        return "", ""
    except (OSError, UnicodeError):
        return "", f"the key file {path.name} cannot be read"
    if not raw:
        return "", f"the key file {path.name} is empty"
    if any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in raw) or len(raw) > 512:
        return "", f"the key file {path.name} does not hold one key"
    return raw, ""


@dataclass(frozen=True)
class Settings:
    quickwit_url: str = "http://127.0.0.1:7280"
    bind: str = "127.0.0.1:3400"
    # The gateway's OpenAI-compatible base (…/v1), the model alias and the console's own virtual key.
    # The question box is off unless all three are present; everything else works without them.
    ask_url: str = ""
    ask_model: str = ""
    ask_key: str = field(default="", repr=False)
    ask_problem: str = ""  # why it is off although something was configured
    # The alias of that key. The console's own translation calls are recorded under it like any other
    # call; the Overview leaves them out unless asked.
    console_alias: str = "traces-console"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        url = e.get("QUICKWIT_URL", cls.quickwit_url).rstrip("/")
        if not re.match(r"^http://[A-Za-z0-9.\-\[\]:]+$", url):
            raise ValueError("QUICKWIT_URL must be http://host[:port] with no path")
        alias = e.get("CONSOLE_KEY_ALIAS", cls.console_alias).strip()
        if not ALIAS_RE.match(alias):
            raise ValueError("CONSOLE_KEY_ALIAS is not a key alias")
        ask_url, model = e.get("LITELLM_URL", "").strip().rstrip("/"), e.get("ASK_MODEL", "").strip()
        key_file = e.get("LITELLM_KEY_FILE", "").strip()
        key, problem = read_key(Path(key_file)) if key_file else ("", "")
        if e.get("ASK_DISABLED", "").strip() == "1":
            ask_url, model, key, problem = "", "", "", "natural-language search is switched off (ASK_DISABLED=1)"
        elif not key:
            ask_url, model = "", ""
            problem = problem or "natural-language search is off: the console has no gateway key"
        elif not ask_url or not URL_RE.match(ask_url):
            ask_url, model, key, problem = "", "", "", "natural-language search is off: LITELLM_URL must be http://host:port/v1"
        elif not MODEL_RE.match(model):
            ask_url, model, key, problem = "", "", "", "natural-language search is off: ASK_MODEL is not a model alias"
        return cls(quickwit_url=url, bind=e.get("BIND", cls.bind), ask_url=ask_url, ask_model=model, ask_key=key,
                   ask_problem=problem, console_alias=alias)  # fmt: skip
