"""
spark_traces: one JSON document per LiteLLM call, shipped to Quickwit (walter/traces).

Loaded only when the traces stack is on (SPARK_TRACES_HOST in site.env): litellm.yaml then lists
`spark_traces.proxy_handler_instance` as a callback and the gateway compose file mounts this file
and sets SPARK_TRACES_URL. With the stack off this file is not installed and nothing imports it.

What is shipped (index spark-llm-calls, walter/traces/indexes/spark-llm-calls.yaml): the model the
client asked for, the model group and deployment that answered, the key alias and its kind, token
counts, cost, latency, status and error, the frontier-breaker marker, and the FULL request and
response content (messages, system prompt, tool calls). The content is private: it stays on the
backend, in Quickwit's data dir. Two things are left out because they are large and repeat on every
call: inline image/audio/file data (replaced by a "[<kind> omitted, N bytes]" note) and tool
definitions (only the tool names are kept; SPARK_TRACES_TOOL_SCHEMAS=1 keeps the definitions).

Never in the way of a request:
  - the logging callbacks only take references and put them on a bounded queue (put_nowait). A full
    queue drops the event and counts it; nothing waits.
  - one daemon thread builds the documents (JSON, truncation) and POSTs them to Quickwit's ingest
    API in small batches with a short timeout. A failed POST drops the batch and counts it: no
    retry, so a Quickwit that is down costs one short timeout per batch in this thread and nothing
    on the request path.
  - every entry point catches everything. A bug here loses a trace, never a model call.
Counters (shipped, dropped because the queue was full, dropped because the POST failed, dropped
because a document could not be built) are logged at most once a minute while something is dropped
and once every ten minutes otherwise: "spark_traces: shipped=.. dropped_queue=.. dropped_post=..".

Environment (set by walter/gateway/compose.yaml):
  SPARK_TRACES_URL           Quickwit REST base, e.g. http://<backend wg ip>:7280. Empty: disabled.
  SPARK_TRACES_INDEX         default spark-llm-calls
  SPARK_TRACES_QUEUE         max queued calls (default 256)
  SPARK_TRACES_TIMEOUT       seconds per POST (default 5)
  SPARK_TRACES_MAX_FIELD     max characters of the request text and of the response text (default 2000000);
                             longer content is cut in the middle and the document says truncated: true
  SPARK_TRACES_TOOL_SCHEMAS  "1": keep full tool definitions in the request
"""

import collections
import datetime
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import urllib.request

from litellm.integrations.custom_logger import CustomLogger

log = logging.getLogger("LiteLLM Proxy")

FRONTIER_PREFIX = "frontier/"
FRONTIER_FALLBACK_TAG = "spark_frontier_fallback"      # spark_hooks.FRONTIER_FALLBACK_TAG
BATCH_MAX_DOCS = 20
BATCH_MAX_BYTES = 8 * 1024 * 1024
SEEN_MAX = 1024
# keys whose string value is inline binary content (OpenAI image_url.url data: URLs, input_audio.data,
# file.file_data, Anthropic source.data)
_BINARY_KEYS = ("data", "file_data", "b64_json")
_DATA_URL_PREFIX = "data:"


def _env_int(name, default):
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if math.isfinite(v) else None


def _get(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _plain(obj, depth=0):
    """obj as JSON-serializable data (pydantic models, dataclasses and unknown objects included)."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if depth > 40:
        return "[nested too deep]"
    if isinstance(obj, dict):
        return {str(k): _plain(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_plain(v, depth + 1) for v in obj]
    for attr in ("model_dump", "dict", "to_dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return _plain(fn(), depth + 1)
            except Exception:
                continue
    if isinstance(obj, (bytes, bytearray)):
        return "[%d bytes]" % len(obj)
    return str(obj)


def strip_binary(obj):
    """Replace inline binary content (data: URLs, base64 payloads) by a short note. Returns a copy."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, str) and (v.startswith(_DATA_URL_PREFIX) or (k in _BINARY_KEYS and len(v) > 256)):
                kind = v[len(_DATA_URL_PREFIX):v.find(";")] if v.startswith(_DATA_URL_PREFIX) and ";" in v[:80] else k
                out[k] = "[%s omitted, %d bytes]" % (kind, len(v))
            else:
                out[k] = strip_binary(v)
        return out
    if isinstance(obj, list):
        return [strip_binary(v) for v in obj]
    return obj


def _tool_names(tools):
    names = []
    if isinstance(tools, list):
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function")
            name = fn.get("name") if isinstance(fn, dict) else None
            name = name or t.get("name") or t.get("type")
            if isinstance(name, str):
                names.append(name)
    return names


def _content_text(content):
    """Readable text of a message content (a string, or a list of typed parts)."""
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                t = p.get("type")
                if isinstance(p.get("text"), str):
                    parts.append(p["text"])
                elif isinstance(p.get("thinking"), str):
                    parts.append("[thinking] " + p["thinking"])
                elif t == "tool_use":
                    parts.append("[tool_use %s] %s" % (p.get("name"), json.dumps(p.get("input"), ensure_ascii=False, default=str)))
                elif t == "tool_result":
                    parts.append("[tool_result] " + _content_text(p.get("content")))
                elif t in ("function_call", "custom_tool_call"):
                    parts.append("[tool_call %s] %s" % (p.get("name"), p.get("arguments") or p.get("input") or ""))
                elif t in ("function_call_output", "custom_tool_call_output"):
                    parts.append("[tool_result] " + _content_text(p.get("output")))
                elif isinstance(p.get("content"), (str, list)):
                    parts.append(_content_text(p["content"]))
                elif t:
                    parts.append("[%s]" % t)
    elif isinstance(content, dict):
        return _content_text([content])
    return "\n".join(x for x in parts if x)


def _tool_calls_text(calls):
    out = []
    if isinstance(calls, list):
        for c in calls:
            fn = _get(c, "function")
            name = _get(fn, "name") or _get(c, "name")
            args = _get(fn, "arguments") or _get(c, "arguments") or _get(c, "input")
            if not isinstance(args, str):
                args = json.dumps(_plain(args), ensure_ascii=False, default=str)
            out.append("[tool_call %s] %s" % (name, args))
    return out


def request_text(messages, system=None):
    """The request as readable text: one "[role] text" block per message, system prompt first."""
    blocks = []
    if system:
        blocks.append("[system] " + _content_text(system))
    if isinstance(messages, str):
        blocks.append("[user] " + messages)
    elif isinstance(messages, list):
        for m in messages:
            if isinstance(m, str):
                blocks.append(m)
                continue
            if not isinstance(m, dict):
                continue
            role = m.get("role") or m.get("type") or "message"
            body = [_content_text(m.get("content"))] if m.get("content") is not None else []
            body += _tool_calls_text(m.get("tool_calls"))
            if m.get("type") in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output", "reasoning"):
                body.append(_content_text([m]))
            text = "\n".join(x for x in body if x)
            if text:
                blocks.append("[%s] %s" % (role, text))
    return "\n\n".join(blocks)


def response_parts(resp):
    """(text, reasoning, tool call names, finish reason) of a chat, messages or responses result."""
    text, reasoning, tools, finish = [], [], [], None
    resp = resp if isinstance(resp, dict) else {}
    for ch in resp.get("choices") or []:                      # chat / text completions
        if not isinstance(ch, dict):
            continue
        finish = finish or ch.get("finish_reason")
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        if isinstance(ch.get("text"), str):
            text.append(ch["text"])
        if msg.get("content") is not None:
            text.append(_content_text(msg["content"]))
        if isinstance(msg.get("reasoning_content"), str):
            reasoning.append(msg["reasoning_content"])
        for c in msg.get("tool_calls") or []:
            name = _get(_get(c, "function"), "name")
            if isinstance(name, str):
                tools.append(name)
        text += _tool_calls_text(msg.get("tool_calls"))
    if isinstance(resp.get("content"), list):                 # anthropic messages
        finish = finish or resp.get("stop_reason")
        for p in resp["content"]:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "thinking" and isinstance(p.get("thinking"), str):
                reasoning.append(p["thinking"])
            elif p.get("type") == "tool_use":
                tools.append(str(p.get("name")))
                text.append(_content_text([p]))
            else:
                text.append(_content_text([p]))
    if isinstance(resp.get("output"), list):                  # responses API
        finish = finish or resp.get("status")
        for item in resp["output"]:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "reasoning":
                reasoning.append(_content_text(item.get("summary") or item.get("content") or []))
            elif t in ("function_call", "custom_tool_call"):
                tools.append(str(item.get("name")))
                text.append(_content_text([item]))
            else:
                text.append(_content_text(item.get("content")))
    return ("\n".join(x for x in text if x), "\n".join(x for x in reasoning if x), tools,
            finish if isinstance(finish, str) else None)


def clip(text, limit):
    """(text cut in the middle to at most `limit` characters, whether it was cut)."""
    if not isinstance(text, str) or len(text) <= limit:
        return text, False
    half = max(1, (limit - 80) // 2)
    return "%s\n[... %d characters omitted by spark_traces ...]\n%s" % (text[:half], len(text) - 2 * half, text[-half:]), True


def _rfc3339(t):
    if isinstance(t, datetime.datetime):
        if t.tzinfo is None:
            t = t.astimezone()          # LiteLLM passes naive local datetimes
        t = t.astimezone(datetime.timezone.utc)
    elif _num(t) is not None:
        t = datetime.datetime.fromtimestamp(float(t), datetime.timezone.utc)
    else:
        t = datetime.datetime.now(datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def _seconds(t):
    if isinstance(t, datetime.datetime):
        return t.timestamp()
    return _num(t)


def route_class(model):
    """local | frontier | lab | host | other, from the model name the request was routed to."""
    if not isinstance(model, str) or not model:
        return "other"
    m = model.lower()
    segs = [s for s in m.replace("local/", "").replace("openai/", "").split("/") if s]
    if any(s == "lab" or s.startswith("lab-") for s in segs):
        return "lab"
    if m.startswith(FRONTIER_PREFIX):
        return "frontier"
    if m.startswith("host/"):
        return "host"
    return "local"


def key_kind(meta):
    """The key's class: provision-keys.py's metadata.kind, with the lab / sandbox / orchestrator marks."""
    if not isinstance(meta, dict):
        return None
    kind = meta.get("kind") if isinstance(meta.get("kind"), str) else None
    if meta.get("lab_tools") is True:
        return "lab-sandbox"
    if "frontier_budget_usd" in meta:
        return "orchestrator"
    if meta.get("lab") is True:
        return (kind + "+lab") if kind else "lab"
    return kind


def _fallback_requested(metadata, call_id):
    """The frontier/ model the client asked for when the breaker answered locally, else None."""
    if isinstance(metadata, dict) and isinstance(metadata.get(FRONTIER_FALLBACK_TAG), str):
        return metadata[FRONTIER_FALLBACK_TAG]
    hooks = sys.modules.get("spark_hooks")
    lookup = getattr(hooks, "fallback_requested", None)
    if callable(lookup) and isinstance(call_id, str):
        try:
            got = lookup(call_id)
            return got if isinstance(got, str) else None
        except Exception:
            return None
    return None


def build_doc(kwargs, response_obj, start_time, end_time, status, max_field=2000000, tool_schemas=False):
    """One spark-llm-calls document from LiteLLM's logging arguments. Pure: no I/O."""
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    slo = kwargs.get("standard_logging_object")
    slo = slo if isinstance(slo, dict) else {}
    lp = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
    md = {}
    for field in ("litellm_metadata", "metadata"):       # /v1/messages and /v1/responses use litellm_metadata
        if isinstance(lp.get(field), dict):
            md = {**md, **lp[field]}
    smd = slo.get("metadata") if isinstance(slo.get("metadata"), dict) else {}
    call_id = kwargs.get("litellm_call_id") or slo.get("id")
    op = kwargs.get("optional_params") if isinstance(kwargs.get("optional_params"), dict) else {}

    group = slo.get("model_group") or md.get("model_group") or kwargs.get("model")
    fallback = _fallback_requested(md, call_id)
    requested = fallback or group
    hidden = slo.get("hidden_params") if isinstance(slo.get("hidden_params"), dict) else {}

    doc = {
        "timestamp": _rfc3339(end_time if end_time is not None else slo.get("endTime")),
        "call_id": call_id if isinstance(call_id, str) else None,
        "trace_id": slo.get("trace_id") if isinstance(slo.get("trace_id"), str) else None,
        "status": "failure" if status == "failure" or slo.get("status") == "failure" else "success",
        "call_type": slo.get("call_type") or kwargs.get("call_type"),
        "model_requested": requested,
        "model_group": group,
        "model_served": slo.get("model") or kwargs.get("model"),
        "provider": slo.get("custom_llm_provider") or kwargs.get("custom_llm_provider"),
        "route_class": route_class(requested if fallback is None else group),
        "frontier_fallback": fallback is not None,
        "frontier_fallback_from": fallback,
        "key_alias": smd.get("user_api_key_alias") or md.get("user_api_key_alias"),
        "key_kind": key_kind(md.get("user_api_key_metadata") or md.get("user_api_key_auth_metadata")),
        "end_user": slo.get("end_user") or None,
        "stream": bool(slo.get("stream") if slo.get("stream") is not None else kwargs.get("stream")),
        "cache_hit": bool(slo.get("cache_hit")) if slo.get("cache_hit") is not None else None,
    }
    api_base = slo.get("api_base") or hidden.get("api_base") or lp.get("api_base")
    if isinstance(api_base, str) and api_base:
        doc["api_base"] = api_base.split("?")[0]
    ua = slo.get("user_agent") or smd.get("user_agent")
    if isinstance(ua, str) and ua:
        doc["user_agent"] = ua[:300]
    route = smd.get("user_api_key_request_route")
    if isinstance(route, str) and route:
        doc["request_route"] = route[:200]

    # tokens, cost, time
    usage = _get(response_obj, "usage")
    def tok(*names):
        for src in (slo, usage):
            for n in names:
                v = _num(_get(src, n)) if src is not None else None
                if v is not None:
                    return int(v)
        return None
    doc["prompt_tokens"] = tok("prompt_tokens", "input_tokens")
    doc["completion_tokens"] = tok("completion_tokens", "output_tokens")
    doc["total_tokens"] = tok("total_tokens")
    if doc["total_tokens"] is None and doc["prompt_tokens"] is not None and doc["completion_tokens"] is not None:
        doc["total_tokens"] = doc["prompt_tokens"] + doc["completion_tokens"]
    for name, details, key in (("cached_tokens", "prompt_tokens_details", "cached_tokens"),
                               ("reasoning_tokens", "completion_tokens_details", "reasoning_tokens")):
        v = _num(_get(_get(usage, details), key)) if usage is not None else None
        if v is None and name == "cached_tokens" and usage is not None:
            v = _num(_get(usage, "cache_read_input_tokens"))
        if v is not None:
            doc[name] = int(v)
    cost = _num(slo.get("response_cost"))
    if cost is None:
        cost = _num(kwargs.get("response_cost"))
    doc["cost_usd"] = float(cost) if cost is not None else None
    t0 = _seconds(start_time) if start_time is not None else _num(slo.get("startTime"))
    t1 = _seconds(end_time) if end_time is not None else _num(slo.get("endTime"))
    if t0 is not None and t1 is not None and t1 >= t0:
        doc["duration_ms"] = round((t1 - t0) * 1000.0, 1)
    first = _seconds(kwargs.get("completion_start_time")) or _num(slo.get("completionStartTime"))
    if t0 is not None and first is not None and first >= t0 and doc["stream"]:
        doc["ttft_ms"] = round((first - t0) * 1000.0, 1)
    if doc.get("duration_ms") and doc["completion_tokens"] and doc["duration_ms"] > 0:
        gen_ms = doc["duration_ms"] - doc.get("ttft_ms", 0.0)
        if gen_ms > 0:
            doc["tokens_per_s"] = round(doc["completion_tokens"] / (gen_ms / 1000.0), 2)

    # error
    if doc["status"] == "failure":
        info = slo.get("error_information") if isinstance(slo.get("error_information"), dict) else {}
        exc = kwargs.get("exception")
        code = info.get("error_code") or _get(exc, "status_code")
        doc["error_code"] = str(code) if code not in (None, "") else None
        doc["error_class"] = info.get("error_class") or (type(exc).__name__ if exc is not None else None)
        msg = slo.get("error_str") or info.get("error_message") or (str(exc) if exc is not None else None)
        doc["error_message"] = clip(msg, 8000)[0] if isinstance(msg, str) else None

    # content
    truncated = False
    messages = slo.get("messages")
    if messages in (None, "", [], {}):
        messages = kwargs.get("messages") if kwargs.get("messages") is not None else kwargs.get("input")
    if isinstance(messages, dict) and "messages" in messages:      # some call types log the whole request body
        op = {**messages, **op}
        messages = messages.get("messages")
    system = op.get("system") if op.get("system") is not None else op.get("instructions")
    messages = strip_binary(_plain(messages))
    system = strip_binary(_plain(system))
    if system is not None and isinstance(messages, list):
        # /v1/messages: LiteLLM already logs the system prompt as the first message
        st = _content_text(system)
        if any(isinstance(m, dict) and m.get("role") in ("system", "developer")
               and _content_text(m.get("content")) == st for m in messages):
            system = None
    tools = _plain(op.get("tools"))
    doc["tools"] = _tool_names(tools) or None
    doc["message_count"] = len(messages) if isinstance(messages, list) else (1 if messages else 0)
    doc["request_text"], cut = clip(request_text(messages, system), max_field)
    truncated |= cut
    request = {"messages": messages}
    if system is not None:
        request["system"] = system
    for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "max_output_tokens", "tool_choice",
              "reasoning_effort", "response_format", "stop", "thinking"):
        if op.get(k) is not None:
            request[k] = _plain(op[k])
    if tool_schemas and tools:
        request["tools"] = tools

    resp = slo.get("response")
    if resp in (None, "", [], {}):
        resp = response_obj
    resp = strip_binary(_plain(resp))
    if isinstance(resp, str):
        resp = {"choices": [{"message": {"role": "assistant", "content": resp}}]}
    text, reasoning, called, finish = response_parts(resp)
    doc["response_text"], cut = clip(text, max_field)
    doc["response_text"] = doc["response_text"] or None      # a failure has no response: leave the field out
    truncated |= cut
    if reasoning:
        doc["reasoning_text"], cut = clip(reasoning, max_field)
        truncated |= cut
    doc["tool_calls"] = called or None
    doc["finish_reason"] = finish
    served = _get(resp, "model")
    if isinstance(served, str) and served:
        doc["response_model"] = served

    # exact request/response, stored but not indexed; dropped when the readable text was already cut
    raw_req = json.dumps(request, ensure_ascii=False, default=str)
    raw_resp = json.dumps(resp, ensure_ascii=False, default=str) if resp is not None else None
    if len(raw_req) <= max_field:
        doc["request_json"] = raw_req
    else:
        truncated = True
    if raw_resp is not None and len(raw_resp) <= max_field:
        doc["response_json"] = raw_resp
    elif raw_resp is not None:
        truncated = True
    doc["truncated"] = truncated
    return {k: v for k, v in doc.items() if v is not None}


class TraceShipper:
    """Bounded queue + one daemon thread that POSTs NDJSON batches to Quickwit's ingest API."""

    def __init__(self, url=None, index=None, max_queue=None, timeout=None, opener=None):
        self.url = (url if url is not None else os.environ.get("SPARK_TRACES_URL", "")).rstrip("/")
        self.index = index or os.environ.get("SPARK_TRACES_INDEX", "") or "spark-llm-calls"
        self.timeout = timeout or _env_int("SPARK_TRACES_TIMEOUT", 5)
        self.max_field = _env_int("SPARK_TRACES_MAX_FIELD", 2000000)
        self.tool_schemas = os.environ.get("SPARK_TRACES_TOOL_SCHEMAS", "") == "1"
        self.queue = queue.Queue(maxsize=max_queue or _env_int("SPARK_TRACES_QUEUE", 256))
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never through a proxy
        self.shipped = self.dropped_queue = self.dropped_post = self.dropped_build = 0
        self._reported = (0, 0, 0, 0)
        self._seen = collections.OrderedDict()      # (call id, status) of recent events: LiteLLM can log one twice
        self._last_report = time.monotonic()
        self._thread = None
        self._lock = threading.Lock()

    @property
    def enabled(self):
        return bool(self.url)

    def submit(self, kwargs, response_obj, start_time, end_time, status):
        """Queue one call. Never blocks, never raises."""
        try:
            if not self.enabled:
                return False
            call_id = kwargs.get("litellm_call_id") if isinstance(kwargs, dict) else None
            if isinstance(call_id, str):
                with self._lock:
                    if (call_id, status) in self._seen:
                        return False
                    self._seen[(call_id, status)] = True
                    while len(self._seen) > SEEN_MAX:
                        self._seen.popitem(last=False)
            self.queue.put_nowait((kwargs, response_obj, start_time, end_time, status))
            self._ensure_thread()
            return True
        except queue.Full:
            self.dropped_queue += 1
            return False
        except Exception:
            self.dropped_build += 1
            return False

    def _ensure_thread(self):
        t = self._thread
        if t is not None and t.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="spark-traces", daemon=True)
                self._thread.start()

    def _build(self, item):
        try:
            doc = build_doc(*item, max_field=self.max_field, tool_schemas=self.tool_schemas)
            return json.dumps(doc, ensure_ascii=False, default=str).encode("utf-8", "replace")
        except Exception as e:
            self.dropped_build += 1
            log.debug("spark_traces: document not built: %r", e)
            return None

    def _post(self, lines):
        body = b"\n".join(lines) + b"\n"
        req = urllib.request.Request("%s/api/v1/%s/ingest" % (self.url, self.index), data=body, method="POST",
                                     headers={"content-type": "application/x-ndjson"})
        ok, rejected = False, 0
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                ok = 200 <= r.status < 300
                try:        # Quickwit answers 200 even when it refused some documents
                    rejected = int(json.loads(r.read(65536)).get("num_rejected_docs") or 0)
                except Exception:
                    rejected = 0
        except Exception as e:
            log.debug("spark_traces: ingest failed: %r", e)
        if ok:
            rejected = max(0, min(rejected, len(lines)))
            self.shipped += len(lines) - rejected
            self.dropped_post += rejected
        else:
            self.dropped_post += len(lines)
        return ok

    def drain_once(self, wait=1.0):
        """Build and POST one batch of what is queued. Returns the number of documents handled."""
        lines, size = [], 0
        try:
            item = self.queue.get(timeout=wait)
        except queue.Empty:
            return 0
        while True:
            line = self._build(item)
            item = None
            if line is not None:
                lines.append(line)
                size += len(line)
            if len(lines) >= BATCH_MAX_DOCS or size >= BATCH_MAX_BYTES:
                break
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
        if lines:
            self._post(lines)
        return len(lines)

    def report(self, force=False):
        now = (self.shipped, self.dropped_queue, self.dropped_post, self.dropped_build)
        if now == self._reported:
            return
        dropping = now[1:] != self._reported[1:]
        age = time.monotonic() - self._last_report
        if not (force or (dropping and age >= 60) or age >= 600):
            return
        self._reported, self._last_report = now, time.monotonic()
        (log.warning if dropping else log.info)(
            "spark_traces: shipped=%d dropped_queue=%d dropped_post=%d dropped_build=%d (index %s)", *now, self.index)

    def _run(self):
        while True:
            try:
                self.drain_once()
                self.report()
            except Exception as e:      # the thread must not die
                log.debug("spark_traces: worker error: %r", e)
                time.sleep(1)


shipper = TraceShipper()


class SparkTraces(CustomLogger):
    """Success and failure logging only: no pre-call hook, nothing on the request path."""

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        shipper.submit(kwargs, response_obj, start_time, end_time, "success")

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        shipper.submit(kwargs, response_obj, start_time, end_time, "failure")

    # sync variants: LiteLLM uses them for non-async SDK calls
    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        shipper.submit(kwargs, response_obj, start_time, end_time, "success")

    def log_failure_event(self, kwargs, response_obj, start_time, end_time):
        shipper.submit(kwargs, response_obj, start_time, end_time, "failure")


proxy_handler_instance = SparkTraces()
if shipper.enabled:
    log.info("spark_traces: shipping LLM call traces to %s (index %s)", shipper.url, shipper.index)
else:
    log.warning("spark_traces: loaded but SPARK_TRACES_URL is empty: nothing is shipped")
