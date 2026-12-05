"""What the dashboard shows per GPU mode: the mode pill, the slot of the card Walter lacks, the Gaming VM panel.
The snapshot comes from the real backend (collector.build()), and the real app.js renders it in node against the
fake DOM in dashboard_harness.js. Skipped where node is not installed."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
APP_JS = HERE.parent / "build" / "app" / "static" / "app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

GIB = 1024**3


def s(value, **labels):
    return {"metric": {"job": "hypervisor", **labels}, "value": [1_700_000_000, str(value)]}


def fast(mode, phase, switch=None, walter_gpus=("0",)):
    """Raw PromQL results: Walter reports `walter_gpus`; the exporter reports mode/phase and maybe a switch."""
    r = {
        "gpu_util": [{"metric": {"gpu": g, "modelName": "NVIDIA GeForce RTX 3090"}, "value": [0, "10"]} for g in walter_gpus],
        "hv_up": [s(1)],
        "hv_mode_state": [s(1, mode=mode)],
        "hv_mode_phase": [s(1, phase=phase)],
        "hv_switch": [s(int(d == switch), direction=d) for d in ("to-game", "to-host", "to-ai", "unknown")],
        "hv_vm_running": [s(0)],
        "hv_vm_state": [s(1, state="shut off")],
        "hv_guest_up": [s(0)],
        "hv_hgpu_up": [s(0)],
    }
    if mode != "ai":
        r["hv_mode_since"] = [s(1_700_000_000)]
    return r


def host_gpu(r):
    r.update({"hv_hgpu_up": [s(1)], "hv_hgpu_info": [s(1, name="NVIDIA GeForce RTX 3090")], "hv_hgpu_util": [s(87)],
              "hv_hgpu_mem_used": [s(20.5 * GIB)], "hv_hgpu_mem_total": [s(24 * GIB)], "hv_hgpu_temp": [s(66)],
              "hv_hgpu_power": [s(301.4)]})
    return r


def gaming_guest(r):
    r.update({"hv_vm_running": [s(1)], "hv_vm_state": [s(1, state="running")], "hv_vm_vcpus": [s(16)],
              "hv_guest_up": [s(1)], "hv_gpu_info": [s(1, name="NVIDIA GeForce RTX 3090")], "hv_gpu_util": [s(97)],
              "hv_gpu_temp": [s(71)], "hv_gpu_power": [s(312)]})
    return r


@pytest.fixture
def show(load_main):
    m = load_main()

    def _show(*fasts, edit=None):
        snaps = []
        for f in fasts:
            m.collector.fast = f
            snap = m.collector.build()
            if edit:
                edit(snap)
            snaps.append(snap)
        p = subprocess.run([NODE, str(HERE / "dashboard_harness.js"), str(APP_JS)], input=json.dumps(snaps),
                           capture_output=True, text=True, timeout=60, check=False)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        return out[0] if len(out) == 1 else out
    return _show


def test_host_mode_with_host_gpu_numbers(show):
    v = show(host_gpu(fast("host", "done")))
    assert v["pill"] == {"hidden": False, "cls": "pill mode mode-host", "text": "HOST MODE", "title": v["pill"]["title"]}
    assert v["pill"]["title"].startswith("GPU mode: host\n")
    assert v["gpu0"] == {"kind": "live"}
    g = v["gpu1"]
    assert g["kind"] == "lent" and g["host"] is True
    assert g["big"] == "GPU1 → host inference" and g["name"] == "· on host" and g["chip"] == "nvidia → host container"
    assert "host inference container" in g["sub"] and "gaming" not in g["sub"]
    assert g["live"] == "on host · 87% util · 20.5 / 24.0 GiB · 66 °C · 301 W"
    assert g["href"] is None and g["cta"] is False       # nothing to jump to: no Gaming VM panel in host mode
    assert v["gaming_shown"] is False


def test_host_mode_before_the_exporter_reports_the_card(show):
    # backend and UI deployed, exporter not yet restarted (no hv_host_gpu_* series at all), or its poll failing
    f = fast("host", "done")
    del f["hv_hgpu_up"]
    for v in show(f, fast("host", "done")):
        g = v["gpu1"]
        assert v["pill"]["text"] == "HOST MODE" and g["kind"] == "lent" and g["host"] is True
        assert g["big"] == "GPU1 → host inference" and g["live"] == "host GPU telemetry not reported"
        assert "not reported" not in g["big"]


@pytest.mark.parametrize("f,label,direction", [
    (fast("host", "host-start", switch="to-host"), "SWITCHING → HOST · host-start", "→ host"),
    (fast("host", "walter-start", switch="to-host"), "SWITCHING → HOST · walter-start", "→ host"),
    (fast("host", "done", switch="to-ai"), "SWITCHING → AI", "→ AI"),            # leaving host mode
    (fast("ai", "none", switch="to-host"), "SWITCHING → HOST", "→ host"),         # before the state file exists
])
def test_switch_to_or_from_host_mode(show, f, label, direction):
    v = show(f)
    g = v["gpu1"]
    assert v["pill"]["cls"] == "pill mode mode-switching" and v["pill"]["text"] == label
    assert g["kind"] == "lent" and g["host"] is True and g["name"] == "· in transit"
    assert g["big"] == "GPU1 → host inference" and direction in g["sub"] and "switch in progress" in g["sub"]
    assert g["live"] == "" and g["href"] is None and g["cta"] is False
    assert v["gaming_shown"] is False


def test_host_numbers_are_not_shown_while_leaving_host_mode(show):
    # ai-mode leaves the state file at host/done: the exporter stops polling, and a lingering series must not show
    f = host_gpu(fast("host", "done", switch="to-ai"))
    assert show(f)["gpu1"]["live"] == "on host · 87% util · 20.5 / 24.0 GiB · 66 °C · 301 W"   # still on the driver
    f["hv_hgpu_up"] = [s(0)]
    assert show(f)["gpu1"]["live"] == ""


# --- game mode and AI mode render exactly as before host mode existed ------------------------------------
GAME_SUB = "Passed through to the gaming VM. Walter serves models from the remaining GPU until the switch back to AI mode."


def test_game_mode_is_unchanged(show):
    v = show(gaming_guest(fast("split", "done")))
    assert v["pill"]["cls"] == "pill mode mode-game" and v["pill"]["text"] == "GAME MODE"
    assert v["gpu1"] == {"kind": "lent", "host": False, "href": "#gaming", "cta": True, "name": "· lent",
                         "chip": "VFIO → gaming VM", "big": "GPU1 → gaming VM", "sub": GAME_SUB,
                         "live": "in guest · 97% util · 71 °C · 312 W"}
    assert v["gaming_shown"] is True


def test_game_mode_vm_states_are_unchanged(show):
    booting = fast("split", "done")
    booting.update({"hv_vm_running": [s(1)], "hv_vm_state": [s(1, state="running")]})
    a, b = show(booting, fast("split", "done"))
    assert a["gpu1"]["live"] == "guest booting / unreachable" and b["gpu1"]["live"] == "VM shut off"
    assert a["gaming_shown"] is True and b["gaming_shown"] is True


@pytest.mark.parametrize("f,label", [
    (fast("split", "gaming-start", switch="to-game"), "SWITCHING → GAME · gaming-start"),
    (fast("split", "done", switch="to-ai"), "SWITCHING → AI"),
    (fast("ai", "none", switch="to-game"), "SWITCHING → GAME"),
    (fast("split", "walter-start"), "SWITCHING · walter-start"),
])
def test_game_switch_is_unchanged(show, f, label):
    v = show(f)
    g = v["gpu1"]
    assert v["pill"]["text"] == label and v["gaming_shown"] is True
    assert g["kind"] == "lent" and g["host"] is False and g["href"] == "#gaming" and g["cta"] is True
    assert g["big"] == "GPU1 → gaming VM" and g["chip"] == "VFIO → gaming VM" and g["name"] == "· in transit"


def test_ai_mode(show):
    both, one = show(fast("ai", "none", walter_gpus=("0", "1")), fast("ai", "none"))
    assert both["pill"]["cls"] == "pill mode mode-ai" and both["pill"]["text"] == "AI MODE"
    assert both["gpu0"] == {"kind": "live"} and both["gpu1"] == {"kind": "live"} and both["gaming_shown"] is False
    g = one["gpu1"]                                    # a card missing in AI mode is a fault, not a loan
    assert g["kind"] == "missing" and g["host"] is False and g["big"] == "GPU1 not reported" and g["cta"] is False


def test_gaming_vm_running_in_host_mode_still_shows_its_panel(show):
    # not a state gpu-mode produces, but a running VM is always shown
    v = show(gaming_guest(host_gpu(fast("host", "done"))))
    assert v["gaming_shown"] is True and v["gpu1"]["big"] == "GPU1 → host inference"


# --- a new page against an old backend, an old exporter, or garbage --------------------------------------
def test_old_backend_without_the_new_keys(show):
    def old(snap):
        del snap["hypervisor"]["lent_to"], snap["hypervisor"]["host_gpu"]
    v = show(gaming_guest(fast("split", "gaming-start", switch="to-game")), edit=old)
    assert v["gpu1"]["big"] == "GPU1 → gaming VM" and v["gpu1"]["host"] is False and v["gaming_shown"] is True


def test_unknown_mode_value_degrades_to_offline_pill(show):
    def odd(snap):
        snap["hypervisor"]["mode"] = "party"
    v = show(fast("host", "done"), edit=odd)
    assert v["pill"]["cls"] == "pill mode mode-unknown" and v["pill"]["text"] == "HYPERVISOR OFFLINE"
    assert v["gpu1"]["kind"] == "missing" and "or the host" not in v["gpu1"]["sub"]


def test_hypervisor_offline(show):
    f = fast("host", "done")
    f["hv_up"] = [s(0)]
    v = show(f)
    assert v["pill"]["text"] == "HYPERVISOR OFFLINE" and v["gpu1"]["kind"] == "missing"
    assert "it may be lent to the gaming VM or the host" in v["gpu1"]["sub"]


def test_garbage_host_gpu_values(show):
    def odd(snap):
        snap["hypervisor"]["host_gpu"] = {"util": "<b>", "mem_used_gib": None, "temp": {}, "power": "9"}
    v = show(host_gpu(fast("host", "done")), edit=odd)
    assert v["gpu1"]["live"] == "on host · —% util · — / — GiB · — °C · — W"


# --- the stream drops (Walter restarts during every switch) ------------------------------------------------
def test_stream_drop_in_host_mode_is_read_as_a_switch(show):
    d = show(host_gpu(fast("host", "done")))["dropped"]
    assert d["pill"] == "WALTER RESTARTING" and d["switch_banner"] is True and "last phase: host mode" in d["banner"]


def test_stream_drop_in_game_and_ai_mode_is_unchanged(show):
    game, ai = show(gaming_guest(fast("split", "done")), fast("ai", "none", walter_gpus=("0", "1")))
    assert game["dropped"]["pill"] == "WALTER RESTARTING" and "last phase: game mode" in game["dropped"]["banner"]
    assert ai["dropped"]["switch_banner"] is False and ai["dropped"]["pill"] == "AI MODE"
