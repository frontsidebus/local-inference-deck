"""The log reader (ARCHITECTURE.md, section 9.14): the engine tool `ask_reader`.

Attackers write part of every security log. With the setting logs.reader_only on, the log connection is in no
run's tool list. A run on a local model asks `ask_reader`; one worker run of its own searches the logs, reads what
it found and fills in a form, and the caller gets only values that code has checked: categories, severities, times,
addresses, counts. The reader sees a sample. The harness takes it from every part of the time range, says what it covers,
and counts over the whole range what the operator's fixed queries match; no model writes or changes any of that. The reader's words and the raw events are in its own run, for the
person who looks at the page.

The reading and the checks are Glovebox, a separate package. It is not part of this repository: the operator puts
the wheel next to the log source, and only the one whose hash is pinned here is loaded.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import importlib
import json
import logging
import re
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import contracts
from ..contracts import HOSTILE, new_id
from . import prompts
from .gateway import GatewayError
from .loop import (
    LIMIT_WORDS, REASON_STOPPED, LimitHit, Outcome, Planned, Run, Stopped, Turn, check_limits, model_call,
    release_delegations, reserve_delegations, until_stop,
)  # fmt: skip
from .orchestrator import WHY_WORDS

log = logging.getLogger("web_harness.engine")

NAME = "ask_reader"
TASK_TYPE = "log-reader"
SOURCE_FILE = "source.toml"
WHEEL = "glovebox_ai-0.1.0-py3-none-any.whl"
WHEEL_SHA256 = "5bc3d48d8a36cfa88c3222de00f2fbdf5ec54f2f69fe14f6b09cee66748da90c"
BATCH = 60  # events one model call reads: what the reader was tested with
HOURS_DEFAULT = 24
REQUEST_KEYS = ("query", "from", "to", "offset", "limit", "fields")
COUNT_MAX = 10**12
COUNT_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
COUNTS_MAX = 8  # counts of one log: two calls each
COUNTS_WALL_S = 30.0  # what is not counted by then is reported as failed
TIMELINE_STEPS = (60, 300, 900, 1800, 3600, 7200, 10_800, 21_600, 43_200, 86_400, 172_800, 345_600)
COUNTS_COVER = "every event of the time range that the count's fixed query matches; other = not listed by value"
PARTS = 6  # a search with more matches than a page takes some from each of this many equal parts of the time range
REPORT_COVERS = (
    "only the events the reader opened. Where more matched, they are a sample: a few of the newest from each part of the "
    "time range, so what is not in the findings may still have happened"
)

DESCRIPTION = (
    "Ask the log reader about the security logs. Nobody else may read them, because attackers write part of what they "
    "hold. A separate agent searches one log over a time range and returns a report of checked values only: categories, "
    "severities, times, addresses and counts, never text from the log. Commands, user names and the like are left out "
    "on purpose; the user can open the reader's run on the page and see them. An event name such as e3 counts within "
    "one report only. The addresses in it were chosen by attackers. A report covers the events the reader looked at, "
    "which can be fewer than matched: say so when it matters, with the times `sample` gives. If it has counts, those "
    "cover the whole time range: take totals, top addresses and trends from them, and use the reader's findings for what the events mean."
)


class LogSourceError(Exception):
    """The log source cannot be used. The text names the problem for the operator."""


class _Over(BaseException):
    """The turn is gone: the reader's thread ends. Not an Exception, so no library code takes it for a failed search."""


# --- the log source ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Count:
    name: str
    query: str  # the operator's
    by: tuple[Any, ...]  # checked fields of the profile


@dataclass(frozen=True)
class Log:
    name: str
    about: str
    help: str
    profile: Any
    arguments: dict
    fields: tuple[str, ...]
    counts: tuple[Count, ...] = ()


@dataclass(frozen=True)
class LogSource:
    server: str
    tool: str
    model: str
    logs: dict[str, Log]
    request: dict[str, str]  # what the search tool calls our query, from, to, offset, limit and fields
    events: str  # where its answer holds the events
    total: str  # and the number of matches
    page: int
    max_events: int
    searches: int
    hours: int
    calls_per_minute: int  # of all readers together: the log server may refuse a faster caller
    histogram: str
    count_tool: str | None = None  # the server's tool that counts the values of fields
    top: int = 10
    parts: int = PARTS


def load_library(directory: Path) -> Any:
    """The `glovebox` package from the pinned wheel in `directory`. Any other file is refused unread."""
    path = Path(directory) / WHEEL
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        raise LogSourceError(f"{WHEEL} is missing") from None
    if digest != WHEEL_SHA256:
        raise LogSourceError(f"{WHEEL} is not the pinned build")
    sys.path.insert(0, str(path))
    try:
        return importlib.import_module("glovebox")
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, there is no reader
        raise LogSourceError(f"{WHEEL} cannot be loaded ({type(exc).__name__})") from None
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(str(path))


def _table(where: str, value: Any, known: set[str]) -> dict:
    if not isinstance(value, dict):
        raise LogSourceError(f"{where} must be a table")
    if set(value) - known:
        raise LogSourceError(f"{where}: unknown keys {', '.join(sorted(map(str, set(value) - known)))}")
    return value


def _text(where: str, table: dict, key: str, default: str | None = None) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise LogSourceError(f"{where}{key} must be a text")
    return value.strip()


def _number(where: str, table: dict, key: str, default: int, top: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top:
        raise LogSourceError(f"{where}{key} must be a whole number from 1 to {top}")
    return value


def _counts(where: str, raw: Any, profile: Any, counting: dict | None) -> tuple[Count, ...]:
    if not isinstance(raw, dict) or len(raw) > COUNTS_MAX:
        raise LogSourceError(f"{where}.counts must be a table of at most {COUNTS_MAX} counts")
    if raw and counting is None:
        raise LogSourceError(f"{where}.counts needs the table counts with the tool that counts")
    checked, out = {c.name: c for c in profile.checked}, []
    for name, entry in raw.items():
        spot = f"{where}.counts.{name}"
        if not COUNT_NAME_RE.fullmatch(name):
            raise LogSourceError(f"{where}.counts: use a-z, 0-9 and _ in a name, 40 characters at most")
        _table(spot, entry, {"query", "by"})
        by = entry.get("by", [])
        if not isinstance(by, list) or len(by) > 4 or not all(isinstance(b, str) and b in checked and checked[b].format != "time" for b in by):
            raise LogSourceError(f"{spot}.by must list at most 4 checked fields of the profile, none of them a time")
        out.append(Count(name, _text(f"{spot}.", entry, "query"), tuple(checked[b] for b in by)))
    return tuple(out)


def load_source(directory: Path, library: Any) -> LogSource:
    """source.toml and the profile of every log, checked. Raises LogSourceError."""
    directory = Path(directory)
    try:
        raw = tomllib.loads((directory / SOURCE_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        raise LogSourceError(f"{SOURCE_FILE} cannot be read") from None
    except tomllib.TOMLDecodeError as exc:
        raise LogSourceError(f"{SOURCE_FILE}: {exc}") from None
    _table(SOURCE_FILE, raw, {"server", "tool", "model", "request", "response", "limits", "counts", "logs"})
    request = _table("request", raw.get("request", {}), set(REQUEST_KEYS))
    response = _table("response", raw.get("response", {}), {"events", "total", "histogram"})
    limits = _table("limits", raw.get("limits", {}), {"events", "searches", "hours", "page", "calls_per_minute", "parts"})
    counting = _table("counts", raw["counts"], {"tool", "top"}) if "counts" in raw else None
    logs: dict[str, Log] = {}
    if not isinstance(raw.get("logs"), dict) or not raw["logs"]:
        raise LogSourceError("logs: at least one log is needed")
    for name, entry in raw["logs"].items():
        where = f"logs.{name}"
        if not contracts.TEAM_NAME_RE.match(name):
            raise LogSourceError(f"{where}: use a-z, 0-9 and dashes, 24 characters at most")
        _table(where, entry, {"about", "help", "profile", "arguments", "fields", "counts"})
        fields, arguments = entry.get("fields"), entry.get("arguments", {})
        if not isinstance(fields, list) or not fields or not all(isinstance(f, str) and f for f in fields):
            raise LogSourceError(f"{where}.fields must be a list of field names")
        if not isinstance(arguments, dict):
            raise LogSourceError(f"{where}.arguments must be a table")
        profile_file = _text(f"{where}.", entry, "profile")
        if Path(profile_file).name != profile_file:
            raise LogSourceError(f"{where}.profile must be a file name")
        try:
            profile = library.load_profile(str(directory / profile_file))
        except Exception as exc:  # noqa: BLE001 - a missing file, bad TOML or a ProfileError: all the operator's to mend
            raise LogSourceError(f"{where}.profile: {type(exc).__name__}: {exc}") from None
        for path in [c.path for c in profile.checked] + [r.path for r in profile.rules]:
            if path not in fields:  # it would be missing from every event, and nobody would notice
                raise LogSourceError(f"{where}: its profile reads {path}, which fields does not list")
        logs[name] = Log(name, _text(f"{where}.", entry, "about"), str(entry.get("help", "")).strip(), profile,
                         dict(arguments), tuple(fields), _counts(where, entry.get("counts", {}), profile, counting))  # fmt: skip
    names = {key: _text("request.", request, key, key) for key in REQUEST_KEYS}
    for entry in logs.values():
        if set(entry.arguments) & set(names.values()):
            raise LogSourceError(f"logs.{entry.name}.arguments sets what the harness sets itself")
    return LogSource(
        server=_text("", raw, "server"), tool=_text("", raw, "tool"), model=_text("", raw, "model"), logs=logs, request=names,
        events=_text("response.", response, "events", "events"), total=_text("response.", response, "total", "total"),
        page=_number("limits.", limits, "page", 25, 100), max_events=_number("limits.", limits, "events", 100, 300),
        searches=_number("limits.", limits, "searches", 6, 20), hours=_number("limits.", limits, "hours", 168, 24 * 90),
        calls_per_minute=_number("limits.", limits, "calls_per_minute", 100, 6000),
        histogram=_text("response.", response, "histogram", "histogram"),
        count_tool=_text("counts.", counting, "tool") if counting is not None else None,
        top=_number("counts.", counting or {}, "top", 10, 20), parts=_number("limits.", limits, "parts", PARTS, 24))  # fmt: skip


def check_model(source: LogSource, index: Any) -> None:
    """The reader's model reads attacker text and nothing stands in for it: local, and not a trusted_input_only one."""
    model = index.models.get(source.model)
    if model is None:
        raise LogSourceError("model is not in the model index")
    if model.frontier or model.trusted_input_only or "tools" not in model.capabilities:
        raise LogSourceError("model must be a local one that can call tools and is not trusted_input_only")


# --- the log server ----------------------------------------------------------------------------------------
class _LogServer:
    """Every call to the log connection, of all readers together, at the pace the log source allows."""

    def __init__(self, deps: Any, source: LogSource):
        self._deps, self._source = deps, source
        self._pause, self._next = 60 / source.calls_per_minute, 0.0

    async def call(self, turn: Turn, tool: str, arguments: dict) -> dict:
        """The answer's JSON object. Raises on anything else; the caller never repeats the text."""
        now = time.monotonic()
        mine = max(now, self._next)
        self._next = mine + self._pause
        if mine > now:
            await until_stop(turn.control, asyncio.sleep(mine - now))
        answer = await until_stop(turn.control, asyncio.wait_for(
            self._deps.toolbox.read_log(self._source.server, tool, arguments), float(self._deps.limits["TOOL_TIMEOUT_S"])))  # fmt: skip
        if not answer.get("ok"):
            raise RuntimeError("the call failed")
        data = json.loads(answer["text"])
        if not isinstance(data, dict):
            raise RuntimeError("the answer has another shape")
        return data


def _whole(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < COUNT_MAX:
        raise ValueError("not a count")
    return value


# --- a sample of the whole time range ----------------------------------------------------------------------
class _Part:
    """One part of the time range for one query: its events, newest first, fetched a page at a time."""

    def __init__(self, start: int, end: int):
        self.start, self.end = start, end
        self.waiting: list[dict] = []
        self.fetched, self.total = 0, None  # total: unknown until the first answer

    @property
    def more(self) -> bool:
        return self.total is None or self.fetched < self.total


class _Search:
    """One query of the reader over the fixed time range, page by page.

    A log server answers newest first, so on a busy log a page is the last few minutes. When more matches than a page
    holds, each page takes turns through equal parts of the range instead; a part with few matches leaves its places to
    the others. `fetch(start, end, offset)` returns (events, matches)."""

    def __init__(self, fetch: Any, start: int, end: int, page: int, parts: int):
        self.fetch, self.start, self.end, self.page = fetch, start, end, page
        parts = max(1, min(parts, page, end - start))
        edges = [start + (end - start) * i // parts for i in range(parts + 1)]
        self.parts = [_Part(a, b) for a, b in reversed(list(zip(edges, edges[1:])))]
        self.pages: list[list[dict]] = []
        self.total: int | None = None
        self.plain: bool | None = None  # everything fits on a page, or the server does not say how much there is

    async def get(self, page: int) -> list[dict]:
        """The page, or the next one when the reader skips some. The same page again is the same events."""
        if page <= len(self.pages):
            return self.pages[page - 1]
        if self.plain is None:
            found, self.total = await self.fetch(self.start, self.end, 0)
            self.plain = self.total is None or self.total <= self.page or len(self.parts) == 1
            events = found if self.plain else await self._spread()
        elif self.plain:
            events, self.total = await self.fetch(self.start, self.end, len(self.pages) * self.page)
        else:
            events = await self._spread()
        self.pages.append(events)
        return events

    async def _spread(self) -> list[dict]:
        taken: dict[int, list[dict]] = {i: [] for i in range(len(self.parts))}
        left, moved = self.page, True
        try:
            while left and moved:
                moved = False
                for i, part in enumerate(self.parts):
                    if not part.waiting and part.more:
                        found, total = await self.fetch(part.start, part.end, part.fetched)
                        part.waiting, part.fetched = found, part.fetched + len(found)
                        part.total = total if found and total is not None else part.fetched
                    if left and part.waiting:
                        taken[i].append(part.waiting.pop(0))
                        left, moved = left - 1, True
        except BaseException:  # a failed page takes nothing: the next try gets these events
            for i, events in taken.items():
                self.parts[i].waiting[:0] = events
            raise
        return [event for events in taken.values() for event in events]


# --- counts over the whole time range ----------------------------------------------------------------------
class _Counting:
    """The operator's counts for one time range. Each number and each value is checked and made anew here."""

    def __init__(self, turn: Turn, source: LogSource, entry: Log, start: int, end: int, library: Any, server: _LogServer):
        self.turn, self.source, self.entry, self.start, self.end = turn, source, entry, start, end
        self.library, self.server = library, server
        self.done: dict[str, dict] = {}

    async def go(self) -> None:
        async def every() -> None:
            for count in self.entry.counts:
                try:
                    self.done[count.name] = await self._one(count)
                except Stopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - never its text, which may quote a log
                    log.warning("the log reader could not count (%s)", type(exc).__name__)

        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(every(), COUNTS_WALL_S)

    def failed(self) -> list[str]:
        return [c.name for c in self.entry.counts if c.name not in self.done]

    async def _one(self, count: Count) -> dict:
        source, names = self.source, self.source.request
        scope = {**self.entry.arguments, names["query"]: count.query, names["from"]: self.start, names["to"]: self.end}
        # One event comes along, because a search tool may not allow none. It is dropped here.
        found = await self.server.call(self.turn, source.tool, {**scope, names["limit"]: 1, names["fields"]: [self.entry.fields[0]]})
        out: dict[str, Any] = {"total": _whole(found[source.total])}
        line = self._timeline(found.get(source.histogram))
        if out["total"] and line:
            out["timeline"] = line
        if out["total"] and count.by:
            answer = await self.server.call(self.turn, source.count_tool or "", {
                **scope, names["fields"]: [c.path for c in count.by], "size": source.top})  # fmt: skip
            out["by"] = {c.name: self._values(c, answer["facets"][c.path], out["total"]) for c in count.by}
        return out

    def _values(self, checked: Any, answer: dict, total: int) -> dict:
        if "error" in answer:
            raise ValueError("not counted")
        listed: dict[str, int] = {}
        for pair in answer["values"][: self.source.top]:
            value = self.library.checked_value(checked.format, pair["value"], checked.allowed)
            if value is not None:
                listed[str(value)] = listed.get(str(value), 0) + _whole(pair["count"])
        ordered = dict(sorted(listed.items(), key=lambda item: -item[1]))
        # Past the top, without the field, or a value that is not what the field may hold.
        return {"listed": ordered, "other": max(0, total - sum(ordered.values()))}

    def _timeline(self, answer: Any) -> dict | None:
        """The server's histogram in at most 25 steps, or None when it gave none that can be used."""
        try:
            interval = _whole(answer["interval_s"])
            points = [(_whole(b["t"]), _whole(b["count"])) for b in answer["buckets"]]
        except (KeyError, TypeError, ValueError):
            return None
        step = next((s for s in TIMELINE_STEPS if interval and s % interval == 0 and (self.end - self.start) / s <= 24), None)
        if step is None or not points:
            return None
        first = self.start // step
        counts = [0] * (self.end // step - first + 1)
        for moment, number in points:
            place = max(moment, self.start) // step - first
            if place >= len(counts):
                return None
            counts[place] += number
        return {"from": _iso(first * step), "step_minutes": step // 60, "counts": counts}


# --- one reading -------------------------------------------------------------------------------------------
class _Bridge:
    """Runs the engine's coroutines for the library, which is ordinary blocking code in a thread of its own."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._over = False
        self._future: Any = None

    def call(self, function: Any, *args: Any) -> Any:
        """In the thread: the coroutine's result, or its exception."""
        with self._lock:
            if self._over:
                raise _Over()
            future = self._future = asyncio.run_coroutine_threadsafe(function(*args), self._loop)
        try:
            return future.result()
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            raise _Over() from None

    def close(self) -> None:
        with self._lock:
            self._over = True
            if self._future is not None:
                self._future.cancel()


class _Reading:
    """One reader run: its model calls, its searches and the events that show both on the page."""

    def __init__(self, turn: Turn, run: Run, source: LogSource, entry: Log, start: int, end: int, library: Any, server: _LogServer):
        self.server = server
        self.turn, self.run, self.source, self.entry = turn, run, source, entry
        self.start, self.end, self.library = start, end, library
        self.open: list[dict] = []  # the reader's calls that have no result yet
        self.searches: list[dict] = []
        self.queries: dict[str, _Search] = {}
        self.failed_searches = 0
        self.limit: LimitHit | None = None
        self.trouble = ""
        self._bridge = _Bridge()

    # what the library calls, in its thread
    def _ask(self, messages: list[dict], tools: list[dict]) -> dict:
        try:
            return self._bridge.call(self._model, messages, tools)
        except LimitHit as hit:
            self.limit = hit
            raise self.library.ModelError("limit") from None
        except GatewayError as exc:
            self.trouble = f"gateway error: {exc.message}"
            raise self.library.ModelError("gateway") from None

    def search(self, query: str, page: int) -> list[dict]:
        return self._bridge.call(self._search, query, page)

    def _read(self, question: str) -> Any:
        box = self.library.Glovebox(self.entry.profile, self._ask, limits=self.library.Limits(
            batch=BATCH, events=self.source.max_events, searches=self.source.searches,
            steps=self.source.searches + 4))  # fmt: skip
        return box.investigate(self, self._task(question))

    def _task(self, question: str) -> str:
        text = (f"{question.strip()}\n\nThe log: {self.entry.about}\nTime range: {_iso(self.start)} to {_iso(self.end)}. It is "
                "fixed: leave the time out of your queries.")  # fmt: skip
        if self.source.parts > 1:
            text += (" One page already holds events from every part of that range, so look at different things: give each part "
                     "of the question a query of its own before you ask for a second page of one.")  # fmt: skip
        return text + (f"\nSearching: {self.entry.help}" if self.entry.help else "")

    async def go(self, question: str) -> Any:
        """The library's Result. A cancelled task does not leave before its thread has ended."""
        thread = asyncio.ensure_future(asyncio.to_thread(self._read, question))
        try:
            return await asyncio.shield(thread)
        except asyncio.CancelledError:
            self._bridge.close()
            await asyncio.gather(thread, return_exceptions=True)
            raise

    # on the engine's loop
    async def _model(self, messages: list[dict], tools: list[dict]) -> dict:
        turn, run = self.turn, self.run
        await self._results(messages)
        check_limits(turn, run)
        run.steps += 1
        await turn.emit({"type": "step.started", "run_id": run.id, "step": run.steps})
        run.head, run.entries, run.tools_payload = messages, [], tools
        asm = await model_call(turn, run)
        calls = asm.tool_calls()
        given = {t["function"]["name"] for t in tools}
        for call in calls:
            name, known = call["function"]["name"], call["function"]["name"] in given
            opened = {"call_id": call["id"], "id": new_id("tool_call"), "known": known, "since": turn.deps.clock()}
            self.open.append(opened)
            await turn.emit({"type": "tool.started", "run_id": run.id, "tool_call_id": opened["id"], "call_id": call["id"],
                             "name": name, "server": None, "arguments": contracts.display_arguments(name, call["function"]["arguments"]),
                             "decision": "run" if known else "deny", "rule": "none" if known else "not_offered",
                             "step": run.steps})  # fmt: skip
            if known and name not in run.tools_used:
                run.tools_used.append(name)
        return {"role": "assistant", "content": asm.text or None, "tool_calls": calls, "finish_reason": asm.finish_reason}

    async def _results(self, messages: list[dict]) -> None:
        """What the library answered to the calls of the last step: it is in the messages of the next one."""
        answers = {m.get("tool_call_id"): str(m.get("content") or "") for m in messages if m.get("role") == "tool"}
        for opened in [o for o in self.open if o["call_id"] in answers]:
            await self._close(opened, answers[opened["call_id"]])

    async def _close(self, opened: dict, text: str, status: str = "ok") -> None:
        self.open.remove(opened)
        if not opened["known"]:
            status, text = "denied", "denied: this tool was not offered to this run"
        limits = self.turn.deps.limits
        cap, shown = int(limits["TOOL_RESULT_CHARS"]), int(limits["TOOL_PREVIEW_CHARS"])
        spent = max(0, int(round((self.turn.deps.clock() - opened["since"]) * 1000)))
        self.run.tool_ms += spent
        await self.turn.emit({
            "type": "tool.completed", "run_id": self.run.id, "tool_call_id": opened["id"], "status": status,
            "preview": text[:shown], "result_chars": len(text), "truncated": len(text) > cap,
            "data_class": HOSTILE if status == "ok" else None, "duration_ms": spent,
            "error": {"code": "not_offered", "message": text} if status == "denied" else None, "child_run_id": None,
            "timing": {"queue_ms": 0, "approval_ms": 0, "exec_ms": spent}, "artifact": None,
            contracts.PRIVATE_KEY: {"result": text[:cap]}})  # fmt: skip

    async def finish(self, status: str = "ok") -> None:
        for opened in list(self.open):
            await self._close(opened, "taken" if status == "ok" else "cancelled: the turn was stopped", status)

    async def _search(self, query: str, page: int) -> list[dict]:
        """One search in the fixed log and time range. The query is the reader's, which has read attacker text."""
        turn, source, names = self.turn, self.source, self.source.request
        if turn.tool_calls >= turn.max_tool_calls:
            raise RuntimeError("the turn's tool calls are used up")
        turn.tool_calls += 1

        async def fetch(start: int, end: int, offset: int) -> tuple[list[dict], int | None]:
            data = await self.server.call(turn, source.tool, {
                **self.entry.arguments, names["query"]: query, names["from"]: start, names["to"]: end,
                names["limit"]: source.page, names["offset"]: offset, names["fields"]: list(self.entry.fields)})  # fmt: skip
            found, total = data[source.events], data.get(source.total)
            if not isinstance(found, list) or not all(isinstance(event, dict) for event in found):
                raise RuntimeError("the answer has another shape")
            whole = isinstance(total, int) and not isinstance(total, bool) and 0 <= total < COUNT_MAX
            return found, total if whole else None

        if query not in self.queries:
            self.queries[query] = _Search(fetch, self.start, self.end, source.page, source.parts)
        search = self.queries[query]
        self.failed_searches += 1  # until it has worked
        found = await search.get(page)
        self.failed_searches -= 1
        self.searches.append({"matched": search.total, "returned": len(found)})
        return found

    def sample(self, result: Any) -> dict:
        """What part of the time range the opened events cover. The records are raw: only their number and their times,
        each checked by the library, leave this function."""
        records = list(result.human.unsafe_for_models()["records"].values())
        path = next((c.path for c in self.entry.profile.checked if c.format == "time"), None)
        times = [t for r in records if path and (t := _moment(self.library.checked_value("time", _at(r, path)))) is not None]
        out: dict[str, Any] = {"events": len(records)}
        if times:
            out |= {"oldest": _iso(min(times)), "newest": _iso(max(times))}
            parts, span = self.source.parts, max(1, self.end - self.start)
            per = [0] * parts
            for moment in times:
                per[min(parts - 1, max(0, (moment - self.start) * parts // span))] += 1
            out["events_in_each_part_of_the_range"] = per  # oldest part first
        return out


def _at(record: dict, path: str) -> Any:
    """The value at a dotted path. A key that itself holds the dots is found first, as the library does it."""
    if path in record:
        return record[path]
    value: Any = record
    for step in path.split("."):
        value = value.get(step) if isinstance(value, dict) else None
    return value


def _moment(checked: Any) -> int | None:
    """Unix seconds of a time the library has checked."""
    try:
        moment = datetime.fromisoformat(checked)
        return int((moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def _iso(moment: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


# --- the tool ----------------------------------------------------------------------------------------------
class AskReader:
    def __init__(self, deps: Any, source: LogSource, library: Any):
        self.deps, self.source, self.library = deps, source, library
        self.server = _LogServer(deps, source)
        self.spec = {"name": NAME, "description": DESCRIPTION, "parameters": {
            "type": "object", "additionalProperties": False, "required": ["log", "question"], "properties": {
                "log": {"type": "string", "enum": list(source.logs),
                        "description": "The log to read. " + "; ".join(f"{n}: {entry.about}" for n, entry in source.logs.items())},
                "question": {"type": "string", "description": "What to find out, self-contained: the reader does not see this conversation."},
                "hours": {"type": "integer", "minimum": 1, "maximum": source.hours,
                          "description": f"Length of the time range in hours. Default {HOURS_DEFAULT}."},
                "ended_hours_ago": {"type": "integer", "minimum": 0, "maximum": 24 * 90,
                                    "description": "When the time range ended, in hours before now. Default 0."}}}}  # fmt: skip

    def _refusal(self, run: Run) -> tuple[str, str] | None:
        """(rule, reason) when the report may not go to this run: it holds values an attacker chose."""
        if run.role != "root" or self.deps.settings.get("logs.reader_only") is not True:
            return "not_offered", "this tool was not offered to this run"
        if run.trusted_input_only:
            return "trusted_input", "the report holds values from outside, which this model may not read"
        if run.frontier_bound and self.deps.toolbox.frontier_block([HOSTILE]):
            return "frontier", "the report holds values attackers chose, which may not go to a frontier model"
        return None

    def offered(self, turn: Turn, run: Run) -> bool:
        return turn.mode in ("single", "orchestrator") and self._refusal(run) is None

    async def decide(self, turn: Turn, run: Run, planned: Planned) -> dict:
        refusal = self._refusal(run)
        if refusal:
            return {"action": "deny", "rule": refusal[0], "reason": refusal[1]}
        args, most = planned.args or {}, int(self.deps.limits["DELEGATE_GOAL_CHARS"])
        name, question = args.get("log"), args.get("question")
        hours, ago = args.get("hours", HOURS_DEFAULT), args.get("ended_hours_ago", 0)
        problem = None
        if not isinstance(name, str) or name not in self.source.logs:
            problem = "log must be one of " + ", ".join(self.source.logs)
        elif not isinstance(question, str) or not question.strip() or len(question) > most:
            problem = f"question must be a text of at most {most} characters"
        elif isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= self.source.hours:
            problem = f"hours must be a whole number from 1 to {self.source.hours}"
        elif isinstance(ago, bool) or not isinstance(ago, int) or not 0 <= ago <= 24 * 90:
            problem = f"ended_hours_ago must be a whole number from 0 to {24 * 90}"
        if problem:
            return {"action": "deny", "reason": f"invalid arguments: {problem}", "rule": "invalid_arguments", "status": "error"}
        model = self.deps.index.models[self.source.model]
        health = getattr(self.deps.gateway, "health", None)
        why = self.deps.pricing.unavailable(model) or (health.usable(model.id) if health is not None else None)
        if why:
            return {"action": "deny", "rule": "model_unavailable", "status": "error",
                    "reason": f"error: the log reader cannot run: {model.id} {WHY_WORDS.get(why, 'is not available')}"}  # fmt: skip
        if not reserve_delegations(turn, run, 1):
            return {"action": "deny", "reason": "delegation limit reached", "rule": "limit"}
        end = int(self.deps.clock()) - ago * 3600
        planned.plan = {"log": self.source.logs[name], "question": question, "start": max(0, end - hours * 3600), "end": max(1, end)}
        return {"action": "run", "reason": "", "rule": "none"}

    async def execute(self, turn: Turn, parent: Run, planned: Planned) -> Outcome:
        deps, plan = self.deps, planned.plan
        now, wall = deps.clock(), float(deps.limits["LIMIT_WORKER_WALL_S"])
        # The run of every call the library makes. No chain: nothing stands in for the reader's model.
        run = Run(id=new_id("run"), role="worker", model=deps.index.models[self.source.model], max_steps=self.source.searches + 4,
                  started=now, deadline=min(turn.deadline, now + wall), interactive=False, frontier_bound=parent.frontier_bound,
                  selectors=[], taint=set(parent.taint) | {HOSTILE}, known_urls=set(), parent=parent, task_type=TASK_TYPE,
                  goal=plan["question"], delegate_call_id=planned.tool_call_id, granted=now, wall_s=wall, cap=turn.deadline)  # fmt: skip
        scope = (self.source, plan["log"], plan["start"], plan["end"], self.library, self.server)
        reading, counting = _Reading(turn, run, *scope), _Counting(turn, *scope)
        await turn.emit({"type": "run.started", "run_id": run.id, "parent_run_id": parent.id, "role": "worker", "model": run.model.id,
                         "task_type": TASK_TYPE, "goal": plan["question"][:500], "delegate_call_id": planned.tool_call_id,
                         "max_steps": run.max_steps, "taint": sorted(run.taint)})  # fmt: skip
        await turn.emit({"type": "run.tools", "run_id": run.id, "offered": ["log_search", "submit_analysis"], "withheld": []})
        result = None
        try:
            await counting.go()
            result = await reading.go(plan["question"])
        except Stopped:
            run.status, run.reason = "cancelled", REASON_STOPPED
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never its text, which may quote a log
            log.error("the log reader failed (%s)", type(exc).__name__)
            run.reason = "internal error"
        await reading.finish("cancelled" if run.status == "cancelled" else "ok")
        outcome = self._outcome(run, reading, counting, result, plan)
        if run.steps == 0:
            release_delegations(turn, 1)
        if reading.limit is not None:
            hit = reading.limit
            await turn.emit({"type": "limit.hit", "scope": hit.scope, "run_id": run.id, "limit": hit.limit, "value": hit.value, "max": hit.maximum})
        await turn.emit({"type": "run.completed", "run_id": run.id, "status": run.status, "reason": run.reason, "steps": run.steps,
                         "usage": dict(run.usage), "cost_usd": round(run.cost, 8), "model_answered": run.answered, "fallback": False,
                         "timing": {"queue_ms": run.queue_ms, "model_ms": run.model_ms, "tool_ms": run.tool_ms,
                                    "duration_ms": max(0, int(round((deps.clock() - run.started) * 1000)))},
                         "taint": sorted(run.taint)})  # fmt: skip
        return outcome

    def _outcome(self, run: Run, reading: _Reading, counting: _Counting, result: Any, plan: dict) -> Outcome:
        """What the caller gets: the library's safe report and numbers of our own. Sets the run's status."""
        if run.status == "cancelled":
            text = "cancelled: the turn was stopped"
            return Outcome(status="cancelled", result=text, content=text, child_run_id=run.id, stopped=True)
        safe = result.safe if result is not None else None
        # "Nothing found" is an answer only when a search has worked.
        blind = safe is not None and safe.status == "no_events" and not reading.searches
        if safe is None or blind or safe.status == "failed":
            why = (LIMIT_WORDS[reading.limit.limit] if reading.limit else reading.trouble or run.reason
                   or ("the logs could not be searched" if blind else "the reader gave no usable analysis"))  # fmt: skip
            run.status, run.reason = "limit" if reading.limit else "failed", why
            text = f"error: no report on the logs: {why}. This says nothing about what the logs hold."
            return Outcome(status="error", result=text, content=text, error={"code": "worker_failed", "message": why}, child_run_id=run.id)
        run.status = "limit" if reading.limit else "completed"
        run.reason = LIMIT_WORDS[reading.limit.limit] if reading.limit else None
        report = {"log": plan["log"].name, "from": _iso(plan["start"]), "to": _iso(plan["end"])}
        if plan["log"].counts:  # first: they stay whole if the text is cut
            report |= {"counts_cover": COUNTS_COVER, "counts": counting.done, "failed_counts": counting.failed()}
        report |= {"report_covers": REPORT_COVERS, "sample": reading.sample(result), "searches": reading.searches,
                   "failed_searches": reading.failed_searches, "report": safe.to_dict()}  # fmt: skip
        text = json.dumps(report, separators=(",", ":"))
        cap = int(self.deps.limits["TOOL_RESULT_CHARS"])
        return Outcome(status="ok", result=text[:cap], content=prompts.tool_content(NAME, None, text[:cap]), data_class=HOSTILE,
                       truncated=len(text) > cap, child_run_id=run.id, taint=frozenset({HOSTILE}))  # fmt: skip


def build(deps: Any, directory: Path | None, library: Any = None) -> dict[str, AskReader]:
    """{"ask_reader": …}, or {} with the reason in `deps.log_reader_problem`. `library`: a test's stand-in."""
    if directory is None or not (Path(directory) / SOURCE_FILE).is_file():
        deps.log_reader_problem = f"there is no log source ({SOURCE_FILE})"
        return {}
    try:
        library = library or load_library(Path(directory))
        source = load_source(Path(directory), library)
        check_model(source, deps.index)
        try:
            deps.toolbox.reserve_logs(source.server)
        except ValueError as exc:
            raise LogSourceError(str(exc)) from None
    except LogSourceError as exc:
        deps.log_reader_problem = str(exc)[:300]
        log.error("the log reader is not available: %s", deps.log_reader_problem)
        return {}
    return {NAME: AskReader(deps, source, library)}
