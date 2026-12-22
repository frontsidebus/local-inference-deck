"""A small in-memory stand-in for the parts of Quickwit 0.9 the traces console uses.

Its response shapes were copied from a real quickwit/quickwit:0.9.3 with these two indexes: descending
sort unless `sort_by` starts with "-", date_histogram keys in milliseconds, min/max over the datetime
field in nanoseconds, `key_as_string` on boolean terms, percentiles as `{"values": {"50.0": ..}}`, a
parse error as HTTP 400 `{"message": "failed to parse query: ..."}`. Both indexes are `mode: dynamic`,
so a field that does not exist matches nothing and is NOT an error (seen on the real one).

It understands enough of the query language for the console's own queries and the tests: `*`, `f:*`,
`f:value`, `f:"phrase"`, `f:>n` (`>=`, `<`, `<=`), `f:[a TO b]`, `f:IN [a b]`, AND / OR / NOT and
parentheses. Matching follows the tokenizer each field has in walter/traces/indexes/*.yaml, read at
import: a `raw` field matches only its whole value; a `default` field is cut into lower-cased
alphanumeric runs and a term or phrase matches those tokens in sequence.
"""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

_TOKEN = re.compile(r'\s*(\(|\)|AND\b|OR\b|NOT\b|[A-Za-z_][\w.\-]*:(?:IN\s*\[[^\]]*\]|\[[^\]]*\]|"(?:[^"\\]|\\.)*"|\*|[^\s()]+)|\*)')
_SEARCH = re.compile(r"^/api/v1/([^/]+)/search$")
_DESCRIBE = re.compile(r"^/api/v1/indexes/([^/]+)/describe$")
_INTERVAL = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_MAPPINGS = Path(__file__).resolve().parents[1] / "indexes"


def _load() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    tokenized: dict[str, set[str]] = {}
    fast: dict[str, set[str]] = {}
    for p in sorted(_MAPPINGS.glob("*.yaml")):
        cfg = yaml.safe_load(p.read_text())
        maps = cfg["doc_mapping"]["field_mappings"]
        tokenized[cfg["index_id"]] = {m["name"] for m in maps if m.get("tokenizer") == "default"}
        fast[cfg["index_id"]] = {m["name"] for m in maps if m.get("fast")}
    return tokenized, fast


TOKENIZED, FAST = _load()


def parse_ts(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def iso(t: float) -> str:
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (d.microsecond // 1000)


def as_list(v: Any) -> list[Any]:
    return [] if v is None else v if isinstance(v, list) else [v]


def words(text: str) -> list[str]:
    """Quickwit's `default` tokenizer: split on anything that is not a letter or digit, lower-case."""
    return re.findall(r"[^\W_]+", text.lower())


def _has_phrase(haystack: list[str], needle: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def _text(v: Any) -> str:
    return ("true" if v else "false") if isinstance(v, bool) else str(v)


class QueryError(ValueError):
    pass


def _tokens(q: str) -> list[str]:
    out, pos = [], 0
    while pos < len(q):
        if q[pos:].strip() == "":
            break
        m = _TOKEN.match(q, pos)
        if not m:
            raise QueryError(q)
        out.append(m.group(1))
        pos = m.end()
    return out


def _num(s: str) -> float:
    try:
        return float(s)
    except ValueError:
        raise QueryError(s) from None


def compile_query(q: str, tokenized: set[str] | frozenset[str] = frozenset()) -> Callable[[dict[str, Any]], bool]:
    toks = _tokens(q)
    pos = 0

    def peek():
        return toks[pos] if pos < len(toks) else None

    def take():
        nonlocal pos
        pos += 1
        return toks[pos - 1]

    def expr():
        left = term_and()
        while peek() == "OR":
            take()
            right = term_and()
            left = (lambda a, b: lambda d: a(d) or b(d))(left, right)
        return left

    def term_and():
        left = unary()
        while peek() == "AND" or (peek() not in (None, ")", "OR")):
            if peek() == "AND":
                take()
            right = unary()
            left = (lambda a, b: lambda d: a(d) and b(d))(left, right)
        return left

    def unary():
        t = peek()
        if t is None:
            raise QueryError(q)
        if t == "NOT":
            take()
            inner = unary()
            return lambda d: not inner(d)
        if t == "(":
            take()
            inner = expr()
            if peek() != ")":
                raise QueryError(q)
            take()
            return inner
        if t in (")", "AND", "OR"):
            raise QueryError(q)
        take()
        if t == "*":
            return lambda d: True
        name, _, value = t.partition(":")
        if value == "*":
            return lambda d: d.get(name) not in (None, [], "")
        if m := re.fullmatch(r"(<=|>=|<|>)(-?[\d.]+)", value):
            op = {"<": float.__lt__, "<=": float.__le__, ">": float.__gt__, ">=": float.__ge__}[m.group(1)]
            n = _num(m.group(2))
            return lambda d: any(isinstance(v, (int, float)) and not isinstance(v, bool) and op(float(v), n) for v in as_list(d.get(name)))
        if m := re.fullmatch(r"\[\s*(\S+)\s+TO\s+(\S+)\s*\]", value):
            lo, hi = _num(m.group(1)), _num(m.group(2))
            return lambda d: any(isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi for v in as_list(d.get(name)))
        if m := re.fullmatch(r"IN\s*\[([^\]]*)\]", value):
            wanted = set(m.group(1).split())
            return lambda d: any(_text(v) in wanted for v in as_list(d.get(name)))
        if value.startswith("["):
            raise QueryError(q)
        if value.startswith('"'):
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if name in tokenized:
            want = words(value)
            return lambda d: any(_has_phrase(words(str(v)), want) for v in as_list(d.get(name)))
        return lambda d: any(_text(v) == value for v in as_list(d.get(name)))

    fn = expr()
    if pos != len(toks):
        raise QueryError(q)
    return fn


def _numbers(docs: list[dict[str, Any]], field: str) -> list[float]:
    return [float(v) for d in docs for v in as_list(d.get(field)) if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _times(docs: list[dict[str, Any]], field: str) -> list[float]:
    return [t for d in docs if (t := parse_ts(d.get(field))) is not None]


def _agg(spec: dict[str, Any], docs: list[dict[str, Any]], fast: set[str]) -> dict[str, Any]:
    sub = spec.get("aggs", {})
    kind = next(k for k in spec if k != "aggs")
    field = spec[kind].get("field")
    if field not in fast:
        raise QueryError(f"field `{field}` is not a fast field")
    if kind == "terms":
        size = spec["terms"].get("size", 10)
        groups: dict[Any, list[dict[str, Any]]] = {}
        for d in docs:
            for v in as_list(d.get(field)):
                groups.setdefault(v, []).append(d)
        rows = []
        for k, v in groups.items():
            b: dict[str, Any] = {"key": int(k) if isinstance(k, bool) else k, "doc_count": len(v)}
            if isinstance(k, bool):
                b["key_as_string"] = "true" if k else "false"
            b.update({n: _agg(s, v, fast) for n, s in sub.items()})
            rows.append(b)
        order = spec["terms"].get("order")
        if order:
            (by, direction), = order.items()
            rows.sort(key=lambda b: (b[by]["value"] if by in b and b[by]["value"] is not None else 0), reverse=direction == "desc")
        else:
            rows.sort(key=lambda b: (-b["doc_count"], str(b["key"])))
        return {"buckets": rows[:size], "sum_other_doc_count": sum(b["doc_count"] for b in rows[size:]), "doc_count_error_upper_bound": 0}
    if kind == "date_histogram":
        iv = spec["date_histogram"]["fixed_interval"]
        step = int(iv[:-1]) * _INTERVAL[iv[-1]]
        groups2: dict[int, list[dict[str, Any]]] = {}
        for d in docs:
            t = parse_ts(d.get("timestamp"))
            if t is not None:
                groups2.setdefault(int(t // step) * step, []).append(d)
        return {"buckets": [{"key": float(k * 1000), "doc_count": len(v), **{n: _agg(s, v, fast) for n, s in sub.items()}}
                            for k, v in sorted(groups2.items())]}  # fmt: skip
    if kind in ("min", "max"):
        ts = _times(docs, field) if field == "timestamp" else _numbers(docs, field)
        scale = 1e9 if field == "timestamp" else 1
        return {"value": (min(ts) if kind == "min" else max(ts)) * scale if ts else None}
    if kind == "sum":
        return {"value": float(sum(_numbers(docs, field)))}
    if kind == "cardinality":
        return {"value": float(len({str(v) for d in docs for v in as_list(d.get(field))}))}
    if kind == "percentiles":
        vals = sorted(_numbers(docs, field))
        out = {}
        for p in spec["percentiles"]["percents"]:
            out[f"{float(p)}"] = vals[min(len(vals) - 1, int(round((p / 100) * (len(vals) - 1))))] if vals else None
        return {"values": out}
    raise QueryError("unsupported aggregation")


class FakeQuickwit:
    def __init__(self) -> None:
        self.docs: dict[str, list[dict[str, Any]]] = {i: [] for i in TOKENIZED}
        self.requests: list[tuple[str, str, Any]] = []
        self.fail_index: str | None = None
        self.reject_query: Callable[[str], bool] | None = None  # answer 400 the way a parse error does
        self.ready = True
        self.raise_timeout = False

    def add(self, index: str, *docs: dict[str, Any]) -> None:
        self.docs[index].extend(docs)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def searches(self) -> list[tuple[str, dict[str, Any]]]:
        return [(_SEARCH.match(p).group(1), b) for m, p, b in self.requests if m == "POST" and _SEARCH.match(p)]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, body))
        if self.raise_timeout:
            raise httpx.ReadTimeout("slow", request=request)
        if request.method == "GET" and path == "/health/readyz":
            return httpx.Response(200 if self.ready else 503, json=self.ready)
        m = _DESCRIBE.match(path)
        if request.method == "GET" and m:
            return self._describe(m.group(1))
        m = _SEARCH.match(path)
        if request.method == "POST" and m:
            return self._search(m.group(1), body or {})
        return httpx.Response(404, json={"message": "route not found"})

    def _missing(self, index: str) -> httpx.Response | None:
        if index not in self.docs or index == self.fail_index:
            return httpx.Response(404, json={"message": f'could not find indexes matching the IDs `["{index}"]`'})
        return None

    def _describe(self, index: str) -> httpx.Response:
        if (r := self._missing(index)) is not None:
            return r
        ts = _times(self.docs[index], "timestamp")
        return httpx.Response(200, json={
            "index_id": index, "num_published_splits": 1, "size_published_splits": 1024 * len(ts),
            "num_published_docs": len(self.docs[index]), "timestamp_field_name": "timestamp",
            "min_timestamp": int(min(ts)) if ts else None, "max_timestamp": int(max(ts)) if ts else None,
        })  # fmt: skip

    def _search(self, index: str, body: dict[str, Any]) -> httpx.Response:
        if (r := self._missing(index)) is not None:
            return r
        try:
            if self.reject_query is not None and self.reject_query(body.get("query", "*")):
                raise QueryError(body.get("query"))
            match = compile_query(body.get("query", "*"), TOKENIZED[index])
        except QueryError:
            return httpx.Response(400, json={"message": f"failed to parse query: `{body.get('query')}`"})
        lo, hi = body.get("start_timestamp"), body.get("end_timestamp")
        docs = []
        for d in self.docs[index]:
            t = parse_ts(d.get("timestamp"))
            if t is None or (lo is not None and t < lo) or (hi is not None and t >= hi):
                continue
            if match(d):
                docs.append(d)
        sort_by = str(body.get("sort_by", "timestamp"))
        asc, field = sort_by.startswith("-"), sort_by.lstrip("-")
        if field not in FAST[index]:
            return httpx.Response(400, json={"message": f"sort by field on type text is currently not supported `{field}`"})

        def sort_key(d: dict[str, Any]) -> tuple[int, float]:
            v = parse_ts(d.get(field)) if field == "timestamp" else d.get(field)
            return (0, 0.0) if not isinstance(v, (int, float)) else (1, float(v))

        present = sorted((d for d in docs if sort_key(d)[0]), key=lambda d: sort_key(d)[1], reverse=not asc)
        docs = present + [d for d in docs if not sort_key(d)[0]]  # documents without the field come last
        off, n = body.get("start_offset", 0), body.get("max_hits", 20)
        out: dict[str, Any] = {
            "num_hits": len(docs), "hits": json.loads(json.dumps(docs[off : off + n])),
            "elapsed_time_micros": 1234, "errors": [],
        }  # fmt: skip
        if body.get("aggs"):
            try:
                out["aggregations"] = {name: _agg(spec, docs, FAST[index]) for name, spec in body["aggs"].items()}
            except QueryError as e:
                return httpx.Response(400, json={"message": str(e)})
        return httpx.Response(200, json=out)
