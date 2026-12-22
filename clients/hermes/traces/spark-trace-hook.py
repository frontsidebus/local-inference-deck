#!/usr/bin/env python3
"""spark-trace-hook: ship Hermes Agent events to the trace store (index spark-agent-events).

A Hermes shell hook (config.yaml `hooks:`; clients/hermes/traces/README.md). Hermes writes one JSON
payload to stdin per event: {hook_event_name, tool_name, tool_input, session_id, cwd, profile, extra}.

    spark-trace-hook.py            hook mode: read one payload on stdin, append one event to the spool
    spark-trace-hook.py --flush    ship the spool now (the hook starts this itself, detached)
    spark-trace-hook.py --status   spool size, counters, the configured target
    spark-trace-hook.py --print-hooks   the `hooks:` entries for ~/.hermes/config.yaml (prints, changes nothing)

The hook never talks to the network and never blocks the agent: it appends one line to a local
spool file and exits 0 with nothing on stdout (so it can never block or change a tool call). When
the last shipment is older than SPARK_TRACES_FLUSH_SECONDS, or a session, delegation or kanban
event arrives, it starts a detached `--flush`, which sends the spool as NDJSON to Quickwit's ingest
API THROUGH SSH TO THE BACKEND:

    ssh <SPARK_TRACES_SSH> curl --data-binary @- <SPARK_TRACES_URL>/api/v1/<index>/ingest

That is the path the operator's tooling already uses (spark-model, the judge's probes): no new
listener, no new credential, nothing reachable from the internet. Quickwit's API has no
authentication and is bound to the backend's WireGuard address, so only a login on the backend
can write to it. A failed shipment keeps the batch for the next flush; the spool is capped
(SPARK_TRACES_SPOOL_MAX_MB, default 50: beyond it new events are dropped and counted).

OFF unless configured: without ~/.config/spark/traces.env (or with SPARK_TRACES_SSH empty) the
hook exits 0 at once and writes nothing.

~/.config/spark/traces.env (KEY=VALUE lines; the process environment wins):
    SPARK_TRACES_SSH=operator@192.168.122.10     BACKEND_SSH_USER@BACKEND_LAN_IP (or an ssh alias)
    SPARK_TRACES_URL=http://10.100.0.2:7280      Quickwit as seen from the backend (BACKEND_WG_IP)
    SPARK_TRACES_INDEX=spark-agent-events
    SPARK_TRACES_FLUSH_SECONDS=30
    SPARK_TRACES_TOOL_INPUT=1                    0: leave tool arguments out
    SPARK_TRACES_TOOL_RESULT=0                   1: add the tool result (cut to SPARK_TRACES_MAX_CHARS)
    SPARK_TRACES_MAX_CHARS=8000                  per text field
    SPARK_TRACES_SPOOL=~/.local/state/spark-traces
PRIVATE CONTENT: tool arguments, delegation goals and summaries and kanban summaries are project
and user text. They go to the backend's trace store and nowhere else.
"""
import datetime
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
import uuid

CONFIG = os.path.expanduser(os.environ.get("SPARK_TRACES_CONFIG", "~/.config/spark/traces.env"))
DEFAULTS = {
    "SPARK_TRACES_SSH": "", "SPARK_TRACES_URL": "", "SPARK_TRACES_INDEX": "spark-agent-events",
    "SPARK_TRACES_FLUSH_SECONDS": "30", "SPARK_TRACES_TOOL_INPUT": "1", "SPARK_TRACES_TOOL_RESULT": "0",
    "SPARK_TRACES_MAX_CHARS": "8000", "SPARK_TRACES_SPOOL": "~/.local/state/spark-traces",
    "SPARK_TRACES_SPOOL_MAX_MB": "50", "SPARK_TRACES_SSH_TIMEOUT": "30",
}
BATCH_MAX_BYTES = 4 * 1024 * 1024
BATCH_MAX_AGE = 7 * 86400
FLUSH_NOW = ("on_session_finalize", "subagent_stop", "kanban_task_completed", "kanban_task_blocked")

EVENT_KIND = {
    "on_session_start": "session", "on_session_end": "session", "on_session_finalize": "session",
    "on_session_reset": "session", "pre_tool_call": "tool", "post_tool_call": "tool",
    "post_api_request": "llm", "api_request_error": "llm",
    "subagent_start": "delegation", "subagent_stop": "delegation",
    "kanban_task_claimed": "kanban", "kanban_task_completed": "kanban", "kanban_task_blocked": "kanban",
    "on_kanban_worker_spawned": "kanban", "on_kanban_worker_exited": "kanban",
    "on_kanban_worker_stale_claim": "kanban", "on_kanban_task_updated": "kanban",
}
# extra fields copied as they are when they are scalars (index: explicit or dynamic)
COPY = ("turn_id", "task_id", "tool_call_id", "api_request_id", "model", "platform", "error_type", "board",
        "assignee", "run_id", "child_session_id", "child_subagent_id", "child_role", "parent_turn_id",
        "parent_subagent_id", "turn_exit_reason", "exit_kind", "exit_code", "outcome", "retry_status",
        "worker_pid", "workspace_path", "profile_name", "old_session_id", "new_session_id", "completed",
        "failed", "interrupted", "heartbeat_stale", "provider", "api_mode", "finish_reason", "response_model",
        "api_call_count", "message_count", "status_code")
TEXT = {"error_message": "error_message", "summary": "summary", "child_summary": "summary", "child_goal": "goal",
        "reason": "reason"}


def load_config(path=None, environ=None):
    cfg = dict(DEFAULTS)
    try:
        with open(path or CONFIG, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                if k in DEFAULTS:
                    cfg[k] = v
    except OSError:
        pass
    for k in DEFAULTS:
        v = (environ if environ is not None else os.environ).get(k)
        if v is not None:
            cfg[k] = v
    cfg["SPARK_TRACES_SPOOL"] = os.path.expanduser(cfg["SPARK_TRACES_SPOOL"])
    return cfg


def enabled(cfg):
    return bool(cfg["SPARK_TRACES_SSH"] and cfg["SPARK_TRACES_URL"])


def _int(cfg, key):
    try:
        return max(0, int(cfg[key]))
    except ValueError:
        return int(DEFAULTS[key])


def _clip(v, limit):
    if not isinstance(v, str):
        v = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(v) <= limit else v[:limit] + " [... %d more characters]" % (len(v) - limit)


def _now():
    t = datetime.datetime.now(datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def build_event(payload, cfg, now=None, host=None):
    """One spark-agent-events document from a Hermes shell-hook payload. Pure."""
    payload = payload if isinstance(payload, dict) else {}
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    limit = _int(cfg, "SPARK_TRACES_MAX_CHARS") or 8000
    name = str(payload.get("hook_event_name") or "unknown")
    doc = {
        "timestamp": now or _now(),
        "event_id": uuid.uuid4().hex,
        "event": name,
        "event_kind": EVENT_KIND.get(name, "other"),
        "agent": "hermes",
        "host": host or socket.gethostname(),
        "profile": payload.get("profile") or extra.get("profile_name") or "default",
        "session_id": payload.get("session_id") or None,
        "cwd": payload.get("cwd") or None,
    }
    if name.startswith("subagent_") and doc["session_id"]:
        doc["parent_session_id"] = doc["session_id"]     # Hermes reports a child under its parent's session
    if isinstance(extra.get("usage"), dict):                # post_api_request: token counts as the agent saw them
        doc["usage"] = {k: v for k, v in extra["usage"].items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    api_s = extra.get("api_duration")
    if isinstance(api_s, (int, float)) and not isinstance(api_s, bool):
        doc["duration_ms"] = round(float(api_s) * 1000.0, 1)
    if payload.get("tool_name"):
        doc["tool_name"] = payload["tool_name"]
    for k in COPY:
        v = extra.get(k)
        if isinstance(v, (str, int, float, bool)) and v != "":
            doc[k] = v
    for src, dst in TEXT.items():
        if extra.get(src) not in (None, ""):
            doc[dst] = _clip(extra[src], limit)
    d = extra.get("duration_ms")
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        doc["duration_ms"] = float(d)
    # status: the tool's own status, else what the event says
    status = extra.get("status") or extra.get("child_status")
    if not status:
        if name == "on_session_start":
            status = "start"
        elif name == "on_session_end":
            status = ("interrupted" if extra.get("interrupted") else "failed" if extra.get("failed")
                      else "completed" if extra.get("completed") else "end")
        elif name == "on_session_finalize":
            status = "finalized"
        elif name.startswith("kanban_task_"):
            status = name[len("kanban_task_"):]
        elif name.startswith("on_kanban_worker_"):
            status = name[len("on_kanban_"):]
        elif name == "subagent_start":
            status = "start"
    if status:
        doc["status"] = str(status)
    if cfg["SPARK_TRACES_TOOL_INPUT"] != "0" and isinstance(payload.get("tool_input"), dict):
        doc["tool_input"] = _clip(payload["tool_input"], limit)
    if cfg["SPARK_TRACES_TOOL_RESULT"] == "1" and extra.get("result") is not None:
        doc["tool_result"] = _clip(extra["result"], limit)
    return {k: v for k, v in doc.items() if v is not None}


# ---------------------------------------------------------------------------------------------- spool
def _paths(cfg):
    d = cfg["SPARK_TRACES_SPOOL"]
    return {"dir": d, "spool": os.path.join(d, "spool.ndjson"), "lock": os.path.join(d, "flush.lock"),
            "stamp": os.path.join(d, "last-flush"), "counters": os.path.join(d, "counters.json")}


def _count(cfg, **inc):
    p = _paths(cfg)["counters"]
    try:
        with open(p, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                c = json.load(f)
            except ValueError:
                c = {}
            for k, v in inc.items():
                c[k] = int(c.get(k, 0)) + v
            f.seek(0)
            f.truncate()
            json.dump(c, f)
    except OSError:
        pass


def spool_size(cfg):
    total = 0
    try:
        for n in os.listdir(cfg["SPARK_TRACES_SPOOL"]):
            if n.endswith(".ndjson"):
                total += os.path.getsize(os.path.join(cfg["SPARK_TRACES_SPOOL"], n))
    except OSError:
        pass
    return total


def append_event(cfg, doc):
    """Append one event to the spool. Returns False when it was dropped (spool full)."""
    p = _paths(cfg)
    os.makedirs(p["dir"], mode=0o700, exist_ok=True)
    if spool_size(cfg) >= _int(cfg, "SPARK_TRACES_SPOOL_MAX_MB") * 1024 * 1024:
        _count(cfg, dropped_spool_full=1)
        return False
    line = (json.dumps(doc, ensure_ascii=False, default=str) + "\n").encode("utf-8", "replace")
    fd = os.open(p["spool"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)              # one write with O_APPEND: lines from parallel hooks do not interleave
    finally:
        os.close(fd)
    return True


def flush_due(cfg, event):
    if event in FLUSH_NOW:
        return True
    try:
        return time.time() - os.path.getmtime(_paths(cfg)["stamp"]) >= _int(cfg, "SPARK_TRACES_FLUSH_SECONDS")
    except OSError:
        return True


def _touch(path):
    with open(path, "a", encoding="utf-8"):
        os.utime(path, None)


def spawn_flush(cfg):
    """Start a detached --flush and return at once."""
    _touch(_paths(cfg)["stamp"])        # before the spawn: parallel hooks do not start a flush each
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--flush"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def ship(cfg, data):
    """Send one NDJSON batch. Returns (ok, rejected docs). Never raises."""
    remote = ("curl -sS -m 20 -H 'content-type: application/x-ndjson' --data-binary @- -w '\\n%%{http_code}' "
              "'%s/api/v1/%s/ingest'" % (cfg["SPARK_TRACES_URL"].rstrip("/"), cfg["SPARK_TRACES_INDEX"]))
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-T", cfg["SPARK_TRACES_SSH"], remote]
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=_int(cfg, "SPARK_TRACES_SSH_TIMEOUT") or 30)
    except (OSError, subprocess.SubprocessError):
        return False, 0
    out = r.stdout.decode("utf-8", "replace").strip()
    body, _, code = out.rpartition("\n")
    if r.returncode != 0 or code.strip() != "200":
        return False, 0
    try:
        return True, int(json.loads(body).get("num_rejected_docs") or 0)
    except ValueError:
        return True, 0


def _chunks(path):
    """The file's lines grouped into batches of at most BATCH_MAX_BYTES."""
    buf, size = [], 0
    with open(path, "rb") as f:
        for line in f:
            if not line.strip():
                continue
            if buf and size + len(line) > BATCH_MAX_BYTES:
                yield buf
                buf, size = [], 0
            buf.append(line)
            size += len(line)
    if buf:
        yield buf


def flush(cfg, shipper=ship):
    """Ship every batch file. One flush at a time (flock); a failed batch stays for the next run."""
    p = _paths(cfg)
    os.makedirs(p["dir"], mode=0o700, exist_ok=True)
    with open(p["lock"], "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        _touch(p["stamp"])
        if os.path.exists(p["spool"]) and os.path.getsize(p["spool"]) > 0:
            os.rename(p["spool"], os.path.join(p["dir"], "batch-%d-%s.ndjson" % (time.time() * 1000, uuid.uuid4().hex[:6])))
        sent = 0
        for name in sorted(n for n in os.listdir(p["dir"]) if n.startswith("batch-") and n.endswith(".ndjson")):
            path = os.path.join(p["dir"], name)
            if time.time() - os.path.getmtime(path) > BATCH_MAX_AGE:
                _count(cfg, dropped_too_old=sum(len(c) for c in _chunks(path)))
                os.unlink(path)
                continue
            ok_all = True
            for chunk in _chunks(path):
                ok, rejected = shipper(cfg, b"".join(chunk))
                if not ok:
                    ok_all = False
                    break
                sent += len(chunk) - rejected
                _count(cfg, shipped=len(chunk) - rejected, rejected=rejected)
            if not ok_all:
                _count(cfg, failed_flushes=1)
                break                   # keep this and the later batches; an early chunk may be sent again
            os.unlink(path)
        return sent


def status(cfg):
    p = _paths(cfg)
    try:
        with open(p["counters"], encoding="utf-8") as f:
            counters = json.load(f)
    except (OSError, ValueError):
        counters = {}
    print("enabled:   %s" % ("yes" if enabled(cfg) else "no (set SPARK_TRACES_SSH and SPARK_TRACES_URL in %s)" % CONFIG))
    print("target:    ssh %s -> %s (index %s)" % (cfg["SPARK_TRACES_SSH"] or "-", cfg["SPARK_TRACES_URL"] or "-",
                                                  cfg["SPARK_TRACES_INDEX"]))
    print("spool:     %s (%d bytes waiting)" % (p["dir"], spool_size(cfg)))
    print("counters:  %s" % (json.dumps(counters, sort_keys=True) if counters else "none yet"))


# Events registered by --print-hooks. Not pre_tool_call: post_tool_call carries the same call with its outcome.
HOOK_EVENTS = ("on_session_start", "on_session_end", "on_session_finalize", "on_session_reset", "post_tool_call",
               "post_api_request", "subagent_start", "subagent_stop", "kanban_task_claimed", "kanban_task_completed",
               "kanban_task_blocked", "on_kanban_worker_spawned", "on_kanban_worker_exited",
               "on_kanban_worker_stale_claim")


def hooks_yaml(script=None, python="/usr/bin/python3"):
    """The entries to merge under `hooks:` in ~/.hermes/config.yaml (each event is a list: append to it)."""
    cmd = "%s %s" % (python, script or os.path.abspath(__file__))
    out = ["hooks:"]
    for ev in HOOK_EVENTS:
        out += ["  %s:" % ev, "    - command: %s" % cmd, "      timeout: 5", "      managed_by: spark-traces"]
    return "\n".join(out) + "\n"


def main(argv):
    if "--print-hooks" in argv:
        sys.stdout.write(hooks_yaml())
        return 0
    cfg = load_config()
    if "--status" in argv:
        status(cfg)
        return 0
    if not enabled(cfg):
        return 0
    if "--flush" in argv:
        flush(cfg)
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        event = build_event(payload, cfg)
        append_event(cfg, event)
        if flush_due(cfg, event["event"]):
            spawn_flush(cfg)
    except Exception:                   # a hook must never fail the agent
        try:
            _count(cfg, hook_errors=1)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.exit(0)
