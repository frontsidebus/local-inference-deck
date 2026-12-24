"""The Turn that the page's `reduce.js` builds from a turn's event stream equals the Turn that
`GET /conversations/{cid}` returns for it, in every field but `started` and `ended` (section 7.4)."""

import shutil

import pytest


@pytest.mark.parametrize("name", ["single_plain", "single", "orchestrator"])
def test_integration_reducer_equals_the_stored_turn(demo_run, reducer_diff, name):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    capture = demo_run["captures"].get(name)
    assert capture is not None, f"the scenario captured no {name} turn"
    assert capture["turn"]["status"] == "completed" and capture["events"][-1]["type"] == "turn.completed"
    status, output = reducer_diff(name, capture)
    assert status == 0, output


def test_integration_captures_cover_tools_and_nesting(demo_run):
    single = demo_run["captures"]["single"]["turn"]
    assert [item["kind"] for item in single["runs"][0]["items"]] == ["message", "tool", "message"]
    orchestrator = demo_run["captures"]["orchestrator"]["turn"]
    assert [run["role"] for run in orchestrator["runs"]] == ["root", "worker", "worker"]
    children = {item["child_run_id"] for item in orchestrator["runs"][0]["items"] if item["kind"] == "tool"}
    assert children == {run["id"] for run in orchestrator["runs"][1:]}
