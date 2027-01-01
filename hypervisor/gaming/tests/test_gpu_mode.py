"""gpu-mode's mode logic (game-mode, host-mode, ai-mode), run for real against a fake host.

No root, GPU or libvirt: virsh, systemctl, ssh and friends are fake_host.py on PATH, the state file lives in a
temporary HOME, and GPU_MODE_SYSFS / GPU_MODE_MEMINFO point gpu-mode at a fake /sys and /proc/meminfo. This pins
what the script decides and in which order. What libvirt, systemd and the NVIDIA driver really do is the
live gates' job (hypervisor/inference/README.md), not this file's.
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_host as fake  # noqa: E402

GAMING = Path(__file__).resolve().parents[1]
ALL, SPLIT = sorted(fake.GPU0 + fake.GPU1), sorted(fake.GPU0)
JUDGE_LINE = " ".join(fake.JUDGE) + " "
CHANGES = ("virsh", ("shutdown", "start", "destroy", "detach-device", "attach-device", "setmem", "setmaxmem",
                     "net-start", "net-destroy", "define", "vcpupin", "iothreadpin", "emulatorpin")), ("systemctl", ("start", "stop"))


class Host:
    def __init__(self, tmp, unit, runit=None):
        self.home, self.sys, self.bindir = tmp / "home", tmp / "sys", tmp / "bin"
        self.state_json, self.log, self.phases = tmp / "state.json", tmp / "calls.log", tmp / "phases.log"
        self.state_file = self.home / ".local/state/gpu-mode"
        for d in (self.home / "vm-backups", self.bindir, self.sys / "class/net", self.sys / "devices/system/cpu"):
            d.mkdir(parents=True)
        for drv in ("vfio-pci", "nvidia"):
            (self.sys / "bus/pci/drivers" / drv).mkdir(parents=True)
        for bdf in fake.GPU0 + fake.GPU1:
            (self.sys / "bus/pci/devices" / bdf).mkdir(parents=True)
            (self.sys / "bus/pci/devices" / bdf / "driver").symlink_to(self.sys / "bus/pci/drivers/vfio-pci")
        (self.sys / "devices/system/cpu/online").write_text("0-31\n")
        for u in ("system.slice", "user.slice", "init.scope"):
            (self.sys / "fs/cgroup" / u).mkdir(parents=True)
            (self.sys / "fs/cgroup" / u / "cpuset.cpus.effective").write_text("0-31\n")
        self.meminfo = tmp / "meminfo"
        self.meminfo.write_text("MemTotal:       131000000 kB\nMemAvailable:   100000000 kB\n")
        self.site = tmp / "site.env"
        self.site.write_text("WALTER_DOMAIN=walter\nBACKEND_SSH_USER=operator\nBACKEND_LAN_IP=192.168.122.10\n"
                             "BACKEND_WG_IP=10.100.0.2\n")
        (self.home / "vm-backups/walter-baseline.xml").write_text(fake.walter_xml(ALL, 80))
        (self.home / "vm-backups/hostdev-gpu1.xml").write_text(fake.hostdev_xml(fake.GPU1[0]))
        (self.home / "vm-backups/hostdev-gpu1a.xml").write_text(fake.hostdev_xml(fake.GPU1[1]))
        (self.home / "vm-backups/hostdev-gpu0.xml").write_text(fake.hostdev_xml(fake.GPU0[0]))
        (self.home / "vm-backups/hostdev-gpu0a.xml").write_text(fake.hostdev_xml(fake.GPU0[1]))
        for name in ("virsh", "systemctl", "ssh", "journalctl", "pgrep", "sleep", "date"):
            self._cmd(name, f'exec {sys.executable} {fake.__file__} {name} "$@"')
        # write_state replaces the state file with mv: record every phase it writes, then really move it
        self._cmd("mv", 'case "$2" in */gpu-mode) echo "$(sed -n s/^mode=//p "$1") $(sed -n s/^phase=//p "$1")" '
                        f'>>"$FAKE_PHASES" ;; esac\nexec {shutil.which("mv")} "$@"')
        self.set(**fake.initial(unit, runit))

    def _cmd(self, name, body):
        p = self.bindir / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)

    # --- the fake host's state
    @property
    def st(self):
        return json.loads(self.state_json.read_text())

    def set(self, **kw):
        st = self.st if self.state_json.exists() else {}
        st.update(kw)
        self.state_json.write_text(json.dumps(st))

    def walter(self, state, cfg, mem, live=None):
        st = self.st
        st["dom"]["walter"] = {"state": state, "cfg": list(cfg), "mem": mem, "maxmem": mem,
                               "live": list(cfg if live is None else live) if state == "running" else []}
        self.set(dom=st["dom"])

    def gaming(self, state):
        st = self.st
        st["dom"]["linux-gaming"]["state"] = state
        self.set(dom=st["dom"])

    def driver(self, name="?", card=fake.GPU1):
        if name != "?":
            fake.set_driver(self.sys, name, card)
        link = self.sys / "bus/pci/devices" / card[0] / "driver"
        return os.path.basename(os.readlink(link)) if link.is_symlink() else None

    def write_state(self, mode, phase, judge=JUDGE_LINE):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(f"mode={mode}\nphase={phase}\nsince=2026-01-01T12:00:00+00:00\njudge={judge}\n")
        if judge:
            self.set(judge=[])

    # --- running gpu-mode and reading what it did
    def run(self, name, *args):
        env = dict(os.environ, HOME=str(self.home), SITE_ENV=str(self.site), GPU_MODE_SYSFS=str(self.sys),
                   GPU_MODE_MEMINFO=str(self.meminfo), FAKE_STATE=str(self.state_json), FAKE_LOG=str(self.log),
                   FAKE_PHASES=str(self.phases), PATH=f"{self.bindir}:{os.environ['PATH']}")
        return subprocess.run(["bash", str(GAMING / name), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)

    def calls(self, name=None):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [ln for ln in lines if name is None or ln.split()[0] == name]

    def changes(self):
        """Calls that change the host: virsh and systemctl verbs that are not reads."""
        out = []
        for ln in self.calls():
            w = [x for x in ln.split() if not x.startswith("-") and x != "qemu:///system"]
            if w[0] == "virsh" and w[1] in ("vcpupin", "emulatorpin") and len(w) == 3:
                continue                                                     # without a CPU list it only reads
            if any(w[0] == cmd and w[1] in verbs for cmd, verbs in CHANGES):
                out.append(" ".join(w))
        return out

    def phase_log(self):
        return self.phases.read_text().splitlines() if self.phases.exists() else []

    def assert_ai_mode(self):
        st, w = self.st, self.st["dom"]["walter"]
        assert (w["state"], sorted(w["live"]), sorted(w["cfg"]), w["mem"], w["maxmem"]) == ("running", ALL, ALL, 80, 80)
        assert st["dom"]["linux-gaming"]["state"] == "shut off" and st["net"] == "no"
        assert self.driver() == "vfio-pci" and st["unit"] in (None, "inactive", "failed")
        assert self.driver(card=fake.GPU0) == "vfio-pci" and st["runit"] in (None, "inactive", "failed")
        assert not self.state_file.exists()


@pytest.fixture(params=["pilot installed", "no pilot"])
def host(request, tmp_path):
    """A host in AI mode, with and without the inference unit installed."""
    return Host(tmp_path, "inactive" if request.param == "pilot installed" else None)


@pytest.fixture
def pilot(tmp_path):
    return Host(tmp_path, "inactive")


def oks(r):
    return [ln[8:] for ln in r.stdout.splitlines() if ln.startswith("  ok:   ")]


def fails(r):
    return [ln[8:] for ln in r.stdout.splitlines() if ln.startswith("  FAIL: ")]


def at_phase(h, mode, phase):
    """Put the host where game-mode (mode=split) or host-mode (mode=host) leaves it when it stops in `phase`."""
    h.write_state(mode, phase)
    if phase == "walter-shutdown":
        h.walter("shut off", ALL, 80)
    elif phase == "walter-reconfig":
        h.walter("shut off", SPLIT, 64)
    elif phase != "judge-paused":
        h.walter("running", SPLIT, 64)
    if (mode, phase) in (("split", "gaming-start"), ("split", "done")):
        h.set(net="yes")
    if (mode, phase) == ("split", "done"):
        h.gaming("running")
    if (mode, phase) == ("host", "done"):
        h.set(unit="active")
        h.driver("nvidia")


# --- pre-checks ------------------------------------------------------------------------------
GAME_CHECKS = [
    "no gpu-mode state (not already in game or host mode",
    "linux-gaming is defined with GPU1",
    "linux-gaming is shut off",
    "Walter is running",
    "Walter's running hostdevs match the baseline",
    "Walter's saved config matches the baseline and has 80 GiB",
    "GPU1 (0000:03:00.0 0000:03:00.1) is on vfio-pci",
    "gaming-guard.service is active",
    "no eval run or GPU guard running",
    "outside Walter's backup window",
    "host RAM: 95 GiB available; needs 16 (24 for the game",
    "Walter reachable over ssh and coder loaded",
]
HOST_CHECKS = [
    GAME_CHECKS[0],
    "linux-gaming is shut off or not defined",
    "inference-gpu.service is installed and not active",
    *GAME_CHECKS[3:7], *GAME_CHECKS[8:10],
    "host RAM: 95 GiB available; needs 16 (32 for the container",
    GAME_CHECKS[11],
]


def assert_checks(r, want):
    got = oks(r)
    assert len(got) == len(want) + 1 and got[-1] == "all pre-checks pass", r.stdout
    for g, w in zip(got, want):
        assert g.startswith(w), (g, w)


def test_game_pre_checks_in_order_and_nothing_changes(host):
    r = host.run("gpu-mode", "check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert_checks(r, GAME_CHECKS)
    assert host.changes() == [] and not host.state_file.exists()
    assert not any("inference-gpu" in c for c in host.calls("systemctl"))   # game mode never asks about the unit


def test_host_mode_check_runs_host_modes_list(pilot):
    r = pilot.run("host-mode", "check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert_checks(r, HOST_CHECKS)
    assert pilot.changes() == []
    assert_checks(pilot.run("game-mode", "check"), GAME_CHECKS)


def test_host_mode_refuses_without_the_unit(tmp_path):
    h = Host(tmp_path, None)
    r = h.run("host-mode", "--yes")
    assert r.returncode == 1 and "pre-checks failed; nothing changed" in r.stderr
    assert [f for f in fails(r) if f.startswith("inference-gpu.service is installed")]
    assert h.changes() == []


@pytest.mark.parametrize("name", ["game-mode", "host-mode"])
@pytest.mark.parametrize("fault,reason", [
    ({"hhmm": "0400"}, "outside Walter's backup window"),
    ({"eval_running": True}, "no eval run or GPU guard running"),
    ({"walter_ssh": False}, "Walter reachable over ssh and coder loaded"),
    ("meminfo", "host RAM: 9 GiB available"),
    ("gaming running", "linux-gaming is shut off"),
    ("gpu1 on nvidia", "GPU1 (0000:03:00.0 0000:03:00.1) is on vfio-pci"),
])
def test_one_failed_pre_check_refuses_and_changes_nothing(pilot, name, fault, reason):
    if fault == "meminfo":
        pilot.meminfo.write_text("MemAvailable:   10000000 kB\n")
    elif fault == "gaming running":
        pilot.gaming("running")
    elif fault == "gpu1 on nvidia":
        pilot.driver("nvidia")
    else:
        pilot.set(**fault)
    r = pilot.run(name, "--yes")
    assert r.returncode == 1 and "pre-checks failed; nothing changed" in r.stderr
    assert [f.startswith(reason) for f in fails(r)] == [True], r.stdout
    assert pilot.changes() == [] and not pilot.state_file.exists() and pilot.st["judge"] == fake.JUDGE


# --- the way in ------------------------------------------------------------------------------
WALTER_SPLIT = [
    "systemctl stop " + " ".join(fake.JUDGE),
    "virsh shutdown walter",
    "virsh detach-device walter HOME/vm-backups/hostdev-gpu1a.xml",
    "virsh detach-device walter HOME/vm-backups/hostdev-gpu1.xml",
    "virsh setmem walter 64G",
    "virsh setmaxmem walter 64G",
    "virsh start walter",
    *[f"virsh vcpupin walter {v} 8-15,24-31" for v in range(4)],
    "virsh emulatorpin walter 8-15,24-31",
]


def test_game_mode_steps_and_phases(host):
    r = host.run("game-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.phase_log() == ["split " + p for p in
                                ("judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "gaming-start", "done")]
    assert [c.replace(str(host.home), "HOME") for c in host.changes()] == WALTER_SPLIT + [
        "virsh net-start gaming-nat", "virsh start linux-gaming"]
    st, w = host.st, host.st["dom"]["walter"]
    assert (w["state"], sorted(w["live"]), sorted(w["cfg"]), w["mem"], w["maxmem"]) == ("running", SPLIT, SPLIT, 64, 64)
    assert st["dom"]["linux-gaming"]["state"] == "running" and st["net"] == "yes" and st["judge"] == []
    assert host.state_file.read_text() == f"mode=split\nphase=done\nsince=2026-01-01T12:00:00+00:00\njudge={JUDGE_LINE}\n"
    assert host.driver() == "vfio-pci" and host.st["unit"] in (None, "inactive")
    assert not any("inference-gpu" in c for c in host.calls("systemctl"))


OTHER = {"vcpu0": "0-31", "vcpu1": "0-31", "emulator": "0-31", "iothread1": "0-31"}


def add_vm(h, name, pins, state="running"):
    st = h.st
    st["dom"][name] = {"state": state, "pins": dict(pins)}
    h.set(dom=st["dom"])


def test_other_running_vms_leave_the_gaming_cores_and_get_their_cpus_back(host):
    """The hook refuses the game while another VM may run on its cores; a VM left running must not block it."""
    kept = {"vcpu0": "8-9", "emulator": "8-15,24-31"}
    add_vm(host, "other", OTHER)
    add_vm(host, "tidy", kept)
    add_vm(host, "idle", OTHER, "shut off")
    r = host.run("game-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert set(host.st["dom"]["other"]["pins"].values()) == {"8-15,24-31"}
    assert host.st["dom"]["tidy"]["pins"] == kept and host.st["dom"]["idle"]["pins"] == OTHER
    assert "other moved to CPUs 8-15,24-31 until ai-mode" in oks(r)
    assert not [c for c in host.changes() if "tidy" in c or "idle" in c]
    assert "phase=done\n" in host.state_file.read_text() and "id-other/vcpu0=0-31 " in host.state_file.read_text()
    r = host.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.st["dom"]["other"]["pins"] == OTHER and host.st["dom"]["tidy"]["pins"] == kept
    host.assert_ai_mode()


def test_a_vm_that_cannot_be_moved_stops_game_mode_and_ai_mode_restores(host):
    add_vm(host, "other", OTHER)
    host.set(pin_fails="id-other")
    r = host.run("game-mode", "--yes")
    assert r.returncode == 1 and "could not move the other VMs off the gaming cores. Run ai-mode." in r.stderr
    assert host.st["dom"]["linux-gaming"]["state"] == "shut off"
    host.set(pin_fails=None)
    assert host.run("ai-mode", "--yes").returncode == 0
    assert host.st["dom"]["other"]["pins"] == OTHER
    host.assert_ai_mode()


def test_ai_mode_ignores_a_moved_vm_that_is_off_by_now(host):
    add_vm(host, "other", OTHER)
    assert host.run("game-mode", "--yes").returncode == 0
    add_vm(host, "other", OTHER, "shut off")
    r = host.run("ai-mode", "--yes")
    assert r.returncode == 0 and "warning" not in r.stdout, r.stdout + r.stderr
    host.assert_ai_mode()


def test_host_mode_leaves_other_vms_alone(pilot):
    add_vm(pilot, "other", OTHER)
    assert pilot.run("host-mode", "--yes").returncode == 0
    assert pilot.st["dom"]["other"]["pins"] == OTHER


def test_host_mode_steps_and_phases(pilot):
    r = pilot.run("host-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert pilot.phase_log() == ["host " + p for p in
                                 ("judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "host-start", "done")]
    assert [c.replace(str(pilot.home), "HOME") for c in pilot.changes()] == WALTER_SPLIT + [
        "systemctl start inference-gpu.service"]
    st, w = pilot.st, pilot.st["dom"]["walter"]
    assert (w["state"], sorted(w["live"]), w["mem"]) == ("running", SPLIT, 64)
    assert st["unit"] == "active" and pilot.driver() == "nvidia"
    assert st["dom"]["linux-gaming"]["state"] == "shut off" and st["net"] == "no"
    assert "mode=host\nphase=done\n" in pilot.state_file.read_text()


def test_a_second_switch_is_refused_while_one_holds_the_lock(pilot):
    pilot.state_file.parent.mkdir(parents=True)
    with open(str(pilot.state_file) + ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        for name in ("game-mode", "host-mode", "ai-mode"):
            r = pilot.run(name, "--yes")
            assert r.returncode == 1 and "another game-mode/host-mode/ai-mode is running" in r.stderr
    assert pilot.changes() == []


@pytest.mark.parametrize("name,never", [("game-mode", "virsh start linux-gaming"),
                                        ("host-mode", "systemctl start inference-gpu.service")])
def test_step_5_stops_when_gpu1_left_vfio_while_walter_restarted(pilot, name, never):
    pilot.set(walter_start_moves_gpu1="nvidia")
    r = pilot.run(name, "--yes")
    assert r.returncode == 1 and "GPU1 is not on vfio-pci after Walter released it. Run ai-mode." in r.stderr
    assert never not in pilot.changes() and "virsh net-start gaming-nat" not in pilot.changes()
    assert f"phase={'gaming-start' if name == 'game-mode' else 'host-start'}\n" in pilot.state_file.read_text()


def test_host_mode_is_not_done_when_the_start_left_gpu1_off_nvidia(pilot):
    pilot.set(start="no-bind")
    r = pilot.run("host-mode", "--yes")
    assert r.returncode == 1 and "GPU1 is on 'vfio-pci', not nvidia. Run ai-mode." in r.stderr
    assert "mode=host\nphase=host-start\n" in pilot.state_file.read_text()
    r = pilot.run("ai-mode", "--yes")                                            # the unit is active: it is stopped
    assert r.returncode == 0, r.stdout + r.stderr
    assert "systemctl stop inference-gpu.service" in pilot.changes()
    pilot.assert_ai_mode()
    assert pilot.st["unit"] == "inactive"


def test_host_mode_ai_is_ai_mode(pilot):
    # the way out when ~/bin/ai-mode is still an older gpu-mode that does not know the unit
    assert pilot.run("host-mode", "--yes").returncode == 0
    r = pilot.run("host-mode", "ai", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "systemctl stop inference-gpu.service" in pilot.changes()
    pilot.assert_ai_mode()


# --- one mode refuses while the other is on ---------------------------------------------------
@pytest.mark.parametrize("on,other", [("host-mode", "game-mode"), ("game-mode", "host-mode")])
def test_the_other_mode_is_refused_and_names_the_mode_that_is_on(pilot, on, other):
    assert pilot.run(on, "--yes").returncode == 0
    before, n = pilot.st, len(pilot.changes())
    r = pilot.run(other, "--yes")
    assert r.returncode == 1 and "pre-checks failed; nothing changed" in r.stderr
    mode = "host" if on == "host-mode" else "split"
    assert f"no gpu-mode state (found mode={mode} phase=done: run ai-mode first)" in fails(r)
    assert "Walter's running hostdevs match the baseline (both GPUs)" in fails(r)
    if on == "host-mode":
        assert any(f.startswith("GPU1 (") for f in fails(r))                    # the host driver has it
    else:
        assert "linux-gaming is shut off or not defined" in fails(r)
    assert pilot.st == before and len(pilot.changes()) == n
    assert f"mode={mode}\nphase=done\n" in pilot.state_file.read_text()


# --- the way back ----------------------------------------------------------------------------
def test_ai_mode_in_ai_mode_restarts_nothing(host):
    r = host.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no restart needed" in r.stdout
    assert host.changes() == [] and host.st["judge"] == fake.JUDGE
    host.assert_ai_mode()


@pytest.mark.parametrize("phase", ["judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "gaming-start", "done"])
def test_ai_mode_restores_from_every_game_mode_phase(host, phase):
    at_phase(host, "split", phase)
    r = host.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    host.assert_ai_mode()
    assert host.st["judge"] == fake.JUDGE                                        # resumed from the state file
    assert not any(c.startswith(("systemctl stop", "systemctl start inference")) for c in host.changes())
    if host.st["unit"] is None:                                                  # no pilot: the unit is only looked up
        assert [c.split()[1] for c in host.calls("systemctl") if "inference-gpu" in c] == ["cat"]
    assert ("virsh shutdown linux-gaming" in host.changes()) == (phase == "done")
    assert ("virsh shutdown walter" in host.changes()) == (phase not in ("judge-paused", "walter-shutdown", "walter-reconfig"))


@pytest.mark.parametrize("phase", ["judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "host-start", "done"])
def test_ai_mode_restores_from_every_host_mode_phase(pilot, phase):
    at_phase(pilot, "host", phase)
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    pilot.assert_ai_mode()
    assert pilot.st["judge"] == fake.JUDGE and pilot.st["unit"] == "inactive"
    assert ("systemctl stop inference-gpu.service" in pilot.changes()) == (phase == "done")


def test_ai_mode_after_a_full_host_session_then_game_mode(pilot):
    for name in ("host-mode", "ai-mode", "game-mode", "ai-mode"):
        r = pilot.run(name, "--yes")
        assert r.returncode == 0, name + r.stdout + r.stderr
    pilot.assert_ai_mode()
    assert pilot.st["judge"] == fake.JUDGE


def test_ai_mode_with_the_unit_active_and_no_state_file(pilot):
    pilot.walter("running", SPLIT, 64)
    pilot.set(unit="active", judge=[])
    pilot.driver("nvidia")
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    pilot.assert_ai_mode()
    assert pilot.changes()[0] == "systemctl stop inference-gpu.service"         # before Walter is touched
    assert pilot.st["judge"] == []                                               # no state file: the judge is left alone
    assert not any(c.startswith("systemctl start") for c in pilot.changes())


def test_ai_mode_stops_a_unit_that_is_still_starting(pilot):
    # host-mode interrupted during `systemctl start`: the start job is still running, the card not yet moved
    at_phase(pilot, "host", "host-start")
    pilot.set(unit="activating")
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert pilot.changes()[0] == "systemctl stop inference-gpu.service"
    pilot.assert_ai_mode()
    assert pilot.st["unit"] == "inactive"


def test_ai_mode_after_a_failed_start_that_execstoppost_cleaned_up(pilot):
    pilot.set(start="fail-stoppost")
    r = pilot.run("host-mode", "--yes")
    assert r.returncode == 1 and "inference-gpu.service did not start" in r.stderr and "Run ai-mode" in r.stderr
    assert "mode=host\nphase=host-start\n" in pilot.state_file.read_text()
    assert pilot.st["unit"] == "failed" and pilot.driver() == "vfio-pci"
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    pilot.assert_ai_mode()
    assert pilot.st["judge"] == fake.JUDGE


@pytest.mark.parametrize("left_on", ["nvidia", None])
def test_ai_mode_with_a_failed_unit_and_the_card_not_on_vfio_names_the_helper(pilot, left_on):
    # The installed unit predates ExecStopPost, or its stop failed too: systemctl stop does nothing on a failed unit.
    pilot.set(start="fail")
    assert pilot.run("host-mode", "--yes").returncode == 1
    pilot.driver(left_on)
    n = len(pilot.changes())
    for _ in range(2):                                                           # running it again does not help
        r = pilot.run("ai-mode", "--yes")
        assert r.returncode == 1
        assert "sudo /usr/local/sbin/inference-gpu stop" in r.stderr and "Don't start Walter" in r.stderr
        assert "ActiveState=failed" in r.stdout and "inference-gpu.service is stopped" not in r.stdout
    assert pilot.changes()[n:] == ["systemctl stop inference-gpu.service"] * 2  # Walter was never touched
    assert "mode=host\nphase=host-start\n" in pilot.state_file.read_text()      # kept for the next ai-mode
    # what `sudo inference-gpu stop` does, then ai-mode again
    pilot.driver("vfio-pci")
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    pilot.assert_ai_mode()


def test_ai_mode_reports_a_refused_stop_instead_of_stopped(pilot):
    assert pilot.run("host-mode", "--yes").returncode == 0
    pilot.set(stop="refused")                                                    # a process still uses the card
    n = len(pilot.changes())
    r = pilot.run("ai-mode", "--yes")
    assert r.returncode == 1 and "GPU1 is on 'nvidia', not vfio-pci" in r.stderr
    assert "processes still use the card" in r.stdout                           # the journal's reason is shown
    assert "sudo /usr/local/sbin/inference-gpu stop" in r.stderr
    assert "inference-gpu.service is stopped" not in r.stdout
    assert pilot.changes()[n:] == ["systemctl stop inference-gpu.service"]
    assert pilot.st["dom"]["walter"]["state"] == "running" and sorted(pilot.st["dom"]["walter"]["live"]) == SPLIT


def test_ai_mode_without_the_unit_keeps_the_reboot_advice(tmp_path):
    h = Host(tmp_path, None)
    h.driver("nvidia")
    r = h.run("ai-mode", "--yes")
    assert r.returncode == 1 and "reboot the host" in r.stderr and "inference-gpu stop" not in r.stderr
    assert h.changes() == []


def test_status_changes_nothing(host):
    r = host.run("gpu-mode", "status")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "state file: none (AI mode)" in r.stdout and "GPU1 driver: vfio-pci vfio-pci" in r.stdout
    assert host.changes() == [] and not host.state_file.exists()


# --- research mode: both cards to the host, Walter with no GPU --------------------------------
@pytest.fixture
def lab(tmp_path):
    """A host in AI mode with both card units installed (inference-setup.sh --apply helper research)."""
    return Host(tmp_path, "inactive", "inactive")


def at_research_phase(h, phase):
    h.write_state("research", phase)
    if phase == "walter-shutdown":
        h.walter("shut off", ALL, 80)
    elif phase == "walter-reconfig":
        h.walter("shut off", [], 16)
    elif phase != "judge-paused":
        h.walter("running", [], 16)
    if phase == "done":
        h.set(unit="active", runit="active")
        h.driver("nvidia")
        h.driver("nvidia", fake.GPU0)


def test_research_mode_check_runs_its_own_list_and_changes_nothing(lab):
    r = lab.run("research-mode", "check")
    assert r.returncode == 0, r.stdout + r.stderr
    got = oks(r)
    assert any(g.startswith("research-gpu.service is installed and not active") for g in got)
    assert any(g.startswith("GPU0 (0000:02:00.0 0000:02:00.1) is passed to Walter") for g in got)
    assert lab.changes() == [] and not lab.state_file.exists()


def test_research_mode_refuses_without_its_unit(pilot):
    r = pilot.run("research-mode", "--yes")
    assert r.returncode == 1 and "pre-checks failed; nothing changed" in r.stderr
    assert any(f.startswith("research-gpu.service is installed and not active") for f in fails(r))
    assert pilot.changes() == [] and not pilot.state_file.exists()


def test_research_mode_steps_and_phases(lab):
    r = lab.run("research-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lab.phase_log() == ["research " + p for p in
                               ("judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "research-start", "done")]
    ch = [c.replace(str(lab.home), "HOME") for c in lab.changes()]
    detached = [c.split("/")[-1] for c in ch if "detach-device" in c]
    assert detached == ["hostdev-gpu1a.xml", "hostdev-gpu1.xml", "hostdev-gpu0a.xml", "hostdev-gpu0.xml"]
    assert "virsh setmem walter 16G" in ch and "virsh setmaxmem walter 16G" in ch
    # the cards move only after Walter is running without them
    assert ch.index("virsh start walter") < ch.index("systemctl start inference-gpu.service") < ch.index("systemctl start research-gpu.service")
    st, w = lab.st, lab.st["dom"]["walter"]
    assert (w["state"], w["live"], w["cfg"], w["mem"]) == ("running", [], [], 16)
    assert st["unit"] == "active" and st["runit"] == "active"
    assert lab.driver() == "nvidia" and lab.driver(card=fake.GPU0) == "nvidia"
    assert "mode=research\nphase=done\n" in lab.state_file.read_text()
    assert st["judge"] == []
    # no local model is asked for: Walter has no card to load one on
    assert not [c for c in lab.calls("ssh") if "ask coder" in c]
    # the gateway is told, with Walter's boot id, after he is up without a GPU
    flag = [c for c in lab.calls("ssh") if "/srv/gateway/research/on" in c]
    assert len(flag) == 1 and "/proc/sys/kernel/random/boot_id" in flag[0]
    assert "keys in RESEARCH_FALLBACK_KEYS get their external stand-in" in r.stdout


@pytest.mark.parametrize("phase", ["judge-paused", "walter-shutdown", "walter-reconfig", "walter-start", "research-start", "done"])
def test_ai_mode_restores_from_every_research_mode_phase(lab, phase):
    at_research_phase(lab, phase)
    r = lab.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    lab.assert_ai_mode()
    assert lab.st["judge"] == fake.JUDGE and lab.st["unit"] == "inactive" and lab.st["runit"] == "inactive"
    for unit in ("inference-gpu.service", "research-gpu.service"):
        assert (f"systemctl stop {unit}" in lab.changes()) == (phase == "done")


def test_research_mode_then_ai_mode_then_the_other_modes(lab):
    for name in ("research-mode", "ai-mode", "host-mode", "ai-mode", "game-mode", "ai-mode"):
        r = lab.run(name, "--yes")
        assert r.returncode == 0, name + r.stdout + r.stderr
    lab.assert_ai_mode()


@pytest.mark.parametrize("other", ["game-mode", "host-mode"])
def test_other_modes_are_refused_in_research_mode(lab, other):
    assert lab.run("research-mode", "--yes").returncode == 0
    n = len(lab.changes())
    r = lab.run(other, "--yes")
    assert r.returncode == 1 and "pre-checks failed; nothing changed" in r.stderr
    assert "no gpu-mode state (found mode=research phase=done: run ai-mode first)" in fails(r)
    assert lab.changes()[n:] == []


def test_research_mode_is_not_done_when_gpu0_never_reached_nvidia(lab):
    lab.set(rstart="no-bind")
    r = lab.run("research-mode", "--yes")
    assert r.returncode == 1 and "GPU0 is on 'vfio-pci', not nvidia. Run ai-mode." in r.stderr
    assert "mode=research\nphase=research-start\n" in lab.state_file.read_text()
    assert lab.run("ai-mode", "--yes").returncode == 0
    lab.assert_ai_mode()


def test_ai_mode_never_starts_walter_while_gpu0_is_off_vfio(lab):
    assert lab.run("research-mode", "--yes").returncode == 0
    lab.set(rstop="refused")                                                     # a process still uses GPU0
    n = len(lab.changes())
    r = lab.run("ai-mode", "--yes")
    assert r.returncode == 1
    assert "GPU0 is on 'nvidia', not vfio-pci" in r.stderr and "Don't start Walter" in r.stderr
    assert "INFERENCE_GPU_CONF=/etc/research-gpu.conf /usr/local/sbin/inference-gpu stop" in r.stderr
    assert not [c for c in lab.changes()[n:] if c.startswith("virsh")]           # Walter was never touched
    assert lab.st["dom"]["walter"]["live"] == []
    # what the helper's stop does, then ai-mode again
    lab.driver("vfio-pci", fake.GPU0)
    r = lab.run("ai-mode", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    lab.assert_ai_mode()
