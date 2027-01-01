"""spark-window: the hypervisor's side of the update window, with every command faked."""
import datetime as dt
import getpass
import importlib.machinery
import importlib.util
import json
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "spark-window"
loader = importlib.machinery.SourceFileLoader("spark_window", str(SRC))
sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("spark_window", loader))
loader.exec_module(sw)


@pytest.fixture
def win(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "BACKUP_STATUS", tmp_path / "status.json")
    monkeypatch.setattr(sw, "REBOOT", tmp_path / "reboot-required")
    monkeypatch.setattr(sw, "COPIES", tmp_path / "copies")
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    w = sw.Window({"owner": getpass.getuser(), "repo": "https://github.com/example/deck"}, tmp_path / "state.json")
    w.home, w.tmp, w.calls, w.backup = tmp_path, tmp_path, [], "ok"
    (tmp_path / ".config/deck").mkdir(parents=True)
    (tmp_path / ".config/deck/site.env").write_text(
        "BACKEND_SSH_USER=op\nBACKEND_LAN_IP=192.0.2.1\nWALTER_DOMAIN=walter  # x\n")
    w.walter_state = {"phase": "done", "result": "ok", "message": "fine"}

    def run(cmd, timeout=600, input=None, cwd=None, env=None):
        line = " ".join(cmd)
        w.calls.append(line)
        if "domstate" in line:
            return 0, "running\n"
        if line.startswith(sw.HOST_BACKUP):
            if w.backup == "ok":
                record(w, "ok", sw.now())
            return 0, ""
        if "state.json" in line:
            return 0, json.dumps(w.walter_state)
        return 0, ""
    w.run = run
    w.merged_pins = lambda: []
    record(w, "ok", sw.now() - dt.timedelta(days=7))
    return w


def record(w, result, at):
    (w.tmp / "status.json").write_text(json.dumps({"walter": {"result": result, "last_ok": at.isoformat()}}))


def did(w, text):
    return [c for c in w.calls if text in c]


def test_never_reboots_this_machine():
    code = re.sub(r'""".*?"""', "", SRC.read_text(), flags=re.S)
    assert "systemctl" not in code and not re.search(r"HOST_PATCH, \"(?!apply)", code) and '"reboot"' not in code


def test_good_week(win):
    assert win.cmd_run() == 0
    order = [i for t in ("host-backup", "submit", "host-patch") for i, c in enumerate(win.calls) if t in c]
    assert len(order) == 3 and order == sorted(order)
    n = len(win.calls)
    assert win.cmd_run() == 0 and len(win.calls) == n            # Wednesday: nothing


def test_a_skipped_copy_that_exits_0_stops_everything(win):
    win.backup = "skipped"                                       # 2026-12-27: skipped, and systemd said success
    assert win.cmd_run() == 1
    assert not did(win, "submit") and not did(win, "host-patch") and did(win, "notify-send")
    assert "no new copy" in win.state["alerts"][0]["body"]


def test_game_mode_puts_it_off_and_the_last_day_alerts(win, monkeypatch):
    (win.tmp / ".local/state").mkdir(parents=True)
    (win.tmp / ".local/state/gpu-mode").touch()
    day = dt.datetime(2027, 1, 5, 4).astimezone()                # a Tuesday
    monkeypatch.setattr(sw, "now", lambda: day)
    assert win.cmd_run() == 0 and "done_week" not in win.state and not win.state.get("alerts")
    monkeypatch.setattr(sw, "now", lambda: day + dt.timedelta(days=3))
    win.cmd_run()
    assert "not done this week" in win.state["alerts"][0]["title"] and not did(win, "host-backup")


def test_rollback_alerts_and_the_host_is_still_updated(win):
    win.walter_state.update(result="rolled-back", message="put back: grafana 13.2.4")
    assert win.cmd_run() == 0
    assert "grafana" in win.state["alerts"][0]["body"] and did(win, "host-patch")


def test_failure_on_walter_stops_before_this_machine_and_keeps_every_copy(win):
    win.walter_state.update(result="failed", message="broken")
    for n in ("20261220-040001", "20270105-040001"):
        (win.tmp / "copies" / n).mkdir(parents=True)
    assert win.cmd_run() == 1 and not did(win, "host-patch")
    assert len(list((win.tmp / "copies").iterdir())) == 2


def test_only_this_windows_copy_stays(win):
    t = sw.now()
    names = ["20261220-040001", (t - dt.timedelta(minutes=5)).strftime("%Y%m%d-%H%M%S"), "notes"]
    for n in names:
        (win.tmp / "copies" / n).mkdir(parents=True)
        (win.tmp / "copies" / n / "vda.qcow2").touch()
    win.drop_old_copies(t + dt.timedelta(days=9))                # the newest is not from this window
    assert len(list((win.tmp / "copies").iterdir())) == 3
    win.drop_old_copies(t)
    assert sorted(p.name for p in (win.tmp / "copies").iterdir()) == sorted(names[1:])


def test_pull_request_names_what_waits(win):
    c = {"key": "ghcr.io/x/y", "old_tag": "v1", "tag": "v2", "why": "fixes 3", "new": "ghcr.io/x/y:v2@sha256:" + "a" * 64}
    bodies = []

    def run(cmd, timeout=600, input=None, cwd=None, env=None):
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(win.open)
        if cmd[:3] == ["gh", "pr", "create"]:
            bodies.append(cmd[-1])
            return 0, "https://example/pr/1\n"
        return 0, "changed"
    win.run, win.open = run, []
    assert "pr/1" in win.pull_request({"installed": [], "waiting": [c]})
    assert "waits for this merge" in bodies[0]
    win.open = [{"number": 7, "headRefName": "auto/image-updates-20270105"}]
    assert "#7" in win.pull_request({"waiting": [c]}) and len(bodies) == 1
    assert win.pull_request({"installed": [{**c, "why": "merged"}]}) is None


def test_reboot_reminder_and_ack(win):
    win.cmd_remind()
    assert not did(win, "notify-send")
    sw.REBOOT.touch()
    win.alert("t", "b")
    win.calls.clear()
    win.cmd_remind()
    assert len(did(win, "notify-send")) == 2 and did(win, "sudo host-patch reboot")
    win.cmd_ack()
    assert win.state["alerts"] == []
