"""Section 10: the shipped model index and its validation."""

import copy
import re
import tomllib

import pytest


@pytest.fixture
def mi():
    import web_harness.engine.model_index as module

    return module


@pytest.fixture
def data(kit):
    return tomllib.loads(kit.INDEX_FILE.read_text(encoding="utf-8"))


def problems(mi, data):
    with pytest.raises(mi.ModelIndexError) as caught:
        mi.parse(data)
    return caught.value.problems


def test_the_shipped_file_is_valid(mi, kit):
    index = mi.load(kit.INDEX_FILE)
    assert index.worker_default == "coder" and index.orchestrator_default == kit.FABLE
    assert list(index.tasks) == ["research", "logs", "code", "review", "summarise", "security"]
    assert index.tasks["research"].model == "coder-fast" and index.tasks["research"].fallback == "coder"
    assert index.tasks["security"].model == "coder" and index.tasks["logs"].fallback is None
    assert all(task.prompt and task.description for task in index.tasks.values())
    coder, fast, fable = index.models["coder"], index.models["coder-fast"], index.models[kit.FABLE]
    assert coder.max_tokens == 8192 + 4096 and fast.max_tokens == 8192 and fable.max_tokens == 16000
    assert coder.parallel_tool_calls == "false" and fable.parallel_tool_calls == "omit"
    assert fable.frontier and not coder.frontier and "vision" not in index.models
    assert set(index.orchestrator_candidates) <= {m for m, v in index.models.items() if "orchestrator" in v.roles}


def test_the_seven_frontier_routes_equal_the_gateway_templates(mi, kit):
    template = kit.HARNESS.parent / "gateway" / "litellm.yaml.tmpl"
    routes = re.findall(r"^\s*-\s*model_name:\s*(frontier/\S+)\s*$", template.read_text(encoding="utf-8"), re.M)
    index = mi.load(kit.INDEX_FILE)
    ours = [m for m, v in index.models.items() if v.route == "frontier"]
    assert len(routes) == 7 and sorted(ours) == sorted(routes)
    assert all(m.startswith("frontier/") for m in ours)
    assert sorted(m for m, v in index.models.items() if v.route == "local") == ["coder", "coder-fast"]


def test_a_task_that_mixes_the_selector_groups_is_rejected(mi, data):
    data["tasks"]["research"]["tools"] = ["web", "mcp:traces"]
    found = problems(mi, data)
    assert len(found) == 1 and found[0].startswith("tasks.research: mixes open-world selectors (web)")
    for pair in (["mcp:onboarded", "mcp:external"], ["web", "mcp:telemetry", "mcp:external"]):
        broken = copy.deepcopy(data)
        broken["tasks"]["research"]["tools"] = pair
        assert "mixes" in problems(mi, broken)[0]
    for fine in (["web", "mcp:onboarded", "mcp:telemetry"], ["mcp:telemetry", "mcp:traces", "mcp:external"], []):
        good = copy.deepcopy(data)
        good["tasks"]["research"]["tools"] = fine
        mi.parse(good)


@pytest.mark.parametrize("change, expected", [
    (lambda d: d["models"]["coder"].update(profile="nope"), "models.coder: unknown profile 'nope'"),
    (lambda d: d["models"]["coder"].update(roles=["single", "boss"]), "models.coder: unknown role 'boss'"),
    (lambda d: d["models"]["coder"].update(route="cloud"), "models.coder: route must be one of frontier, local"),
    (lambda d: d["tasks"]["code"].update(tools=["shell"]), "tasks.code: unknown selector 'shell'"),
    (lambda d: d["tasks"]["code"].update(model="ghost"), "tasks.code.model: 'ghost' is not in models"),
    (lambda d: d["tasks"]["code"].update(fallback="ghost"), "tasks.code.fallback: 'ghost' is not in models"),
    (lambda d: d["models"]["coder-fast"].update(roles=["single"]), "tasks.research.model: 'coder-fast' lacks the role worker"),
    (lambda d: d["orchestrator"].update(default="coder"), "orchestrator.default: 'coder' lacks the role orchestrator"),
    (lambda d: d["orchestrator"].update(candidates=["frontier/gpt-6-luna"]),
     "orchestrator.candidates: 'frontier/gpt-6-luna' lacks the role orchestrator"),
    (lambda d: d["orchestrator"].update(candidates=["ghost"]), "orchestrator.candidates: 'ghost' is not in models"),
    (lambda d: d.update(worker_default="frontier/claude-haiku-5-5"),
     "worker_default: 'frontier/claude-haiku-5-5' is not a local model"),
    (lambda d: d.update(worker_default="ghost"), "worker_default: 'ghost' is not in models"),
    (lambda d: d.update(version=2), "version must be 1"),
    (lambda d: d["profiles"]["llamacpp"].update(parallel_tool_calls="maybe"),
     "profiles.llamacpp: parallel_tool_calls must be one of omit, true, false"),
    (lambda d: d["models"]["coder"].update(context_tokens=0), "models.coder: context_tokens must be a positive integer"),
])  # fmt: skip
def test_validation(mi, data, change, expected):
    change(data)
    assert expected in problems(mi, data)


def test_every_problem_is_listed_at_once(mi, data):
    data["models"]["coder"]["profile"] = "nope"
    data["tasks"]["code"]["tools"] = ["shell"]
    data["version"] = 3
    assert len(problems(mi, data)) == 3


def test_an_unreadable_or_broken_file(mi, tmp_path):
    with pytest.raises(mi.ModelIndexError):
        mi.load(tmp_path / "missing.toml")
    broken = tmp_path / "broken.toml"
    broken.write_text("version = [", encoding="utf-8")
    with pytest.raises(mi.ModelIndexError) as caught:
        mi.load(broken)
    assert "not valid TOML" in caught.value.problems[0]
    empty = tmp_path / "empty.toml"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(mi.ModelIndexError) as caught:
        mi.load(empty)
    assert len(caught.value.problems) >= 5


def test_build_engine_stops_the_app_on_an_invalid_index(kit, tmp_path):
    from web_harness.engine import build_engine

    bad = tmp_path / "model-index.toml"
    bad.write_text(kit.INDEX_FILE.read_text(encoding="utf-8").replace('tools = ["web", "mcp:onboarded"]',
                                                                       'tools = ["web", "mcp:traces"]'), encoding="utf-8")  # fmt: skip
    with pytest.raises(SystemExit) as caught:
        build_engine(litellm_url=kit.GATEWAY_URL, litellm_key=kit.GATEWAY_KEY, fallback_model="coder",
                     model_index_file=bad, user_salt="s", toolbox=kit.FakeToolbox(), settings=kit.Settings())  # fmt: skip
    assert "tasks.research: mixes" in str(caught.value)
