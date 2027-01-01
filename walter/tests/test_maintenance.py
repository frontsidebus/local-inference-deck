"""walter/maintenance: the update window. A fake host stands in for docker, apt and systemd; the compose files, the
state and the data copies are real files in a temp dir. The update checker is the real one with a fake network."""
import datetime as dt
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_deploy import deploy, write_env

REPO = Path(__file__).resolve().parents[2]
NOW = dt.datetime.now(dt.timezone.utc)
A, B, C = ("sha256:" + x * 64 for x in "abc")
OLD_DATE = (NOW - dt.timedelta(days=30)).isoformat()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pins = load("pins", REPO / "walter/maintenance/pins.py")
sm = load("spark_maintenance", REPO / "walter/maintenance/spark_maintenance.py")
COMPOSE = """services:
  db:
    # postgres:17 (pinned)
    image: postgres@%s
  grafana:
    image: grafana/grafana:13.2.3@%s   # dashboards
""" % (A, A)


class FakeHost:
    """Docker, apt and systemd. `broken`: digests whose containers never get healthy."""

    def __init__(self, tmp):
        self.tmp, self.calls, self.t = tmp, [], 0.0
        self.broken, self.skip_backup, self.fail, self.upgrades = set(), False, set(), []
        self.slots, self.driver, self.gpu_ok, self.model = False, "1.0", True, "ready"
        (tmp / "vol").mkdir()
        (tmp / "vol/data").write_text("before")

    def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t

    def up(self):
        text = (self.tmp / "srv/gw/compose.yaml").read_text()
        return not any(d in text for d in self.broken)

    def run(self, cmd, timeout=600, env=None):
        line = " ".join(cmd)
        self.calls.append(line)
        if any(f in line for f in self.fail):
            return 1, "error"
        if cmd[:2] == ["docker", "ps"]:
            return 0, json.dumps({"Names": "gw-db-1", "Labels": "", "Status": "Up 1 hour (healthy)" if self.up()
                                  else "Up 1 minute (unhealthy)"}) + "\n"
        if "image inspect" in line:
            return 0, OLD_DATE + "\n"
        if "volume inspect" in line:
            return 0, str(self.tmp / "vol") + "\n"
        if "up -d" in line and not self.up():
            (self.tmp / "vol/data").write_text("migrated by the new version")
        if cmd[0] in ("cp", "rsync"):
            subprocess.run(cmd, check=True)
        if cmd[0] == "nvidia-smi":
            return (0, "1\n1\n") if self.gpu_ok else (9, "version mismatch")
        if line.startswith("systemctl start spark-backup") and not self.skip_backup:
            (self.tmp / "LAST_OK").write_text(dt.datetime.now(dt.timezone.utc).isoformat() + " x\n")
        if line.startswith("apt-get -s"):
            return 0, "".join("Inst %s [%s] (2.0 x)\n" % u for u in self.upgrades)
        if "modinfo" in line:
            return 0, self.driver + "\n"
        return 0, ""

    def http(self, url, key_file=None, body=None, timeout=20):
        if url.endswith("/running"):
            return {"running": [{"model": "m", "state": self.model, "proxy": "http://m"}]}
        if url.endswith("/slots"):
            return [{"is_processing": self.slots}]
        return {"choices": [1]}

    def did(self, text):
        return [c for c in self.calls if text in c]


@pytest.fixture
def box(tmp_path):
    host = FakeHost(tmp_path)
    (tmp_path / "srv/gw").mkdir(parents=True)
    (tmp_path / "srv/gw/compose.yaml").write_text(COMPOSE)
    for f, text in (("key", "k"), ("boot", "boot-1"), ("nvidia", "NVRM: x  Kernel Module  1.0  y")):
        (tmp_path / f).write_text(text)
    cfg = {"state_dir": str(tmp_path / "state"), "pins": str(REPO / "walter/maintenance/pins.py"),
           "compose_glob": str(tmp_path / "srv/*/compose.yaml"), "disk_copy_max_hours": 6, "min_age_days": 3,
           "idle_wait_seconds": 60, "image_wait_seconds": 60, "boot_wait_seconds": 60, "settle_seconds": 5, "gpus": 2,
           "free_gib": {}, "backups": [["spark-backup.service", str(tmp_path / "LAST_OK")]], "restore_test": "restore",
           "units": ["docker"], "http_checks": ["http://x/health"], "gateway": "http://gw",
           "gateway_keys": [str(tmp_path / "key")], "models": ["coder"], "llama_swap": "http://ls",
           "llama_swap_key": str(tmp_path / "key"), "harness_db": "", "nvidia_proc": str(tmp_path / "nvidia"),
           "boot_id": str(tmp_path / "boot"), "reboot_required": str(tmp_path / "reboot-required"),
           "images": {"docker.io/postgres": {"mode": "auto", "volumes": ["pg"]},
                      "docker.io/grafana/grafana": {"mode": "auto"}}}
    (tmp_path / "state").mkdir()
    m = sm.Maintenance(cfg, host, pins)
    m.tmp = tmp_path
    m.plan = ([], [])
    m.candidates = lambda chk: m.plan
    m.cfg["update_check"] = str(REPO / "walter/maintenance/pins.py")     # loaded, not used: candidates is faked
    assert m.submit({"disk_copy": NOW.isoformat(), "approved": []}) == 0
    return m


PG = {"key": "docker.io/postgres", "old": A, "old_tag": "17", "new": "postgres:17@" + B, "tag": "17", "why": "rebuilt"}


def compose(m):
    return (m.tmp / "srv/gw/compose.yaml").read_text()


# ---- pins -------------------------------------------------------------------------------------------------------

def test_replace_keeps_the_layout_and_moves_the_comment():
    text, n = pins.replace(COMPOSE, A, "postgres:18@" + B)
    assert n == 1 and "# postgres:18\n    image: postgres@%s\n" % B in text
    text, n = pins.replace(COMPOSE, A, "grafana/grafana:13.2.4@" + B)
    assert n == 1 and "image: grafana/grafana:13.2.4@%s   # dashboards\n" % B in text
    assert pins.replace(COMPOSE, C, "postgres:18@" + B) == (COMPOSE, 0)


def test_tags_come_from_the_comment():
    assert pins.tagged(COMPOSE) == ["postgres:17@" + A, "grafana/grafana:13.2.3@" + A]


def test_every_pinned_image_of_the_repo_is_read():
    """A compose file whose pin this code cannot read would silently never be updated."""
    for f in (REPO / "walter").glob("*/compose.yaml.tmpl"):
        text = f.read_text()
        assert len(pins.tagged(text)) == len(re.findall(r"^\s*image:.*@sha256:", text, re.M)), f


def test_repin_changes_templates_and_dockerfiles(tmp_path):
    shutil.copytree(REPO / "walter", tmp_path / "walter", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (tmp_path / "refs").write_text(json.dumps(["python:3.13-alpine@" + C, "ghcr.io/berriai/litellm:v1.999.0@" + B]))
    assert pins.main(["repin", str(tmp_path), "--refs", str(tmp_path / "refs")]) == 0
    assert C in (tmp_path / "walter/harness/web/Dockerfile").read_text()
    assert C in (tmp_path / "walter/monitoring/compose.yaml.tmpl").read_text()
    gw = (tmp_path / "walter/gateway/compose.yaml.tmpl").read_text()
    assert "# ghcr.io/berriai/litellm:v1.999.0\n    image: ghcr.io/berriai/litellm@" + B in gw


# ---- what may be installed ---------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def chk(tmp_path_factory):
    d = tmp_path_factory.mktemp("chk")
    text = (REPO / "walter/update-check/spark-update-check.py.tmpl").read_text()
    (d / "chk.py").write_text(text.replace("${BACKEND_SSH_USER}", "op"))
    return load("chk", d / "chk.py")


class Net:
    def __init__(self, releases, advisories):
        self.rels = [{"tag_name": t, "draft": False, "prerelease": pre, "published_at":
                      (NOW - dt.timedelta(days=age)).strftime("%Y-%m-%dT%H:%M:%SZ")} for t, age, pre in releases]
        self.advs = [{"vulnerabilities": [{"vulnerable_version_range": "< " + p, "patched_versions": p}],
                      "published_at": "2026-12-01T00:00:00Z"} for p in advisories]

    def github(self, path, params=None):
        return self.advs

    def _gh_get(self, url):
        return self.rels, {}


@pytest.mark.parametrize("cur,releases,advisories,tag,alone", [
    ("v3.15.0", [("v3.17.0", 40, False), ("v3.15.1", 40, False)], [], "v3.15.0", True),              # nothing to fix
    ("v3.15.0", [("v3.17.0", 40, False), ("v3.15.1", 40, False)], ["3.15.1"], "v3.15.1", True),      # smallest step
    ("v3.15.0", [("v3.17.0", 40, False), ("v3.15.1", 40, False)], ["3.15.1", "3.16.0"], "v3.17.0", True),
    ("v3.15.0", [("v4.0.0", 40, False)], ["4.0.0"], "v3.15.0", True),                                # a major never
    ("v3.15.0", [("v3.15.1", 1, False), ("v3.15.2-rc1", 40, True)], ["3.15.1"], "v3.15.0", True),    # too new, rc
    ("0.60.6", [("v0.62.0", 40, False)], ["0.62.0"], "0.62.0", False),                               # 0.x minor: a person
    ("17", [], [], "17", True)])
def test_target(box, chk, cur, releases, advisories, tag, alone):
    key = "ghcr.io/google/cadvisor"
    got = box.target(chk, Net(releases, advisories), key, cur)
    assert (got[0], got[2]) == (tag, alone)


def test_merged_pin_installs_but_the_repos_old_pin_does_not_undo_an_update(box, chk, monkeypatch):
    del box.candidates
    monkeypatch.setattr(chk, "Http", lambda token: None)
    monkeypatch.setattr(box, "target", lambda *a: (_ for _ in ()).throw(RuntimeError("offline")))
    box.state["request"]["approved"] = {"docker.io/postgres": "postgres:17@" + B}
    assert [c["new"] for c in box.candidates(chk)[0]] == ["postgres:17@" + B]
    # A was installed by an earlier window, where the repo still says B
    (box.tmp / "state/overrides.json").write_text(json.dumps({"overrides": [{"base": B, "ref": "postgres:17@" + A}]}))
    assert box.candidates(chk) == ([], [])


# ---- gates: nothing may change ------------------------------------------------------------------------------------

def untouched(m):
    return compose(m) == COMPOSE and not m.host.did("apt-get") and not m.host.did("docker pull") \
        and not m.host.did("reboot")


def test_a_backup_job_that_exits_0_without_a_backup_stops_everything(box):
    box.plan = ([PG], [])
    box.host.skip_backup = True
    (box.tmp / "LAST_OK").write_text((NOW - dt.timedelta(hours=12)).isoformat() + " old\n")
    box.run()
    assert box.state["result"] == "failed" and "without a new backup" in box.state["message"] and untouched(box)


@pytest.mark.parametrize("breaks,result,text", [
    (lambda m: m.host.fail.add("restore"), "failed", "does not restore"),
    (lambda m: m.host.fail.add("systemctl start spark-backup"), "failed", "nothing was updated"),
    (lambda m: m.host.broken.add(A), "failed", "not healthy before"),
    (lambda m: setattr(m.host, "slots", True), "deferred", "in use"),
    (lambda m: m.state["request"].update(disk_copy=(NOW - dt.timedelta(hours=7)).isoformat()), "failed", "disk copy")])
def test_gates(box, breaks, result, text):
    box.plan = ([PG], [])
    breaks(box)
    box.save()
    box.run()
    assert box.state["result"] == result and text in box.state["message"] and untouched(box)


def test_submit_refuses_a_second_window_and_a_bad_request(box):
    with pytest.raises(ValueError):
        box.submit({"disk_copy": NOW.isoformat()})
    box.save(phase="done")
    with pytest.raises(ValueError):
        box.submit({"disk_copy": NOW.isoformat(), "approved": ["postgres:17; rm -rf /"]})


# ---- images ------------------------------------------------------------------------------------------------------

def test_good_update_is_recorded_for_deploy(box):
    box.plan = ([PG], [])
    box.run()
    assert box.state["result"] == "ok", box.state
    assert B in compose(box)
    assert pins.load_overrides(box.tmp / "state/overrides.json") == [{"base": A, "ref": "postgres:17@" + B}]
    assert not box.host.did("reboot")


def test_bad_update_goes_back_with_its_data_and_is_not_tried_again(box):
    box.plan = ([PG], [])
    box.host.broken.add(B)
    box.run()
    assert box.state["result"] == "rolled-back" and "postgres 17" in box.state["message"]
    assert compose(box) == COMPOSE and (box.tmp / "vol/data").read_text() == "before"
    assert box.refused() == {B} and not (box.tmp / "state/overrides.json").exists()
    assert box.state["inflight"] is None


def test_a_bug_during_an_update_puts_the_image_back(box, monkeypatch):
    box.plan = ([PG], [])
    monkeypatch.setattr(box, "record", lambda c: 1 / 0)
    box.run()
    assert box.state["result"] == "failed" and "ZeroDivisionError" in box.state["message"] and compose(box) == COMPOSE


def test_power_cut_during_an_update_is_undone_at_boot(box, monkeypatch):
    box.plan = ([PG], [])

    def cut(job):
        raise KeyboardInterrupt
    with monkeypatch.context() as mp:
        mp.setattr(box, "start", cut)
        with pytest.raises(KeyboardInterrupt):
            box.run()
    assert B in compose(box)
    again = sm.Maintenance(box.cfg, box.host, pins)
    again.resume()
    assert compose(box) == COMPOSE and again.state["result"] == "failed" and "put back" in again.state["message"]


# ---- packages and the reboot -------------------------------------------------------------------------------------

def reboots(m):
    return len(m.host.did("systemctl reboot"))


def boot(m, driver):
    (m.tmp / "boot").write_text("boot-%s-%d" % (driver, reboots(m)))
    (m.tmp / "nvidia").write_text("NVRM: x  Kernel Module  %s  y" % driver)
    n = sm.Maintenance(m.cfg, m.host, pins)
    n.tmp = m.tmp
    n.resume()
    return n


@pytest.fixture
def upgrade(box, monkeypatch):
    box.host.upgrades = [("nvidia-driver-580", "1.0")]
    monkeypatch.setattr(sm.Maintenance, "save_packages", lambda self, ch: (
        (self.rundir / "debs").mkdir(exist_ok=True), (self.rundir / "debs/nvidia-driver-580_1.0_amd64.deb").touch(), [])[2])
    real = box.host.run

    def run(cmd, timeout=600, env=None):
        if cmd[0] == "apt-get" and cmd[-1] == "upgrade" and "-s" not in cmd:
            box.host.driver = "2.0"
        if "--allow-downgrades" in cmd:
            box.host.driver = "1.0"
        return real(cmd, timeout, env)
    box.host.run = run
    return box


def test_new_driver_reboots_and_finishes_after_the_boot(upgrade):
    upgrade.run()
    assert upgrade.state["phase"] == "rebooted" and reboots(upgrade) == 1
    n = boot(upgrade, "2.0")
    assert n.state["result"] == "ok" and reboots(upgrade) == 1 and not upgrade.host.did("--allow-downgrades")


def test_a_driver_that_does_not_work_is_put_back_once(upgrade):
    upgrade.run()
    upgrade.host.gpu_ok = False
    n = boot(upgrade, "2.0")
    assert upgrade.host.did("--allow-downgrades") and reboots(upgrade) == 2 and n.state["phase"] == "rebooted"
    upgrade.host.gpu_ok = True
    n = boot(upgrade, "1.0")
    assert n.state["result"] == "failed" and "old ones are back" in n.state["message"] and reboots(upgrade) == 2


def test_no_reboot_loop_when_the_old_packages_do_not_help(upgrade):
    upgrade.run()
    upgrade.host.gpu_ok = False
    boot(upgrade, "2.0")
    n = boot(upgrade, "1.0")
    assert n.state["result"] == "failed" and reboots(upgrade) == 2


def test_failed_upgrade_is_put_back_without_a_reboot(upgrade):
    upgrade.host.fail.add("--with-new-pkgs upgrade")
    real = upgrade.host.run
    upgrade.host.run = lambda cmd, timeout=600, env=None: (0, "Inst nvidia-driver-580 [1.0] (2.0 x)\n") \
        if "-s" in cmd else real(cmd, timeout, env)
    upgrade.run()
    assert upgrade.state["result"] == "failed" and upgrade.host.did("--allow-downgrades") and not reboots(upgrade)


def test_driver_upgraded_without_a_reboot_is_repaired_by_the_window(box):
    """What happened on 2027-01-01: packages new, module old, nothing starts on the GPUs."""
    box.plan = ([PG], [])
    box.host.driver, box.host.gpu_ok, box.host.model = "2.0", False, "starting"
    box.run()
    assert reboots(box) == 1 and compose(box) == COMPOSE and box.host.did("systemctl start spark-backup")
    box.host.gpu_ok, box.host.model = True, "ready"
    assert boot(box, "2.0").state["result"] == "ok"


def test_resume_does_nothing_without_an_open_window(box):
    box.save(phase="done", result="ok")
    before = len(box.host.calls)
    assert box.resume() == 0 and len(box.host.calls) == before


# ---- deploy.sh ---------------------------------------------------------------------------------------------------

def test_deploy_installs_it_and_keeps_an_image_the_window_installed(tmp_path):
    env, root = write_env(tmp_path, RESTIC_BUCKET="spark-backups-example"), tmp_path / "root"
    deploy(root, env)
    cfg = json.loads((root / "etc/spark-maintenance/config.json").read_text())
    assert [b[0] for b in cfg["backups"]] == ["spark-backup.service", "spark-offsite.service"]
    assert (root / "usr/local/sbin/spark-maintenance").stat().st_mode & 0o777 == 0o750
    f = root / "srv/monitoring/compose.yaml"
    (ref,) = [r for r in pins.refs(f.read_text()) if "grafana" in r]
    new = "grafana/grafana:13.2.99@" + B
    o = root / "var/lib/spark-maintenance/overrides.json"
    o.write_text(json.dumps({"overrides": [{"base": ref.split("@")[1], "ref": new}]}))
    assert "pin " in deploy(root, env) and new in f.read_text()
    o.write_text(json.dumps({"overrides": [{"base": C, "ref": new}]}))         # the repo's pin has moved on
    deploy(root, env)
    assert ref in f.read_text() and new not in f.read_text()


def test_config_without_optional_components_is_valid(tmp_path):
    deploy(tmp_path / "root", write_env(tmp_path))
    cfg = json.loads((tmp_path / "root/etc/spark-maintenance/config.json").read_text())
    assert [b[0] for b in cfg["backups"]] == ["spark-backup.service"]


@pytest.mark.parametrize("bucket,daily,weekly", [("", 14, 8), ("spark-backups-example", 1, 0)])
def test_one_local_backup_only_with_an_offsite_copy(tmp_path, bucket, daily, weekly):
    deploy(tmp_path / "root", write_env(tmp_path, RESTIC_BUCKET=bucket))
    text = (tmp_path / "root/usr/local/sbin/spark-backup.sh").read_text()
    assert re.findall(r"^KEEP_\w+=(\d+)$", text, re.M) == [str(daily), str(weekly)]
