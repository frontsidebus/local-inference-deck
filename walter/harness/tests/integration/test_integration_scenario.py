"""Every tier-A step of ARCHITECTURE.md section 18 (A3), in-process: `demo/scenario.py` against the real
app, engine, toolbox and MCP servers, with the demo's fakes for the gateway and the upstream systems."""

import pytest


@pytest.mark.parametrize("number", range(1, 31))
def test_integration_step_passes(demo_run, number):
    result = demo_run["results"][number]
    assert result["status"] == "PASS", f"step {number} ({result['title']}): {result['detail']}"


def test_integration_ran_every_step_once(demo_run, demo_module):
    scenario = demo_module("scenario")
    assert sorted(demo_run["results"]) == [n for n, *_ in scenario.STEPS] == list(range(1, 31))


def test_integration_app_built_the_real_engine_and_toolbox(demo_run):
    assert demo_run["built"] == {"engine": "NativeEngine", "toolbox": "Toolbox"}


def test_integration_waits_were_made_on_the_clock_not_the_wall(demo_run):
    # the rate limit of six turns a minute and the 30 s retry of a failed server were waited out by moving
    # the clock: the run saw minutes pass, the test did not
    assert demo_run["clock_moved"] > 60
    assert demo_run["seconds"] < 60


def test_integration_version_2_steps_waited_out_the_breaker_and_the_probe_hold_on_the_clock(demo_run):
    # three cool-downs of 30 s, the five minutes of the probe hold, a gateway restart of 20 s
    assert demo_run["clock_moved"] > 300 + 3 * 30 + 20
    assert demo_run["restarts"] == 1, "step 17 restarts the app once, on the same state directory"


def test_integration_a_model_that_is_off_gets_at_most_two_requests_each_time(demo_run):
    """Section 9.10 end to end: whatever way coder-fast is off, a run finds out with one or two requests and
    everybody after it with none. Over the whole scenario the model went off four times."""
    requests = demo_run["gateway_requests"]
    # a request for coder-fast that got no answer is one whose run then asked coder for the same step
    asked: dict[tuple[str, str], list[str]] = {}
    for request in requests:
        agent = request["user_agent"]
        run, step = agent.split("run=")[1].split(";")[0], agent.split("step=")[1].split(";")[0]
        asked.setdefault((run, step), []).append(request["model"])
    moved = [models for models in asked.values() if "coder-fast" in models and models[-1] == "coder"]
    assert len(moved) == 4
    assert all(1 <= models.count("coder-fast") <= 2 and models.count("coder") == 1 for models in moved), moved
    assert sorted(models.count("coder-fast") for models in moved) == [1, 1, 1, 2], "only the 429 way needs a second request"


def test_integration_every_request_carries_its_turn_s_trace(demo_run):
    by_turn: dict[str, set] = {}
    for request in demo_run["gateway_requests"]:
        agent = request["user_agent"]
        trace = agent.split("trace=")[1].split(";")[0].rstrip(")")
        run = agent.split("run=r_")[1].split(";")[0]
        assert request["traceparent"] == f"00-{trace}-{run}-01"
        by_turn.setdefault(agent.split("turn=")[1].split(";")[0], set()).add(trace)
    assert len(by_turn) > 40 and all(len(traces) == 1 for traces in by_turn.values())
    assert len({next(iter(traces)) for traces in by_turn.values()}) == len(by_turn)


def test_integration_gateway_saw_only_the_pseudonym_and_never_a_forbidden_field(demo_run):
    requests = demo_run["gateway_requests"]
    assert len(requests) >= 100
    users = {r["user"] for r in requests}
    assert len(users) == 2 and all(u.startswith("wh-") and len(u) == 15 for u in users)
    forbidden = {"temperature", "top_p", "top_k", "tool_choice", "fallbacks", "reasoning_effort", "thinking"}
    for request in requests:
        assert not forbidden & set(request["fields"]), request["fields"]
        assert request["user_agent"].startswith("spark-web-harness/")
        text = str(request["messages"])
        assert "alice" not in request["user"] and "bob" not in request["user"]
        assert "demo-token" not in text and "edge" not in request["user"]


def test_integration_local_calls_send_parallel_tool_calls_false_only_with_tools(demo_run):
    for request in demo_run["gateway_requests"]:
        local = not request["model"].startswith("frontier/")
        assert ("parallel_tool_calls" in request["fields"]) == (local and bool(request["tools"])), request["fields"]


def test_integration_tool_list_of_a_run_never_changes(demo_run):
    by_run: dict[str, list] = {}
    for request in demo_run["gateway_requests"]:
        run = request["user_agent"].split("run=")[1].split(";")[0]
        by_run.setdefault(run, []).append(request["tools"])
    assert any(len(lists) > 1 for lists in by_run.values())
    for run, lists in by_run.items():
        assert all(tools == lists[0] for tools in lists), run


def test_integration_secret_files_are_private(demo_run):
    tmp = demo_run["tmp"]
    for path in [tmp / "state" / "harness.db", tmp / "state" / "user-salt", tmp / "state" / "tools" / "registry.json",
                 *(tmp / "secrets").iterdir()]:  # fmt: skip
        assert path.stat().st_mode & 0o777 == 0o600, path.name
    registry = (tmp / "state" / "tools" / "registry.json").read_text(encoding="utf-8")
    assert "demo-token" not in registry and "handbook" in registry
    assert (tmp / "secrets" / "mcp-handbook.header").read_text(encoding="utf-8").strip() == "Bearer demo-token"
    # the two files the version 2 steps wrote: the external connection's token and the scrape token
    for name in ("mcp-ext-sectel.token", "metrics.token"):
        assert (tmp / "run-secrets" / name).stat().st_mode & 0o777 == 0o600, name
    assert len((tmp / "run-secrets" / "metrics.token").read_text(encoding="utf-8").strip()) >= 32
