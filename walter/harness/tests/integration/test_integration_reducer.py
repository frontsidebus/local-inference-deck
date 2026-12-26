"""The Turn that the page's `reduce.js` builds from a turn's event stream equals the Turn that
`GET /conversations/{cid}` returns for it, in every field but `started` and `ended` (section 7.4); and the
graph that `graph.js` builds from the live stream equals the one it builds from `GET .../trace` (9.13)."""

import json
import shutil

import pytest


@pytest.mark.parametrize("name", ["single_plain", "single", "orchestrator", "swarm"])
def test_integration_reducer_equals_the_stored_turn(demo_run, reducer_diff, name):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    capture = demo_run["captures"].get(name)
    assert capture is not None, f"the scenario captured no {name} turn"
    assert capture["turn"]["status"] == "completed" and capture["events"][-1]["type"] == "turn.completed"
    status, output = reducer_diff(name, capture)
    assert status == 0, output


def test_integration_reducer_compared_a_swarm_turn_with_an_attachment_and_an_artifact(demo_run, reducer_diff):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    status, output = reducer_diff("swarm", demo_run["captures"]["swarm"])
    assert status == 0, output
    assert "4 runs, 1 swarms, 1 attachments" in output, output


def test_integration_graph_of_the_stream_equals_the_graph_of_the_trace(demo_run, node_compare):
    """Nodes, edges, states and swarms: what the map shows live is what it shows after a reload."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    capture = demo_run["captures"]["swarm"]
    assert capture["trace"], "the scenario captured no trace of the swarm turn"
    status, output = node_compare("graph", "swarm", {"events": capture["events"], "trace": capture["trace"]})
    assert status == 0, output
    seen = json.loads(output)
    assert seen["nodes"] == 4 and seen["swarms"] == 1 and seen["states"] == ["done"] * 4, seen
    assert seen["kinds"].count("delegate") == 3 and seen["edges"] >= 3, seen


def test_integration_captures_cover_tools_and_nesting(demo_run):
    single = demo_run["captures"]["single"]["turn"]
    assert [item["kind"] for item in single["runs"][0]["items"]] == ["message", "tool", "message"]
    orchestrator = demo_run["captures"]["orchestrator"]["turn"]
    assert [run["role"] for run in orchestrator["runs"]] == ["root", "worker", "worker"]
    children = {item["child_run_id"] for item in orchestrator["runs"][0]["items"] if item["kind"] == "tool"}
    assert children == {run["id"] for run in orchestrator["runs"][1:]}


def test_integration_swarm_capture_holds_a_swarm_an_attachment_and_an_artifact(demo_run):
    capture = demo_run["captures"]["swarm"]
    turn = capture["turn"]
    assert turn["mode"] == "swarm" and turn["swarm"] == {"team": "review-panel"} and turn["trace_id"]
    assert [run["member"] for run in turn["runs"]] == [None, "reviewer#1", "reviewer#2", "reviewer#3"]
    assert len(turn["swarms"]) == 1 and turn["swarms"][0]["tally"]["approve"] == 3
    assert len(turn["user"]["attachments"]) == 1 and turn["user"]["attachments"][0]["state"] == "live"
    tools = [item for item in turn["runs"][0]["items"] if item["kind"] == "tool"]
    assert [item["name"] for item in tools] == ["swarm", "artifact_write", "file_read"]
    assert tools[1]["artifact"]["name"] == "review.md" and tools[1]["artifact"]["version"] == 1
    assert tools[0]["child_run_id"] is None  # the members are the runs whose delegate_call_id is this call's id
    assert {run["delegate_call_id"] for run in turn["runs"][1:]} == {tools[0]["id"]}
    types = [event["type"] for event in capture["events"]]
    assert {"files.attached", "swarm.started", "swarm.progress", "swarm.completed", "artifact.written", "run.waiting"} <= set(types)
    assert all(event["type"] not in ("text.delta", "reasoning.delta") for event in capture["trace"])
