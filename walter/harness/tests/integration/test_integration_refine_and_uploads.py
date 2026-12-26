"""A draft-and-critique loop and an upload, each in a demo of its own (the real app, engine and file store
against the demo's fake gateway): a report written as a file is handed on inside the loop, the loop ends as
`approved` when the critic approves, and a class that enters a turn with an upload is counted."""

from __future__ import annotations

import asyncio
import os
import re
import secrets

ALICE = "alice"
REFINE_TEXT = ('Write a long report as a file.\n!tool artifact_write {"name": "draft.md", "content": "# Draft"}\n'
               '!tool file_read {"name": "draft.md"}\n!then\n!verdict reject')  # fmt: skip


def play(world_cls, tmp_path, body):
    async def go():
        async with world_cls(tmp_path, seed_v1=False) as world:
            return await body(world, world.demo)

    return asyncio.run(go())


def test_integration_refine_a_report_written_as_a_file_goes_through_a_refine_loop(demo_world, tmp_path):
    async def body(world, d):
        cid = await d.conversation(ALICE)
        turn = await d.turn(ALICE, cid, REFINE_TEXT, swarm={"pattern": "refine", "roles": ["code", "review"], "rounds": 2})
        runs = [r["run_id"] for r in turn.of("run.started", role="worker")]
        names = {s["tool_call_id"]: s["name"] for s in turn.of("tool.started")}
        calls = {run: [(names[e["tool_call_id"]], e["status"]) for e in turn.of("tool.completed", run_id=run)] for run in runs}
        draft, critique, revision = runs[:3]
        # The author's first run writes the draft. (Its read is decided with the write, in one batch, before
        # the file exists: that refusal is the batch rule of 9.12, and not what this test is about.)
        assert ("artifact_write", "ok") in calls[draft], calls
        # Nobody that is handed the report is refused its file: the critic reads it and may write to it, and
        # the author's revision, a new run, reads and rewrites the draft its first run created.
        assert sorted(calls[critique]) == sorted(calls[revision]) == [("artifact_write", "ok"), ("file_read", "ok")], calls
        assert not [e for e in turn.of("tool.completed") if e["run_id"] in runs[1:] and e["status"] != "ok"]
        assert turn.one("swarm.completed")["stop_reason"] in ("round_limit", "no_change")

    play(demo_world, tmp_path, body)


def test_integration_refine_ends_as_approved_when_the_critic_approves(demo_world, tmp_path):
    """The outcome `approved` of 9.11, through the app: one round, two runs, and nothing of a second round."""

    async def body(world, d):
        cid = await d.conversation(ALICE)
        turn = await d.turn(ALICE, cid, "Write a short note.\n!verdict approve",
                            swarm={"pattern": "refine", "roles": ["code", "review"], "rounds": 2})
        assert turn.end["status"] == "completed", turn.end
        begin, end = turn.one("swarm.started"), turn.one("swarm.completed")
        assert (begin["pattern"], begin["rounds_max"], begin["runs_max"]) == ("refine", 2, 5)
        assert (end["status"], end["stop_reason"], end["rounds"], end["runs"], end["verdict"]) == \
            ("completed", "approved", 1, 2, "approve"), end
        assert [v["verdict"] for v in end["tally"]["voters"]] == ["approve"]
        author, critic = turn.of("run.started", role="worker")
        assert (author["round"], critic["round"], critic["after"]) == (1, 1, [author["run_id"]])
        assert all(e["status"] == "completed" for e in turn.of("run.completed"))
        # what is stored says the same, and the author was not asked for a revision
        stored = await d.stored_turn(ALICE, cid, turn.id)
        (swarm,) = stored["swarms"]
        assert (swarm["stop_reason"], swarm["rounds"], swarm["runs"], swarm["verdict"]) == ("approved", 1, 2, "approve")
        assert len([r for r in stored["runs"] if r["swarm_id"] == swarm["id"]]) == 2

    play(demo_world, tmp_path, body)


def test_integration_upload_a_class_that_comes_with_an_upload_is_counted(demo_world, tmp_path):
    async def body(world, d):
        token = secrets.token_hex(24)
        fd = os.open(world.metrics_token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")

        async def entered() -> int:
            scraped = await d.edge.get("/metrics", headers={"Authorization": f"Bearer {token}"})
            assert scraped.status_code == 200
            return int(float(re.search(r"^harness_taint_entered_total (\S+)$", scraped.text, re.M).group(1)))

        before = await entered()
        cid = await d.conversation(ALICE)
        notes = await d.upload(ALICE, cid, "notes.txt", "Some notes.\n")
        assert notes["classes"] == ["external"]
        turn = await d.turn(ALICE, cid, "!tool telemetry__telemetry_snapshot {}", attachments=[notes["id"]])
        changes = [e["taint"] for e in turn.of("taint.changed")]
        assert changes[0] == ["external"] and changes[-1] == ["external", "internal"], changes
        assert await entered() == before + 2  # the upload's class and the tool's
        # the next turn starts with both: an attachment of a class the conversation holds adds nothing
        again = await d.turn(ALICE, cid, "And again.", attachments=[notes["id"]])
        assert not again.of("taint.changed") and await entered() == before + 2

    play(demo_world, tmp_path, body)
