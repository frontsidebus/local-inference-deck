"""walter/traces: index configs, the Quickwit config and compose file, and apply.sh.

Offline: templates are rendered with scripts/render.sh and site.env.example (traces turned on with a fake
example host); apply.sh runs against a fake Quickwit REST API on 127.0.0.1. Run:
    python3 -m pytest walter/traces/tests -q -p no:cacheprovider
"""
import http.server
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
TRACES = REPO / "walter" / "traces"
EXAMPLE = REPO / "site.env.example"
RENDER = REPO / "scripts" / "render.sh"
INDEXES = sorted((TRACES / "indexes").glob("*.yaml"))
FIELD_TYPES = {"text", "i64", "u64", "f64", "bool", "datetime", "json", "ip", "bytes"}


def example_value(key):
    return re.search(rf"^{key}=([^\s#]*)", EXAMPLE.read_text(), re.M).group(1).strip('"')


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("traces")
    env = tmp / "site.env"
    env.write_text(re.sub(r"^SPARK_TRACES_HOST=.*$", 'SPARK_TRACES_HOST="traces.example.com"', EXAMPLE.read_text(),
                          flags=re.M))
    out = {}
    for name in ("compose.yaml", "quickwit.yaml"):
        r = subprocess.run(["bash", str(RENDER), "-e", str(env), str(TRACES / f"{name}.tmpl"), str(tmp / name)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        out[name] = yaml.safe_load((tmp / name).read_text())
        out[name + ":text"] = (tmp / name).read_text()
    return out


# --- indexes ------------------------------------------------------------------------------------

def test_the_two_indexes_exist():
    assert [p.stem for p in INDEXES] == ["spark-agent-events", "spark-llm-calls"]


@pytest.mark.parametrize("path", INDEXES, ids=lambda p: p.stem)
def test_index_config_is_valid(path):
    cfg = yaml.safe_load(path.read_text())
    assert str(cfg["version"]) == "0.7" and cfg["index_id"] == path.stem
    assert re.search(rf"^index_id: {re.escape(path.stem)}$", path.read_text(), re.M)   # apply.sh greps this line
    dm = cfg["doc_mapping"]
    assert dm["mode"] == "dynamic"                     # an undeclared field is kept, not a rejected document
    names = [f["name"] for f in dm["field_mappings"]]
    assert len(names) == len(set(names)), "duplicate field"
    by = {f["name"]: f for f in dm["field_mappings"]}
    for f in dm["field_mappings"]:
        assert re.fullmatch(r"(array<)?(\w+)>?", f["type"]).group(2) in FIELD_TYPES, f
        assert re.fullmatch(r"[a-z][a-z0-9_]*", f["name"]), f
    ts = by[dm["timestamp_field"]]
    assert ts["type"] == "datetime" and ts["fast"] is True and "rfc3339" in ts["input_formats"]
    for name in cfg["search_settings"]["default_search_fields"]:
        assert by[name]["type"] == "text" and by[name].get("tokenizer", "default") != "raw", name
    for name in dm.get("tag_fields", []):
        assert name in by


@pytest.mark.parametrize("path", INDEXES, ids=lambda p: p.stem)
def test_retention_default_is_90_days_in_the_form_deploy_rewrites(path):
    cfg = yaml.safe_load(path.read_text())
    assert cfg["retention"] == {"period": "90 days", "schedule": "daily"}
    assert len(re.findall(r"^  period: 90 days$", path.read_text(), re.M)) == 1    # walter/deploy.sh seds this line
    assert "TRACES_RETENTION_DAYS" in path.read_text()


def test_llm_calls_mapping_supports_the_documented_queries():
    by = {f["name"]: f for f in yaml.safe_load((TRACES / "indexes/spark-llm-calls.yaml").read_text())
          ["doc_mapping"]["field_mappings"]}
    for name in ("model_requested", "model_group", "model_served", "key_alias", "key_kind", "status", "route_class"):
        assert by[name]["tokenizer"] == "raw" and by[name]["fast"] is True, name       # exact match + aggregations
    for name in ("prompt_tokens", "completion_tokens", "total_tokens", "cost_usd", "duration_ms"):
        assert by[name]["type"] in ("i64", "u64", "f64") and by[name]["fast"] is True, name
    assert by["frontier_fallback"]["type"] == "bool"
    for name in ("request_text", "response_text"):
        assert by[name]["type"] == "text" and by[name].get("tokenizer", "default") == "default"
        assert by[name].get("stored", True) is True
    for name in ("request_json", "response_json"):                                   # kept, not indexed
        assert by[name].get("indexed") is False and by[name].get("stored", True) is True


def test_readme_names_only_fields_that_exist():
    by_index = {p.stem: {f["name"] for f in yaml.safe_load(p.read_text())["doc_mapping"]["field_mappings"]}
                for p in INDEXES}
    readme = (TRACES / "README.md").read_text()
    table = readme.split("### Fields of `spark-llm-calls`")[1].split("\n## ")[0]
    first = set()
    for row in re.findall(r"^\| (`[^|]+) \|", table, re.M):          # the field column
        first |= set(re.findall(r"`([a-z_]+)`", row))
    assert first and first <= by_index["spark-llm-calls"], sorted(first - by_index["spark-llm-calls"])
    named = set(re.findall(r"`([a-z_]+)`", table))                   # ... and fields named in a description
    assert by_index["spark-llm-calls"] - named <= {"cache_hit"}, "a field is missing from the README table"
    queries = readme.split("## Searching")[1].split("## Retention")[0]
    used = set(re.findall(r"\b([a-z_]+):", " ".join(re.findall(r"^[a-z_]+:.*$", queries, re.M))))
    assert used and used <= by_index["spark-llm-calls"] | by_index["spark-agent-events"], used


# --- Quickwit config and compose -------------------------------------------------------------------

def test_quickwit_config(rendered):
    q, wg = rendered["quickwit.yaml"], example_value("BACKEND_WG_IP")
    assert q["listen_address"] == wg and q["advertise_address"] == wg and q["rest"]["listen_port"] == 7280
    assert q["metastore_uri"].startswith("file:///quickwit/qwdata/")
    assert q["default_index_root_uri"].startswith("file:///quickwit/qwdata/")       # local files only
    assert "s3://" not in rendered["quickwit.yaml:text"]
    assert q["indexer"]["enable_otlp_endpoint"] is False and q["jaeger"]["enable_endpoint"] is False
    assert "${" not in rendered["quickwit.yaml:text"]


def test_compose_is_pinned_hardened_and_bound_to_the_tunnel_address(rendered):
    c, wg = rendered["compose.yaml"], example_value("BACKEND_WG_IP")
    assert set(c["services"]) == {"quickwit", "console"}     # the console: walter/tests/test_deploy.py
    svc = c["services"]["quickwit"]
    # the console reads the store through Quickwit's search API only: the data directory is not mounted into it
    assert not any("traces" in v.split(":")[0] and "secrets" not in v for v in c["services"]["console"]["volumes"])
    assert re.fullmatch(r"quickwit/quickwit:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", svc["image"])
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert svc["user"] == "10002:10002" and "privileged" not in svc
    assert svc["network_mode"] == "host" and "ports" not in svc
    env = svc["environment"]
    assert env["QW_LISTEN_ADDRESS"] == wg              # the image default is 0.0.0.0 and it wins over the yaml
    assert env["QW_DISABLE_TELEMETRY"] == "1"
    assert svc["mem_limit"] == "4g" and svc["pids_limit"] == 512 and svc["cpus"] == 2
    assert svc["restart"] == "unless-stopped" and svc["logging"]["options"]["max-size"]
    assert "healthcheck" in svc and f"/dev/tcp/{wg}/7280" in " ".join(svc["healthcheck"]["test"])
    assert "${" not in rendered["compose.yaml:text"]


def test_data_dir_is_on_the_models_disk_and_outside_the_backups(rendered):
    models = example_value("MODELS_DIR")
    vols = rendered["compose.yaml"]["services"]["quickwit"]["volumes"]
    assert f"{models}/traces:/quickwit/qwdata" in vols
    assert "./quickwit.yaml:/quickwit/config/quickwit.yaml:ro" in vols and len(vols) == 2
    # spark-backup tars /srv/* and the offsite job copies ${MODELS_DIR}/backups: the trace data is in neither
    backup = "\n".join(p.read_text() for p in (REPO / "walter/backup").glob("*.tmpl"))
    assert "traces" not in backup
    assert not f"{models}/traces".startswith((f"{models}/backups", "/srv"))
    deploy = (REPO / "walter/deploy.sh").read_text()
    assert 'mkdir_p "$MODELS_DIR/traces" 0700 "$TRACES_UID" "$TRACES_UID"' in deploy and "TRACES_UID=10002" in deploy


# --- apply.sh against a fake Quickwit -----------------------------------------------------------------

class FakeQuickwit:
    def __init__(self, ready=True, refuse_put=False):
        self.indexes, self.calls, self.ready, self.refuse_put = {}, [], ready, refuse_put
        fq = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self, code, body=b"{}"):
                self.send_response(code)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                fq.calls.append((self.command, self.path))
                if self.path == "/health/readyz":
                    return self._answer(200 if fq.ready else 503, b"true")
                m = re.fullmatch(r"/api/v1/indexes(?:/([\w-]+))?", self.path)
                if not m:
                    return self._answer(404)
                if self.command == "POST" and not m.group(1):
                    assert self.headers["content-type"] == "application/yaml"
                    cfg = yaml.safe_load(body)
                    fq.indexes[cfg["index_id"]] = cfg
                    return self._answer(200)
                if self.command == "GET":
                    return self._answer(200 if m.group(1) in fq.indexes else 404)
                if self.command == "PUT":
                    if fq.refuse_put:
                        return self._answer(400, b'{"message": "cannot change the timestamp field"}')
                    fq.indexes[m.group(1)] = yaml.safe_load(body)
                    return self._answer(200)
                return self._answer(405)
            do_GET = do_POST = do_PUT = do_DELETE = _handle

            def log_message(self, *a):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def quickwit():
    q = FakeQuickwit()
    yield q
    q.close()


def configs(tmp_path):
    d = tmp_path / "cfg" / "indexes"
    d.mkdir(parents=True)
    for p in INDEXES:
        (d / p.name).write_text(p.read_text())
    return tmp_path / "cfg"


def apply(cfg, state, url, *extra):
    r = subprocess.run(["bash", str(TRACES / "apply.sh"), "--configs", str(cfg), "--state", str(state), "--url", url,
                        "--wait", "2", *extra], capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def test_apply_creates_then_is_idempotent(tmp_path, quickwit):
    cfg, state = configs(tmp_path), tmp_path / "state"
    rc, out, err = apply(cfg, state, quickwit.url)
    assert rc == 0, err
    assert "created index spark-llm-calls" in out and "created index spark-agent-events" in out
    assert "restart-needed" not in out and set(quickwit.indexes) == {"spark-llm-calls", "spark-agent-events"}
    writes = [c for c in quickwit.calls if c[0] != "GET"]
    rc, out, err = apply(cfg, state, quickwit.url)
    assert rc == 0 and out.count("unchanged") == 2 and "restart-needed" not in out
    assert [c for c in quickwit.calls if c[0] != "GET"] == writes        # the second run wrote nothing


def test_apply_updates_a_changed_index_and_asks_for_a_restart(tmp_path, quickwit):
    cfg, state = configs(tmp_path), tmp_path / "state"
    apply(cfg, state, quickwit.url)
    f = cfg / "indexes/spark-llm-calls.yaml"
    f.write_text(f.read_text().replace("period: 90 days", "period: 30 days"))
    rc, out, err = apply(cfg, state, quickwit.url)
    assert rc == 0, err
    assert "updated index spark-llm-calls" in out and "index spark-agent-events unchanged" in out
    assert out.rstrip().splitlines()[-1] == "restart-needed"            # walter/deploy.sh looks for this
    assert quickwit.indexes["spark-llm-calls"]["retention"]["period"] == "30 days"
    assert ("PUT", "/api/v1/indexes/spark-llm-calls") in quickwit.calls
    rc, out, _ = apply(cfg, state, quickwit.url)
    assert rc == 0 and "restart-needed" not in out


def test_apply_never_deletes(tmp_path, quickwit):
    cfg, state = configs(tmp_path), tmp_path / "state"
    apply(cfg, state, quickwit.url)
    (cfg / "indexes/spark-agent-events.yaml").unlink()                  # a config that went away
    rc, out, _ = apply(cfg, state, quickwit.url)
    assert rc == 0 and "spark-agent-events" in quickwit.indexes
    assert not [c for c in quickwit.calls if c[0] == "DELETE"]
    assert "DELETE" not in (TRACES / "apply.sh").read_text()


def test_apply_reports_a_refused_update_and_retries_next_time(tmp_path):
    q = FakeQuickwit(refuse_put=True)
    try:
        cfg, state = configs(tmp_path), tmp_path / "state"
        q.refuse_put = False
        apply(cfg, state, q.url)
        q.refuse_put = True
        f = cfg / "indexes/spark-llm-calls.yaml"
        f.write_text(f.read_text() + "\n# changed\n")
        rc, out, err = apply(cfg, state, q.url)
        assert rc == 3 and "refused the update (HTTP 400)" in err and "restart-needed" not in out
        q.refuse_put = False
        rc, out, _ = apply(cfg, state, q.url)                           # not marked as applied: tried again
        assert rc == 0 and "updated index spark-llm-calls" in out
    finally:
        q.close()


def test_apply_fails_cleanly_when_quickwit_is_not_ready(tmp_path):
    q = FakeQuickwit(ready=False)
    try:
        rc, out, err = apply(configs(tmp_path), tmp_path / "state", q.url)
        assert rc == 3 and "not ready" in err and not q.indexes
    finally:
        q.close()
    rc, out, err = apply(tmp_path / "cfg", tmp_path / "state", "http://127.0.0.1:1")
    assert rc == 3 and "not ready" in err


def test_apply_rejects_a_misnamed_config_and_bad_usage(tmp_path, quickwit):
    cfg = configs(tmp_path)
    (cfg / "indexes/other.yaml").write_text((cfg / "indexes/spark-llm-calls.yaml").read_text())
    rc, out, err = apply(cfg, tmp_path / "state", quickwit.url)
    assert rc == 3 and "index_id does not match the file name" in err and "other" not in quickwit.indexes
    r = subprocess.run(["bash", str(TRACES / "apply.sh"), "--nope"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 2
    r = subprocess.run(["bash", str(TRACES / "apply.sh")], capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "usage" in r.stderr
