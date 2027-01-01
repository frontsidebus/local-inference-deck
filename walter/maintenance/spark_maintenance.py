#!/usr/bin/env python3
"""spark-maintenance -- Walter's weekly update window.

The hypervisor starts it (hypervisor/maintenance/spark-window) after it has made a full copy of Walter's system disk.
Nothing is changed until every gate passes: that copy is recent, Walter is healthy and idle, and a fresh backup made
here restores. Then, in this order:

  1. container images   one at a time; each is tested, and put back with its data if a test fails
  2. Ubuntu packages    including the kernel and the NVIDIA driver; the old packages are saved first
  3. a reboot           only when an update needs it, and only when Walter is idle
  4. the same tests     if they fail after the reboot, the old packages are put back and Walter reboots once more

  spark-maintenance submit < request.json    check the request and start the window (the hypervisor calls this)
  spark-maintenance status                   the state, as JSON
  spark-maintenance plan                     what the container step would do now; changes nothing
  spark-maintenance check                    run the tests now; changes nothing
  spark-maintenance run | resume             what the systemd units call

State: /var/lib/spark-maintenance (state.json, overrides.json, runs/). No secrets in it. python3 and python3-yaml.
"""
import contextlib
import datetime as dt
import fcntl
import glob
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CONFIG = os.environ.get("SPARK_MAINTENANCE_CONFIG", "/etc/spark-maintenance/config.json")
APT = ["apt-get", "-y", "-o", "DPkg::Lock::Timeout=900", "-o", "Dpkg::Options::=--force-confdef",
       "-o", "Dpkg::Options::=--force-confold"]
STABLE = re.compile(r"v?\d+\.\d+\.\d+")


class Stop(Exception):
    """A gate did not pass. `result` is deferred (try another day) or failed (tell the owner)."""
    def __init__(self, result, why):
        super().__init__(why)
        self.result = result


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.isoformat(timespec="seconds")


def write_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


class Host:
    """Everything that touches the machine, so the tests can replace it."""
    sleep = staticmethod(time.sleep)
    clock = staticmethod(time.monotonic)

    def run(self, cmd, timeout=600, env=None):
        """-> (exit code, stdout+stderr). Never raises for a failing command."""
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", timeout=timeout, env={**os.environ, **(env or {})})
            return p.returncode, p.stdout
        except subprocess.TimeoutExpired:
            return 124, "timed out after %d s: %s" % (timeout, cmd[0])
        except OSError as e:
            return 127, str(e)

    def http(self, url, key_file=None, body=None, timeout=20):
        """-> parsed JSON, or text. Raises OSError / ValueError. The key never appears on a command line."""
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None)
        if body:
            req.add_header("Content-Type", "application/json")
        if key_file:
            req.add_header("Authorization", "Bearer " + Path(key_file).read_text().strip())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(2_000_000).decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except ValueError:
            return raw


class Maintenance:
    def __init__(self, cfg, host=None, pins=None):
        self.cfg, self.host = cfg, host or Host()
        self.dir = Path(cfg["state_dir"])
        self.pins = pins or load_module("pins", cfg["pins"])
        self.state = {}

    # ---- state -----------------------------------------------------------------------------------------------
    def load(self):
        with contextlib.suppress(FileNotFoundError):
            self.state = json.loads((self.dir / "state.json").read_text())
        return self.state

    def save(self, **kw):
        self.state.update(kw, updated=iso(now()))
        write_json(self.dir / "state.json", self.state)

    def log(self, msg):
        print("spark-maintenance: " + msg, flush=True)
        self.state.setdefault("log", []).append("%s %s" % (iso(now()), msg))
        self.save()

    @property
    def rundir(self):
        d = self.dir / "runs" / self.state["run"]
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d

    # ---- tests -----------------------------------------------------------------------------------------------
    def containers(self):
        rc, out = self.host.run(["docker", "ps", "-a", "--format", "{{json .}}"], 60)
        if rc:
            return None
        return [json.loads(line) for line in out.splitlines() if line.startswith("{")]

    def unhealthy(self):
        """Names of long-running containers that are not healthy (one-shot containers that exited 0 are fine)."""
        cs = self.containers()
        if cs is None:
            return ["docker does not answer"]
        bad = [c["Names"] for c in cs if "(healthy)" not in c["Status"] and not c["Status"].startswith("Exited (0)")]
        running = {c["Names"] for c in cs if c["Status"].startswith("Up")}
        bad += ["%s (missing)" % n for n in self.state.get("expected", []) if n not in running]
        return sorted(set(bad))

    def problems(self, models=True):
        """Everything that is wrong with Walter now; [] is a pass."""
        bad = ["container " + n for n in self.unhealthy()]
        rc, out = self.host.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"], 60)
        gpus = len(out.split()) if rc == 0 else 0
        if gpus != self.cfg["gpus"]:
            bad.append("nvidia-smi shows %d of %d GPUs" % (gpus, self.cfg["gpus"]))
        for url in self.cfg["http_checks"]:
            try:
                self.host.http(url)
            except (OSError, ValueError) as e:
                bad.append("%s: %s" % (url, e))
        for unit in self.cfg["units"]:
            if self.host.run(["systemctl", "is-active", "-q", unit], 30)[0]:
                bad.append("unit %s is not active" % unit)
        if models and not bad:       # a model answers through the gateway: LiteLLM, its database, llama-swap, the GPU
            key = next((k for k in self.cfg["gateway_keys"] if os.path.exists(k)), None)
            if not key:
                bad.append("no gateway key to test with")
            for alias in self.cfg["models"] if key else []:
                try:
                    r = self.host.http(self.cfg["gateway"] + "/v1/chat/completions", key, {
                        "model": alias, "max_tokens": 300, "messages": [{"role": "user", "content": "Say ok"}]}, 300)
                    if not r["choices"]:
                        raise ValueError("empty answer")
                except (OSError, ValueError, KeyError, TypeError) as e:
                    bad.append("model %s: %s" % (alias, e))
        return bad

    def wait_good(self, seconds):
        """Wait until every test passes, twice in a row with a pause. -> the last problems ([] = good)"""
        end, good = self.host.clock() + seconds, 0
        while True:
            bad = self.problems()
            good = 0 if bad else good + 1
            if good == 2 or self.host.clock() >= end:
                return bad
            self.host.sleep(self.cfg["settle_seconds"] if good else 10)

    def busy(self):
        """What is using Walter, or ''. Anything that cannot be read counts as busy."""
        out = []
        db = self.cfg["harness_db"]
        if db and os.path.exists(db):
            try:
                with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)) as c:
                    n = c.execute("select count(*) from turns where status = 'running'").fetchone()[0]
                if n:
                    out.append("%d chat turn(s)" % n)
            except sqlite3.Error as e:
                out.append("harness database: %s" % e)
        try:
            for m in self.host.http(self.cfg["llama_swap"] + "/running", self.cfg["llama_swap_key"])["running"]:
                if self.state.get("repair") and m["state"] != "ready":
                    continue        # it cannot load: the driver is what this run repairs
                if m["state"] != "ready" or any(s.get("is_processing") for s in self.host.http(m["proxy"] + "/slots")):
                    out.append("model " + m["model"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            out.append("llama-swap: %s" % e)
        return ", ".join(out)

    def wait_idle(self, seconds):
        """Idle three times in a row, 20 s apart. -> '' or what is busy"""
        end, quiet = self.host.clock() + seconds, 0
        while True:
            b = self.busy()
            quiet = 0 if b else quiet + 1
            if quiet == 3:
                return ""
            if self.host.clock() >= end:
                return b or "not quiet for long enough"
            self.host.sleep(20)

    # ---- gates -----------------------------------------------------------------------------------------------
    def gate(self):
        req = self.state["request"]
        age = now() - dt.datetime.fromisoformat(req["disk_copy"])
        if not dt.timedelta(0) <= age <= dt.timedelta(hours=self.cfg["disk_copy_max_hours"]):
            raise Stop("failed", "the full disk copy is from %s: not recent enough to update" % req["disk_copy"])
        rc, out = self.host.run(["dpkg", "--audit"], 60)
        if rc or out.strip():
            raise Stop("failed", "dpkg reports unfinished packages: run sudo dpkg --configure -a")
        for path, gib in self.cfg["free_gib"].items():
            if shutil.disk_usage(path).free < gib * 2**30:
                raise Stop("failed", "less than %d GiB free on %s" % (gib, path))
        loaded, installed = self.driver()
        # the driver was upgraded without a reboot: nothing can start on the GPUs, and the reboot is the repair
        self.state["repair"] = bool(installed and loaded != installed)
        busy = self.wait_idle(self.cfg["idle_wait_seconds"])
        if busy:
            raise Stop("deferred", "Walter is in use (%s)" % busy)
        bad = [] if self.state["repair"] else self.problems()
        if bad:
            raise Stop("failed", "Walter was not healthy before the update, so nothing was changed: " + "; ".join(bad))
        self.state["expected"] = sorted(c["Names"] for c in self.containers()
                                        if c["Status"].startswith("Up") and "llama-swap=1" not in c.get("Labels", ""))
        self.backup()

    def backup(self):
        before = now() - dt.timedelta(seconds=1)
        self.log("backup: starting")
        for unit, stamp in self.cfg["backups"]:
            rc, out = self.host.run(["systemctl", "start", unit], 4 * 3600)
            if rc:
                raise Stop("failed", "%s failed, so nothing was updated" % unit)
            # an exit code is not proof (a skipped job exits 0): the job's own record must be newer than this run
            try:
                when = dt.datetime.fromisoformat(Path(stamp).read_text().split()[0])
            except (OSError, ValueError, IndexError):
                when = None
            if when is None or when < before.replace(microsecond=0):
                raise Stop("failed", "%s ended without a new backup, so nothing was updated" % unit)
        rc, out = self.host.run([self.cfg["restore_test"]], 1800)
        if rc:
            bad = [line for line in out.splitlines() if "FAIL" in line]
            raise Stop("failed", "the new backup does not restore, so nothing was updated: " + "; ".join(bad)[:300])
        self.log("backup: made, and restores")

    # ---- container images ------------------------------------------------------------------------------------
    def images(self):
        """{key: {ref, tag, digest, uses: [(compose file, service)]}} for every digest-pinned image in use."""
        import yaml
        found = {}
        for f in sorted(glob.glob(self.cfg["compose_glob"])):
            text = Path(f).read_text()
            for name, svc in (yaml.safe_load(text).get("services") or {}).items():
                ref = svc.get("image", "")
                if "@sha256:" not in ref:
                    continue
                key, tag, digest = self.pins.split(ref)
                i = found.setdefault(key, {"ref": ref, "tag": tag, "digest": digest, "uses": []})
                if i["digest"] != digest:
                    raise Stop("failed", "%s is pinned to two digests" % key)
                i["uses"].append((f, name))
                i["tag"] = i["tag"] or self.pins.comment_tag(text, ref)
        return found

    def candidates(self, chk):
        """-> (install, waiting). Each: {key, old, new, tag, why}. `install` needs nobody; `waiting` needs a merge."""
        http = chk.Http(self.token(chk))
        approved = self.state.get("request", {}).get("approved", {})
        refused = self.refused()
        ours = {(self.pins.split(o["ref"])[2], o["base"])       # the repo's pin that an earlier window replaced
                for o in self.pins.load_overrides(self.dir / "overrides.json")}
        install, waiting = [], []
        for key, i in sorted(self.images().items()):
            policy = self.cfg["images"].get(key, {"mode": "merge"})
            name = key.split("/", 1)[1]
            repo_path = i["ref"].split("@")[0]
            if i["tag"] and repo_path.endswith(":" + i["tag"]):
                repo_path = repo_path[:-len(i["tag"]) - 1]
            base = {"key": key, "old": i["digest"], "old_tag": i["tag"]}
            if key in approved:                       # merged into main by the owner
                _, tag, digest = self.pins.split(approved[key])
                if digest not in refused | {i["digest"]} and (i["digest"], digest) not in ours and not self.older(chk, tag, i["tag"]):
                    install.append({**base, "new": "%s:%s@%s" % (repo_path, tag, digest), "tag": tag, "why": "merged"})
                    continue
            if not i["tag"]:
                continue
            try:
                tag, why, series = self.target(chk, http, key, i["tag"])
                img = chk.split_ref(i["ref"])
                digest, _ = http.registry_manifest(img["registry"], img["repo"], tag)
            except (RuntimeError, chk.RateLimited, OSError, ValueError) as e:
                self.log("%s: could not check for updates (%s)" % (name, e))
                continue
            if not digest or digest == i["digest"]:
                continue
            c = {**base, "new": "%s:%s@%s" % (repo_path, tag, digest), "tag": tag, "why": why}
            if digest in refused:
                continue
            (install if policy["mode"] == "auto" and series else waiting).append(c)
        return install, waiting

    def target(self, chk, http, key, cur):
        """The smallest step that fixes the most published advisories. -> (tag, why, may install by itself)"""
        rebuilt = (cur, "rebuilt image, same version", True)
        repo = chk.IMAGE_TO_GITHUB.get(key) or (key[len("ghcr.io/"):] if key.startswith("ghcr.io/") else None)
        ver = chk.parse_ver(cur)
        if not repo or not STABLE.fullmatch(cur) or not ver:
            return rebuilt
        advs = [a for a in http.github("/repos/%s/security-advisories" % repo, {"state": "published", "per_page": 100})
                if not a.get("withdrawn_at")]

        def hits(tag, published):
            when = chk.parse_iso(published)
            return sum(chk.evaluate_advisory(a, chk.parse_ver(tag), lambda: when)[0] == "AFFECTED" for a in advs)
        rels = http._gh_get("https://api.github.com/repos/%s/releases?per_page=100" % repo)[0]
        have = hits(cur, next((r["published_at"] for r in rels if r["tag_name"].lstrip("v") == cur.lstrip("v")), None))
        if not have:
            return rebuilt
        parts = [int(x) for x in cur.lstrip("v").split(".")]
        limit = now() - dt.timedelta(days=self.cfg["min_age_days"])
        best = None
        for r in rels:
            t = r["tag_name"]
            if r["draft"] or r["prerelease"] or not STABLE.fullmatch(t) or chk.parse_iso(r["published_at"]) > limit:
                continue
            p = [int(x) for x in t.lstrip("v").split(".")]
            if p[0] != parts[0] or p <= parts:
                continue
            rank = (hits(t, r["published_at"]), p)
            if rank[0] < have and (best is None or rank < best):
                best = rank
        if not best:
            return rebuilt
        # before 1.0 a new minor version may break things, as a new major does later
        series = parts[0] > 0 or best[1][1] == parts[1]
        tag = ("v" if cur.startswith("v") else "") + ".".join(map(str, best[1]))
        left = ", %d remain" % best[0] if best[0] else ""
        return tag, "fixes %d published advisories%s" % (have - best[0], left), series

    @staticmethod
    def older(chk, new, cur):
        a, b = chk.parse_ver(new or ""), chk.parse_ver(cur or "")
        return bool(a and b and a.kind == b.kind and a < b)

    @staticmethod
    def token(chk):
        try:
            return Path(chk.TOKEN_FILE).read_text().strip() or None
        except OSError:
            return None

    def refused(self):
        """Digests that failed here before: not tried again by themselves."""
        try:
            return set(json.loads((self.dir / "refused.json").read_text()))
        except FileNotFoundError:
            return set()

    def compose(self, f, *args, timeout=900):
        return self.host.run(["docker", "compose", "-f", f, *args], timeout)

    def update_image(self, c):
        """Install one image and test. -> True, or False when it was put back. Raises Stop if putting back failed."""
        name = c["key"].rsplit("/", 1)[-1]
        rc, out = self.host.run(["docker", "pull", "-q", c["new"]], 1800)
        if rc:
            self.log("%s: could not download %s; skipped" % (name, c["tag"]))
            return None
        rc, out = self.host.run(["docker", "image", "inspect", "-f", "{{.Created}}", c["new"]], 60)
        try:
            young = now() - dt.datetime.fromisoformat(out.strip()[:19] + "+00:00") < dt.timedelta(
                days=self.cfg["min_age_days"])
        except ValueError:
            young = True
        if young and c["why"] != "merged":
            self.log("%s: %s is newer than %d days; waiting" % (name, c["tag"], self.cfg["min_age_days"]))
            return None
        uses = self.images()[c["key"]]["uses"]
        policy = self.cfg["images"].get(c["key"], {})
        snap = self.rundir / re.sub(r"\W+", "-", c["key"])
        job = {"name": name, "files": sorted({f for f, _ in uses}), "services": sorted({s for _, s in uses}),
               "stop": policy.get("stop") or sorted({s for _, s in uses}), "volumes": policy.get("volumes", []),
               "snap": str(snap), "new": c["new"]}
        snap.mkdir(parents=True, exist_ok=True)
        for n, f in enumerate(job["files"]):
            shutil.copy2(f, snap / ("compose.%d" % n))
        if job["volumes"] and not self.snapshot(job):
            self.log("%s: could not copy its data, so it was not updated" % name)
            self.compose(job["files"][0], "up", "-d", *job["stop"])
            return None
        self.log("%s: %s -> %s (%s)" % (name, c["old_tag"], c["tag"], c["why"]))
        self.save(inflight=job)          # from here on a crash or a power cut is undone by `resume`
        for f in job["files"]:
            text, n = self.pins.replace(Path(f).read_text(), c["old"], c["new"])
            tmp = Path(f + ".tmp")
            tmp.write_text(text)
            shutil.copymode(f, tmp)
            os.replace(tmp, f)
        why = self.start(job)
        if not why:
            self.record(c)
            self.save(inflight=None)
            return True
        self.log("%s: FAILED (%s); putting %s back" % (name, why, c["old_tag"]))
        self.undo()
        write_json(self.dir / "refused.json", sorted(self.refused() | {self.pins.split(c["new"])[2]}))
        return False

    def snapshot(self, job):
        if self.compose(job["files"][0], "stop", *job["stop"])[0]:
            return False
        for v in job["volumes"]:
            src = self.volume(v)
            if not src or self.host.run(["cp", "-a", src, "%s/%s" % (job["snap"], v)], 1800)[0]:
                return False
        return True

    def volume(self, v):
        rc, out = self.host.run(["docker", "volume", "inspect", "-f", "{{.Mountpoint}}", v], 60)
        out = out.strip()
        return out if rc == 0 and out.startswith("/") and len(out) > 10 else None

    def start(self, job):
        for f in job["files"]:
            rc, out = self.compose(f, "up", "-d")
            if rc:
                return "it did not start"
        return "; ".join(self.wait_good(self.cfg["image_wait_seconds"]))[:400]

    def undo(self):
        """Put the image in state.inflight back, with its data."""
        job = self.state["inflight"]
        for f in job["files"]:
            self.compose(f, "stop", *(job["stop"] if f == job["files"][0] else job["services"]))
        for v in job["volumes"]:
            dst, src = self.volume(v), "%s/%s" % (job["snap"], v)
            if not dst or not os.path.isdir(src) or self.host.run(
                    ["rsync", "-aHAX", "--delete", src + "/", dst + "/"], 1800)[0]:
                raise Stop("failed", "%s could not be put back: its data copy is in %s" % (job["name"], src))
        for n, f in enumerate(job["files"]):
            shutil.copy2("%s/compose.%d" % (job["snap"], n), f)
        why = self.start(job)
        if why:
            raise Stop("failed", "%s was put back but Walter is still not healthy: %s" % (job["name"], why))
        self.log("%s: the old version is back and every test passes" % job["name"])
        self.save(inflight=None)

    def record(self, c):
        """Remember the new pin for walter/deploy.sh until the repo has it (pins.py)."""
        path = self.dir / "overrides.json"
        have = self.pins.load_overrides(path)
        base = c["old"]
        keep = []
        for o in have:
            key, _, digest = self.pins.split(o["ref"])
            if key == c["key"] and digest == c["old"]:
                base = o["base"]
            elif key != c["key"]:
                keep.append(o)
        if c["why"] != "merged":
            keep.append({"base": base, "ref": c["new"]})
        write_json(path, {"overrides": keep})

    def update_images(self):
        install, waiting = self.candidates(load_module("update_check", self.cfg["update_check"]))
        done, back = [], []
        for c in install:
            busy = self.wait_idle(self.cfg["idle_wait_seconds"])
            if busy:
                raise Stop("deferred", "Walter came into use (%s) after %d image update(s)" % (busy, len(done)))
            r = self.update_image(c)
            if r is not None:
                (done if r else back).append({k: c[k] for k in ("key", "old", "old_tag", "new", "tag", "why")})
            self.save(installed=done, rolled_back=back)
        self.save(waiting=waiting)

    # ---- Ubuntu packages -------------------------------------------------------------------------------------
    def upgrade_list(self):
        """[(package, old version or None)] that apt would install. `upgrade` never removes a package."""
        rc, out = self.host.run(["apt-get", "-s", "--with-new-pkgs", "upgrade"], 300)
        if rc:
            raise Stop("failed", "apt could not plan the upgrade")
        found = []
        for line in out.splitlines():
            m = re.match(r"Inst (\S+)(?: \[([^\]]+)\])? \(", line)
            if m:
                found.append((m[1], m[2]))
        return found

    def save_packages(self, changes):
        """Keep the installed version of every package that will change. -> names that could not be saved"""
        debs = self.rundir / "debs"
        debs.mkdir(exist_ok=True)
        os.chmod(debs, 0o755)
        missing = []
        for pkg, old in changes:
            if not old:
                continue
            bare = pkg.split(":")[0]
            pattern = "%s_%s_*.deb" % (bare, old.replace(":", "%3a"))
            cached = glob.glob("/var/cache/apt/archives/" + glob.escape(pattern[:-5]) + "*.deb")
            if cached:
                shutil.copy2(cached[0], debs)
                continue
            self.host.run(["sh", "-c", 'cd "$1" && apt-get download -q "$2=$3"', "sh", str(debs), pkg, old], 300)
            if not list(debs.glob(glob.escape(pattern[:-5]) + "*.deb")):
                self.host.run(["sh", "-c", 'cd "$1" && dpkg-repack "$2"', "sh", str(debs), pkg], 300)
            if not list(debs.glob(bare + "_*.deb")):
                missing.append(pkg)
        return missing

    def driver(self):
        """(loaded, installed) NVIDIA module versions; installed is for the kernel that boots next."""
        try:
            loaded = re.search(r"Kernel Module\s+([\d.]+)", Path(self.cfg["nvidia_proc"]).read_text())
        except OSError:
            loaded = None
        rc, out = self.host.run(["sh", "-c", 'k=$(readlink -f /boot/vmlinuz); modinfo -k "${k#/boot/vmlinuz-}" '
                                 '-F version nvidia'], 60)
        return (loaded[1] if loaded else None), (out.strip() if rc == 0 else None)

    def update_packages(self):
        """-> True when a reboot is needed"""
        rc, out = self.host.run([*APT, "update", "-q"], 900)
        if rc:
            raise Stop("failed", "apt update failed, so no packages were upgraded")
        changes = self.upgrade_list()
        if changes:
            missing = self.save_packages(changes)
            gpu = [p for p in missing if "nvidia" in p]
            if gpu:
                raise Stop("failed", "could not save the old NVIDIA packages (%s), so none were upgraded" % " ".join(gpu))
            self.log("packages: upgrading %d (%d cannot be put back)" % (len(changes), len(missing)))
            self.save(packages=[p for p, _ in changes])
            rc, out = self.host.run([*APT, "--with-new-pkgs", "upgrade"], 3600,
                                    {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"})
            (self.rundir / "apt.log").write_text(out)
            audit = self.host.run(["dpkg", "--audit"], 60)[1].strip()
            if rc or audit or not self.driver()[1]:
                self.log("packages: the upgrade FAILED; putting the old packages back")
                self.downgrade()
                raise Stop("failed", "the package upgrade failed; see %s/apt.log" % self.rundir)
        loaded, installed = self.driver()
        return os.path.exists(self.cfg["reboot_required"]) or (installed is not None and loaded != installed)

    def downgrade(self):
        debs = sorted(str(p) for p in (self.rundir / "debs").glob("*.deb"))
        self.save(packages_back=True)
        if not debs:
            return
        env = {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"}
        self.host.run(["dpkg", "--configure", "-a"], 1800, env)
        rc, out = self.host.run([*APT, "--allow-downgrades", "install", *debs], 3600, env)
        (self.rundir / "apt-downgrade.log").write_text(out)
        if rc:
            raise Stop("failed", "the old packages could not be put back: see %s/apt-downgrade.log" % self.rundir)

    def reboot(self):
        busy = self.wait_idle(self.cfg["idle_wait_seconds"])
        if busy:
            raise Stop("failed", "the updates are installed but Walter was busy (%s), so it still needs a reboot" % busy)
        self.log("rebooting")
        self.save(phase="rebooted", boot=self.boot_id())
        rc, out = self.host.run(["systemctl", "reboot"], 60)
        if rc:
            raise Stop("failed", "the reboot could not be started")

    def boot_id(self):
        return Path(self.cfg["boot_id"]).read_text().strip()

    # ---- the run ---------------------------------------------------------------------------------------------
    def finish(self, result, message):
        self.save(phase="done", result=result, message=message, finished=iso(now()))
        self.log("%s: %s" % (result, message))

    def summary(self):
        s = self.state
        bits = ["%d container image(s) updated" % len(s.get("installed", [])),
                "%d package(s) upgraded" % len(s.get("packages", []))]
        if s.get("rolled_back"):
            bits.append("put back after a failed test: " + ", ".join(
                "%s %s" % (c["key"].rsplit("/", 1)[-1], c["tag"]) for c in s["rolled_back"]))
        return "; ".join(bits)

    def end(self):
        self.tidy()
        self.finish("rolled-back" if self.state.get("rolled_back") else "ok", self.summary())

    def tidy(self):
        """After a good run only the newest run's copies are kept, and images replaced by earlier runs go."""
        for p in (self.dir / "runs").glob("*/"):
            if p.name != self.state["run"]:
                shutil.rmtree(p)
        old = self.dir / "replaced.json"
        if old.exists():
            for ref in json.loads(old.read_text()):
                self.host.run(["docker", "image", "rm", ref], 120)       # refuses while a container uses it
        write_json(old, [c["key"] + "@" + c["old"] for c in self.state.get("installed", [])])

    def guarded(self, step):
        try:
            step()
        except Stop as e:
            self.finish(e.result, str(e))
        except Exception as e:      # noqa: BLE001  (a bug must end in an alert, with the image put back if one was open)
            msg = "%s: %s" % (type(e).__name__, e)
            if self.state.get("inflight"):
                try:
                    self.undo()
                except Exception as e2:     # noqa: BLE001
                    msg += "; and the image in progress could not be put back: %s" % e2
            self.finish("failed", msg)
        return 0

    def run(self):
        self.load()

        def steps():
            self.save(phase="checking")
            self.gate()
            self.save(phase="images")
            if not self.state["repair"]:
                self.update_images()
            self.save(phase="packages")
            if self.update_packages():
                self.reboot()
                return
            bad = self.wait_good(self.cfg["boot_wait_seconds"])
            if bad:
                raise Stop("failed", "after the updates: " + "; ".join(bad))
            self.end()
        return self.guarded(steps)

    def resume(self):
        """At every boot: finish a run that a reboot (or a power cut) interrupted."""
        self.load()
        if self.state.get("phase") in (None, "done"):
            return 0

        def steps():
            if self.state.get("inflight"):
                self.undo()
                raise Stop("failed", "Walter restarted during a container update; the old version was put back")
            if self.state["phase"] != "rebooted":
                raise Stop("failed", "Walter restarted in the middle of the window (step: %s)" % self.state["phase"])
            if self.state["boot"] == self.boot_id():
                return
            bad = self.wait_good(self.cfg["boot_wait_seconds"])
            if not bad and self.state.get("packages_back"):
                raise Stop("failed", "the new packages did not work (%s); the old ones are back and every test passes"
                           % self.state.get("boot_problem", "?"))
            if not bad:
                return self.end()
            self.log("after the reboot: " + "; ".join(bad))
            if self.state.get("packages_back") or not self.state.get("packages"):
                raise Stop("failed", "Walter is not healthy after the reboot: " + "; ".join(bad))
            self.save(boot_problem="; ".join(bad)[:300])
            self.log("putting the old packages back")
            self.downgrade()
            self.log("rebooting once more")
            self.save(boot=self.boot_id())
            self.host.run(["systemctl", "reboot"], 60)
        return self.guarded(steps)

    def submit(self, req):
        """Validate the hypervisor's request, store it, start the unit."""
        if self.load().get("phase") not in (None, "done"):
            raise ValueError("a window is already running")
        dt.datetime.fromisoformat(req["disk_copy"])
        approved = {}
        for ref in req.get("approved", []):
            key, tag, _ = self.pins.split(ref)
            if not tag:
                raise ValueError("an approved image needs a tag: %s" % ref)
            approved[key] = ref
        self.state = {"run": now().strftime("%Y%m%d-%H%M%S"), "phase": "starting", "started": iso(now()),
                      "request": {"disk_copy": req["disk_copy"], "approved": approved}}
        self.save()
        rc, out = self.host.run(["systemctl", "start", "--no-block", "spark-maintenance.service"], 60)
        if rc:
            self.finish("failed", "the service did not start")
        return rc


def main(argv):
    cmd = argv[0] if len(argv) == 1 else ""
    if cmd not in ("submit", "status", "plan", "check", "run", "resume"):
        print(__doc__)
        return 2
    cfg = json.loads(Path(CONFIG).read_text())
    m = Maintenance(cfg)
    if cmd == "status":
        print(json.dumps(m.load(), indent=1))
        return 0
    if os.geteuid() != 0:
        print("run it with sudo", file=sys.stderr)
        return 1
    m.dir.mkdir(parents=True, exist_ok=True)
    if cmd == "check":
        bad = m.problems()
        print("\n".join(bad) or "every test passes")
        return 1 if bad else 0
    if cmd == "plan":
        m.save = lambda **kw: None
        install, waiting = m.candidates(load_module("update_check", cfg["update_check"]))
        for title, items in (("would install", install), ("waits for a merge", waiting)):
            print(title + ":")
            for c in items:
                print("  %s %s -> %s (%s)" % (c["key"], c["old_tag"], c["tag"], c["why"]))
        return 0
    with open(m.dir / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another spark-maintenance is running", file=sys.stderr)
            return 1
        return m.submit(json.load(sys.stdin)) if cmd == "submit" else getattr(m, cmd)()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, KeyError) as e:
        sys.exit("spark-maintenance: %s" % e)
