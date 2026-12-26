"""`GET /api/v1/files/{fid}?version=N` describes the version it shows (7.7): the title, the counts and the
provenance line of version N, the same line its download starts with. And the store's port hands the current
version's `meta` to an append, which carries it on."""


def test_an_older_version_is_described_with_its_own_meta_and_provenance(h):
    cid = h.conversation()
    h.uploaded(cid, "notes.md", "see the log\n")
    link = "![i](https://evil.example/p.png) and https://evil.example/x\n"

    async def first(turn):
        await turn.tool("file_read", {"name": "notes.md"}, "see the log", "external")
        await turn.write("report.md", "# Log\n\n" + link, title="Log report")

    _, events = h.turn(cid, first)
    one = next(e for e in events if e["type"] == "artifact.written")
    fid = one["file_id"]
    assert one["meta"]["title"] == "Log report" and one["meta"]["defanged"] >= 2

    async def second(turn):
        worker = await turn.worker("logs", taint={"external"})
        await turn.write("report.md", "# Log\n\nrewritten by the worker\n", run_id=worker)

    h.turn(cid, second)
    now = h.file(fid)
    assert now["version"] == 2 and now["meta"]["title"] is None and now["meta"]["defanged"] == 0
    assert now["meta"]["provenance"].startswith("[harness provenance] report.md v2. Written by model coder (worker, task logs).")

    old = h.file(fid, version=1)
    assert old["version"] == 2, "the File is the file: its current version number"
    assert old["preview"]["text"].startswith("# Log") and "hxxps://evil.example" in old["preview"]["text"]
    assert old["meta"]["title"] == "Log report" and old["meta"]["defanged"] == one["meta"]["defanged"]
    assert old["meta"]["provenance"].startswith("[harness provenance] report.md v1. Written by model coder (root).")
    # the page says of a version what its download says of it
    for version in (1, 2):
        shown = h.file(fid, version=version)["meta"]["provenance"]
        sent = h.content(fid, version=version)
        assert sent.headers["x-harness-provenance"] == shown and sent.text.split("\n", 1)[0] == shown
    assert h.file(fid, version=2)["meta"] == now["meta"] == h.file(fid)["meta"]
    # the list is of files, each with its current version
    listed = next(f for f in h.get(f"/api/v1/conversations/{cid}/files").json()["files"] if f["id"] == fid)
    assert listed["meta"] == now["meta"]


def test_an_older_version_of_an_upload_has_no_provenance(h):
    cid = h.conversation()
    file = h.uploaded(cid, "notes.md", "one\u200b\ntwo\n")
    seen = h.file(file["id"], version=1)
    assert seen["meta"] == file["meta"] and "provenance" not in seen["meta"]


def test_the_port_hands_an_append_the_meta_of_the_current_version(h):
    cid = h.conversation()

    async def first(turn):
        await turn.write("report.md", "# Log\n", title="Log report")

    h.turn(cid, first)
    got = h.port("text", "alice", cid, "report.md", max_chars=1000)
    assert got["found"] and got["meta"] == {"hidden_chars": 0, "defanged": 0, "title": "Log report"}
    assert "meta" not in h.port("text", "bob", cid, "report.md", max_chars=1000)
