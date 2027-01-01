#!/usr/bin/env python3
"""Stand-ins for the commands gpu-mode runs (virsh, systemctl, ssh, journalctl, pgrep, sleep, date), for
test_gpu_mode.py. Called as `fake_host.py <command> <args...>` by one-line wrappers on PATH.

The host is one JSON file ($FAKE_STATE) plus GPU1's driver link in the fake sysfs ($GPU_MODE_SYSFS). Every
call is appended to $FAKE_LOG. The inference unit follows systemd's rules as documented, not as observed:
stop does nothing on a unit that is not active, and a refused ExecStop still ends the stop job with exit 0.
"""
import json
import os
import sys
from pathlib import Path

GPU0 = ("0000:02:00.0", "0000:02:00.1")
GPU1 = ("0000:03:00.0", "0000:03:00.1")
GUEST = {GPU0[0]: "05:00.0", GPU0[1]: "06:00.0", GPU1[0]: "09:00.0", GPU1[1]: "0a:00.0"}   # guest bus:slot.fn
CODER, CODER_FAST = "muse-glimmer-1.5-30b", "qwen3.6-35b-a3b"
INF_UNIT = "inference-gpu.service"
RES_UNIT = "research-gpu.service"
HOST_LISTS = ("8-15,24-31", "8-9")           # CPU lists in these tests that keep off the game's cores
JUDGE = ["judge-review.path", "judge-review.timer", "judge-runaway-watch.service"]


def initial(unit="inactive", runit=None):
    """AI mode. unit=None: the pilot is not installed on this host. runit: the same for research mode's unit."""
    return {
        "dom": {"walter": {"state": "running", "live": list(GPU0 + GPU1), "cfg": list(GPU0 + GPU1), "mem": 80,
                           "maxmem": 80},
                "linux-gaming": {"state": "shut off"}},
        "net": "no", "judge": list(JUDGE), "unit": unit, "start": "ok", "stop": "ok", "walter_ssh": True,
        "runit": runit, "rstart": "ok", "rstop": "ok",
    }


def hostdev_xml(bdf):
    dom, bus, rest = bdf.split(":")
    slot, fn = rest.split(".")
    gbus, grest = GUEST[bdf].split(":")
    gslot, gfn = grest.split(".")
    return (f"<hostdev mode='subsystem' type='pci' managed='yes'><source>"
            f"<address domain='0x{dom}' bus='0x{bus}' slot='0x{slot}' function='0x{fn}'/></source>"
            f"<address type='pci' domain='0x0000' bus='0x{gbus}' slot='0x{gslot}' function='0x{gfn}'/></hostdev>")


def walter_xml(devs, mem, maxmem=None):
    kib = 1048576
    return (f"<domain type='kvm'><name>walter</name><memory unit='KiB'>{(maxmem or mem) * kib}</memory>"
            f"<currentMemory unit='KiB'>{mem * kib}</currentMemory><vcpu placement='static'>4</vcpu><devices>"
            + "".join(hostdev_xml(d) for d in sorted(devs)) + "</devices></domain>")


def set_driver(sysfs, name, card=GPU1):
    """The card's VGA function: name = a driver, or None for no driver bound."""
    link = Path(sysfs) / "bus/pci/devices" / card[0] / "driver"
    if link.is_symlink():
        link.unlink()
    if name:
        link.symlink_to(Path(sysfs) / "bus/pci/drivers" / name)


def virsh(st, a):
    while a and a[0] in ("-q", "-c"):
        a = a[2:] if a[0] == "-c" else a[1:]
    cmd, rest = a[0], [x for x in a[1:] if not x.startswith("--")]
    doms = st["dom"]
    if cmd in ("net-info", "net-start", "net-destroy"):
        if cmd == "net-info":
            print(f"Name:           {rest[0]}\nActive:         {st['net']}")
        else:
            st["net"] = "yes" if cmd == "net-start" else "no"
        return 0
    if cmd == "list":                          # --uuid; the fake's uuids are "id-<name>"
        print("\n".join(f"id-{n}" for n, d in doms.items() if d["state"] == "running") + "\n")
        return 0
    d = doms.get(rest[0].removeprefix("id-"))
    if d is None:
        print(f"error: failed to get domain '{rest[0]}'", file=sys.stderr)
        return 1
    if cmd == "domname":
        print(rest[0].removeprefix("id-") + "\n")
    elif cmd in ("vcpupin", "iothreadinfo") and len(rest) == 1:
        kind = "vcpu" if cmd == "vcpupin" else "iothread"
        print("\n".join(f" {t.removeprefix(kind)}      {c}" for t, c in d["pins"].items() if t.startswith(kind)))
    elif cmd == "emulatorpin" and len(rest) == 1:
        print(d["pins"]["emulator"] + "\n")     # as virsh -q prints it: no header and no "*:"
    elif cmd == "domstate":
        print(d["state"])
    elif cmd == "dumpxml":
        if rest[0] == "walter":
            print(walter_xml(d["cfg"] if "--inactive" in a else d["live"], d["mem"], d["maxmem"]))
        else:
            print(f"<domain><name>{rest[0]}</name><title>{rest[0]} [final]</title><devices/></domain>")
    elif cmd in ("shutdown", "destroy"):
        d["state"] = "shut off"
        if "live" in d:
            d["live"] = []
    elif cmd == "start":
        if d["state"] == "running":
            print("error: Domain is already active", file=sys.stderr)
            return 1
        if rest[0] == "linux-gaming" and any(d["state"] == "running" and set(d.get("pins", {}).values()) - set(HOST_LISTS)
                                             for d in doms.values()):   # the hook's rule
            print("hook: may run on the gaming cores", file=sys.stderr)
            return 1
        d["state"] = "running"
        if "cfg" in d:
            d["live"] = list(d["cfg"])
        if rest[0] == "walter" and st.get("walter_start_moves_gpu1"):   # a fault: GPU1 leaves vfio-pci meanwhile
            set_driver(os.environ["GPU_MODE_SYSFS"], st["walter_start_moves_gpu1"])
    elif cmd in ("detach-device", "attach-device"):
        text = Path(rest[1]).read_text()
        bdf = next(b for b in GUEST if hostdev_xml(b) == text.strip())
        if cmd == "detach-device":
            d["cfg"].remove(bdf)
        else:
            d["cfg"].append(bdf)
    elif cmd in ("setmem", "setmaxmem"):
        d["mem" if cmd == "setmem" else "maxmem"] = int(rest[1].rstrip("G"))
    elif cmd == "dominfo":
        print("Autostart:      enable")
    elif cmd in ("vcpupin", "iothreadpin", "emulatorpin"):
        if st.get("pin_fails") == rest[0]:
            return 1
        if "pins" in d:
            d["pins"]["emulator" if cmd == "emulatorpin" else cmd[:-3] + rest[1]] = rest[-1]
    elif cmd == "autostart":
        pass
    else:
        print(f"fake virsh: unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


def systemctl(st, a):
    sysfs = os.environ["GPU_MODE_SYSFS"]
    if "--user" in a:
        a = [x for x in a if x != "--user"]
        cmd, units = a[0], [x for x in a[1:] if not x.startswith("-")]
        if cmd == "is-active":
            if "-q" not in a:
                print("\n".join("active" if u in st["judge"] else "inactive" for u in units))
            return 0 if all(u in st["judge"] for u in units) else 3
        if cmd == "stop":
            st["judge"] = [u for u in st["judge"] if u not in units]
        elif cmd == "start":
            st["judge"] += [u for u in units if u not in st["judge"]]
        return 0
    cmd, units = a[0], [x for x in a[1:] if not x.startswith("-") and x.endswith(".service")]
    unit = units[0]
    if unit not in (INF_UNIT, RES_UNIT):       # gaming-guard.service
        if cmd == "is-active" and "-q" not in a:
            print("active")
        return 0
    # The two card units behave alike: the inference unit moves GPU1, the research unit GPU0.
    k, start, stop, card = ("unit", "start", "stop", GPU1) if unit == INF_UNIT else ("runit", "rstart", "rstop", GPU0)
    if cmd == "is-active":
        if "-q" not in a:
            print(st[k] or "inactive")
        return 0 if st[k] == "active" else 3
    if st[k] is None:
        print(f"Unit {unit} could not be found.", file=sys.stderr)
        return 5 if cmd == "stop" else 1
    if cmd == "cat":
        print("# fake unit")
    elif cmd == "show":
        print(f"ActiveState={st[k]}\nResult={'exit-code' if st[k] == 'failed' else 'success'}")
    elif cmd == "start":
        if st[start] == "ok":
            st[k] = "active"
            set_driver(sysfs, "nvidia", card)
        elif st[start] == "no-bind":          # the start reports success, the card never moved
            st[k] = "active"
        else:                                  # "fail": card left on nvidia; "fail-stoppost": ExecStopPost returned it
            st[k] = "failed"
            set_driver(sysfs, "nvidia" if st[start] == "fail" else "vfio-pci", card)
            return 1
    elif cmd == "stop":
        if st[k] in ("active", "activating"):
            if st[stop] == "ok":
                st[k] = "inactive"
                set_driver(sysfs, "vfio-pci", card)
            else:                              # "refused": ExecStop died, the card stays where it was
                st[k] = "failed"
    return 0


def ssh(st, a):
    line = " ".join(a)
    w = st["dom"]["walter"]
    if w["state"] != "running" or not st["walter_ssh"]:
        return 255
    if "nvidia-smi" in line:
        if GPU0[0] not in w["live"]:
            return 9                           # no card: nvidia-smi cannot talk to the driver
        print("0, 00000000:05:00.0")
        if GPU1[0] in w["live"]:
            print("1, 00000000:09:00.0")
    elif "bash -s -- running" in line:
        print(f"{CODER} ready")
    elif "bash -s -- ask coder-fast" in line:
        if GPU1[0] not in w["live"]:
            return 22
        print(CODER_FAST)
    elif "bash -s -- ask coder" in line:
        if GPU0[0] not in w["live"]:
            return 22
        print(CODER)
    return 0                                   # idle: nothing busy


def main():
    name, a = sys.argv[1], sys.argv[2:]
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(" ".join([name, *a]) + "\n")
    path = Path(os.environ["FAKE_STATE"])
    st = json.loads(path.read_text())
    if name == "date":
        print(st.get("hhmm", "1200") if "-u" in a else "2026-01-01T12:00:00+00:00")
        return 0
    if name == "pgrep":
        return 0 if st.get("eval_running") else 1
    if name == "journalctl":
        print("inference-gpu: processes still use the card (4242, llama-server;); stop them")
        return 0
    if name == "sleep":
        return 0
    rc = {"virsh": virsh, "systemctl": systemctl, "ssh": ssh}[name](st, a)
    path.write_text(json.dumps(st))
    return rc


if __name__ == "__main__":
    sys.exit(main())
