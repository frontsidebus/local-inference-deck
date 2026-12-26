"""The log rule of sections 16.2 and 9.13, pinned twice: at run time, with a marker in everything a user,
a model or a tool wrote, and statically, over every logging call of the package."""

import ast
import logging
import re
from pathlib import Path

from web_harness import contracts

APP = Path(__file__).resolve().parents[2] / "web" / "app"
LOGGER_NAME = re.compile(r"(^|_)(log|logger|logging)$", re.IGNORECASE)  # log, access_log, self._log, logger
LOG_METHODS = ("debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log")
# what a logging call may never mention: the text of a user, a model or a tool, and who the user is
CONTENT_NAMES = frozenset({
    "text", "goal", "context", "content", "arguments", "result", "name", "file_name", "filename", "user_id",
    "email", "prompt", "preview", "reasoning", "title", "message", "items", "query", "headers", "body", "display",
})  # fmt: skip
# The explicit allow-list: (file, name) pairs that are logged on purpose. Each is a name that is not content.
#   tools/__init__.py  `name` is the exposed name of a tool the toolbox was asked to call and found in its
#                      own registry (a call to an unknown name returns before any log line);
#                      `result` is read for its ok flag, sizes, duration and error code only.
ALLOWED = frozenset({
    ("tools/__init__.py", "name"),
    ("tools/__init__.py", "result"),
})  # fmt: skip
ALLOWED_RESULT_KEYS = frozenset({"ok", "chars", "duration_ms", "error", "code"})  # what is read of that `result`


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_no_canary_in_any_log_record(kit):
    """A single turn, an orchestrator turn with a swarm, an attachment, an artifact write and a failing
    tool, each with a distinct marker in the user text, the user id, the goal, a file name, file content,
    tool arguments, a tool result and the gateway key: no record's formatted message holds a marker."""
    handler = Records()
    tree = logging.getLogger("web_harness")
    level = tree.level
    tree.addHandler(handler)
    tree.setLevel(logging.DEBUG)
    key = "sk-" + "CANARYGATEWAYKEY-0123456789abcdef"  # in two parts: no key-shaped literal in the tree
    user = "canary-user-7f3a"
    markers = [key, user, "CANARY", "canary"]
    try:
        key_file = kit.tmp_path / "litellm-key"
        key_file.write_text(key + "\n", encoding="utf-8")
        h = kit.harness(env={"LITELLM_KEY_FILE": str(key_file)})

        # a single turn: an onboarded tool call with an approval
        script, more = kit.marked_script("turn-single")
        markers += more
        single = h.conversation(user)
        tid, events = h.run(single, script, user, text="CANARYTEXT what does the handbook say?")
        assert any(e["type"] == "approval.resolved" for e in events)

        # an orchestrator turn with a swarm, an attachment, an artifact write and a failing tool
        script, more = kit.marked_script("turn-swarm")
        markers += more
        cid = h.conversation(user, mode="orchestrator", model="frontier/claude-fable-5-2")
        tid, events = h.run(cid, script, user, text="CANARYTEXT review the attached note",
                            swarm={"pattern": "map", "roles": ["review"], "items": ["CANARYITEM a", "CANARYITEM b"]})  # fmt: skip
        kinds = {e["type"] for e in events}
        assert {"swarm.started", "swarm.completed", "files.attached", "artifact.written", "model.failover"} <= kinds
        assert any(e["type"] == "tool.completed" and e["status"] == "error" for e in events)
        assert sum(1 for e in events if e["type"] == "run.started" and e["role"] == "worker") == 3

        # what an upload counts, with an outcome that is not one (the registry replaces it, and says nothing)
        h.core.metrics.inc("uploads_total", outcome="CANARYOUTCOME")
        h.core.metrics.inc("upload_bytes_total", 1840)

        # everything that reads the turn afterwards
        assert h.get(f"/api/v1/turns/{tid}/trace", user).status_code == 200
        assert h.get(f"/api/v1/turns/{tid}/trace", "bob").status_code == 404
        assert h.get(f"/api/v1/conversations/{cid}", user).status_code == 200
        assert h.scrape("/metrics").status_code == 200
        assert h.scrape("/readyz").status_code == 200
        assert h.scrape("/metrics", token="CANARYTOKEN" + kit.METRICS_TOKEN).status_code == 401
        assert h.client.get("/metrics?probe=CANARYQUERY", headers={"Authorization": "Bearer CANARYBEARER"}).status_code == 401

        # the failures this module logs: an event the registry cannot count, a source that raises, an
        # engine and a toolbox that raise with the content in the exception's text, an event the journal
        # cannot reduce, and a turn whose engine raises
        h.core.metrics.on_event({"type": "run.started", "goal": "CANARYGOAL"}, None)
        h.core.metrics.gauges(lambda: {}["CANARYSOURCE"])

        def raising(*_args):
            raise RuntimeError("CANARYEXCEPTION the prompt was: secret")

        async def raising_status():
            raise RuntimeError("CANARYEXCEPTION the tool said: secret")

        routing, status = h.engine.routing, h.toolbox.status
        h.engine.routing, h.toolbox.status = raising, raising_status
        assert h.scrape("/readyz").status_code == 200 and h.scrape("/metrics").status_code == 200
        h.engine.routing, h.toolbox.status = routing, status

        class Unreadable(dict):
            def __getitem__(self, key):
                raise RuntimeError("CANARYEXCEPTION in an event")

        h.core.journal._write(h.core.store._db, Unreadable(type="notice", level="info"), seq=999, turn_id=tid,
                              cid=cid, user_id=user, ts=kit.T0)  # fmt: skip

        failing, more = kit.marked_script("turn-single")
        markers += more
        h.engine.scripts.append(failing[:6])
        run_turn = type(h.engine).run_turn

        async def crashing(self, request, emit, control):
            for event in self.scripts.pop(0):
                await emit(event)
            raise RuntimeError("CANARYEXCEPTION the engine saw: " + request["text"])

        type(h.engine).run_turn = crashing
        try:
            r = h.request("POST", f"/api/v1/conversations/{single}/turns", user,
                          body={"text": "CANARYTEXT again", "client_id": "client-crash"})  # fmt: skip
            assert r.status_code == 202
            crashed = r.json()["turn_id"]
            h.wait_for(lambda: not h.core.turns.is_running(crashed))
            assert h.get(f"/api/v1/turns/{crashed}", user).json()["status"] == "failed"
        finally:
            type(h.engine).run_turn = run_turn
        assert h.client.portal.call(h.core.journal.prune) == 0
        h.close()
    finally:
        tree.removeHandler(handler)
        tree.setLevel(level)

    assert len(markers) > 80
    names = {r.name for r in handler.records}
    # the run really was logged, by the core and by this module
    assert {"web_harness.access", "web_harness.turns", "web_harness.metrics", "web_harness.journal",
            "web_harness.observe"} <= names, names  # fmt: skip
    assert all(name == "web_harness" or name.startswith("web_harness.") for name in names)
    said = [r.getMessage() for r in handler.records]
    assert any("counting an event raised" in line for line in said)
    assert any("a gauge source raised KeyError" in line for line in said)
    assert any("for the journal raised RuntimeError" in line for line in said)
    assert any("the engine raised RuntimeError" in line for line in said)
    for record in handler.records:
        line = record.getMessage()
        for marker in markers:
            assert marker not in line, (record.name, marker, line[:200])
        # the lines of this module are checked whole: also what a formatter would add (a traceback)
        if record.name in ("web_harness.metrics", "web_harness.journal", "web_harness.observe"):
            assert record.exc_info is None and not record.stack_info
            assert "?" not in line and "\n" not in line
    # no query string, no header value, no token in the access log
    access = [r.getMessage() for r in handler.records if r.name == "web_harness.access"]
    assert any(line.startswith("GET /metrics 401") for line in access)
    assert not any(line.startswith("GET /metrics 200") for line in access)  # an answered scrape is not logged
    for line in access:
        assert kit.METRICS_TOKEN not in line and kit.EDGE_SECRET not in line and "Bearer" not in line


def logging_calls(tree: ast.AST):
    """Every call `<something named like a logger>.<level>(...)` of a module."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr not in LOG_METHODS:
            continue
        base = node.func.value
        name = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
        if LOGGER_NAME.search(name):
            yield node


def mentioned(node: ast.AST) -> set[str]:
    """The names an expression mentions: variables, attributes and constant string keys."""
    out: set[str] = set()
    for part in ast.walk(node):
        if isinstance(part, ast.Name):
            out.add(part.id)
        elif isinstance(part, ast.Attribute):
            out.add(part.attr)
        elif isinstance(part, ast.Constant) and isinstance(part.value, str):
            out.add(part.value)
    return out


def check_source(relative: str, source: str) -> tuple[int, list[str]]:
    """(the number of logging calls, what is wrong with them)."""
    problems: list[str] = []
    count = 0
    for call in logging_calls(ast.parse(source)):
        count += 1
        where = f"{relative}:{call.lineno}"
        arguments = list(call.args)
        if call.func.attr == "log" and arguments:
            arguments = arguments[1:]  # the level
        if not arguments or not isinstance(arguments[0], ast.Constant) or not isinstance(arguments[0].value, str):
            problems.append(f"{where}: the message is not a constant format string")
            continue
        values = arguments[1:] + [k.value for k in call.keywords if k.arg not in ("exc_info", "stack_info", "stacklevel")]
        for value in values:
            for name in sorted(mentioned(value) & CONTENT_NAMES):
                if (relative, name) not in ALLOWED:
                    problems.append(f"{where}: a log argument mentions `{name}`")
            if (relative, "result") in ALLOWED:
                for part in ast.walk(value):
                    if (isinstance(part, ast.Subscript) and isinstance(part.value, ast.Name) and part.value.id == "result"
                            and not (isinstance(part.slice, ast.Constant) and part.slice.value in ALLOWED_RESULT_KEYS)):  # fmt: skip
                        problems.append(f"{where}: `result` is read for something that is not a flag, a size or a code")
    return count, problems


def test_log_calls_format_no_content_fields():
    """An AST walk over web/app: no logging call whose arguments mention text, goal, context, content,
    arguments, result, a file's name, user_id or email, and every message is a constant format string
    (so nothing is formatted into it before the logger sees it)."""
    files = sorted(APP.rglob("*.py"))
    assert len(files) > 20
    seen: dict[str, int] = {}
    problems: list[str] = []
    for path in files:
        relative = path.relative_to(APP).as_posix()
        count, found = check_source(relative, path.read_text(encoding="utf-8"))
        seen[relative] = count
        problems += found
    assert not problems, "\n".join(problems)
    assert sum(seen.values()) >= 30
    for relative in ("metrics.py", "journal.py", "api_observe.py", "hub.py", "turns.py", "main.py", "api.py"):
        assert seen.get(relative), f"the walk found no logging call in {relative}"
    # every allow-list entry is still needed: a stale one would hide the next mistake
    for relative, name in ALLOWED:
        source = (APP / relative).read_text(encoding="utf-8")
        assert any(name in mentioned(v) for call in logging_calls(ast.parse(source)) for v in call.args[1:]), (relative, name)

    # the walk itself: what it must catch, and what it must let through
    caught = {
        'log.info("turn %s by %s", turn_id, user_id)': "user_id",
        'log.info("goal %s", run.goal)': "goal",
        'log.warning("upload %s", info["name"])': "name",
        'log.error("tool said %s", outcome.get("text"))': "text",
        'self._log.debug("args %s", call.arguments)': "arguments",
        'logger.info("mail %s", ident.email)': "email",
        'access_log.info("%s", request.headers)': "headers",
        'log.log(logging.INFO, "result %s", result)': "result",
        'log.info("wrote %s", content[:20])': "content",
        'log.info("ctx %s", extra=context)': "context",
    }
    for line, name in caught.items():
        count, found = check_source("x.py", line)
        assert count == 1 and found == [f"x.py:1: a log argument mentions `{name}`"], line
    for line in ('log.info(f"turn {turn_id} said {text}")', 'log.info("turn %s said %s" % (turn_id, text))',
                 'log.info("turn {} said {}".format(turn_id, text))', "log.info(text)", 'log.info("a" + text)'):  # fmt: skip
        count, found = check_source("x.py", line)
        assert count == 1 and found == ["x.py:1: the message is not a constant format string"], line
    for line in ('log.info("turn ended turn=%s", state.turn_id)', 'log.error("raised %s", type(exc).__name__)',
                 'log.exception("unexpected %s on %s %s", type(exc).__name__, request.method, request.url.path)',
                 'log.info("tool=%s ms=%d", spec.exposed, duration_ms)', 'catalogue.info("x %s", text)'):  # fmt: skip
        count, found = check_source("x.py", line)
        assert found == [], line
    assert check_source("tools/__init__.py", 'log.info("tool=%s ok=%s", name, result["ok"])')[1] == []
    assert check_source("tools/__init__.py", 'log.info("tool=%s said %s", name, result["text"])')[1] == [
        "tools/__init__.py:1: a log argument mentions `text`",
        "tools/__init__.py:1: `result` is read for something that is not a flag, a size or a code"]  # fmt: skip
    assert set(contracts.TEXT_KEYS) - {"private", "meta", "call_id"} <= CONTENT_NAMES
