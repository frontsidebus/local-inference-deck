"""The opt-in frontier routes (FRONTIER_GATEWAY): paid provider models behind the `orchestrator` key.

Covers the rendered litellm.yaml and compose.yaml (off: byte for byte what the templates give without the
frontier blocks; on: the routes, their explicit prices, the provider key file for LiteLLM only) and
provision-keys.py (the orchestrator class is the only one with a frontier route; its budget is sent at creation
and kept in sync). Nothing leaves the process: LiteLLM is a fake `api`.

Run: python3 -m pytest walter/gateway/tests -q -p no:cacheprovider
"""
import re
import subprocess

import pytest
import yaml

from test_provision_keys import KEY, REPO, WALTER, fake_litellm, key_obj, litellm_key_allows, load, render

GATEWAY = WALTER / "gateway"
ROUTES = ["frontier/claude-fable-5-2", "frontier/claude-opus-5-6", "frontier/claude-haiku-5-5",
          "frontier/gpt-6.3-astra", "frontier/gpt-6-luna", "frontier/gemini-4-carbon", "frontier/gemini-helium"]
PROVIDER_KEYS = {"anthropic": "os.environ/ANTHROPIC_API_KEY", "openai": "os.environ/OPENAI_API_KEY",
                 "gemini": "os.environ/GEMINI_API_KEY"}
FRONTIER_BLOCK = re.compile(r"^[^\n]*@@if FRONTIER_GATEWAY@@[^\n]*\n.*?^[^\n]*@@endif@@[^\n]*\n", re.S | re.M)


def site_env(tmp_path, **overrides):
    text = (REPO / "site.env.example").read_text()
    for k, v in overrides.items():
        text, n = re.subn(rf"^{k}=.*$", f'{k}="{v}"', text, flags=re.M)
        assert n, k
    env = tmp_path / "site.env"
    env.write_text(text)
    return env


def render_text(tmp_path, src, **overrides):
    """Render one template file (src: a path or template text) with the example site and the overrides."""
    if not hasattr(src, "read_text"):
        p = tmp_path / "in" / "t.yaml.tmpl"
        p.parent.mkdir(exist_ok=True)
        p.write_text(src)
        src = p
    out = tmp_path / "out.yaml"
    r = subprocess.run(["bash", str(REPO / "scripts" / "render.sh"), "-e", str(site_env(tmp_path, **overrides)),
                        str(src), str(out)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return out.read_text()


# --- rendering -------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["litellm.yaml.tmpl", "compose.yaml.tmpl"])
def test_switch_off_renders_as_if_the_frontier_block_were_not_there(tmp_path, name):
    """Off (the example site), the output is byte for byte the render of the template with its frontier block cut
    out by this test, so adding the block changed nothing for a site that does not turn it on."""
    tmpl = (GATEWAY / name).read_text()
    without, n = FRONTIER_BLOCK.subn("", tmpl)
    assert n == 1 and "FRONTIER" not in without and "frontier" not in without
    off = render_text(tmp_path, GATEWAY / name)
    assert off == render_text(tmp_path, without)
    assert "frontier" not in off.lower() and "ANTHROPIC" not in off and "env_file" not in off
    assert off != render_text(tmp_path, GATEWAY / name, FRONTIER_GATEWAY="1")


def test_switch_on_renders_the_routes(tmp_path):
    off = yaml.safe_load(render_text(tmp_path, GATEWAY / "litellm.yaml.tmpl"))
    on = yaml.safe_load(render_text(tmp_path, GATEWAY / "litellm.yaml.tmpl", FRONTIER_GATEWAY="1"))
    names = [m["model_name"] for m in on["model_list"]]
    assert [n for n in names if n.startswith("frontier/")] == ROUTES
    assert [n for n in names if not n.startswith("frontier/")] == [m["model_name"] for m in off["model_list"]]
    assert {k: v for k, v in on.items() if k != "model_list"} == {k: v for k, v in off.items() if k != "model_list"}
    routes = {m["model_name"]: m for m in on["model_list"]}
    # the safety net is unchanged: a plain Claude name is still local coder, and no wildcard reaches a paid route
    assert routes["claude-*"] == next(m for m in off["model_list"] if m["model_name"] == "claude-*")
    assert routes["claude-*"]["litellm_params"]["model"] == "openai/coder"
    for name in ROUTES:
        p = routes[name]["litellm_params"]
        provider, model = p["model"].split("/", 1)
        assert model == name[len("frontier/"):] and p["api_key"] == PROVIDER_KEYS[provider], name
        assert "api_base" not in p and p["timeout"] == p["stream_timeout"] == routes["coder"]["litellm_params"]["timeout"]
        # Opus 5.6 and Haiku 5.5 refuse temperature: every Anthropic entry drops the sampling parameters
        assert p.get("additional_drop_params") == (["temperature", "top_p", "top_k"] if provider == "anthropic" else None)
        assert "supported_endpoints" not in routes[name]["model_info"], name
        assert not litellm_key_allows(name, ["local/*", "claude-*"]), name


def test_every_frontier_route_has_explicit_nonzero_prices(tmp_path):
    """LITELLM_LOCAL_MODEL_COST_MAP is on and the bundled table does not know these models: a route without its
    own prices would count as free, and the orchestrator key's budget would never bite."""
    compose = render_text(tmp_path, GATEWAY / "compose.yaml.tmpl", FRONTIER_GATEWAY="1")
    assert 'LITELLM_LOCAL_MODEL_COST_MAP: "True"' in compose
    on = yaml.safe_load(render_text(tmp_path, GATEWAY / "litellm.yaml.tmpl", FRONTIER_GATEWAY="1"))
    seen = 0
    for m in on["model_list"]:
        info = m.get("model_info", {})
        if not m["model_name"].startswith("frontier/"):
            assert not info.get("input_cost_per_token") and not info.get("output_cost_per_token"), m["model_name"]
            continue
        seen += 1
        name = m["model_name"]
        for k in ("input_cost_per_token", "output_cost_per_token", "cache_read_input_token_cost"):
            assert isinstance(info[k], float) and 0 < info[k] < 1e-3, (name, k, info[k])   # a float, not a YAML string
        assert info["cache_read_input_token_cost"] < info["input_cost_per_token"] < info["output_cost_per_token"], name
        if m["litellm_params"]["model"].startswith("anthropic/"):   # cache writes are billed above the input price
            assert info["cache_creation_input_token_cost"] == pytest.approx(1.25 * info["input_cost_per_token"]), name
        assert info["mode"] == "chat" and info["supports_function_calling"] and info["supports_vision"], name
        assert info["max_tokens"] == info["max_output_tokens"] > 0 and info["max_input_tokens"] > 0, name
        # tiered prices are written as the flat HIGHER tier: no *_above_* key whose support is unverified
        assert not [k for k in info if "_above_" in k], name
    assert seen == len(ROUTES)
    prices = {m["model_name"]: m["model_info"] for m in on["model_list"]}
    per_m = lambda n, k: round(prices[n][k] * 1e6, 6)   # noqa: E731
    assert [per_m("frontier/claude-fable-5-2", k) for k in ("input_cost_per_token", "output_cost_per_token")] == [8, 40]
    assert [per_m("frontier/claude-haiku-5-5", k) for k in ("input_cost_per_token", "output_cost_per_token")] == [0.5, 2.5]
    assert [per_m("frontier/gpt-6.3-astra", k) for k in ("input_cost_per_token", "output_cost_per_token")] == [16, 60]
    assert [per_m("frontier/gpt-6-luna", k) for k in ("input_cost_per_token", "output_cost_per_token")] == [0.2, 0.75]
    assert [per_m("frontier/gemini-helium", k) for k in ("input_cost_per_token", "output_cost_per_token")] == [1.5, 7.5]


def test_only_litellm_gets_the_provider_key_file(tmp_path):
    on = yaml.safe_load(render_text(tmp_path, GATEWAY / "compose.yaml.tmpl", FRONTIER_GATEWAY="1"))
    off = yaml.safe_load(render_text(tmp_path, GATEWAY / "compose.yaml.tmpl"))
    assert on["services"]["litellm"].pop("env_file") == ["./frontier.env"]
    assert on == off                                   # nothing else differs: db gets nothing
    assert [s for s, v in off["services"].items() if "env_file" in v] == []
    text = (GATEWAY / "compose.yaml.tmpl").read_text()   # the keys come from the file, never from .env interpolation
    assert not re.search(r"\$\{(ANTHROPIC|OPENAI|GEMINI)_API_KEY", text)
    for other in sorted(WALTER.glob("*/compose.yaml.tmpl")):
        if other.parent.name != "gateway":
            assert "frontier.env" not in other.read_text() and "ANTHROPIC_API_KEY" not in other.read_text(), other


# --- the orchestrator key ----------------------------------------------------------------

@pytest.fixture
def on(tmp_path):
    return load(render(tmp_path, FRONTIER_GATEWAY="1"), tmp_path)


@pytest.fixture
def off(tmp_path):
    d = tmp_path / "off"
    d.mkdir()
    return load(render(d), tmp_path)


def test_routes_in_provision_keys_are_the_ones_in_litellm_yaml(on, off):
    ll = yaml.safe_load((GATEWAY / "litellm.yaml.tmpl").read_text())
    assert on.FRONTIER_ROUTES == [m["model_name"] for m in ll["model_list"]
                                  if m["model_name"].startswith("frontier/")] == ROUTES
    assert off.FRONTIER_ROUTES == [] and off.FRONTIER_GATEWAY is False and on.FRONTIER_GATEWAY is True
    assert not [m for m in on.FRONTIER_ROUTES if "*" in m]     # exact names: /v1/models lists no key wildcard


def test_only_the_orchestrator_class_holds_a_frontier_route(tmp_path, on, off):
    every = load(render(tmp_path, FRONTIER_GATEWAY="1", HOST_INFERENCE="1", LAB_WEBUI="1", LAB_SANDBOX="1",
                        LAB_KEY_ALIASES="alice", HARNESS_KEYS="claude-code codex hermes opencode open-webui digest"),
                 tmp_path)
    for mod in (on, every):
        assert set(mod.KEY_CLASSES) == {"agent", "open-webui", "digest", "user", "open-webui-lab", "lab-sandbox",
                                        "orchestrator"}
        for cls, models in mod.KEY_CLASSES.items():
            reach = [r for r in ROUTES if litellm_key_allows(r, models)]
            assert reach == (ROUTES if cls == "orchestrator" else []), cls
            assert not [m for m in models if "frontier" in m] or cls == "orchestrator", cls
        assert mod.KEY_CLASSES["orchestrator"] == ROUTES + mod.KEY_CLASSES["agent"]
        for name, kind in mod.managed_names():
            models, lab = mod.desired(name, kind)
            reach = [r for r in ROUTES if litellm_key_allows(r, models)]
            assert reach == (ROUTES if name == "orchestrator" else []), name
            assert (mod.desired_budget(name, kind) is not None) is (name == "orchestrator"), name
        assert mod.desired("orchestrator", "harness")[1] is False            # never a lab key
        assert mod.desired("orchestrator", "user")[0] == mod.KEY_CLASSES["user"]   # only the reserved harness alias
    for cls, models in off.KEY_CLASSES.items():
        assert not [m for m in models if "frontier" in m], cls
    assert off.KEY_CLASSES["orchestrator"] == off.KEY_CLASSES["agent"]


def test_the_key_exists_only_while_the_switch_is_on(tmp_path, on, off):
    assert on.creatable("orchestrator") and not off.creatable("orchestrator")
    assert ("orchestrator", "harness") in on.managed_names() and ("orchestrator", "harness") in off.managed_names()
    dup = load(render(tmp_path, FRONTIER_GATEWAY="1", HARNESS_KEYS="hermes orchestrator"), tmp_path)
    assert [n for n, _ in dup.managed_names()].count("orchestrator") == 1
    assert dup.desired("orchestrator", "harness")[0][:len(ROUTES)] == ROUTES
    listed_but_off = load(render(tmp_path, HARNESS_KEYS="hermes orchestrator"), tmp_path)
    assert not listed_but_off.creatable("orchestrator")       # HARNESS_KEYS alone never makes the paid key
    reserved = load(render(tmp_path, SPARK_USERS="alice orchestrator"), tmp_path)
    with pytest.raises(SystemExit):
        reserved.check_lab_aliases()


def test_budget_is_sent_on_create_and_the_secret_goes_to_the_key_dir(tmp_path, capsys):
    mod = load(render(tmp_path, FRONTIER_GATEWAY="1", FRONTIER_MONTHLY_USD="75"), tmp_path)
    gw = tmp_path / "srv" / "gateway"
    gw.mkdir(parents=True)
    (gw / ".env").write_text("LITELLM_MASTER_KEY=sk-master-for-the-test\n")
    made, calls = {}, []

    def api(method, path, master, body=None):
        calls.append((method, path, body))
        if path.startswith("/key/list"):
            alias = re.search(r"key_alias=([^&]+)", path)
            return {"keys": [k for k in made.values() if not alias or k["key_alias"] == alias[1]], "total_pages": 1}
        if path == "/key/generate":
            made[body["key_alias"]] = dict(key_obj(body["key_alias"], body["models"], KEY + body["key_alias"],
                                                   body["metadata"]),
                                           max_budget=body.get("max_budget"), budget_duration=body.get("budget_duration"))
            return {"key": KEY + body["key_alias"]}
        raise AssertionError(path)
    mod.api, mod.wait_healthy = api, lambda timeout=300: True
    mod.main()
    gen = {c[2]["key_alias"]: c[2] for c in calls if c[1] == "/key/generate"}
    orch = gen["orchestrator"]
    assert orch["max_budget"] == 75.0 and orch["budget_duration"] == "30d"
    assert orch["models"] == mod.KEY_CLASSES["orchestrator"] and orch["metadata"]["lab"] is False
    assert orch["rpm_limit"] == 60 and orch["max_parallel_requests"] == 4
    for alias, body in gen.items():
        if alias != "orchestrator":
            assert "max_budget" not in body and "budget_duration" not in body, alias
            assert not [m for m in body["models"] if "frontier" in m], alias
    key_file = gw / "keys" / "orchestrator.key"                 # where the operator picks it up: root 0600
    assert key_file.read_text() == KEY + "orchestrator\n" and key_file.stat().st_mode & 0o777 == 0o600
    assert not [c for c in calls if c[1] == "/key/update"]     # created with its budget: nothing left to sync
    err = capsys.readouterr().err
    assert "orchestrator key: FRONTIER_GATEWAY is ON (paid frontier/ routes; budget $75 / 30d)" in err
    assert KEY not in err and "sk-master" not in err


def test_budget_is_kept_in_sync_on_update(tmp_path, on, capsys):
    full = on.KEY_CLASSES["orchestrator"]
    assert on.monthly_budget() == 50.0                           # the example default
    live = dict(key_obj("orchestrator", full, metadata={"kind": "harness", "lab": False}),
                max_budget=50.0, budget_duration="30d")
    assert on.plan_update("orchestrator", "harness", live) is None
    assert on.plan_update("orchestrator", "harness", dict(live, max_budget=50)) is None   # 50 == 50.0
    # FRONTIER_MONTHLY_USD changed in site.env: the next run sends the new budget, and only that
    raised = load(render(tmp_path, FRONTIER_GATEWAY="1", FRONTIER_MONTHLY_USD="120.5"), tmp_path)
    assert raised.plan_update("orchestrator", "harness", live) == {"max_budget": 120.5, "budget_duration": "30d"}
    # a key without a budget, with another reset period, or with a stale allow-list
    for cur in (dict(live, max_budget=None), dict(live, budget_duration=None), dict(live, budget_duration="1d")):
        assert on.plan_update("orchestrator", "harness", cur) == {"max_budget": 50.0, "budget_duration": "30d"}
    assert on.plan_update("orchestrator", "harness", dict(live, models=["coder"])) == {"models": full}
    kd = tmp_path / "srv" / "gateway" / "keys"
    kd.mkdir(parents=True)
    (kd / "orchestrator.key").write_text(KEY + "\n")
    calls = []
    fake_litellm(on, [dict(live, max_budget=None, budget_duration=None, models=[])], calls)
    on.sync_models([("orchestrator", "harness")], "master")
    (update,) = [c[2] for c in calls if c[1] == "/key/update"]
    assert update == {"models": full, "max_budget": 50.0, "budget_duration": "30d", "key": KEY}
    err = capsys.readouterr().err
    assert "budget none -> $50 / 30d" in err and KEY not in err
    # no other key's budget is ever touched, whatever it holds
    for name, kind in on.managed_names():
        if name != "orchestrator":
            cur = {"models": on.desired(name, kind)[0], "metadata": {"lab": on.desired(name, kind)[1]},
                   "max_budget": 3.0, "budget_duration": "1d"}
            body = on.plan_update(name, kind, cur) or {}
            assert "max_budget" not in body and "budget_duration" not in body, name


def test_a_foreign_key_under_the_orchestrator_alias_gets_no_frontier_route(on, off, capsys):
    """No keys/orchestrator.key on this host: whoever made a key under the reserved alias gets nothing paid.
    Taking the routes off (switch off) still reaches it."""
    calls = []
    fake_litellm(on, [key_obj("orchestrator", ["coder"], KEY, {"kind": "harness"})], calls)
    on.sync_models([("orchestrator", "harness")], "master")
    assert not [c for c in calls if c[1] == "/key/update"]
    err = capsys.readouterr().err
    assert "WARN    orchestrator" in err and "NOT given the frontier routes" in err and KEY not in err
    stray = key_obj("orchestrator", ROUTES + ["coder"], KEY, {"kind": "harness", "lab": False})
    fake_litellm(off, [stray], calls)
    off.sync_models([("orchestrator", "harness")], "master")
    (update,) = [c[2] for c in calls if c[1] == "/key/update"]
    assert update == {"models": off.KEY_CLASSES["agent"], "key": stray["token"]}


def test_switching_off_takes_the_routes_off_the_key_and_leaves_its_budget(off):
    live = dict(key_obj("orchestrator", ROUTES + off.KEY_CLASSES["agent"], metadata={"kind": "harness", "lab": False}),
                max_budget=50.0, budget_duration="30d")
    assert off.plan_update("orchestrator", "harness", live) == {"models": off.KEY_CLASSES["agent"]}
    assert off.desired_budget("orchestrator", "harness") is None


@pytest.mark.parametrize("bad", ["0", "-5", "lots", "nan", "inf"])
def test_a_budget_that_is_not_a_positive_number_stops_the_run(tmp_path, bad):
    mod = load(render(tmp_path, FRONTIER_GATEWAY="1", FRONTIER_MONTHLY_USD=bad), tmp_path, dry=True)
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert "FRONTIER_MONTHLY_USD" in str(e.value)


def test_dry_run_announces_the_key_and_its_budget(tmp_path, capsys):
    mod = load(render(tmp_path, FRONTIER_GATEWAY="1"), tmp_path, dry=True)
    mod.main()
    err = capsys.readouterr().err
    assert "would create harness key orchestrator" in err and "budget $50 / 30d" in err
    assert "frontier/claude-fable-5-2" in err
    d = tmp_path / "off"
    d.mkdir()
    quiet = load(render(d), d, dry=True)
    quiet.main()
    err = capsys.readouterr().err
    assert "orchestrator key: FRONTIER_GATEWAY is off" in err
    assert "would create harness key orchestrator" not in err and "frontier/" not in err
