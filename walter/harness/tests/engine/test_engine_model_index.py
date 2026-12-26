"""Section 10: the shipped model index, its validation, version 2 of the file and the upgrade of version 1."""

import copy
import re
import tomllib

import pytest

V1 = """
version = 1
worker_default = "coder"

[orchestrator]
default = "frontier/claude-fable-5-2"

[profiles.anthropic]
max_tokens = 16000
[profiles.llamacpp]
parallel_tool_calls = "false"
max_tokens = 8192
reasoning_headroom = 4096

[models."frontier/claude-fable-5-2"]
profile = "anthropic"
route = "frontier"
roles = ["single", "orchestrator", "worker"]
context_tokens = 1000000
[models."frontier/claude-haiku-5-5"]
profile = "anthropic"
route = "frontier"
roles = ["single", "worker"]
context_tokens = 1000000
[models.coder]
profile = "llamacpp"
route = "local"
roles = ["single", "worker"]
context_tokens = 131072
forced_reasoning = true
some_later_key = "version 1 ignored what it did not know"
[models."coder-fast"]
profile = "llamacpp"
route = "local"
roles = ["single", "worker"]
context_tokens = 131072

[tasks.research]
description = "Find sources."
model = "coder-fast"
fallback = "coder"
tools = ["web"]
[tasks.review]
description = "Review."
model = "frontier/claude-haiku-5-5"
tools = []
[tasks.code]
description = "Write code."
model = "coder"
tools = []
"""


@pytest.fixture
def mi():
    import web_harness.engine.model_index as module

    return module


@pytest.fixture
def data(kit):
    return tomllib.loads(kit.INDEX_FILE.read_text(encoding="utf-8"))


@pytest.fixture
def v1():
    return tomllib.loads(V1)


def problems(mi, data):
    with pytest.raises(mi.ModelIndexError) as caught:
        mi.parse(data)
    return caught.value.problems


def test_the_shipped_file_is_valid(mi, kit):
    index = mi.load(kit.INDEX_FILE)
    assert index.version == 2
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


def test_the_shipped_file_in_version_2(mi, kit):
    index = mi.load(kit.INDEX_FILE)
    tasks = index.tasks
    # the security chain names coder alone: no later change of worker_default can give it another model
    assert tasks["security"].models == ("coder",) and tasks["logs"].models == ("coder",)
    assert tasks["research"].models == ("coder-fast", "coder") and tasks["summarise"].models == ("coder-fast", "coder")
    assert [t.type for t in tasks.values() if t.spread] == ["research", "summarise"]
    assert tasks["research"].needs == {"tools"} and tasks["code"].needs == frozenset() and tasks["code"].steps is None
    coder, fast, fable = index.models["coder"], index.models["coder-fast"], index.models[kit.FABLE]
    assert (coder.slots, fast.slots, fable.slots) == (1, 1, 3)  # frontier: the default SLOTS_FRONTIER
    assert coder.capabilities == {"tools", "reasoning", "local"}
    assert fast.capabilities == {"tools", "local"}  # the profile's, and the derived one
    assert fable.capabilities == {"tools", "reasoning", "json", "long_context"}
    assert fast.intermittent and not coder.intermittent and fast.fallback == ("coder",) and coder.fallback == ()
    assert fast.first_byte_s is None and fable.fallback == ()
    # every chain that names coder-fast also names coder (9.10 "Game mode")
    assert all("coder" in t.models for t in tasks.values() if "coder-fast" in t.models)
    assert list(index.swarms) == ["review-panel", "draft-and-critique", "research-map", "incident-triage"]
    panel, refine, triage = index.swarms["review-panel"], index.swarms["draft-and-critique"], index.swarms["incident-triage"]
    assert (panel.pattern, panel.quorum, panel.rounds) == ("panel", "majority", None)
    assert panel.members == (mi.Member("reviewer", "review", 3, ("correctness", "security", "clarity")),)
    assert (refine.pattern, refine.rounds, [m.name for m in refine.members]) == ("refine", 2, ["author", "critic"])
    assert [(m.name, m.role, m.count, m.lens) for m in triage.members] == [
        ("collect", "logs", 1, ()), ("assess", "security", 1, ()), ("summary", "summarise", 1, ())]  # fmt: skip
    assert index.swarms["research-map"].pattern == "map"
    # the one standing warning: the team that reads the connected systems runs under a local root only
    assert len(index.warnings) == 1 and index.warnings[0].startswith("swarms.incident-triage: ")
    assert "local root" in index.warnings[0]
    assert mi.sensitive_members(index, triage) == ["collect", "assess"] and mi.sensitive_members(index, panel) == []
    assert mi.SENSITIVE_SELECTORS == ("mcp:traces", "mcp:external") and mi.OPEN_WORLD_SELECTORS == ("web", "mcp:onboarded")


def test_the_seven_frontier_routes_equal_the_gateway_templates(mi, kit):
    template = kit.HARNESS.parent / "gateway" / "litellm.yaml.tmpl"
    routes = re.findall(r"^\s*-\s*model_name:\s*(frontier/\S+)\s*$", template.read_text(encoding="utf-8"), re.M)
    index = mi.load(kit.INDEX_FILE)
    ours = [m for m, v in index.models.items() if v.route == "frontier"]
    assert len(routes) == 7 and sorted(ours) == sorted(routes)
    assert all(m.startswith("frontier/") for m in ours)
    assert sorted(m for m, v in index.models.items() if v.route == "local") == ["coder", "coder-fast"]


def test_a_task_that_mixes_the_selector_groups_is_rejected(mi, data):
    del data["swarms"]  # the teams have rules of their own about what a role may hold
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
    (lambda d: d["tasks"]["code"].update(models=["ghost"]), "tasks.code.models: 'ghost' is not in models"),
    (lambda d: d["tasks"]["code"].update(models=["coder", "ghost"]), "tasks.code.models: 'ghost' is not in models"),
    (lambda d: d["tasks"]["code"].update(models=[]), "tasks.code: models must be a non-empty list of model ids"),
    (lambda d: d["tasks"]["code"].pop("models"), "tasks.code: models must be a non-empty list of model ids"),
    (lambda d: d["tasks"]["code"].update(models=["coder", "coder"]), "tasks.code.models: a model is named twice"),
    (lambda d: d["models"]["coder-fast"].update(roles=["single"]),
     "tasks.research.models: 'coder-fast' lacks the role worker"),
    (lambda d: d["orchestrator"].update(default="coder"), "orchestrator.default: 'coder' lacks the role orchestrator"),
    (lambda d: d["orchestrator"].update(candidates=["frontier/gpt-6-luna"]),
     "orchestrator.candidates: 'frontier/gpt-6-luna' lacks the role orchestrator"),
    (lambda d: d["orchestrator"].update(candidates=["ghost"]), "orchestrator.candidates: 'ghost' is not in models"),
    (lambda d: d.update(worker_default="frontier/claude-haiku-5-5"),
     "worker_default: 'frontier/claude-haiku-5-5' is not a local model"),
    (lambda d: d.update(worker_default="ghost"), "worker_default: 'ghost' is not in models"),
    (lambda d: d.update(version=3), "this harness reads model index versions 1 and 2"),
    (lambda d: d.update(version="2"), "version must be 1 or 2"),
    (lambda d: d.pop("version"), "version must be 1 or 2"),
    (lambda d: d["profiles"]["llamacpp"].update(parallel_tool_calls="maybe"),
     "profiles.llamacpp: parallel_tool_calls must be one of omit, true, false"),
    (lambda d: d["models"]["coder"].update(context_tokens=0), "models.coder: context_tokens must be a positive integer"),
    # --- the keys of version 2 ---
    (lambda d: d["models"]["coder"].update(slots=0), "models.coder: slots must be 1 to 16"),
    (lambda d: d["models"]["coder"].update(slots=17), "models.coder: slots must be 1 to 16"),
    (lambda d: d["models"]["coder"].update(slots=True), "models.coder: slots must be 1 to 16"),
    (lambda d: d["models"]["coder"].update(intermittent="yes"), "models.coder: intermittent must be true or false"),
    (lambda d: d["models"]["coder"].update(first_byte_s=4), "models.coder: first_byte_s must be 5 to 300"),
    (lambda d: d["models"]["coder"].update(first_byte_s=301), "models.coder: first_byte_s must be 5 to 300"),
    (lambda d: d["models"]["coder"].update(capabilities=["tools", "telepathy"]),
     "models.coder: unknown capability 'telepathy'"),
    (lambda d: d["models"]["coder"].update(capabilities=["tools", "local"]),
     "models.coder: the capability 'local' is derived and may not be written"),
    (lambda d: d["profiles"]["llamacpp"].update(capabilities=["long_context"]),
     "profiles.llamacpp: the capability 'long_context' is derived and may not be written"),
    (lambda d: d["models"]["coder"].update(capabilities="tools"), "models.coder: capabilities must be a list of strings"),
    (lambda d: d["models"]["coder"].update(fallback="coder-fast"), "models.coder: fallback must be a list of model ids"),
    (lambda d: d["models"]["coder"].update(fallback=["ghost"]), "models.coder.fallback: 'ghost' is not in models"),
    (lambda d: d["models"]["coder"].update(fallback=["coder"]), "models.coder.fallback: a model cannot fall back to itself"),
    (lambda d: d["models"]["coder-fast"].update(fallback=["coder", "coder"]),
     "models.coder-fast.fallback: a model is named twice"),
    (lambda d: d["tasks"]["code"].update(needs=["telepathy"]), "tasks.code: unknown capability 'telepathy' in needs"),
    (lambda d: d["tasks"]["code"].update(needs="tools"), "tasks.code: needs must be a list of capabilities"),
    (lambda d: d["tasks"]["code"].update(spread="yes"), "tasks.code: spread must be true or false"),
    (lambda d: d["tasks"]["code"].update(steps=1), "tasks.code: steps must be 2 to 30"),
    (lambda d: d["tasks"]["code"].update(steps=31), "tasks.code: steps must be 2 to 30"),
    (lambda d: d["tasks"]["code"].update(model="coder"),
     "tasks.code: 'model' is a version 1 key; name the chain in models"),
    (lambda d: d["tasks"]["code"].update(fallback="coder"),
     "tasks.code: 'fallback' is a version 1 key; name the chain in models"),
    (lambda d: d.update(swarms=[]), "swarms: must be a table of teams"),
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


# --- version 1 ------------------------------------------------------------------------------------------
def test_a_version_1_file_loads_and_is_upgraded(mi, v1):
    index = mi.parse(v1)
    assert index.version == 1 and index.data is v1  # the admin view shows the file as it is
    assert index.swarms == {} and index.warnings == ()
    assert index.tasks["research"].models == ("coder-fast", "coder")
    assert (index.tasks["research"].model, index.tasks["research"].fallback) == ("coder-fast", "coder")
    assert index.tasks["research"].spread is False and index.tasks["research"].needs == frozenset()
    coder, fable = index.models["coder"], index.models[FABLE := "frontier/claude-fable-5-2"]
    # every model gets ["tools"], and the breaker and the scheduler get their defaults
    assert coder.capabilities == {"tools", "local"} and fable.capabilities == {"tools", "long_context"}
    assert (coder.slots, fable.slots) == (1, 3) and not coder.intermittent and coder.fallback == ()
    assert coder.first_byte_s is None and FABLE in index.models


def test_an_upgraded_version_1_file_keeps_worker_default_at_the_end_of_every_chain(mi, v1):
    index = mi.parse(v1)
    assert index.tasks["review"].models == ("frontier/claude-haiku-5-5", "coder")
    assert index.tasks["code"].models == ("coder",)  # without duplicates
    assert all(task.models[-1] == index.worker_default for task in index.tasks.values())
    upgraded = mi.upgrade_v1(v1)
    assert upgraded["version"] == 2 and v1["version"] == 1  # the file's data is not changed
    assert upgraded["tasks"]["research"] == {"description": "Find sources.", "tools": ["web"],
                                             "models": ["coder-fast", "coder"]}  # fmt: skip
    assert "model" in v1["tasks"]["research"]
    v1["worker_default"] = "coder-fast"
    assert mi.parse(v1).tasks["code"].models == ("coder", "coder-fast")


def test_a_version_1_file_reports_against_the_keys_it_has(mi, v1):
    for change, expected in [
        (lambda d: d["tasks"]["code"].update(model="ghost"), "tasks.code.model: 'ghost' is not in models"),
        (lambda d: d["tasks"]["code"].update(fallback="ghost"), "tasks.code.fallback: 'ghost' is not in models"),
        (lambda d: d["tasks"]["code"].pop("model"), "tasks.code.model: None is not in models"),
        (lambda d: d["models"]["coder-fast"].update(roles=["single"]),
         "tasks.research.model: 'coder-fast' lacks the role worker"),
        (lambda d: d.update(worker_default="ghost"), "worker_default: 'ghost' is not in models"),
    ]:  # fmt: skip
        broken = copy.deepcopy(v1)
        change(broken)
        assert expected in problems(mi, broken), expected


def test_an_unknown_key_is_a_problem_in_version_2_and_x_is_not(mi, data, v1):
    for where, table in [("the file", data), ("orchestrator", data["orchestrator"]),
                         ("profiles.llamacpp", data["profiles"]["llamacpp"]), ("models.coder", data["models"]["coder"]),
                         ("tasks.code", data["tasks"]["code"])]:  # fmt: skip
        broken = copy.deepcopy(data)
        target = broken
        for part in ([] if where == "the file" else where.split(".")):
            target = target[part]
        target["fallbck"] = "coder"
        assert problems(mi, broken) == [f"{where}: unknown key 'fallbck'"]
        target.pop("fallbck")
        target["x-note"] = {"anything": [1, 2]}
        mi.parse(broken)
        assert table is not None
    data["swarms"]["review-panel"]["x-owner"] = "alice"
    data["swarms"]["review-panel"]["members"][0]["x-note"] = "fine"
    mi.parse(data)
    data["swarms"]["review-panel"]["members"][0]["model"] = "coder"  # a member never names a model
    assert problems(mi, data) == ["swarms.review-panel: member 1: unknown key 'model'"]
    # version 1 ignored a key it did not know, and still does
    v1["tasks"]["code"]["fallbck"] = "coder"
    v1["surprise"] = True
    mi.parse(v1)


# --- chains ---------------------------------------------------------------------------------------------
def test_local_task_with_frontier_fallback_is_rejected(mi, data, v1):
    data["tasks"]["code"]["models"] = ["coder", "frontier/claude-haiku-5-5"]
    assert problems(mi, data) == [
        "tasks.code.models: the frontier model 'frontier/claude-haiku-5-5' follows the local model 'coder'"]  # fmt: skip
    data["tasks"]["code"]["models"] = ["frontier/claude-haiku-5-5", "coder", "coder-fast"]  # frontier first is fine
    mi.parse(data)
    data["tasks"]["code"]["models"] = ["frontier/claude-haiku-5-5", "coder", "frontier/gpt-6-luna"]
    assert "follows the local model 'coder'" in problems(mi, data)[0]
    # the same file in version 1 syntax: a chain that starts local is local throughout there as well
    v1["tasks"]["code"]["fallback"] = "frontier/claude-haiku-5-5"
    assert problems(mi, v1) == [
        "tasks.code.fallback: the frontier model 'frontier/claude-haiku-5-5' follows the local model 'coder'"]  # fmt: skip


def test_root_fallback_to_another_provider_is_rejected(mi, data):
    models = data["models"]
    models["frontier/claude-fable-5-2"]["fallback"] = ["frontier/gpt-6.3-astra"]
    assert problems(mi, data) == [
        "models.frontier/claude-fable-5-2.fallback: 'frontier/gpt-6.3-astra' is another provider's model "
        "(openai, not anthropic)"]  # fmt: skip
    # the same provider is fine, and so is a local model after it (the data then stays on the deck)
    models["frontier/claude-fable-5-2"]["fallback"] = ["frontier/claude-opus-5-6"]
    assert mi.parse(data).models["frontier/claude-fable-5-2"].fallback == ("frontier/claude-opus-5-6",)
    models["frontier/claude-haiku-5-5"]["fallback"] = ["coder", "coder-fast"]
    mi.parse(data)
    # never a frontier model after a local one, and never a frontier fallback of a local model
    models["frontier/claude-haiku-5-5"]["fallback"] = ["coder", "frontier/claude-opus-5-6"]
    found = problems(mi, data)
    assert ("models.frontier/claude-haiku-5-5.fallback: the frontier model 'frontier/claude-opus-5-6' follows the "
            "local model 'coder'") in found  # fmt: skip
    models["frontier/claude-haiku-5-5"]["fallback"] = []
    models["coder"]["fallback"] = ["frontier/claude-haiku-5-5"]
    found = problems(mi, data)
    assert "models.coder.fallback: 'frontier/claude-haiku-5-5' is another provider's model (anthropic, not llamacpp)" in found
    assert "models.coder.fallback: the frontier model 'frontier/claude-haiku-5-5' follows the local model 'coder'" in found


def test_a_fallback_that_lacks_a_role_of_its_model_is_rejected(mi, data):
    # fable serves single, orchestrator and worker; haiku is no orchestrator, coder neither
    data["models"]["frontier/claude-fable-5-2"]["fallback"] = ["frontier/claude-haiku-5-5"]
    assert problems(mi, data) == [
        "models.frontier/claude-fable-5-2.fallback: 'frontier/claude-haiku-5-5' lacks the role orchestrator of "
        "'frontier/claude-fable-5-2'"]  # fmt: skip
    data["models"]["frontier/claude-fable-5-2"]["fallback"] = ["coder"]
    assert "lacks the role orchestrator" in problems(mi, data)[0]
    data["models"]["coder"]["roles"] = ["single", "orchestrator", "worker"]
    mi.parse(data)


def test_needs_that_nobody_satisfies(mi, data):
    data["tasks"]["code"]["needs"] = ["vision"]
    assert problems(mi, data) == ["tasks.code: no model of the chain has every capability it needs (vision)"]
    data["tasks"]["code"]["needs"] = ["tools", "x-fast"]
    assert "x-fast" in problems(mi, data)[0]
    data["models"]["coder"]["capabilities"] = ["tools", "x-fast"]
    assert mi.parse(data).tasks["code"].needs == {"tools", "x-fast"}
    # one model of the chain is enough (the others are skipped at run time), and a derived capability counts
    data["tasks"]["research"]["needs"] = ["tools", "x-fast"]
    data["tasks"]["summarise"]["needs"] = ["local"]
    mi.parse(data)
    data["tasks"]["code"]["needs"] = ["long_context"]
    assert "long_context" in problems(mi, data)[0]


def test_warnings_are_not_fatal(mi, data):
    del data["models"]["coder"]["slots"]
    data["tasks"]["code"]["spread"] = True
    data["tasks"]["logs"]["models"] = ["frontier/claude-haiku-5-5", "coder"]
    index = mi.parse(data)
    assert index.models["coder"].slots == 1
    assert set(index.warnings) == {
        "models.coder: a local model without an explicit slots (taken as 1)",
        "tasks.code: spread is set and the chain names one model",
        "tasks.logs: reads sensitive sources and its chain holds a frontier model, which the taint rules will skip",
        "swarms.incident-triage: it reads sensitive sources (collect, assess), so the team can only run under a "
        "local root"}  # fmt: skip


# --- teams ----------------------------------------------------------------------------------------------
def team(pattern="panel", members=None, **more):
    if members is None:
        members = [{"name": "reviewer", "role": "review", "count": 2}]
    return {"description": "A team.", "pattern": pattern, "members": members, **more}


def test_check_swarm_on_a_users_team(mi, kit):
    index = mi.load(kit.INDEX_FILE)
    swarm, found = mi.check_swarm(index, "night-review", team(quorum="unanimous"))
    assert found == [] and swarm == mi.Swarm("night-review", "A team.", "panel", (mi.Member("reviewer", "review", 2, ()),),
                                              None, "unanimous")  # fmt: skip
    swarm, found = mi.check_swarm(index, "loop", team("refine", [{"name": "author", "role": "code"},
                                                                 {"name": "critic", "role": "review"}], rounds=4))  # fmt: skip
    assert found == [] and swarm.rounds == 4 and swarm.quorum is None
    swarm, found = mi.check_swarm(index, "solo", {"pattern": "fanout", "members": [{"name": "a", "role": "code"}]})
    assert found == [] and swarm.description == "" and swarm.members[0].count == 1
    # the function only needs the task types
    assert mi.check_swarm(index, "x", "not a table") == (None, ["must be a table"])


def test_a_team_name_with_a_dot_is_rejected(mi, kit, data):
    index = mi.load(kit.INDEX_FILE)
    for name in ("my.night-review", "Night", "9lives", "a" * 25, "", "with space", None):
        swarm, found = mi.check_swarm(index, name, team())
        assert swarm is None and found == [
            "the name must be a lower-case letter followed by at most 23 lower-case letters, digits or hyphens"], name
    assert mi.check_swarm(index, "a" * 24, team())[1] == []
    # so a team of the index can never equal a user's my.<name>
    data["swarms"]["my.panel"] = team()
    assert problems(mi, data)[0].startswith("swarms.my.panel: the name must be")


@pytest.mark.parametrize("table, expected", [
    (team("vote"), "pattern must be one of fanout, map, panel, refine, pipeline"),
    (team(members=[]), "members must be a non-empty list"),
    (team(members="reviewer"), "members must be a non-empty list"),
    (team(members=["reviewer"]), "member 1: must be a table"),
    (team(members=[{"name": "reviewer", "role": "judge", "count": 2}]),
     "member 1: role must be one of the task types (research, logs, code, review, summarise, security)"),
    (team(members=[{"name": "Reviewer", "role": "review", "count": 2}]),
     "member 1: the name must be a lower-case letter followed by at most 23 lower-case letters, digits or hyphens"),
    (team(members=[{"name": "a", "role": "review"}, {"name": "a", "role": "code"}]), "member 2: the name 'a' is used twice"),
    (team(members=[{"name": "a", "role": "review", "count": 0}]), "member 1: count must be 1 to 6"),
    (team(members=[{"name": "a", "role": "review", "count": 7}]), "member 1: count must be 1 to 6"),
    (team(members=[{"name": "a", "role": "review", "count": 4}, {"name": "b", "role": "code", "count": 3}]),
     "the team has 7 instances, more than 6"),
    (team(members=[{"name": "a", "role": "review", "count": 2, "lens": ["one"]}]),
     "member 1: lens must hold no entry or one per instance (2)"),
    (team(members=[{"name": "a", "role": "review", "count": 2, "lens": ["one", 2]}]), "member 1: lens must be a list of strings"),
    (team(members=[{"name": "a", "role": "review", "count": 2, "lens": ["one", "x" * 81]}]),
     "member 1: a lens is longer than 80 characters"),
    (team(description="x" * 201), "description is longer than 200 characters"),
    (team(description=7), "description must be a string"),
    (team(members=[{"name": "a", "role": "review"}]), "panel needs at least two instances"),
    (team("refine", [{"name": "a", "role": "code"}]), "refine needs exactly two members with count = 1 (the author, then the critic)"),
    (team("refine", [{"name": "a", "role": "code"}, {"name": "b", "role": "review", "count": 2}]),
     "refine needs exactly two members with count = 1 (the author, then the critic)"),
    (team("refine", [{"name": "a", "role": "code"}, {"name": "b", "role": "review"}, {"name": "c", "role": "review"}]),
     "refine needs exactly two members with count = 1 (the author, then the critic)"),
    (team("map", [{"name": "a", "role": "code"}, {"name": "b", "role": "review"}]), "map needs exactly one member"),
    (team("pipeline", [{"name": "a", "role": "code"}]), "pipeline needs 2 to 6 members with count = 1"),
    (team("pipeline", [{"name": "a", "role": "code"}, {"name": "b", "role": "review", "count": 2}]),
     "pipeline needs 2 to 6 members with count = 1"),
    (team("pipeline", [{"name": f"s{i}", "role": "code"} for i in range(7)]), "the team has 7 instances, more than 6"),
    (team(rounds=2), "rounds is only for the pattern refine"),
    (team("refine", [{"name": "a", "role": "code"}, {"name": "b", "role": "review"}], rounds=0), "rounds must be 1 to 4"),
    (team("refine", [{"name": "a", "role": "code"}, {"name": "b", "role": "review"}], rounds=5), "rounds must be 1 to 4"),
    (team("refine", [{"name": "a", "role": "code"}, {"name": "b", "role": "review"}], quorum="any"),
     "quorum is only for the pattern panel"),
    (team(quorum="most"), "quorum must be one of majority, unanimous, any"),
    (team(model="coder"), "the team: unknown key 'model'"),
    (team(members=[{"name": "a", "role": "review", "count": 2, "model": "coder"}]), "member 1: unknown key 'model'"),
])  # fmt: skip
def test_every_swarm_rule(mi, kit, table, expected):
    swarm, found = mi.check_swarm(mi.load(kit.INDEX_FILE), "team", table)
    assert swarm is None and expected in found, found


def test_the_shapes_a_pattern_allows(mi, kit):
    index = mi.load(kit.INDEX_FILE)
    fine = [team("fanout", [{"name": "a", "role": "code", "count": 3}, {"name": "b", "role": "research"}]),
            team("map", [{"name": "a", "role": "research"}]),
            team("panel", [{"name": "a", "role": "review"}, {"name": "b", "role": "security"}]),
            team("pipeline", [{"name": f"s{i}", "role": "code"} for i in range(6)]),
            team("panel", [{"name": "a", "role": "review", "count": 6, "lens": ["x" * 80] * 6}])]  # fmt: skip
    for table in fine:
        assert mi.check_swarm(index, "team", table)[1] == [], table


def test_sensitive_stage_may_not_feed_an_open_world_stage(mi, kit, data):
    index = mi.load(kit.INDEX_FILE)
    stage = lambda name, role: {"name": name, "role": role}  # noqa: E731
    said = "collect (logs) reads sensitive sources and would hand its report to look (research), which has open-world tools"
    # directly
    assert mi.check_swarm(index, "t", team("pipeline", [stage("collect", "logs"), stage("look", "research")]))[1] == [said]
    # and through later stages
    found = mi.check_swarm(index, "t", team("pipeline", [stage("collect", "logs"), stage("sum", "summarise"),
                                                         stage("look", "research")]))[1]  # fmt: skip
    assert found == [said]
    # the other direction is fine: what the web said may be judged against the logs
    assert mi.check_swarm(index, "t", team("pipeline", [stage("look", "research"), stage("collect", "logs")]))[1] == []
    # refine hands reports both ways, so either order is rejected
    for members in ([stage("author", "research"), stage("critic", "security")],
                    [stage("author", "security"), stage("critic", "research")]):  # fmt: skip
        found = mi.check_swarm(index, "t", team("refine", members))[1]
        assert len(found) == 1 and "reads sensitive sources and would hand its report to" in found[0]
    # patterns without a handoff may mix: each member reports to the root only
    assert mi.check_swarm(index, "t", team("fanout", [stage("collect", "logs"), stage("look", "research")]))[1] == []
    # the shipped pipeline (logs -> security -> summarise) is the tested example of the rule holding
    assert "incident-triage" in index.swarms
    # and it is rejected at load, like a task that mixes the groups
    data["swarms"]["incident-triage"]["members"][2]["role"] = "research"
    found = problems(mi, data)
    assert found == [
        "swarms.incident-triage: collect (logs) reads sensitive sources and would hand its report to summary "
        "(research), which has open-world tools",
        "swarms.incident-triage: assess (security) reads sensitive sources and would hand its report to summary "
        "(research), which has open-world tools"]  # fmt: skip
