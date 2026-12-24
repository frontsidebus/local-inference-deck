"""The pure helpers and tables of contracts.py (appendix A)."""

import pytest


def test_package_versions(contracts):
    import spark_mcp
    import web_harness

    assert web_harness.__version__ == contracts.VERSION == "0.1.0"
    assert spark_mcp.__version__ == "0.1.0"


def test_new_id(contracts):
    seen = set()
    for kind, prefix in contracts.ID_PREFIX.items():
        value = contracts.new_id(kind)
        assert value.startswith(prefix + "_") and contracts.ID_RE.match(value)
        seen.add(value)
    assert len(seen) == len(contracts.ID_PREFIX)
    assert contracts.new_id("turn") != contracts.new_id("turn")
    with pytest.raises(KeyError):
        contracts.new_id("nothing")
    for bad in ("t_123", "x_0123456789abcdef", "t_0123456789ABCDEF", "t_0123456789abcdef\n", "t-0123456789abcdef"):
        assert not contracts.ID_RE.fullmatch(bad)


@pytest.mark.parametrize("value", ["alice", "bob", "a.b_c-d+e@example.com", "A1", "x" * 96])
def test_user_id_accepts(contracts, value):
    assert contracts.USER_ID_RE.fullmatch(value)


@pytest.mark.parametrize("value", ["", "x" * 97, "al ice", "alice/..", "alice;", "ali\tce", "<alice>", "al:ice"])
def test_user_id_refuses(contracts, value):
    assert not contracts.USER_ID_RE.fullmatch(value)


def test_check_event(contracts):
    contracts.check_event({"type": "taint.changed", "taint": []})
    contracts.check_event({"type": "step.started", "run_id": None, "step": None})  # a value may be None
    contracts.check_event({"type": "step.started", "run_id": "r", "step": 1, "extra": 1})
    with pytest.raises(ValueError, match="unknown event type"):
        contracts.check_event({"type": "turn.exploded"})
    with pytest.raises(ValueError, match="unknown event type"):
        contracts.check_event({})
    with pytest.raises(ValueError, match="step.started: missing run_id, step"):
        contracts.check_event({"type": "step.started"})
    for kind, keys in contracts.EVENT_KEYS.items():
        full = {"type": kind, **dict.fromkeys(keys)}
        contracts.check_event(full)
        for key in keys:
            with pytest.raises(ValueError, match=key):
                contracts.check_event({k: v for k, v in full.items() if k != key})


def test_event_tables(contracts):
    assert contracts.EVENT_TYPES == tuple(contracts.EVENT_KEYS) and len(contracts.EVENT_TYPES) == 17
    assert set(contracts.DELTA_TYPES) <= set(contracts.EVENT_TYPES)
    for keys in contracts.EVENT_KEYS.values():
        assert len(set(keys)) == len(keys)
        assert not {"type", "seq", "ts", "turn_id", contracts.PRIVATE_KEY} & set(keys)


def test_to_wire_adds_the_envelope_and_strips_private(contracts, transcript):
    for n, event in enumerate(transcript, start=1):
        before = dict(event)
        wire = contracts.to_wire(event, seq=n, ts=1000.5 + n, turn_id="t_0000000000000001")
        assert event == before  # the engine's event is not changed
        assert contracts.PRIVATE_KEY not in wire
        assert list(wire)[:3] == ["seq", "ts", "turn_id"]
        assert (wire["seq"], wire["ts"], wire["turn_id"]) == (n, 1000.5 + n, "t_0000000000000001")
        rest = {k: v for k, v in wire.items() if k not in ("seq", "ts", "turn_id")}
        assert rest == {k: v for k, v in event.items() if k != contracts.PRIVATE_KEY}
        assert "result" not in wire
    assert any(contracts.PRIVATE_KEY in e for e in transcript)


def test_closing_message(contracts):
    assert contracts.closing_message("cancelled") == {
        "role": "assistant",
        "content": "[the turn ended before an answer: cancelled]",
    }


def test_worst_class(contracts):
    c = contracts
    assert c.DATA_CLASSES == ("private", "hostile", "external", "internal")
    assert c.worst_class([]) is None and c.worst_class(set()) is None
    assert c.worst_class(["internal"]) == "internal"
    assert c.worst_class(["internal", "external"]) == "external"
    assert c.worst_class({"external", "hostile", "internal"}) == "hostile"
    assert c.worst_class(["internal", "private", "hostile"]) == "private"
    assert c.worst_class(["unknown"]) is None


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://example.com", "https://example.com/"),
        ("HTTPS://Docs.Example.COM/Path?Q=1#frag", "https://docs.example.com/Path?Q=1"),
        ("  http://example.com/a b  ", "http://example.com/a b"),
        ("https://example.com:8443/x?a=1&b=2", "https://example.com:8443/x?a=1&b=2"),
        ("https://example.com/#only-fragment", "https://example.com/"),
        ("https://example.com?q=1", "https://example.com/?q=1"),
        ("ftp://example.com/file", None),
        ("file:///etc/hosts", None),
        ("javascript:alert(1)", None),
        ("//example.com/path", None),
        ("/relative/path", None),
        ("example.com/path", None),
        ("https:///path", None),
        ("https://", None),
        ("", None),
        ("http://[::1", None),  # urlsplit raises ValueError
    ],
)
def test_norm_url(contracts, url, expected):
    assert contracts.norm_url(url) == expected


def test_norm_url_is_idempotent(contracts):
    once = contracts.norm_url("HTTPS://Example.com/A?b=C#d")
    assert contracts.norm_url(once) == once


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", set()),
        (None, set()),
        ("no links here, only example.com", set()),
        ("See https://example.com/a.", {"https://example.com/a"}),
        ("(https://example.com/llama.cpp/releases).", {"https://example.com/llama.cpp/releases"}),
        ("Is it https://example.com/a?b=1?", {"https://example.com/a?b=1"}),
        ("<https://example.com/x> and \"https://example.com/y\"", {"https://example.com/x", "https://example.com/y"}),
        ("`https://example.com/z`", {"https://example.com/z"}),
        ("HTTP://EXAMPLE.COM/Up, then http://example.com/Up", {"http://example.com/Up"}),
        ("https://example.com/a#one https://example.com/a#two", {"https://example.com/a"}),
        ("two\nhttps://a.example.com\nhttps://b.example.com/p;", {"https://a.example.com/", "https://b.example.com/p"}),
        ("ftp://example.com/f and https://", set()),
    ],
)
def test_extract_urls(contracts, text, expected):
    assert contracts.extract_urls(text) == expected


def test_extract_urls_on_the_transcripts(contracts, orchestrator):
    search = next(e for e in orchestrator if e["type"] == "tool.completed" and "releases" in e["preview"])
    assert contracts.extract_urls(search["private"]["result"]) == {"https://example.com/llama.cpp/releases"}


def test_limits_table(contracts):
    c = contracts
    for name, (default, maximum) in c.LIMITS.items():
        assert name.isupper() and default > 0
        assert c.limit(name) == default
        assert maximum is None or maximum >= default
    assert set(c.SETTING_LIMITS.values()) == {n for n, (_, m) in c.LIMITS.items() if m is not None}
    assert c.limit("LIMIT_STEPS") == 12 and c.LIMITS["LIMIT_STEPS"][1] == 30
    assert c.limit("LIMIT_TURN_COST_USD") == 1.0 and c.limit("LIMIT_USER_DAILY_COST_USD") == 5.0
    assert c.limit("APPROVAL_TIMEOUT_S") == 120 and c.limit("EVENTS_KEEP_S") == 600 and c.limit("HEARTBEAT_S") == 15
    assert c.limit("USER_TEXT_BYTES") == 49_152 and c.limit("BODY_BYTES") == 65_536
    with pytest.raises(KeyError):
        c.limit("LIMIT_NOTHING")


def test_errors(contracts):
    c = contracts
    assert all(400 <= status <= 599 for status in c.ERROR_CODES.values())
    err = c.HarnessError("not_admin", "admins only")
    assert (err.code, err.message, err.status, str(err)) == ("not_admin", "admins only", 403, "not_admin: admins only")
    assert c.HarnessError("probe_failed", "x", 400).status == 400
    assert c.HarnessError("unlisted_code", "x").status == 500
    for code in ("context_full", "model_unavailable", "taint_blocks_model"):
        refusal = c.EngineRefusal(code, "no")
        assert isinstance(refusal, c.HarnessError) and refusal.status == 409
    admin = c.ToolAdminError("too_many_tools", "30 at most")
    assert isinstance(admin, c.HarnessError) and admin.status == 409
    denied = c.EgressDenied("private address")
    assert isinstance(denied, c.HarnessError)
    assert (denied.code, denied.message, denied.status) == ("url_not_allowed", "private address", 400)


def test_shape_helper(contracts):
    events = [
        {"type": "turn.started"},
        {"type": "run.started", "run_id": "r1", "role": "root"},
        {"type": "notice", "run_id": None},
        {"type": "text.delta", "run_id": "r1"},
        {"type": "text.delta", "run_id": "r1"},
        {"type": "reasoning.delta", "run_id": "r1"},
        {"type": "text.delta", "run_id": "r1"},
        {"type": "tool.started", "run_id": "r1", "tool_call_id": "k1", "name": "delegate"},
        {"type": "tool.started", "run_id": "r1", "tool_call_id": "k2", "name": "web_search"},
        {"type": "tool.started", "run_id": "r1", "tool_call_id": "k3", "name": "delegate"},
        {"type": "run.started", "run_id": "r3", "role": "worker", "delegate_call_id": "k3"},
        {"type": "run.started", "run_id": "r2", "role": "worker", "delegate_call_id": "k1"},
        {"type": "text.delta", "run_id": "r2"},
        {"type": "text.delta", "run_id": "r3"},
        {"type": "text.delta", "run_id": "r2"},
        {"type": "turn.completed"},
    ]
    assert contracts.shape(events) == {
        "turn": ["turn.started", "notice", "turn.completed"],
        "root": ["run.started", "text.delta", "reasoning.delta", "text.delta"] + ["tool.started"] * 3,
        "worker2": ["run.started", "text.delta"],
        "worker1": ["run.started", "text.delta"],
    }
    assert contracts.shape([]) == {"turn": []}


def test_contracts_imports_the_standard_library_only(contracts):
    import ast
    import sys
    from pathlib import Path

    tree = ast.parse(Path(contracts.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names)
