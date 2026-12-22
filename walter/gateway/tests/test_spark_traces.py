"""Unit tests for walter/gateway/hooks/spark_traces.py: the trace logger never blocks or fails a call.

Run: python3 -m pytest walter/gateway/tests/test_spark_traces.py -q -p no:cacheprovider
LiteLLM is not needed (its CustomLogger base class is stubbed) and nothing leaves the machine: the
Quickwit side is a local http.server on 127.0.0.1, a closed port, or a fake opener.
"""
import asyncio
import datetime
import http.server
import importlib.util
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
WALTER = HERE.parents[1]
HOOK = WALTER / "gateway" / "hooks" / "spark_traces.py"
INDEX = WALTER / "traces" / "indexes" / "spark-llm-calls.yaml"


def _load():
    if "litellm.integrations.custom_logger" not in sys.modules:
        litellm = types.ModuleType("litellm")
        integrations = types.ModuleType("litellm.integrations")
        custom_logger = types.ModuleType("litellm.integrations.custom_logger")
        custom_logger.CustomLogger = type("CustomLogger", (), {})
        sys.modules.update({"litellm": litellm, "litellm.integrations": integrations,
                            "litellm.integrations.custom_logger": custom_logger})
    spec = importlib.util.spec_from_file_location("spark_traces_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


T = _load()
T0 = datetime.datetime(2026, 12, 22, 10, 0, 0, tzinfo=datetime.timezone.utc)
T1 = T0 + datetime.timedelta(seconds=2)


def call(call_id="c-1", model="coder", content="find the zebrafinch", **extra):
    """kwargs as LiteLLM hands them to a log callback (the parts build_doc reads)."""
    kw = {
        "litellm_call_id": call_id, "model": "openai/" + model, "call_type": "acompletion",
        "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": content}],
        "litellm_params": {"metadata": {"user_api_key_alias": "hermes", "user_api_key_metadata": {"kind": "harness"}},
                           "proxy_server_request": {"body": {"model": model}, "url": "http://x/v1/chat/completions"}},
        "standard_logging_object": {
            "model": "openai/" + model, "model_group": model, "prompt_tokens": 11, "completion_tokens": 5,
            "total_tokens": 16, "response_cost": 0.0, "status": "success", "call_type": "acompletion",
            "metadata": {"user_api_key_alias": "hermes"},
        },
    }
    kw.update(extra)
    return kw


RESPONSE = {"model": "coder", "choices": [{"finish_reason": "stop", "message": {
    "role": "assistant", "content": "a small bird", "reasoning_content": "think"}}],
    "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}}


class FakeResp:
    def __init__(self, status=200, body=b'{"num_docs_for_processing": 1}'):
        self.status, self._body = status, body

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, result=None):
        self.requests, self.result = [], result or FakeResp()

    def open(self, req, timeout=None):
        self.requests.append((req.full_url, req.data, timeout, dict(req.header_items())))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def shipper(opener=None, **kw):
    kw.setdefault("url", "http://127.0.0.1:9")
    s = T.TraceShipper(opener=opener or FakeOpener(), **kw)
    s._ensure_thread = lambda: None        # tests drive drain_once() themselves
    return s


# --- the document -----------------------------------------------------------------------------

def test_build_doc_carries_metadata_and_full_content():
    d = T.build_doc(call(), RESPONSE, T0, T1, "success")
    assert d["call_id"] == "c-1" and d["status"] == "success"
    assert d["model_requested"] == "coder" and d["model_group"] == "coder" and d["model_served"] == "openai/coder"
    assert d["key_alias"] == "hermes" and d["key_kind"] == "harness" and d["route_class"] == "local"
    assert (d["prompt_tokens"], d["completion_tokens"], d["total_tokens"]) == (11, 5, 16)
    assert d["cost_usd"] == 0.0 and d["duration_ms"] == 2000.0
    assert d["frontier_fallback"] is False and "frontier_fallback_from" not in d
    assert "find the zebrafinch" in d["request_text"] and "be brief" in d["request_text"]
    assert d["response_text"] == "a small bird" and d["reasoning_text"] == "think"
    assert d["finish_reason"] == "stop" and d["truncated"] is False
    assert d["timestamp"].startswith("2026-12-22T10:00:02")
    json.dumps(d)                                          # serializable as it is


def test_every_field_is_declared_in_the_index():
    """The index is dynamic, but a field build_doc writes must have an explicit mapping (type, fast, tokenizer)."""
    declared = {f["name"] for f in yaml.safe_load(INDEX.read_text())["doc_mapping"]["field_mappings"]}
    docs = [T.build_doc(call(), RESPONSE, T0, T1, "success"),
            T.build_doc(call(stream=True, optional_params={"tools": [{"type": "function", "function": {"name": "get_weather"}}]}),
                        RESPONSE, T0, T1, "failure"),
            T.build_doc(call(litellm_params={"metadata": {"spark_frontier_fallback": "frontier/opus"}}),
                        RESPONSE, T0, T1, "success")]
    written = set().union(*docs)
    assert written <= declared, sorted(written - declared)
    assert {"timestamp", "request_text", "response_text", "key_alias", "model_requested", "cost_usd",
            "duration_ms", "status", "frontier_fallback"} <= written


def test_frontier_fallback_marker_from_metadata_and_from_the_hook_lookup(monkeypatch):
    kw = call(litellm_params={"metadata": {"spark_frontier_fallback": "frontier/opus"},
                              "proxy_server_request": {"body": {"model": "frontier/opus"}}})
    d = T.build_doc(kw, RESPONSE, T0, T1, "success")
    assert d["frontier_fallback"] is True and d["frontier_fallback_from"] == "frontier/opus"
    assert d["model_requested"] == "frontier/opus" and d["model_group"] == "coder"
    assert d["route_class"] == "local"                     # what answered, not what was asked for
    # /v1/messages loses the metadata tag: spark_hooks keeps the call id -> requested model
    hooks = types.ModuleType("spark_hooks")
    hooks.fallback_requested = lambda call_id: "frontier/sonnet" if call_id == "c-9" else None
    monkeypatch.setitem(sys.modules, "spark_hooks", hooks)
    d = T.build_doc(call("c-9"), RESPONSE, T0, T1, "success")
    assert d["frontier_fallback"] is True and d["frontier_fallback_from"] == "frontier/sonnet"
    assert T.build_doc(call("c-8"), RESPONSE, T0, T1, "success")["frontier_fallback"] is False


def test_images_and_base64_are_replaced_by_a_note():
    blob = "A" * 50000
    msgs = [{"role": "user", "content": [{"type": "text", "text": "what is this"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64," + blob}}]}]
    d = T.build_doc(call(messages=msgs), RESPONSE, T0, T1, "success")
    text = json.dumps(d)
    assert blob[:200] not in text and "omitted" in text and "what is this" in d["request_text"]
    assert len(text) < 5000


def test_tool_definitions_are_reduced_to_names_unless_asked():
    tools = [{"type": "function", "function": {"name": "get_weather", "description": "D" * 500,
                                               "parameters": {"type": "object", "properties": {}}}}]
    d = T.build_doc(call(optional_params={"tools": tools}), RESPONSE, T0, T1, "success")
    assert d["tools"] == ["get_weather"] and "DDDD" not in json.dumps(d)
    d = T.build_doc(call(optional_params={"tools": tools}), RESPONSE, T0, T1, "success", tool_schemas=True)
    assert "DDDD" in json.dumps(d)


def test_long_content_is_cut_and_flagged():
    d = T.build_doc(call(content="x" * 5000), RESPONSE, T0, T1, "success", max_field=1000)
    assert d["truncated"] is True and len(d["request_text"]) < 1200
    assert "request_json" not in d                          # the raw copy is dropped rather than cut mid-JSON


def test_failure_document():
    exc = RuntimeError("upstream said no")
    exc.status_code = 404
    kw = call(exception=exc)
    kw["standard_logging_object"].update(status="failure", error_str="upstream said no")
    d = T.build_doc(kw, None, T0, T1, "failure")
    assert d["status"] == "failure" and "upstream said no" in d["error_message"]
    assert d["error_class"] == "RuntimeError" and str(d["error_code"]) == "404"
    assert "response_text" not in d


@pytest.mark.parametrize("kwargs", [None, {}, {"messages": "not a list"}, {"standard_logging_object": 7},
                                    {"litellm_params": None, "messages": [None, 3, {"content": object()}]}])
def test_build_doc_survives_malformed_input(kwargs):
    d = T.build_doc(kwargs, object(), None, None, "failure")
    assert d["status"] == "failure" and isinstance(d["timestamp"], str)


def test_the_key_itself_is_never_in_the_document():
    kw = call()
    client, upstream = "client-key-not-real", "upstream-key-not-real"         # placeholders, not key formats
    kw["litellm_params"]["metadata"].update(user_api_key=client, user_api_key_hash="hash-abc")
    kw["litellm_params"]["proxy_server_request"]["headers"] = {"authorization": "Bearer " + client}
    kw["api_key"] = upstream
    text = json.dumps(T.build_doc(kw, RESPONSE, T0, T1, "success"))
    assert client not in text and upstream not in text and "hash-abc" not in text
    assert "authorization" not in text.lower()


# --- shipping: never on the request path --------------------------------------------------------

def test_disabled_without_a_url():
    s = T.TraceShipper(url="", opener=FakeOpener())
    assert not s.enabled and s.submit(call(), RESPONSE, T0, T1, "success") is False
    assert s.queue.qsize() == 0 and s._thread is None


def test_batch_is_posted_as_ndjson_to_the_ingest_endpoint():
    op = FakeOpener()
    s = shipper(op, url="http://198.51.100.9:7280/", timeout=5)
    for i in range(3):
        assert s.submit(call("c-%d" % i), RESPONSE, T0, T1, "success") is True
    assert s.drain_once(wait=0) == 3
    (url, body, timeout, headers), = op.requests
    assert url == "http://198.51.100.9:7280/api/v1/spark-llm-calls/ingest" and timeout == 5
    assert {k.lower(): v for k, v in headers.items()}["content-type"] == "application/x-ndjson"
    docs = [json.loads(l) for l in body.decode().splitlines()]
    assert [d["call_id"] for d in docs] == ["c-0", "c-1", "c-2"]
    assert (s.shipped, s.dropped_post, s.dropped_queue) == (3, 0, 0)


def test_batches_are_bounded():
    op = FakeOpener()
    s = shipper(op, max_queue=100)
    for i in range(T.BATCH_MAX_DOCS + 5):
        s.submit(call("c-%d" % i), RESPONSE, T0, T1, "success")
    assert s.drain_once(wait=0) == T.BATCH_MAX_DOCS and s.drain_once(wait=0) == 5 and len(op.requests) == 2


def test_full_queue_drops_and_counts_without_blocking():
    s = shipper(max_queue=2)
    t0 = time.monotonic()
    results = [s.submit(call("c-%d" % i), RESPONSE, T0, T1, "success") for i in range(50)]
    assert time.monotonic() - t0 < 0.5
    assert results.count(True) == 2 and s.dropped_queue == 48 and s.queue.qsize() == 2


def test_one_call_logged_twice_is_shipped_once():
    """LiteLLM runs both the sync and the async failure logger for some errors (auth failures)."""
    s = shipper()
    assert s.submit(call("dup"), None, T0, T1, "failure") is True
    assert s.submit(call("dup"), None, T0, T1, "failure") is False
    assert s.submit(call("dup"), RESPONSE, T0, T1, "success") is True      # another status is another event
    assert s.queue.qsize() == 2
    for i in range(T.SEEN_MAX + 10):
        s._seen[("x-%d" % i, "success")] = True
    s.queue = type(s.queue)(maxsize=10)
    s.submit(call("one-more"), RESPONSE, T0, T1, "success")
    assert len(s._seen) <= T.SEEN_MAX                                       # the memory of seen calls is bounded


@pytest.mark.parametrize("result", [OSError("connection refused"), socket.timeout("timed out"),
                                    FakeResp(status=503, body=b"no shards"), ValueError("weird")])
def test_post_failure_is_counted_and_swallowed(result):
    s = shipper(FakeOpener(result))
    s.submit(call(), RESPONSE, T0, T1, "success")
    assert s.drain_once(wait=0) == 1
    assert s.shipped == 0 and s.dropped_post == 1 and s.queue.qsize() == 0   # dropped, not retried, not requeued


def test_rejected_documents_in_a_200_are_counted_as_dropped():
    s = shipper(FakeOpener(FakeResp(body=b'{"num_docs_for_processing": 2, "num_rejected_docs": 1}')))
    s.submit(call("a"), RESPONSE, T0, T1, "success")
    s.submit(call("b"), RESPONSE, T0, T1, "success")
    s.drain_once(wait=0)
    assert (s.shipped, s.dropped_post) == (1, 1)


def test_a_document_that_cannot_be_built_does_not_stop_the_batch(monkeypatch):
    s, real = shipper(), T.build_doc

    def flaky(kwargs, *a, **kw):
        if kwargs.get("litellm_call_id") == "bad":
            raise RuntimeError("boom")
        return real(kwargs, *a, **kw)
    monkeypatch.setattr(T, "build_doc", flaky)
    for cid in ("a", "bad", "b"):
        s.submit(call(cid), RESPONSE, T0, T1, "success")
    assert s.drain_once(wait=0) == 2 and s.dropped_build == 1 and s.shipped == 2


def test_submit_never_raises():
    s = shipper()
    s.queue = None                                           # anything going wrong inside
    assert s.submit(call(), RESPONSE, T0, T1, "success") is False and s.dropped_build == 1
    assert s.submit(None, None, None, None, "success") is False


def test_callbacks_return_at_once_when_quickwit_is_unreachable(monkeypatch):
    """End to end with the real worker thread and a closed local port: the log callbacks stay instant."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()                                             # nothing listens there now
    s = T.TraceShipper(url="http://127.0.0.1:%d" % port, timeout=1)
    monkeypatch.setattr(T, "shipper", s)
    h = T.SparkTraces()
    t0 = time.monotonic()
    for i in range(20):
        asyncio.run(h.async_log_success_event(call("a-%d" % i), RESPONSE, T0, T1))
        asyncio.run(h.async_log_failure_event(call("f-%d" % i), None, T0, T1))
        h.log_success_event(call("s-%d" % i), RESPONSE, T0, T1)
        h.log_failure_event(call("g-%d" % i), None, T0, T1)
    assert time.monotonic() - t0 < 1.0
    deadline = time.monotonic() + 10
    while s.dropped_post + s.dropped_queue < 80 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert s.dropped_post + s.dropped_queue == 80 and s.shipped == 0
    assert s._thread.is_alive() and s._thread.daemon


def test_slow_quickwit_does_not_delay_the_callback(monkeypatch):
    """A server that accepts and then stalls longer than the timeout: the caller is not held up."""
    class Stall(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            time.sleep(3)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stall)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = T.TraceShipper(url="http://127.0.0.1:%d" % srv.server_address[1], timeout=1)
        monkeypatch.setattr(T, "shipper", s)
        t0 = time.monotonic()
        asyncio.run(T.SparkTraces().async_log_success_event(call(), RESPONSE, T0, T1))
        assert time.monotonic() - t0 < 0.5
        deadline = time.monotonic() + 8
        while s.dropped_post < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert s.dropped_post == 1 and s.shipped == 0       # gave up after its own 1 s timeout
    finally:
        srv.shutdown()
        srv.server_close()


def test_real_post_reaches_a_local_server():
    got = []

    class Ingest(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.rfile.read(int(self.headers["content-length"]))))
            body = b'{"num_docs_for_processing": 1}'
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Ingest)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = T.TraceShipper(url="http://127.0.0.1:%d" % srv.server_address[1], timeout=5)
        s._ensure_thread = lambda: None
        s.submit(call(), RESPONSE, T0, T1, "success")
        assert s.drain_once(wait=0) == 1 and s.shipped == 1
        assert got[0][0] == "/api/v1/spark-llm-calls/ingest" and b"zebrafinch" in got[0][1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_module_has_no_request_path_hooks():
    """Only log callbacks: nothing that LiteLLM awaits before or while it answers a request."""
    names = {n for n in vars(T.SparkTraces) if not n.startswith("_")}
    assert names == {"async_log_success_event", "async_log_failure_event", "log_success_event", "log_failure_event"}
