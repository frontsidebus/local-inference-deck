"""hypervisor/interp: the pins (weights, CPython, packages), the container's isolation settings, and the session
helper's order of operations against fake commands.

Building the container needs root and Incus, and running a model needs the GPU: those are the first run in
README.md, not unit tests.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
SETUP = (HERE / "interp-setup.sh").read_text()
FETCH = (HERE / "fetch-weights.sh").read_text()
SESSION = (HERE / "interp-session").read_text()
LOCK = (HERE / "requirements.lock").read_text()
GATED = ("google/gemma-2-2b", "google/gemma-2-2b-it", "google/gemma-3-12b-it")
SAES = ("google/gemma-scope-2b-pt-res", "google/gemma-scope-2-12b-it")
SMOKE_MODELS = GATED[:2]


def fake_cmd(bindir, name, body):
    p = bindir / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)


def weight_rows():
    return [ln.split("|") for ln in FETCH.splitlines() if re.match(r"[\w.-]+/[\w.-]+@", ln) and ln.count("|") == 3]


# --- weights ---------------------------------------------------------------------------------

def test_every_weight_file_is_pinned_to_a_commit_a_size_and_a_sha256():
    rows = weight_rows()
    assert {r[0].split("@")[0] for r in rows} == {*GATED, *SAES}
    for repo, path, size, sha in rows:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", repo), repo
        assert size.isdigit() and int(size) > 0, path
        # fetch-weights.sh accepts "-" for a pin not recorded yet (a gated repo before its first fetch); a
        # committed list has none.
        assert re.fullmatch(r"[0-9a-f]{64}", sha), f"{repo} {path}: no sha256"
    assert len({r[0] for r in rows}) == 5                         # one commit per repo


def test_the_sae_is_pinned_by_sha256_and_smoke_reads_what_is_fetched():
    smoke = (HERE / "smoke.py").read_text()
    sae = [r for r in weight_rows() if r[0].startswith("google/gemma-scope-2b-pt-res@")]
    assert len(sae) == 1 and re.fullmatch(r"[0-9a-f]{64}", sae[0][3])
    assert f'"{sae[0][1]}"' in smoke and '"google/gemma-scope-2b-pt-res"' in smoke
    for repo in SMOKE_MODELS:
        assert f'"{repo}"' in smoke


def test_smoke_reads_both_sae_formats_and_can_split_a_model_over_cards():
    smoke = (HERE / "smoke.py").read_text()
    assert '.endswith(".safetensors")' in smoke and "np.load(path)" in smoke       # Gemma Scope 2, Gemma Scope
    assert '"--n-devices"' in smoke and "n_devices=n_devices" in smoke
    # a split and an explicit device are mutually exclusive in TransformerLens: the split call names no device
    split = smoke[smoke.index("if n_devices > 1:"):smoke.index("else:", smoke.index("if n_devices > 1:"))]
    assert "device=" not in split
    sae = [r for r in weight_rows() if r[0].startswith("google/gemma-scope-2-12b-it@") and r[1].endswith(".safetensors")]
    assert len(sae) == 1


@pytest.fixture
def fetch(tmp_path):
    dest = tmp_path / "interp"
    (dest / "hf").mkdir(parents=True)
    site = tmp_path / "site.env"
    site.write_text(f'INTERP_DIR="{dest}"   # comment\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()

    def run(*args, **env):
        e = dict(os.environ, SITE_ENV=str(site), HOME=str(tmp_path), PATH=f"{bindir}:{os.environ['PATH']}", **env)
        e.pop("HF_TOKEN", None) if "HF_TOKEN" not in env else None
        return subprocess.run(["bash", str(HERE / "fetch-weights.sh"), *args], env=e, capture_output=True, text=True)

    run.dest, run.bindir, run.tmp = dest, bindir, tmp_path
    return run


def test_list_and_pins_change_nothing(fetch):
    r = fetch("--list")
    assert r.returncode == 0 and "to download: 42.5 GB" in r.stdout and "sha256 not recorded" not in r.stdout
    r = fetch("--pins")
    assert r.returncode == 0 and r.stdout.splitlines() == ["|".join(row) for row in weight_rows()]
    assert list((fetch.dest / "hf").iterdir()) == []


def test_the_token_reaches_curl_in_a_header_file_never_on_the_command_line(fetch):
    """Fake curl records its arguments and the header file, then fails like a 401 does."""
    fake_cmd(fetch.bindir, "df", "echo Avail; echo 999999999999")
    fake_cmd(fetch.bindir, "curl", f"""printf '%s\\n' "$@" >>"{fetch.tmp}/argv"
for a in "$@"; do case $a in @*) cat "${{a#@}}" >>"{fetch.tmp}/headers" ;; esac; done
exit 22""")
    r = fetch(HF_TOKEN="hf_SECRETTOKEN123")
    argv = (fetch.tmp / "argv").read_text()
    assert r.returncode == 1 and "is gated" in r.stderr
    assert "hf_SECRETTOKEN123" not in argv and "hf_SECRETTOKEN123" not in r.stdout + r.stderr
    assert "Authorization: Bearer hf_SECRETTOKEN123" in (fetch.tmp / "headers").read_text()
    # every file comes from its pinned commit, into the hub cache layout
    urls = [a for a in argv.splitlines() if a.startswith("https://")]
    assert len(urls) == len(weight_rows())
    assert all(re.fullmatch(r"https://huggingface\.co/[\w.-]+/[\w.-]+/resolve/[0-9a-f]{40}/\S+", u) for u in urls)
    snap = fetch.dest / "hf/hub/models--google--gemma-2-2b-it"
    assert (snap / "refs/main").read_text() == "299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8"
    assert f"{snap}/snapshots/299a8560bedf22ed1c72a8a11e7dce4a7f9f51f8/config.json" in argv


def test_check_hub_compares_disk_with_the_hubs_record_and_fails_on_a_masked_or_different_hash(fetch):
    """Fake curl answers paths-info: the right git id for one small file, a masked sha256, and a wrong sha256."""
    rows = [r for r in weight_rows() if r[0].startswith("google/gemma-scope-2-12b-it@")]
    snap = fetch.dest / "hf/hub/models--google--gemma-scope-2-12b-it/snapshots" / rows[0][0].split("@")[1]
    for _, path, _, _ in rows:
        (snap / path).parent.mkdir(parents=True, exist_ok=True)
        (snap / path).write_text("hello\n")
    git_id = subprocess.run(["git", "hash-object", str(snap / rows[0][1])], capture_output=True, text=True).stdout.strip()
    answers = {"good": {"oid": git_id}, "masked": {"oid": "x", "lfs": {"oid": "*" * 64}}, "bad": {"oid": "x", "lfs": {"oid": "0" * 64}}}

    def run(first, second):
        body = json.dumps([dict(answers[first], path=rows[0][1]), dict(answers[second], path=rows[1][1])])
        (fetch.tmp / "answer.json").write_text(body)
        fake_cmd(fetch.bindir, "curl", f"""printf '%s\\n' "$@" >>"{fetch.tmp}/argv"
cat >/dev/null
case "$*" in *gemma-scope-2-12b-it/paths-info/*) cat "{fetch.tmp}/answer.json" ;; *) exit 22 ;; esac""")
        return fetch("--check-hub", HF_TOKEN="hf_SECRETTOKEN123")

    r = run("good", "masked")
    assert r.returncode == 1 and f"OK (git) google/gemma-scope-2-12b-it {rows[0][1]}" in r.stdout
    assert "the Hub hides this hash" in r.stderr and "no answer from the Hub" in r.stderr     # the other repos: 22
    assert "hf_SECRETTOKEN123" not in (fetch.tmp / "argv").read_text() + r.stdout + r.stderr
    r = run("good", "bad")
    assert r.returncode == 1 and "FAIL (sha256 differs from the Hub)" in r.stderr


# --- the environment -------------------------------------------------------------------------

def test_setup_pins_downloads_by_sha256():
    for name in ("PY_SHA256", "TSG_SHA256"):
        assert re.search(rf"^{name}=[0-9a-f]{{64}}\b", SETUP, re.M), name
    # packages: hashes required, wheels only on the host, and no index inside the container
    assert "--require-hashes --only-binary :all:" in SETUP.replace("\\\n        ", "")
    assert SETUP.count("--no-index") == 2 and "pip download" in SETUP


def test_lock_is_fully_hashed_and_torch_is_the_cuda_12_build():
    pins = re.findall(r"^([A-Za-z0-9_.-]+)(==| @ )(\S+) \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", LOCK, re.M)
    names = {p[0].lower() for p in pins}
    entries = [ln for ln in LOCK.splitlines() if ln and not ln.startswith((" ", "#"))]
    assert len(pins) == len(entries) > 100                        # every entry is pinned and has hashes
    # torch is the only package named by URL: the CUDA 12.9 build from PyTorch's index. The rest is PyPI.
    assert [(p[0], p[2]) for p in pins if p[1] == " @ "] == [
        ("torch", next(ln for ln in (HERE / "requirements.in").read_text().splitlines() if ln.startswith("torch @ "))[8:])]
    assert re.fullmatch(r"https://download\.pytorch\.org/whl/cu129/torch-[\d.]+%2Bcu129-cp312-cp312-manylinux_\S+_x86_64\.whl",
                        next(p[2] for p in pins if p[0] == "torch"))
    assert "--extra-index-url" not in SETUP and "--index-url" not in SETUP
    assert not [n for n in names if n.startswith("nvidia-") and not n.endswith("-cu12")]
    # the one sdist stays out of the lock and is pinned in the setup script
    assert "transformers-stream-generator" not in names and "TSG=transformers-stream-generator-" in SETUP
    wanted = [re.split(r"[=<> ]", ln)[0] for ln in (HERE / "requirements.in").read_text().splitlines()
              if ln and not ln.startswith("#")]
    assert wanted and all(w in names for w in wanted)


def test_container_has_no_network_and_is_unprivileged():
    assert "--no-profiles" in SETUP and "security.idmap.isolated=true" in SETUP
    assert "security.privileged" not in SETUP and "security.nesting=false" in SETUP
    assert "shift=true" not in SETUP                              # no host directory is writable from inside
    assert re.findall(r"listen=tcp:([^:]+):", SETUP) == ["127.0.0.1"]      # JupyterLab on the host's loopback only
    assert 'path=/srv/hf readonly=true' in SETUP and 'path=/mnt/wheels readonly=true' in SETUP
    assert 'incus config device remove "$CT" wheels' in SETUP     # the package directory is gone after the build
    assert "network" not in re.findall(r"device add .*", SETUP).__repr__()


def test_setup_refuses_without_the_helper_that_returns_the_card():
    helper = (HERE.parent / "inference/inference-gpu").read_text()
    assert re.search(r"^stop_card_sharers\(\) \{", helper, re.M) and "    stop_card_sharers\n" in helper
    assert "grep -q '^stop_card_sharers()' \"$HELPER\"" in SETUP


# --- the notebooks ---------------------------------------------------------------------------

NOTEBOOKS = sorted((HERE / "notebooks").glob("*.ipynb"))


def test_notebooks_are_listed_in_the_readme_and_load_only_fetched_models():
    readme = (HERE / "README.md").read_text()
    fetched = {r[0].split("@")[0] for r in weight_rows()}
    assert NOTEBOOKS
    for nb in NOTEBOOKS:
        assert f"`{nb.name}`" in readme, nb.name
        text = nb.read_text()
        for repo in re.findall(r'boot_transformers\(\\"([^"\\]+)\\"', text):
            assert repo in fetched, f"{nb.name} loads {repo}, which fetch-weights.sh does not fetch"
        assert "boot_transformers" in text


@pytest.mark.parametrize("nb", NOTEBOOKS, ids=lambda p: p.name)
def test_notebook_is_committed_without_outputs_and_its_code_compiles(nb):
    doc = json.loads(nb.read_text())
    assert doc["nbformat"] == 4 and doc["metadata"]["kernelspec"]["name"] == "python3"
    code = [c for c in doc["cells"] if c["cell_type"] == "code"]
    assert code and doc["cells"][0]["cell_type"] == "markdown"
    for cell in code:
        # no outputs: they would carry images and whatever the last run printed
        assert cell["outputs"] == [] and cell["execution_count"] is None
        compile("".join(cell["source"]), nb.name, "exec")


# --- the session helper ----------------------------------------------------------------------

def test_session_and_setup_agree():
    for name in ("RUN_UID", "CT"):
        pat = rf"^{name}=(\w+)"
        assert re.search(pat, SETUP, re.M)[1] == re.search(pat, SESSION, re.M)[1], name
    port = re.search(r"^LAB_PORT=(\d+)", SETUP, re.M)[1]
    assert re.search(rf"^LAB_URL=http://127\.0\.0\.1:{port}$", SESSION, re.M)
    unit = (HERE.parent / "inference/inference-gpu.service").read_text()
    assert "INF_UNIT=inference-gpu.service" in SESSION and "ExecStart=/usr/local/sbin/inference-gpu start" in unit


@pytest.fixture
def session(tmp_path):
    """Fake sudo runs its arguments; fake incus keeps container states in files and logs what it is asked."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "log"
    for name, st in (("inference", "RUNNING"), ("interp", "STOPPED")):
        (tmp_path / f"state-{name}").write_text(st + "\n")
    fake_cmd(bindir, "sudo", 'exec "$@"')
    fake_cmd(bindir, "systemctl", f'case "$*" in *research-gpu*) cat "{tmp_path}/runit" 2>/dev/null ;; *) cat "{tmp_path}/unit" ;; esac')
    fake_cmd(bindir, "incus", f"""case "$1" in
  list) n=$(printf '%s' "$6" | tr -d '^$'); cat "{tmp_path}/state-$n" 2>/dev/null ;;
  config) case "$3" in
      show) cat "{tmp_path}/devices" 2>/dev/null ;;
      add) echo "add $5 $8" >>"{log}"; echo "$5:" >>"{tmp_path}/devices" ;;
      remove) echo "remove $5" >>"{log}"; : >"{tmp_path}/devices" ;;
    esac ;;
  start) echo "start $2" >>"{log}"; echo RUNNING >"{tmp_path}/state-$2" ;;
  stop) echo "stop $2" >>"{log}"; echo STOPPED >"{tmp_path}/state-$2" ;;
esac""")
    (tmp_path / "unit").write_text("active\n")

    def run(*args):
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        return subprocess.run(["bash", str(HERE / "interp-session"), *args], env=env, capture_output=True, text=True)

    run.tmp, run.log = tmp_path, log
    return run


def test_start_needs_host_mode(session):
    (session.tmp / "unit").write_text("inactive\n")
    r = session("start")
    assert r.returncode == 1 and "host-mode first" in r.stderr
    assert not session.log.exists()


def test_start_stops_inference_before_it_starts_interp(session):
    r = session("start")
    assert r.returncode == 0, r.stderr
    assert session.log.read_text() == "stop inference\nstart interp\n"
    r = session("start")                                          # already running: nothing more happens
    assert r.returncode == 0 and session.log.read_text() == "stop inference\nstart interp\n"


def test_start_in_research_mode_gives_interp_the_second_card_and_takes_it_away_outside(session, tmp_path):
    conf = tmp_path / "research-gpu.conf"
    conf.write_text("GPU=0000:01:00.0\nCONTAINER=\n")
    script = tmp_path / "interp-session"
    script.write_text(SESSION.replace("RES_CONF=/etc/research-gpu.conf", f"RES_CONF={conf}"))
    env = dict(os.environ, PATH=f"{session.tmp}/bin:{os.environ['PATH']}")

    def run(cmd):
        return subprocess.run(["bash", str(script), cmd], env=env, capture_output=True, text=True)

    (session.tmp / "runit").write_text("active\n")
    r = run("start")
    assert r.returncode == 0 and "both cards (research mode)" in r.stdout, r.stderr
    # the device is added while the container is stopped
    assert session.log.read_text() == "stop inference\nadd gpu0 pci=0000:01:00.0\nstart interp\n"
    # a later session in host mode: the second card is not on the host's driver, so its device must go first
    (session.tmp / "state-interp").write_text("STOPPED\n")
    (session.tmp / "runit").write_text("inactive\n")
    session.log.write_text("")
    r = run("start")
    assert r.returncode == 0 and "started with GPU1" in r.stdout, r.stderr
    assert session.log.read_text() == "remove gpu0\nstart interp\n"


def test_smoke12b_needs_research_mode(session):
    (session.tmp / "state-interp").write_text("RUNNING\n")
    r = session("smoke12b")                                       # host mode: one card, the model cannot load
    assert r.returncode == 1 and "not in research mode" in r.stderr


def test_stop_hands_the_card_back_through_the_helper(session, tmp_path):
    helper = tmp_path / "inference-gpu"
    helper.write_text(f'#!/bin/sh\necho "helper $*" >>"{session.log}"\n')
    helper.chmod(0o755)
    script = tmp_path / "interp-session"
    script.write_text(SESSION.replace("HELPER=/usr/local/sbin/inference-gpu", f"HELPER={helper}"))
    (session.tmp / "state-interp").write_text("RUNNING\n")
    env = dict(os.environ, PATH=f"{session.tmp}/bin:{os.environ['PATH']}")
    r = subprocess.run(["bash", str(script), "stop"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert session.log.read_text() == "stop interp\nhelper start\n"


def test_url_and_shell_need_a_running_container(session):
    for cmd in ("url", "shell", "smoke", "smoke12b", "run"):
        r = session(cmd)
        assert r.returncode == 1 and "is not running" in r.stderr, cmd


def test_two_gpu_check_parses_prints_its_usage_and_never_starts_walter_before_gpu0_is_back():
    script = HERE / "two-gpu-check"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    stop = text[text.index("cmd_stop() {"):text.index("case ${1:-} in")]
    # ai-mode starts Walter; it must come after the check that GPU0 is on vfio-pci
    assert stop.index('[[ $(driver "$GPU0") == vfio-pci ]]') < stop.index('"$GPU_MODE" ai')
    assert "Do NOT start Walter" in stop
    assert "two-gpu-check" in (HERE / "README.md").read_text()
