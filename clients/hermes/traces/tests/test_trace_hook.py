"""clients/hermes/traces/spark-trace-hook.py: the Hermes hook never blocks, fails or prints, and ships over SSH.

Offline: HOME, the config and the spool are under tmp_path; `ssh` is a fake script on PATH (or a fake shipper
function), so nothing leaves the machine and the real ~/.hermes and ~/.config are never read.
Run: python3 -m pytest clients/hermes/traces/tests -q -p no:cacheprovider
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[4]
HOOK = REPO / "clients/hermes/traces/spark-trace-hook.py"
INDEX = REPO / "walter/traces/indexes/spark-agent-events.yaml"

spec = importlib.util.spec_from_file_location("spark_trace_hook_under_test", HOOK)
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)


def cfg_for(tmp_path, **over):
    cfg = dict(H.DEFAULTS, SPARK_TRACES_SSH="operator@backend.example", SPARK_TRACES_URL="http://10.100.0.2:7280",
               SPARK_TRACES_SPOOL=str(tmp_path / "spool"))
    cfg.update(over)
    return cfg


TOOL = {"hook_event_name": "post_tool_call", "tool_name": "terminal", "tool_input": {"command": "ls -la /srv"},
        "session_id": "s-1", "cwd": "/work/project", "profile": "default",
        "extra": {"duration_ms": 42, "status": "ok", "tool_call_id": "tc-1", "turn_id": "t-1", "result": "R" * 100}}


def run_hook(tmp_path, payload, *args, env=None, config=True, path_prefix=None):
    home = tmp_path / "home"
    (home / ".config/spark").mkdir(parents=True, exist_ok=True)
    conf = home / ".config/spark/traces.env"
    if config and not conf.exists():
        conf.write_text("SPARK_TRACES_SSH=operator@backend.example\nSPARK_TRACES_URL='http://10.100.0.2:7280'\n"
                        "SPARK_TRACES_FLUSH_SECONDS=3600\n")
    e = {"HOME": str(home), "PATH": (path_prefix + os.pathsep if path_prefix else "") + os.environ["PATH"],
         "SPARK_TRACES_SPOOL": str(tmp_path / "spool")}
    e.update(env or {})
    data = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    if isinstance(data, str):
        data = data.encode()
    return subprocess.run([sys.executable, str(HOOK), *args], input=data, capture_output=True, env=e, timeout=30)


def spool_lines(tmp_path):
    out = []
    for f in sorted((tmp_path / "spool").glob("*.ndjson")):
        out += [json.loads(l) for l in f.read_text().splitlines()]
    return out


def fake_ssh(tmp_path, body='{"num_docs_for_processing": 1}', code="200", rc=0, sleep=0):
    """A fake `ssh` that records its arguments and stdin and answers like the remote curl."""
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    f = d / "ssh"
    f.write_text("#!/bin/sh\nsleep %s\nprintf '%%s\\n' \"$*\" >> '%s'\ncat >> '%s'\nprintf '%%s\\n%%s' '%s' '%s'\nexit %d\n"
                 % (sleep, tmp_path / "ssh.args", tmp_path / "ssh.stdin", body, code, rc))
    f.chmod(0o755)
    return str(d)


# --- the event ----------------------------------------------------------------------------------

def test_tool_event_fields(tmp_path):
    d = H.build_event(TOOL, cfg_for(tmp_path), now="2026-12-22T10:00:00.000Z", host="ws")
    assert d["event"] == "post_tool_call" and d["event_kind"] == "tool" and d["agent"] == "hermes" and d["host"] == "ws"
    assert d["session_id"] == "s-1" and d["profile"] == "default" and d["cwd"] == "/work/project"
    assert d["tool_name"] == "terminal" and d["status"] == "ok" and d["duration_ms"] == 42.0
    assert d["tool_call_id"] == "tc-1" and d["turn_id"] == "t-1"
    assert json.loads(d["tool_input"]) == {"command": "ls -la /srv"}
    assert "tool_result" not in d                      # results are off unless asked for
    assert len(d["event_id"]) == 32


def test_content_switches_and_clipping(tmp_path):
    d = H.build_event(TOOL, cfg_for(tmp_path, SPARK_TRACES_TOOL_INPUT="0"))
    assert "tool_input" not in d
    d = H.build_event(TOOL, cfg_for(tmp_path, SPARK_TRACES_TOOL_RESULT="1", SPARK_TRACES_MAX_CHARS="10"))
    assert d["tool_result"].startswith("R" * 10 + " [... 90 more") and len(d["tool_input"]) < 60


@pytest.mark.parametrize("name,kind,status", [
    ("on_session_start", "session", "start"), ("on_session_finalize", "session", "finalized"),
    ("subagent_stop", "delegation", None), ("kanban_task_completed", "kanban", "completed"),
    ("on_kanban_worker_exited", "kanban", "worker_exited"), ("post_api_request", "llm", None),
    ("something_new", "other", None)])
def test_event_kinds(tmp_path, name, kind, status):
    d = H.build_event({"hook_event_name": name, "session_id": "s", "extra": {}}, cfg_for(tmp_path))
    assert d["event_kind"] == kind and d.get("status") == status


def test_delegation_and_usage(tmp_path):
    d = H.build_event({"hook_event_name": "subagent_stop", "session_id": "parent", "extra": {
        "child_session_id": "child", "child_role": "leaf", "child_status": "completed", "child_summary": "done it",
        "child_goal": "do it"}}, cfg_for(tmp_path))
    assert d["parent_session_id"] == "parent" and d["child_session_id"] == "child" and d["status"] == "completed"
    assert d["summary"] == "done it" and d["goal"] == "do it"
    d = H.build_event({"hook_event_name": "post_api_request", "extra": {
        "model": "coder", "api_duration": 1.5, "usage": {"prompt_tokens": 10, "x": "no", "ok": True}}}, cfg_for(tmp_path))
    assert d["model"] == "coder" and d["duration_ms"] == 1500.0 and d["usage"] == {"prompt_tokens": 10}


@pytest.mark.parametrize("payload", [None, [], "text", {"extra": "not a dict"}, {"hook_event_name": 5, "tool_input": 3}])
def test_build_event_survives_malformed_payloads(tmp_path, payload):
    d = H.build_event(payload, cfg_for(tmp_path))
    assert d["agent"] == "hermes" and isinstance(d["event"], str)


def test_explicit_index_fields_cover_the_core_event():
    declared = {f["name"] for f in yaml.safe_load(INDEX.read_text())["doc_mapping"]["field_mappings"]}
    d = H.build_event(TOOL, dict(H.DEFAULTS, SPARK_TRACES_SPOOL="/nonexistent"))
    assert set(d) <= declared, sorted(set(d) - declared)
    assert set(H.EVENT_KIND.values()) == {"session", "tool", "llm", "delegation", "kanban"}


# --- hook mode: silent, fast, exit 0 ----------------------------------------------------------

def test_off_without_config_writes_nothing(tmp_path):
    r = run_hook(tmp_path, TOOL, config=False)
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""
    assert not (tmp_path / "spool").exists()


def test_hook_appends_one_line_prints_nothing_and_exits_0(tmp_path):
    (tmp_path / "spool").mkdir()
    (tmp_path / "spool/last-flush").write_text("")           # a recent flush: this event starts none
    t0 = time.monotonic()
    r = run_hook(tmp_path, TOOL)
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""     # stdout would be read as a hook directive
    assert time.monotonic() - t0 < 5
    (ev,) = spool_lines(tmp_path)
    assert ev["tool_name"] == "terminal" and ev["session_id"] == "s-1"
    assert stat.S_IMODE((tmp_path / "spool/spool.ndjson").stat().st_mode) == 0o600


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[1,2]", b"\xff\xfe"])
def test_hook_never_fails_on_bad_input(tmp_path, stdin):
    (tmp_path / "spool").mkdir()
    (tmp_path / "spool/last-flush").write_text("")
    r = run_hook(tmp_path, stdin)
    assert r.returncode == 0 and r.stdout == b""


def test_hook_exits_0_when_the_spool_cannot_be_written(tmp_path):
    (tmp_path / "spool").write_text("a file where the directory should be")
    r = run_hook(tmp_path, TOOL)
    assert r.returncode == 0 and r.stdout == b""


def test_hook_does_not_wait_for_a_slow_backend(tmp_path):
    """A session end starts a flush; the hook returns while the (fake, slow) ssh is still running."""
    bindir = fake_ssh(tmp_path, sleep=3)
    t0 = time.monotonic()
    r = run_hook(tmp_path, {"hook_event_name": "on_session_finalize", "session_id": "s-1", "extra": {}},
                 path_prefix=bindir)
    took = time.monotonic() - t0
    assert r.returncode == 0 and took < 2.5, took
    deadline = time.monotonic() + 15
    while not (tmp_path / "ssh.stdin").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    assert json.loads((tmp_path / "ssh.stdin").read_text().splitlines()[0])["event"] == "on_session_finalize"
    while list((tmp_path / "spool").glob("*.ndjson")) and time.monotonic() < deadline:
        time.sleep(0.1)                                      # let the detached flush finish before tmp_path goes


def test_spool_cap_drops_and_counts(tmp_path):
    cfg = cfg_for(tmp_path, SPARK_TRACES_SPOOL_MAX_MB="0")
    assert H.append_event(cfg, {"event": "x"}) is False
    assert json.loads((tmp_path / "spool/counters.json").read_text())["dropped_spool_full"] == 1
    assert spool_lines(tmp_path) == []


# --- flush ------------------------------------------------------------------------------------------

def test_flush_ships_and_clears(tmp_path):
    cfg, sent = cfg_for(tmp_path), []
    for i in range(3):
        H.append_event(cfg, {"event": "e%d" % i})
    assert stat.S_IMODE((tmp_path / "spool").stat().st_mode) == 0o700   # the spool holds private content
    n = H.flush(cfg, shipper=lambda c, data: (sent.append(data) or True, 0))
    assert n == 3 and [json.loads(l)["event"] for l in sent[0].splitlines()] == ["e0", "e1", "e2"]
    assert spool_lines(tmp_path) == []
    assert json.loads((tmp_path / "spool/counters.json").read_text())["shipped"] == 3


def test_failed_flush_keeps_the_batch_for_the_next_one(tmp_path):
    cfg = cfg_for(tmp_path)
    H.append_event(cfg, {"event": "a"})
    assert H.flush(cfg, shipper=lambda c, d: (False, 0)) == 0
    H.append_event(cfg, {"event": "b"})                      # arrives while the backend is down
    assert sorted(e["event"] for e in spool_lines(tmp_path)) == ["a", "b"]
    sent = []
    assert H.flush(cfg, shipper=lambda c, d: (sent.append(d) or True, 0)) == 2
    assert spool_lines(tmp_path) == [] and len(sent) == 2
    c = json.loads((tmp_path / "spool/counters.json").read_text())
    assert c["failed_flushes"] == 1 and c["shipped"] == 2


def test_old_batches_are_dropped(tmp_path):
    cfg = cfg_for(tmp_path)
    H.append_event(cfg, {"event": "old"})
    H.flush(cfg, shipper=lambda c, d: (False, 0))
    (batch,) = (tmp_path / "spool").glob("batch-*.ndjson")
    old = time.time() - H.BATCH_MAX_AGE - 60
    os.utime(batch, (old, old))
    assert H.flush(cfg, shipper=lambda c, d: (True, 0)) == 0 and not batch.exists()
    assert json.loads((tmp_path / "spool/counters.json").read_text())["dropped_too_old"] == 1


def test_ship_goes_through_ssh_to_the_ingest_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", fake_ssh(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg = cfg_for(tmp_path)
    assert H.ship(cfg, b'{"event":"x"}\n') == (True, 0)
    args = (tmp_path / "ssh.args").read_text()
    assert "BatchMode=yes" in args and "ConnectTimeout=5" in args and "operator@backend.example" in args
    assert "http://10.100.0.2:7280/api/v1/spark-agent-events/ingest" in args and "--data-binary @-" in args
    assert (tmp_path / "ssh.stdin").read_text() == '{"event":"x"}\n'


@pytest.mark.parametrize("kw,expect", [
    (dict(code="503"), (False, 0)), (dict(rc=255), (False, 0)), (dict(code="429"), (False, 0)),
    (dict(body='{"num_rejected_docs": 2}'), (True, 2)), (dict(body="not json"), (True, 0))])
def test_ship_results(tmp_path, monkeypatch, kw, expect):
    monkeypatch.setenv("PATH", fake_ssh(tmp_path, **kw) + os.pathsep + os.environ["PATH"])
    assert H.ship(cfg_for(tmp_path), b"{}\n") == expect


def test_ship_without_ssh_binary_or_on_timeout_is_a_failure_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert H.ship(cfg_for(tmp_path), b"{}\n") == (False, 0)
    monkeypatch.setenv("PATH", fake_ssh(tmp_path, sleep=5) + os.pathsep + "/usr/bin:/bin")
    assert H.ship(cfg_for(tmp_path, SPARK_TRACES_SSH_TIMEOUT="1"), b"{}\n") == (False, 0)


# --- config and the hooks snippet ---------------------------------------------------------------

def test_config_file_env_precedence_and_enabled(tmp_path):
    f = tmp_path / "traces.env"
    f.write_text("# comment\nSPARK_TRACES_SSH=\"op@host\"\nSPARK_TRACES_URL=http://a:7280\nUNKNOWN=1\nbroken line\n")
    cfg = H.load_config(str(f), environ={})
    assert cfg["SPARK_TRACES_SSH"] == "op@host" and "UNKNOWN" not in cfg and H.enabled(cfg)
    assert H.load_config(str(f), environ={"SPARK_TRACES_URL": ""})["SPARK_TRACES_URL"] == ""
    assert not H.enabled(H.load_config(str(tmp_path / "missing"), environ={}))


def test_print_hooks_is_valid_yaml_and_changes_nothing(tmp_path):
    r = run_hook(tmp_path, b"", "--print-hooks", config=False)
    assert r.returncode == 0
    hooks = yaml.safe_load(r.stdout)["hooks"]
    assert set(hooks) == set(H.HOOK_EVENTS) and "pre_tool_call" not in hooks
    for entries in hooks.values():
        (e,) = entries
        assert e["managed_by"] == "spark-traces" and e["command"].endswith(" " + str(HOOK)) and e["timeout"] == 5
        assert "fail_closed" not in e and "matcher" not in e
    assert not (tmp_path / "spool").exists() and not (tmp_path / "home/.hermes").exists()
    assert set(H.HOOK_EVENTS) <= set(H.EVENT_KIND)
