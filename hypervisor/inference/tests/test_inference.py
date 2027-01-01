"""hypervisor/inference: the root helper's refusals (against a fake sysfs and fake commands) and the pins that
must agree between llama-swap.yaml, inference-setup.sh and fetch-models.sh.

The real bind and unbind need a GPU and root; they are the pilot's first gate (README.md), not a unit test.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parents[1]
HELPER = HERE / "inference-gpu"
GPU = "0000:03:00.0"


def fake_cmd(bindir, name, body):
    p = bindir / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)


@pytest.fixture
def host(tmp_path):
    """A fake /sys with GPU on vfio-pci, a config, and harmless stand-ins for the commands the helper runs."""
    sys = tmp_path / "sys"
    dev = sys / "bus/pci/devices" / GPU
    dev.mkdir(parents=True)
    (dev / "driver_override").write_text("\n")
    for d in ("vfio-pci", "nvidia"):
        (sys / "bus/pci/drivers" / d).mkdir(parents=True)
        (sys / "bus/pci/drivers" / d / "unbind").write_text("")
    (sys / "bus/pci/drivers_probe").write_text("")
    (dev / "driver").symlink_to(sys / "bus/pci/drivers/vfio-pci")
    conf = tmp_path / "inference-gpu.conf"
    conf.write_text(f"GPU={GPU}\nCONTAINER=inference\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("modprobe", "nvidia-modprobe", "incus", "virsh", "nvidia-smi"):
        fake_cmd(bindir, name, "exit 0")

    def run(*args):
        env = dict(os.environ, INFERENCE_GPU_CONF=str(conf), INFERENCE_GPU_SYSFS=str(sys),
                   PATH=f"{bindir}:{os.environ['PATH']}")
        return subprocess.run(["bash", str(HELPER), *args], env=env, capture_output=True, text=True)

    def set_driver(name):
        (dev / "driver").unlink()
        (dev / "driver").symlink_to(sys / "bus/pci/drivers" / name)

    run.dev, run.sys, run.conf, run.bindir, run.set_driver = dev, sys, conf, bindir, set_driver
    return run


def test_status_changes_nothing(host):
    r = host("status")
    assert r.returncode == 0 and "driver: vfio-pci" in r.stdout
    assert host.dev.joinpath("driver_override").read_text() == "\n"


def test_start_refuses_a_card_on_another_driver(host):
    (host.sys / "bus/pci/drivers/nouveau").mkdir()
    host.set_driver("nouveau")
    r = host("start")
    assert r.returncode == 1 and "not vfio-pci" in r.stderr
    assert host.dev.joinpath("driver_override").read_text() == "\n"


def test_start_refuses_while_a_running_vm_has_the_card(host):
    xml = ("<domain><devices><hostdev mode='subsystem' type='pci' managed='yes'><source>"
           "<address domain='0x0000' bus='0x03' slot='0x00' function='0x0'/></source></hostdev></devices></domain>")
    fake_cmd(host.bindir, "virsh", f"""case "$*" in *list*) echo walter ;; *dumpxml*) cat <<'EOF'
{xml}
EOF
;; esac""")
    r = host("start")
    assert r.returncode == 1 and "running VM (walter)" in r.stderr
    assert host.sys.joinpath("bus/pci/drivers/vfio-pci/unbind").read_text() == ""   # never unbound


def test_start_puts_the_card_back_when_nvidia_does_not_take_it(host):
    # In the fake tree a probe changes nothing, so the driver link stays on vfio-pci: the failure path.
    r = host("start")
    assert r.returncode == 1 and "nvidia did not take" in r.stderr
    assert host.sys.joinpath("bus/pci/drivers/vfio-pci/unbind").read_text() == GPU + "\n"
    assert host.dev.joinpath("driver_override").read_text() == "vfio-pci\n"


def test_stop_refuses_while_a_process_uses_the_card(host):
    host.set_driver("nvidia")
    fake_cmd(host.bindir, "nvidia-smi", 'case "$*" in *compute-apps*) echo "4242, llama-server" ;; esac')
    r = host("stop")
    assert r.returncode == 1 and "4242" in r.stderr
    assert host.sys.joinpath("bus/pci/drivers/nvidia/unbind").read_text() == ""     # never unbound


def test_stop_asks_about_processes_on_its_own_card_only(host):
    # In research mode two instances run, one per card: a process on the other card must not block this one.
    host.set_driver("nvidia")
    log = host.bindir.parent / "smi.log"
    fake_cmd(host.bindir, "nvidia-smi", f'echo "$*" >>"{log}"')
    host("stop")
    asked = [ln for ln in log.read_text().splitlines() if "compute-apps" in ln]
    assert asked and all(f"--id={GPU}" in ln for ln in asked)


def test_an_empty_container_moves_the_card_and_starts_nothing(host):
    # research-gpu.service: GPU0's config names no container
    host.conf.write_text(f"GPU={GPU}\nCONTAINER=\n")
    log = host.bindir.parent / "incus.log"
    fake_cmd(host.bindir, "incus", f'echo "$*" >>"{log}"')
    host.set_driver("nvidia")
    r = host("start")
    assert r.returncode == 0 and "no container" in r.stdout, r.stderr
    assert not log.exists() or not [ln for ln in log.read_text().splitlines() if ln.split()[0] in ("start", "stop")]
    r = host("status")
    assert r.returncode == 0 and "container (none)" in r.stdout


def test_research_unit_runs_the_same_helper_with_its_own_config_and_returns_the_card_after_a_failed_start():
    unit = (HERE / "research-gpu.service").read_text()
    assert "Environment=INFERENCE_GPU_CONF=/etc/research-gpu.conf" in unit
    for line in ("ExecStart=/usr/local/sbin/inference-gpu start", "ExecStop=/usr/local/sbin/inference-gpu stop",
                 "ExecStopPost=/usr/local/sbin/inference-gpu stop"):
        assert line in unit
    assert "[Install]" not in unit                       # never enabled: both cards boot on vfio-pci
    assert 'RES_CONF=/etc/research-gpu.conf' in SETUP and 'action.lookup("unit") == "$RES_UNIT"' in SETUP
    assert "ALL_STEPS=(\"${DEFAULT_STEPS[@]}\" gateway research)" in SETUP   # optional: only when named


def test_stop_on_vfio_clears_the_override(host):
    host.dev.joinpath("driver_override").write_text("nvidia\n")
    r = host("stop")
    assert r.returncode == 0, r.stderr
    assert host.dev.joinpath("driver_override").read_text() == "\n"


def test_stop_with_no_driver_bound_asks_vfio_to_take_the_card(host):
    # A start that failed between the vfio-pci unbind and the nvidia bind leaves the card without a driver.
    host.dev.joinpath("driver").unlink()
    host.dev.joinpath("driver_override").write_text("nvidia\n")
    r = host("stop")
    assert host.dev.joinpath("driver_override").read_text() == "vfio-pci\n"
    assert host.sys.joinpath("bus/pci/drivers_probe").read_text() == GPU + "\n"
    assert host.sys.joinpath("bus/pci/drivers/nvidia/unbind").read_text() == ""
    # In the fake tree a probe binds nothing, so the helper must say the card is still not on vfio-pci.
    assert r.returncode == 1 and "vfio-pci did not take" in r.stderr


def test_stop_twice_is_harmless(host):
    # ExecStop and then ExecStopPost both run stop.
    for _ in range(2):
        r = host("stop")
        assert r.returncode == 0, r.stderr
    assert host.sys.joinpath("bus/pci/drivers/vfio-pci/unbind").read_text() == ""
    assert host.sys.joinpath("bus/pci/drivers_probe").read_text() == ""


def test_stop_also_stops_another_running_container_that_has_the_card(host):
    # hypervisor/interp shares GPU1 with the inference container. Only running containers with this card stop.
    log = host.conf.parent / "incus.log"
    fake_cmd(host.bindir, "incus", f"""case "$*" in
  "list -f csv -c ns") printf 'inference,STOPPED\\ninterp,RUNNING\\nother,RUNNING\\nidle,STOPPED\\n' ;;
  list*) echo STOPPED ;;
  "config device show interp") printf 'gpu:\\n  gputype: physical\\n  pci: "{GPU}"\\n  type: gpu\\n' ;;
  "config device show idle") printf 'gpu:\\n  pci: {GPU}\\n  type: gpu\\n' ;;
  "config device show other") printf 'gpu:\\n  pci: 0000:01:00.0\\n  type: gpu\\n' ;;
  stop*) echo "$*" >>"{log}" ;;
esac""")
    r = host("stop")
    assert r.returncode == 0, r.stderr
    assert log.read_text() == "stop interp --timeout 90\n"
    assert "container interp stopped" in r.stdout


def nvidia_smi_log(host, mode="Enabled"):
    log = host.conf.parent / "smi.log"
    fake_cmd(host.bindir, "nvidia-smi", f"""echo "$*" >>"{log}"
case "$*" in *query-gpu=persistence_mode*) echo {mode} ;; esac""")
    return log


def test_start_turns_persistence_mode_on_and_stop_turns_it_off_before_the_unbind(host):
    # An idle card without it is initialised and shut down by every nvidia-smi poll (README, "Idle card").
    host.set_driver("nvidia")
    fake_incus(host, "")
    log = nvidia_smi_log(host)
    r = host("start")
    assert r.returncode == 0 and "persistence mode on" in r.stdout, r.stderr
    assert f"--id={GPU} --persistence-mode=1" in log.read_text().splitlines()
    log.unlink()
    r = host("stop")          # in the fake tree the unbind moves nothing, so stop ends "did not take"; see above
    calls = log.read_text().splitlines()
    assert calls[-1] == f"--id={GPU} --persistence-mode=0"        # after the compute-apps check, last before unbind
    assert host.sys.joinpath("bus/pci/drivers/nvidia/unbind").read_text() == GPU + "\n"


def test_start_goes_on_when_persistence_mode_cannot_be_set(host):
    host.set_driver("nvidia")
    fake_incus(host, "")
    nvidia_smi_log(host, mode="Disabled")
    r = host("start")
    assert r.returncode == 0 and "warning: could not turn on persistence mode" in r.stdout
    assert started(host)


def test_unit_returns_the_card_after_a_failed_start():
    # systemd runs ExecStop only after a successful start; ExecStopPost also runs when the start failed.
    unit = (HERE / "inference-gpu.service").read_text()
    for key in ("ExecStop", "ExecStopPost"):
        assert re.findall(rf"^{key}=(.*)$", unit, re.M) == ["/usr/local/sbin/inference-gpu stop"], key
    assert "[Install]" not in unit                                # never enabled at boot


@pytest.mark.parametrize("line", ["GPU=0000:03:00.1", "GPU=03:00.0", "GPU=0000:03:00.0; reboot"])
def test_config_must_name_the_vga_function(host, line):
    host.conf.write_text(line + "\nCONTAINER=inference\n")
    r = host("status")
    assert r.returncode == 1 and "must be the card's .0 function" in r.stderr


# --- pins that must agree --------------------------------------------------------------------
SETUP = (HERE / "inference-setup.sh").read_text()
FETCH = (HERE / "fetch-models.sh").read_text()
CONFIG = yaml.safe_load((HERE / "llama-swap.yaml").read_text())


def test_models_are_native_processes_from_the_pinned_build():
    build = re.search(r"^LLAMA_BUILD=(\S+)$", SETUP, re.M).group(1)
    tree = re.search(r"^LLAMA_TREE_SHA256=(\S+)$", SETUP, re.M).group(1)
    assert CONFIG["macros"]["server"].startswith(f"/opt/llama.cpp/{build}-{tree[:16]}/llama-server ")
    for mid, m in CONFIG["models"].items():
        assert "docker" not in m["cmd"] and "${server}" in m["cmd"], mid
    assert CONFIG["captureBuffer"] == 0


def test_every_model_file_is_fetched_with_a_commit_and_sha256():
    rows = [ln.split("|") for ln in FETCH.splitlines() if ln.count("|") == 4 and not ln.startswith("#")]
    assert rows
    fetched = set()
    for repo, path, sub, size, sha in rows:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", repo), repo
        assert size.isdigit() and re.fullmatch(r"[0-9a-f]{64}", sha), path
        fetched.add(f"/models/gguf/{sub}/{Path(path).name}")
    for mid, m in CONFIG["models"].items():
        for f in re.findall(r"/models/gguf/\S+", m["cmd"]):
            assert f in fetched, f"{mid}: {f} is not in fetch-models.sh"


def test_setup_pins_downloads_by_sha256_and_keeps_llama_swap_in_step_with_walter():
    for name in ("LLAMA_SHA256", "CUDART_SHA256", "LLAMA_SWAP_SHA256"):
        assert re.search(rf"^{name}=[0-9a-f]{{64}}\b", SETUP, re.M), name
    assert re.search(r"^ZABBLY_FPR=[0-9A-F]{40}\b", SETUP, re.M)
    deploy = (HERE.parents[1] / "walter/deploy.sh").read_text()
    for name in ("LLAMA_SWAP_VERSION", "LLAMA_SWAP_SHA256"):
        pat = rf"^{name}=(\S+)"
        assert re.search(pat, SETUP, re.M).group(1) == re.search(pat, deploy, re.M).group(1), name


def test_container_has_no_network_and_is_unprivileged():
    assert "--no-profiles" in SETUP and "security.idmap.isolated=true" in SETUP
    assert "security.privileged" not in SETUP and "security.nesting=false" in SETUP
    assert "listen=tcp:127.0.0.1:" in SETUP                      # the API is on the host's loopback only


def test_gpu_mode_has_host_mode():
    gaming = HERE.parent / "gaming"
    assert os.readlink(gaming / "host-mode") == "gpu-mode"
    r = subprocess.run(["bash", str(gaming / "gpu-mode"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "host-mode" in r.stdout and "ai-mode" in r.stdout
    assert os.readlink(gaming / "research-mode") == "gpu-mode" and "research-mode" in r.stdout


# --- the gateway step: a listener outside loopback only behind its nft guard ---------------------------------

DEVICES_WIDE = """api:
  connect: tcp:127.0.0.1:8080
  listen: tcp:127.0.0.1:18080
  type: proxy
api-walter:
  connect: tcp:127.0.0.1:8080
  listen: tcp:192.0.2.1:18080
  type: proxy"""


def fake_incus(host, devices):
    fake_cmd(host.bindir, "incus", f"""case "$*" in
  list*) echo STOPPED ;;
  "config device show"*) cat <<'EOF'
{devices}
EOF
;;
  start*) echo started >>"{host.conf}.incus" ;;
esac""")


def started(host):
    return Path(f"{host.conf}.incus").exists()


def test_start_refuses_a_bridge_listener_without_the_guard(host):
    host.set_driver("nvidia")
    fake_incus(host, DEVICES_WIDE)
    fake_cmd(host.bindir, "nft", "exit 1")
    r = host("start")
    assert r.returncode == 1 and "192.0.2.1" in r.stderr and "inference_api_guard is not loaded" in r.stderr
    assert not started(host)


def test_start_with_the_guard_loaded_starts_the_container(host):
    host.set_driver("nvidia")
    fake_incus(host, DEVICES_WIDE)
    fake_cmd(host.bindir, "nft", 'case "$*" in "list table inet inference_api_guard") exit 0 ;; esac; exit 1')
    r = host("start")
    assert r.returncode == 0, r.stderr
    assert started(host)


def test_start_with_loopback_only_never_asks_nft(host):
    host.set_driver("nvidia")
    fake_incus(host, DEVICES_WIDE.split("api-walter:")[0])
    fake_cmd(host.bindir, "nft", "exit 1")
    r = host("start")
    assert r.returncode == 0, r.stderr
    assert started(host)


def test_guard_template_admits_only_walter_on_the_api_port():
    text = (HERE / "inference-api-guard.nft.tmpl").read_text()
    rules = [line.strip() for line in text.splitlines() if "tcp dport" in line and not line.startswith("#")]
    assert rules == ['iifname "lo" tcp dport 18080 accept',
                     "ip saddr ${BACKEND_LAN_IP} ip daddr ${HYPERVISOR_BRIDGE_IP} tcp dport 18080 counter accept",
                     "tcp dport 18080 counter drop"]
    assert "hook forward" not in text and "flush ruleset" not in text


def test_gateway_step_is_optional_and_shares_the_api_port():
    setup = (HERE / "inference-setup.sh").read_text()
    assert re.search(r"^DEFAULT_STEPS=\(headless helper incus models container\)$", setup, re.M)
    assert '((${#STEPS[@]})) || STEPS=("${DEFAULT_STEPS[@]}")' in setup
    port = re.search(r"^API_PORT=(\d+)", setup, re.M)[1]
    litellm = (HERE.parents[1] / "walter/gateway/litellm.yaml.tmpl").read_text()
    assert f"tcp dport {port} counter drop" in (HERE / "inference-api-guard.nft.tmpl").read_text()
    assert f"api_base: http://${{HYPERVISOR_BRIDGE_IP}}:{port}/v1" in litellm
    # the route asks the container's llama-swap for an alias it serves
    aliases = [a for m in yaml.safe_load((HERE / "llama-swap.yaml").read_text())["models"].values()
               for a in m.get("aliases", [])]
    assert re.search(r"model_name: host/qwen4\n\s+litellm_params:\n\s+model: openai/(\S+)", litellm)[1] in aliases


def test_gateway_key_sends_the_key_on_stdin_only(tmp_path):
    """Fake sudo prints a key, fake ssh records its arguments and stdin: the key is in stdin, never in argv."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_cmd(bindir, "sudo", "echo SECRETKEY123")
    fake_cmd(bindir, "ssh", f'printf "%s\\n" "$@" >"{tmp_path}/argv"; cat >"{tmp_path}/stdin"')
    site = tmp_path / "site.env"
    site.write_text('BACKEND_SSH_USER=operator   # comment\nBACKEND_LAN_IP="192.0.2.10"\n')
    env = dict(os.environ, SITE_ENV=str(site), PATH=f"{bindir}:{os.environ['PATH']}")
    r = subprocess.run(["bash", str(HERE / "gateway-key.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    argv = (tmp_path / "argv").read_text()
    assert argv.splitlines()[0] == "operator@192.0.2.10"
    assert "SECRETKEY123" not in argv and "SECRETKEY123" not in r.stdout + r.stderr
    assert (tmp_path / "stdin").read_text() == "SECRETKEY123\n"


def test_gateway_key_remote_script_replaces_the_line(tmp_path):
    """The script Walter runs, against a scratch .env: one HOST_INFERENCE_KEY line, the rest kept, mode 600."""
    text = (HERE / "gateway-key.sh").read_text()
    remote = re.search(r"^REMOTE='(.*?)'$", text, re.S | re.M)[1]
    env_file = tmp_path / ".env"
    env_file.write_text("LLAMA_SWAP_KEY=abc\nHOST_INFERENCE_KEY=old\n")
    remote = remote.replace("/srv/gateway/.env", str(env_file)).replace('chown root:root "$t"; ', "")
    r = subprocess.run(["sh", "-c", remote], input="newkey42\n", capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert env_file.read_text() == "LLAMA_SWAP_KEY=abc\nHOST_INFERENCE_KEY=newkey42\n"
    assert oct(env_file.stat().st_mode & 0o777) == "0o600" and "newkey42" not in r.stdout + r.stderr
    bad = subprocess.run(["sh", "-c", remote], input="has space\n", capture_output=True, text=True)
    assert bad.returncode == 1 and env_file.read_text().endswith("HOST_INFERENCE_KEY=newkey42\n")
