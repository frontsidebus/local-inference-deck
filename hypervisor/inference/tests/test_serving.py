"""The serving identity of the host inference container: treehash.py, inference-serving and the pins they rest on.

inference-serving runs here against a fake root filesystem (INFERENCE_SERVING_ROOTFS), so no Incus is needed.
Run: python3 -m pytest hypervisor/inference/tests -q -p no:cacheprovider
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path[:0] = [str(HERE), str(REPO / "walter" / "models" / "lib")]
import swapcmd     # noqa: E402
import treehash    # noqa: E402

SERVING = HERE / "inference-serving"
SETUP = (HERE / "inference-setup.sh").read_text()
CONFIG = (HERE / "llama-swap.yaml").read_text()
SCHEMA = json.loads((REPO / "contracts/serving-identity/serving.schema.json").read_text())


def pin(name):
    return re.search(rf"^{name}=(\S+)", SETUP, re.M).group(1)


LLAMA_DIR = f"{pin('LLAMA_BUILD')}-{pin('LLAMA_TREE_SHA256')[:treehash.HEX]}"


# --- treehash -------------------------------------------------------------------------------------------------
def build(d: Path):
    d.mkdir(parents=True)
    (d / "llama-server").write_bytes(b"\x7fELF server")
    (d / "libllama.so.1.1.1").write_bytes(b"\x7fELF lib")
    (d / "libllama.so.1").symlink_to("libllama.so.1.1.1")
    (d / "libllama.so").symlink_to("libllama.so.1")
    return d


def test_tree_hash_covers_names_and_content_and_not_modes_or_times(tmp_path):
    a = build(tmp_path / "a")
    h = treehash.tree_sha256_path(str(a))
    assert re.fullmatch(r"[0-9a-f]{64}", h)
    (a / "llama-server").chmod(0o700)
    os.utime(a / "llama-server", (1, 1))
    assert treehash.tree_sha256_path(str(a)) == h
    (a / "llama-server").write_bytes(b"\x7fELF servex")
    assert treehash.tree_sha256_path(str(a)) != h
    b = build(tmp_path / "b")
    (b / "llama-server").rename(b / "llama-server2")
    assert treehash.tree_sha256_path(str(b)) != h


def test_tree_hash_is_the_same_whether_a_copy_kept_the_library_links(tmp_path):
    a = build(tmp_path / "a")
    b = tmp_path / "b"
    subprocess.run(["cp", "-rL", str(a), str(b)], check=True)          # every link written out as a file
    assert not (b / "libllama.so").is_symlink()
    assert treehash.tree_sha256_path(str(a)) == treehash.tree_sha256_path(str(b))


def test_tree_hash_never_follows_a_link_out_of_the_directory(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("one")
    a = build(tmp_path / "a")
    (a / "evil").symlink_to("../secret")
    (a / "abs").symlink_to(str(secret))
    (a / "loop").symlink_to("loop")
    h = treehash.tree_sha256_path(str(a))
    secret.write_text("two")
    assert treehash.tree_sha256_path(str(a)) == h, "the link's target text is hashed, never the file behind it"


def test_tree_hash_cli(tmp_path):
    a = build(tmp_path / "a")
    r = subprocess.run([sys.executable, "-I", str(HERE / "treehash.py"), str(a)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == treehash.tree_sha256_path(str(a))
    r = subprocess.run([sys.executable, "-I", str(HERE / "treehash.py"), str(a / "none")], capture_output=True, text=True)
    assert r.returncode != 0 and "treehash:" in r.stderr


# --- the pins -------------------------------------------------------------------------------------------------
def test_every_cmd_runs_from_the_directory_named_by_the_pinned_tree_hash():
    assert re.fullmatch(r"[0-9a-f]{64}", pin("LLAMA_TREE_SHA256"))
    assert "LLAMA_DIR=$LLAMA_BUILD-${LLAMA_TREE_SHA256:0:%d}" % treehash.HEX in SETUP
    cmds = swapcmd.commands(CONFIG)
    assert cmds
    for mid, cmd in cmds.items():
        assert cmd.startswith(f"/opt/llama.cpp/{LLAMA_DIR}/llama-server "), mid
    # the step checks the assembled directory against the pin before it installs it, and points the unit at it
    assert '[[ $tree == "$LLAMA_TREE_SHA256" ]] || die' in SETUP
    assert "Environment=LD_LIBRARY_PATH=/opt/llama.cpp/$LLAMA_DIR\n" in SETUP
    assert "/opt/llama.cpp/$LLAMA_BUILD" not in SETUP


def test_the_base_image_is_pinned_by_fingerprint_and_a_copy_is_kept():
    assert re.fullmatch(r"[0-9a-f]{64}", pin("IMAGE_FPR")) and set(pin("IMAGE_FPR")) != {"0"}
    assert 'incus init "$IMAGE_FPR" "$CT"' in SETUP
    assert not re.search(r"incus (init|launch) \S*images:", SETUP), "never from a moving alias"
    assert 'incus image copy "images:$IMAGE_FPR" local:' in SETUP and 'incus image export "$IMAGE_FPR"' in SETUP


def test_kept_image_accepts_only_files_that_hash_to_the_fingerprint(tmp_path):
    """kept_image, cut out of the setup script: one file, or metadata and root file in either listing order."""
    import hashlib
    fn = re.search(r"^kept_image\(\) \{\n.*?^\}\n", SETUP, re.S | re.M).group(0)
    meta, root = b"metadata tarball", b"root squashfs"

    def kept(files, fpr):
        keep = tmp_path / str(len(list(tmp_path.iterdir())))
        keep.mkdir()
        for name, data in files.items():
            (keep / name).write_bytes(data)
        r = subprocess.run(["bash", "-c", f"set -euo pipefail\nIMAGE_KEEP={keep}\nIMAGE_FPR={fpr}\n{fn}\nkept_image"],
                           capture_output=True, text=True)
        return r.returncode, [Path(p).name for p in r.stdout.split()]

    split = hashlib.sha256(meta + root).hexdigest()
    assert kept({"a.tar.xz": meta, "b.squashfs": root}, split) == (0, ["a.tar.xz", "b.squashfs"])
    assert kept({"z-meta.tar.xz": meta, "a.root": root}, split) == (0, ["z-meta.tar.xz", "a.root"])
    assert kept({"one.tar.xz": meta}, hashlib.sha256(meta).hexdigest()) == (0, ["one.tar.xz"])
    assert kept({"a.tar.xz": meta, "b.squashfs": root + b"x"}, split)[0] == 1
    assert kept({}, split)[0] == 1


def test_helper_step_installs_the_reader_with_a_rule_for_that_one_program():
    assert "$U ALL=(root) NOPASSWD: $SERVING" in SETUP and "Defaults!$SERVING env_reset, !setenv" in SETUP
    assert "visudo -cqf -" in SETUP and 'put "$SUDOERS" 440' in SETUP
    assert pin("SERVING") == "/usr/local/sbin/inference-serving"
    for lib in ("treehash.py", "swapcmd.py"):
        assert f'put "$LIBDIR/{lib}" 644' in SETUP


# --- inference-serving ----------------------------------------------------------------------------------------
@pytest.fixture
def ct(tmp_path):
    """A fake container root filesystem holding the repo's config, a build directory and llama-swap's unit."""
    root = tmp_path / "rootfs"
    tmp_build = build(tmp_path / "stage")
    name = f"b1-{treehash.tree_sha256_path(str(tmp_build))[:treehash.HEX]}"
    (root / "opt/llama.cpp").mkdir(parents=True)
    tmp_build.rename(root / "opt/llama.cpp" / name)
    (root / "etc/llama-swap").mkdir(parents=True)
    (root / "etc/llama-swap/config.yaml").write_text(CONFIG.replace(LLAMA_DIR, name))
    (root / "etc/systemd/system").mkdir(parents=True)
    (root / "etc/systemd/system/llama-swap.service").write_text(
        f"[Service]\nEnvironment=HOME=/var/lib/llama-swap\nEnvironment=LD_LIBRARY_PATH=/opt/llama.cpp/{name}\n")
    conf = tmp_path / "inference-gpu.conf"
    conf.write_text("GPU=0000:03:00.0\nCONTAINER=inference\n")

    def run(*args):
        env = {"PATH": "/usr/bin:/bin", "INFERENCE_GPU_CONF": str(conf), "INFERENCE_SERVING_ROOTFS": str(root)}
        return subprocess.run([sys.executable, "-I", str(SERVING), *args], capture_output=True, text=True, env=env)

    run.root, run.name, run.build, run.conf = root, name, root / "opt/llama.cpp" / name, conf
    return run


def record(r):
    d = json.loads(r.stdout)
    pytest.importorskip("jsonschema").validate(d, SCHEMA)
    return d


def test_serving_json_matches_the_c4_schema_and_swapcmd(ct):
    r = ct("serving", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    d = record(r)
    text = (ct.root / "etc/llama-swap/config.yaml").read_text()
    assert d["ok"] and d["verb"] == "serving" and "error" not in d
    assert d["models"] == swapcmd.entries(text) and d["config_sha256"] == swapcmd.sha256_text(text)
    assert d["config"] == "inference:/etc/llama-swap/config.yaml"
    out = json.dumps(d)
    assert "/opt/llama.cpp" not in out and str(ct.root) not in out, "no cmd text and no host path leaves the host"
    plain = ct()
    assert plain.returncode == 0 and "qwen4-35b-a3b" in plain.stdout and "qwen4" in plain.stdout


def test_a_new_build_changes_the_cmd_hash(ct):
    before = record(ct("--json"))["models"]["qwen4-35b-a3b"]["cmd_sha256"]
    (ct.build / "llama-server").write_bytes(b"\x7fELF another build")
    name = f"b1-{treehash.tree_sha256_path(str(ct.build))[:treehash.HEX]}"
    ct.build.rename(ct.build.parent / name)
    for f in ("etc/llama-swap/config.yaml", "etc/systemd/system/llama-swap.service"):
        (ct.root / f).write_text((ct.root / f).read_text().replace(ct.name, name))
    d = record(ct("--json"))
    assert d["ok"] and d["models"]["qwen4-35b-a3b"]["cmd_sha256"] != before


@pytest.mark.parametrize("what", ["binary", "library", "added"])
def test_files_that_no_longer_match_the_directory_name_are_reported(ct, what):
    if what == "binary":
        (ct.build / "llama-server").write_bytes(b"\x7fELF patched")
    elif what == "library":
        (ct.build / "libllama.so.1.1.1").write_bytes(b"\x7fELF other lib")
    else:
        (ct.build / "libextra.so").write_bytes(b"preloaded")
    r = ct("--json")
    d = record(r)
    assert r.returncode == 1 and d["ok"] is False and "tree hash" in d["error"]
    assert d["models"], "the hashes are still reported, with the reason they cannot be trusted"


def test_a_cmd_outside_a_hashed_directory_is_reported(ct):
    cfg = ct.root / "etc/llama-swap/config.yaml"
    cfg.write_text(cfg.read_text().replace(f"/opt/llama.cpp/{ct.name}/llama-server", "/usr/local/bin/llama-server"))
    r = ct("--json")
    d = record(r)
    assert r.returncode == 1 and not d["ok"] and "does not start with" in d["error"]


def test_a_unit_that_loads_libraries_from_elsewhere_is_reported(ct):
    unit = ct.root / "etc/systemd/system/llama-swap.service"
    unit.write_text(unit.read_text().replace(ct.name, "other"))
    r = ct("--json")
    assert r.returncode == 1 and "LD_LIBRARY_PATH" in record(r)["error"]


def test_links_in_the_container_cannot_point_the_reader_at_host_files(ct, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text((ct.root / "etc/llama-swap/config.yaml").read_text())
    (ct.root / "etc/llama-swap/config.yaml").unlink()
    (ct.root / "etc/llama-swap/config.yaml").symlink_to(outside)
    r = ct("--json")
    d = record(r)
    assert r.returncode == 1 and not d["ok"] and d["models"] == {} and "cannot read" in d["error"]
    # the same for a directory on the way
    (ct.root / "etc/llama-swap/config.yaml").unlink()
    (ct.root / "etc/llama-swap").rmdir()
    real = tmp_path / "real"
    real.mkdir()
    (real / "config.yaml").write_text(outside.read_text())
    (ct.root / "etc/llama-swap").symlink_to(real)
    assert ct("--json").returncode == 1


def test_bad_arguments_and_a_missing_config_are_refused(ct):
    assert ct("--config", "/etc/shadow").returncode == 2
    assert ct("/etc").returncode == 2
    ct.conf.write_text("GPU=0000:03:00.0\nCONTAINER=../x\n")
    r = ct("--json")
    assert r.returncode == 1 and "malformed" in record(r)["error"]


def test_reader_takes_its_libraries_from_roots_directory_when_installed():
    src = SERVING.read_text()
    assert 'if HERE == "/usr/local/sbin":\n    sys.path.append("/usr/local/lib/inference")' in src
    assert src.startswith("#!/usr/bin/python3 -I\n") and (HERE / "treehash.py").read_text().startswith("#!/usr/bin/python3 -I\n")


def test_a_second_run_can_replace_the_running_binary_and_a_failed_run_stops_the_container():
    # Found on the hardware (2026-12-08): the unit is enabled after the first run, so the second run pushed
    # llama-swap over a running binary ("text file busy") and left the container running without its GPU.
    stop, push = SETUP.index("systemctl stop llama-swap.service"), SETUP.index('"$CT/usr/local/bin/llama-swap"')
    assert stop < push
    assert SETUP.index("PROVISIONING=$CT") < SETUP.index('run incus start "$CT"')
    handler = SETUP[SETUP.index("on_exit() {"):SETUP.index("trap on_exit EXIT")]
    assert 'incus stop "$PROVISIONING"' in handler
    after_stop = SETUP[SETUP.index('run incus stop "$CT" --timeout 60'):]
    assert after_stop.index("PROVISIONING=\n") < after_stop.index("nvidia.runtime=true")
