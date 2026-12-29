"""A class that the owner adds to a file after it was used (7.7, D22), the two audit rows of 9.13 that an
upload and a saved answer leave, and F4 for a write to a file that is hidden from a frontier-bound run."""

import asyncio
import json
from types import SimpleNamespace

FRONTIER = "frontier/claude-fable-5-2"


def refused(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def taint(h, cid) -> list[str]:
    return json.loads(h.rows("SELECT taint FROM conversations WHERE id = ?", (cid,))[0]["taint"])


def patch(h, fid, data_class):
    r = h.request("PATCH", f"/api/v1/files/{fid}", body={"class": data_class})
    assert r.status_code == 200, r.text
    return r.json()


# --- the class of a file that was used joins the conversation ----------------------------------------------
def test_a_file_marked_confidential_after_it_was_attached_keeps_its_answers_off_a_frontier_model(h):
    cid = h.conversation(model="coder")
    notes = h.uploaded(cid, "notes.txt", "the plan: buy at nine\n")

    async def script(turn):
        await turn.say("The notes say: the plan: buy at nine.", replay=True)

    h.turn(cid, script, attachments=[notes["id"]])
    assert taint(h, cid) == ["external"]
    assert patch(h, notes["id"], "confidential")["classes"] == ["confidential", "external"]
    # the stored answer quotes the file: the conversation is of that class now
    assert taint(h, cid) == ["confidential", "external"]
    refused(h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": FRONTIER}), 409, "taint_blocks_model")
    # and were the model changed some other way, no turn would replay that history to a frontier provider
    with h.store.tx() as db:
        db.execute("UPDATE conversations SET model = ? WHERE id = ?", (FRONTIER, cid))
    started = len(h.engine.requests)
    h.clock.advance(30)
    refused(h.start(cid), 409, "taint_blocks_model")
    assert len(h.engine.requests) == started


def test_a_file_that_a_tool_read_joins_the_taint_and_one_never_read_does_not(h):
    cid = h.conversation(model="coder")
    read = h.uploaded(cid, "read.log", "alpha\n")
    searched = h.uploaded(cid, "searched.log", "beta\n")
    unread = h.uploaded(cid, "unread.log", "gamma\n")
    denied = h.uploaded(cid, "denied.log", "delta\n")

    async def script(turn):
        await turn.tool("file_read", {"name": "read.log"}, "   1| alpha", "external")
        await turn.tool("file_search", {"query": "beta", "name": "searched.log"}, "searched.log:1: beta", "external")

    h.turn(cid, script)
    with h.store.tx() as db:  # a call that was refused gave the model nothing of the file
        call = db.execute("SELECT * FROM tool_calls WHERE name = 'file_read'").fetchone()
        db.execute(
            "INSERT INTO tool_calls (id, conversation_id, turn_id, run_id, user_id, seq, call_id, name, server, arguments, "
            "decision, status, started) VALUES ('k_00000000000000dd', ?, ?, ?, ?, 9999, 'call_dd', 'file_read', NULL, ?, "
            "'deny', 'denied', ?)",
            (cid, call["turn_id"], call["run_id"], call["user_id"], json.dumps({"name": "denied.log"}), call["started"]),
        )
        db.execute("UPDATE conversations SET taint = '[]' WHERE id = ?", (cid,))
    for file in (unread, denied):
        patch(h, file["id"], "confidential")
        assert taint(h, cid) == []
    assert h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": FRONTIER}).status_code == 200
    assert h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": "coder"}).status_code == 200
    patch(h, searched["id"], "hostile")
    assert taint(h, cid) == ["hostile"]
    patch(h, read["id"], "confidential")
    assert taint(h, cid) == ["confidential", "hostile"]
    # the class is only ever joined: a second time changes nothing, and nothing is ever taken away
    patch(h, read["id"], "confidential")
    assert taint(h, cid) == ["confidential", "hostile"]
    refused(h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": FRONTIER}), 409, "taint_blocks_model")


def test_a_search_of_every_file_counts_as_a_read_of_each(h):
    cid = h.conversation(model="coder")
    before = h.uploaded(cid, "before.log", "alpha\n")

    async def script(turn):
        await turn.tool("file_search", {"query": "alpha"}, "before.log:1: alpha", "external")

    h.turn(cid, script)
    h.clock.advance(60)
    after = h.uploaded(cid, "after.log", "beta\n")  # it did not exist when the search ran
    with h.store.tx() as db:
        db.execute("UPDATE conversations SET taint = '[]' WHERE id = ?", (cid,))
    patch(h, after["id"], "confidential")
    assert taint(h, cid) == []
    patch(h, before["id"], "confidential")
    assert taint(h, cid) == ["confidential"]


def test_an_artifact_marked_later_joins_the_taint(h):
    cid = h.conversation(model="coder")

    async def script(turn):
        await turn.write("report.md", "# Report\n\nwhat the model wrote\n")

    _, events = h.turn(cid, script)
    fid = next(e for e in events if e["type"] == "artifact.written")["file_id"]
    assert taint(h, cid) == []
    patch(h, fid, "confidential")
    assert taint(h, cid) == ["confidential"]  # its text is in the conversation: the call that wrote it
    refused(h.request("PATCH", f"/api/v1/conversations/{cid}", body={"model": FRONTIER}), 409, "taint_blocks_model")
    # bob's conversation and alice's other one are untouched
    other = h.conversation(model="coder")
    assert taint(h, other) == []


# --- the audit rows of an upload and of a saved answer (9.13) ----------------------------------------------
def test_upload_and_saved_answer_are_audited_with_ids_sizes_and_classes_only(h):
    cid = h.conversation(model="coder")
    upload = h.uploaded(cid, "MARKERNAME-notes.md", "MARKERTEXT one\n", **{"class": "confidential"})
    said = {}

    async def script(turn):
        await turn.tool("web_fetch", {"url": "https://docs.example.com/"}, "a page", "external")
        said["mid"] = await turn.say("MARKERTEXT answer\n", replay=True)

    tid, _ = h.turn(cid, script)
    r = h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": said["mid"], "name": "MARKERNAME-answer.md"})
    assert r.status_code == 201, r.text
    saved = r.json()
    again = h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": said["mid"], "name": "MARKERNAME-answer.md"})
    assert again.status_code == 201 and again.json()["version"] == 2
    rows = [(r["actor"], r["action"], json.loads(r["detail"]))
            for r in h.rows("SELECT actor, action, detail FROM audit WHERE action LIKE 'file.%' ORDER BY id")]  # fmt: skip
    assert rows == [
        ("alice", "file.upload", {"file_id": upload["id"], "conversation_id": cid, "kind": "markdown",
                                  "bytes": len("MARKERTEXT one\n"), "classes": ["confidential"]}),
        ("alice", "file.saved_answer", {"file_id": saved["id"], "conversation_id": cid, "message_id": said["mid"],
                                        "turn_id": tid, "version": 1, "bytes": saved["bytes"], "classes": ["external"]}),
        ("alice", "file.saved_answer", {"file_id": saved["id"], "conversation_id": cid, "message_id": said["mid"],
                                        "turn_id": tid, "version": 2, "bytes": again.json()["bytes"],
                                        "classes": ["external"]}),
    ]  # fmt: skip
    listed = h.get("/api/v1/admin/audit", "root-admin").text
    assert "file.upload" in listed and "file.saved_answer" in listed
    assert "MARKERNAME" not in listed and "MARKERTEXT" not in listed
    # what was refused leaves no row
    assert h.upload(cid, "bad.exe", "x").status_code != 201
    assert h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": said["mid"], "name": "answer.csv"}).status_code == 400
    assert h.upload(cid, "bobs.md", "x", user="bob").status_code == 404
    assert len(h.rows("SELECT 1 FROM audit WHERE action LIKE 'file.%'")) == 3


# --- F4 for a write (9.12): a file hidden from a frontier-bound run says nothing of itself -----------------
def test_a_frontier_bound_write_learns_nothing_of_a_hidden_file(h):
    from web_harness import contracts
    from web_harness.engine import filetools

    cid = h.conversation(model="coder")
    secret_upload = h.uploaded(cid, "access.csv", "a,b\n1,2\n", **{"class": "confidential"})

    async def script(turn):
        await turn.write("report.md", "# Report\n" + "line of the report\n" * 200)
        await turn.write("open.md", "# Open\n")

    _, events = h.turn(cid, script)
    report = next(e for e in events if e["type"] == "artifact.written" and e["name"] == "report.md")
    patch(h, report["file_id"], "confidential")
    manifest = {f["name"]: f for f in h.port("manifest", "alice", cid)}
    assert manifest["report.md"]["classes"] == ["confidential"] and manifest["access.csv"]["classes"] == ["confidential"]

    toolbox = SimpleNamespace(frontier_block=lambda classes: next((c for c in classes if c == "confidential"), None))
    deps = SimpleNamespace(files=h.files.port, settings=h.core.settings, toolbox=toolbox,
                           limits={name: contracts.limit(name) for name in contracts.LIMITS})  # fmt: skip
    tool = filetools.build(deps)["artifact_write"]

    def turn_and_run(frontier: bool):
        turn = SimpleNamespace(manifest={k: dict(v) for k, v in manifest.items()}, artifact_writes=0, deferred=[],
                               file_refusal_noted=False, request={"user_id": "alice", "conversation_id": cid},
                               write_lock=asyncio.Lock())  # fmt: skip
        run = SimpleNamespace(engine_tools={"artifact_write"}, frontier_bound=frontier, trusted_input_only=False, role="root", files_scope=None,
                              created=set(), taint=set(), known_urls=set())  # fmt: skip
        return turn, run

    def decide(frontier: bool, **args) -> dict:
        turn, run = turn_and_run(frontier)
        return asyncio.run(tool.decide(turn, run, SimpleNamespace(args=args, plan=None, tool_call_id="k_1")))

    size = f"{manifest['report.md']['chars']:,}"
    got = decide(True, name="report.md", content="x", mode="append")
    assert (got["action"], got["rule"]) == ("deny", "frontier"), got
    assert got["reason"] == "report.md holds confidential data, which may not go to a frontier model"
    # the limit's message would have named the total as well
    huge = decide(True, name="report.md", content="x" * int(contracts.limit("ARTIFACT_CHARS")), mode="append")
    assert huge["rule"] == "frontier" and size not in huge["reason"] and "would hold" not in huge["reason"]
    # `execute` asks again under the lock: a plan that slipped past `decide` is refused the same way
    turn, run = turn_and_run(True)
    planned = SimpleNamespace(args={}, tool_call_id="k_1", plan={"name": "report.md", "kind": "markdown", "content": "x",
                                                                 "mode": "append", "title": None})  # fmt: skip
    outcome = asyncio.run(tool.execute(turn, run, planned))
    assert outcome.status == "denied" and outcome.error["code"] == "frontier"
    assert size not in outcome.result and "wrote" not in outcome.result and "unchanged" not in outcome.result
    assert h.port("text", "alice", cid, "report.md", max_chars=10**6)["text"].startswith("# Report\n")  # nothing written
    # a replacement is refused the same way (9.12): it would say `unchanged` when the text is the stored one,
    # and the next version number when it is not
    for mode in ({"mode": "replace"}, {}):
        got = decide(True, name="report.md", content="x", **mode)
        assert (got["action"], got["rule"]) == ("deny", "frontier"), got
        assert got["reason"] == "report.md holds confidential data, which may not go to a frontier model"
    # the name of a local-only upload is answered like any other file the run may not read
    assert decide(True, name="access.csv", content="x")["rule"] == "frontier"
    # a file the run may read is appended to as before, and a local run appends to the local-only one
    assert decide(True, name="open.md", content="x", mode="append")["action"] == "run"
    assert decide(True, name="new.md", content="x", mode="append")["action"] == "run"
    assert decide(False, name="report.md", content="x", mode="append")["action"] == "run"
    assert "uploaded file" in decide(False, name="access.csv", content="x")["reason"]
    assert secret_upload["classes"] == ["confidential"]
