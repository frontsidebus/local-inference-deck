"""Storage (6.2, 9.12): the effects of the two file events, classes that only grow, versions and pruning,
the quota, deletion, and that nothing is written while a turn runs."""

import asyncio
import json
import sqlite3
import time

import pytest

from web_harness import contracts
from web_harness.store import Store

T0 = 1_800_000_000.0


def refused(r, status: int, code: str) -> None:
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def answer_of(events: list[dict]) -> str:
    return next(e["message_id"] for e in events if e["type"] == "message.completed" and e["role"] == "assistant")


def test_an_artifact_write_becomes_a_file_and_a_second_one_a_new_version(h):
    cid = h.conversation()

    async def first(turn):
        await turn.write("report.md", "# Report\n\nfirst\n", title="Weekly report")

    tid, events = h.turn(cid, first)
    written = next(e for e in events if e["type"] == "artifact.written")
    assert "private" not in written and "content" not in written  # the content is the server's
    fid = written["file_id"]
    file = h.file(fid)
    assert (file["origin"], file["name"], file["kind"], file["version"], file["classes"]) == ("artifact", "report.md", "markdown", 1, [])
    assert (file["bytes"], file["chars"], file["lines"]) == (written["bytes"], written["chars"], written["lines"]) == (16, 16, 3)
    assert file["meta"]["title"] == "Weekly report" and file["meta"]["hidden_chars"] == 0 and file["meta"]["defanged"] == 0
    assert file["meta"]["provenance"] == "[harness provenance] report.md v1. Written by model coder (root). Not reviewed by a person."
    assert file["preview"] == {"text": "# Report\n\nfirst\n", "truncated": False}
    assert h.rows("SELECT sha256 FROM file_versions WHERE file_id = ?", (fid,))[0]["sha256"] == written["sha256"]

    async def second(turn):
        assert turn.manifest["report.md"]["version"] == 1  # the request's manifest is the store's
        await turn.write("report.md", "# Report\n\nsecond\n")

    tid2, events2 = h.turn(cid, second)
    again = next(e for e in events2 if e["type"] == "artifact.written")
    assert (again["file_id"], again["version"], again["created"]) == (fid, 2, False)
    file = h.file(fid)
    assert file["version"] == 2 and file["preview"]["text"] == "# Report\n\nsecond\n" and file["meta"]["title"] is None
    assert [(v["version"], v["turn_id"], v["has_content"]) for v in file["versions"]] == [(2, tid2, True), (1, tid, True)]
    assert all(v["run_id"] and contracts.ID_RE.match(v["run_id"]) for v in file["versions"])
    assert h.file(fid, version=1)["preview"]["text"] == "# Report\n\nfirst\n"
    assert h.content(fid, version=1, raw=1).text == "# Report\n\nfirst\n"
    assert h.content(fid, raw=1).text == "# Report\n\nsecond\n"
    assert h.get(f"/api/v1/files/{fid}?version=3").status_code == 404
    assert h.get(f"/api/v1/files/{fid}/content?version=3").status_code == 404
    # "²" and "٣" pass str.isdigit(): the first is no int() at all, the second a digit no client sends
    for bad in ("0", "-1", "abc", "1.5", "9" * 12, "%C2%B2", "1%C2%B2", "%D9%A3"):
        refused(h.get(f"/api/v1/files/{fid}?version={bad}"), 400, "bad_request")
        refused(h.get(f"/api/v1/files/{fid}/content?version={bad}"), 400, "bad_request")
    refused(h.get(f"/api/v1/files/{fid}/content?raw=yes"), 400, "bad_request")
    # the tool card's artifact, which the core stores, names this file
    item = h.get(f"/api/v1/conversations/{cid}").json()["turns"][1]["runs"][0]["items"][0]
    assert item["artifact"] == {"file_id": fid, "name": "report.md", "version": 2}
    assert [f["id"] for f in h.listing(cid)["files"]] == [fid]


def test_the_preview_stops_at_its_cap(h):
    cid = h.conversation()
    cap = int(contracts.limit("FILE_PREVIEW_CHARS"))
    fid = h.uploaded(cid, "long.txt", "x" * (cap + 10))["id"]
    preview = h.file(fid)["preview"]
    assert len(preview["text"]) == cap and preview["truncated"] is True
    assert len(h.content(fid).text) == cap + 10  # the download is the rest


def test_file_classes_only_grow(h):
    cid = h.conversation()
    upload = h.uploaded(cid, "notes.md", **{"class": "hostile"})

    async def tainted(turn):
        await turn.tool("web_fetch", {"url": "https://www.example.com/"}, "a page", "external")
        await turn.tool("traces_search", {}, "a prompt", "private")
        await turn.write("report.md", "# One\n")

    _, events = h.turn(cid, tainted)
    fid = next(e for e in events if e["type"] == "artifact.written")["file_id"]
    assert h.file(fid)["classes"] == ["external", "private"]

    # a write event with fewer classes (an engine that forgot the file's own): the file keeps what it had,
    # and so does the version that event wrote
    async def forgetful(turn):
        await turn.write("report.md", "# Two\n", classes=[])

    h.turn(cid, forgetful)
    file = h.file(fid)
    assert file["version"] == 2 and file["classes"] == ["external", "private"]
    assert [v["classes"] for v in file["versions"]] == [["external", "private"], ["external", "private"]]

    async def other(turn):
        await turn.write("report.md", "# Three\n", classes=["hostile", "not-a-class", 7])

    h.turn(cid, other)
    file = h.file(fid)
    assert file["classes"] == ["external", "hostile", "private"]
    assert [v["classes"] for v in file["versions"]] == [["external", "hostile", "private"], ["external", "private"], ["external", "private"]]

    # PATCH adds one class, to the file and to every version; no value removes one
    r = h.request("PATCH", f"/api/v1/files/{fid}", body={"class": "confidential"})
    assert r.status_code == 200 and r.json()["classes"] == ["confidential", "external", "hostile", "private"]
    assert all("confidential" in v["classes"] for v in h.file(fid)["versions"])
    r = h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "confidential"})
    assert r.json()["classes"] == ["confidential", "hostile"]
    assert h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "confidential"}).json()["classes"] == ["confidential", "hostile"]
    for body in ({"class": "external"}, {"class": "internal"}, {"class": "private"}, {"class": ""}, {"class": None},
                 {"classes": []}, {"class": "hostile", "remove": "confidential"}, {}, {"class": ["hostile"]}):  # fmt: skip
        refused(h.request("PATCH", f"/api/v1/files/{upload['id']}", body=body), 400, "bad_request")
    assert h.file(upload["id"])["classes"] == ["confidential", "hostile"]
    # what the engine is told is the grown set
    by_name = {f["name"]: f["classes"] for f in h.port("manifest", "alice", cid)}
    assert by_name == {"notes.md": ["confidential", "hostile"], "report.md": ["confidential", "external", "hostile", "private"]}
    assert h.port("read", "alice", cid, "report.md", version=1)["file"]["classes"] == by_name["report.md"]
    # a deleted file takes no class
    assert h.request("DELETE", f"/api/v1/files/{upload['id']}").status_code == 204
    refused(h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "hostile"}), 404, "not_found")


def test_delete_conversation_removes_file_content(h):
    cid, kept_cid = h.conversation(), h.conversation()
    marker = "MARKER-7f3a-in-a-file"
    upload = h.uploaded(cid, "access.log", f"line one\n{marker}\n")
    kept = h.uploaded(kept_cid, "kept.log", f"{marker} stays\n")

    async def script(turn):
        await turn.tool("file_read", {"name": "access.log"}, f"   2| {marker}", "external")
        await turn.tool("file_search", {"query": "MARKER"}, f"access.log:2: {marker}", "external")
        await turn.write("report.md", f"# Report\n\n{marker}\n")

    h.turn(cid, script, attachments=[upload["id"]])
    assert h.listing(cid)["usage"]["bytes"] > len(marker) * 3
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    files = h.rows("SELECT state, deleted FROM files WHERE conversation_id = ?", (cid,))
    assert len(files) == 2 and all(f["state"] == "deleted" and f["deleted"] == h.clock.now for f in files)
    versions = h.rows("SELECT v.content FROM file_versions v JOIN files f ON f.id = v.file_id WHERE f.conversation_id = ?", (cid,))
    assert len(versions) == 2 and all(v["content"] is None for v in versions)
    results = h.rows("SELECT name, result FROM tool_calls WHERE conversation_id = ? AND name LIKE 'file_%'", (cid,))
    assert len(results) == 2 and all(r["result"] == "[removed with the conversation]" for r in results)
    # the marker is in no file row and no file tool result of that conversation any more
    for table, column in (("file_versions", "content"), ("files", "name"), ("turn_files", "info")):
        hits = h.rows(f"SELECT COUNT(*) FROM {table} WHERE {column} LIKE ?", (f"%{marker}%",))[0][0]
        assert hits == (1 if table == "file_versions" else 0), table  # the one hit is the other conversation's file
    # the other conversation is untouched, and the user's quota got the bytes back
    assert h.content(kept["id"]).text == f"{marker} stays\n"
    assert h.listing(kept_cid)["usage"]["bytes"] == len(f"{marker} stays\n")
    assert h.port("manifest", "alice", cid) == []


def on_disk(h, marker: str) -> dict[str, int]:
    """How often the text is in the database's files, the write-ahead log included."""
    return {p.name: p.read_bytes().count(marker.encode()) for p in (h.tmp_path / "state").glob("harness.db*")}


def test_deleted_text_is_in_no_file_of_the_database(h):
    """6.3: secure_delete overwrites the pages of the main file; the write-ahead log holds the old pages
    until it is emptied, so a transaction that erases file text empties it."""
    marker = "MARKER-91c4-on-the-disk"
    text = "".join(f"{n} {marker}\n" for n in range(50))

    async def script(turn):
        await turn.tool("file_read", {"name": "secret.log"}, f"   2| {marker}", "confidential")

    cid = h.conversation()
    upload = h.uploaded(cid, "secret.log", text, **{"class": "confidential"})
    h.turn(cid, script, attachments=[upload["id"]])
    assert sum(on_disk(h, marker).values()) >= 50  # the text was there to be found
    assert h.request("DELETE", f"/api/v1/files/{upload['id']}").status_code == 204
    assert set(on_disk(h, marker).values()) == {0}

    h.uploaded(cid, "again.log", text)
    assert sum(on_disk(h, marker).values()) >= 50
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    assert set(on_disk(h, marker).values()) == {0}

    # a version that pruning empties is erased text as well
    h.clock.advance(61)  # six turn starts a minute
    cid = h.conversation()
    for n in range(int(contracts.limit("ARTIFACT_VERSIONS_KEPT")) + 2):
        async def write(turn, body=f"{marker}\n" if n == 0 else f"version {n}\n"):
            await turn.write("report.md", body)

        h.turn(cid, write)
        h.clock.advance(11)
    assert set(on_disk(h, marker).values()) == {0}


def test_a_reader_only_delays_the_erasing_of_the_log(h):
    """Another process that reads the database (the backup) keeps the log from being emptied. The delete
    neither fails nor waits for it; the first write after the reader went away empties the log. A log
    that a crash left behind is emptied at the next start."""
    marker = "MARKER-02be-behind-a-reader"
    cid = h.conversation()
    upload = h.uploaded(cid, "secret.log", f"{marker}\n")
    reader = sqlite3.connect(h.tmp_path / "state" / "harness.db", isolation_level=None)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1  # its snapshot holds the text
        began = time.monotonic()
        assert h.request("DELETE", f"/api/v1/files/{upload['id']}").status_code == 204
        assert time.monotonic() - began < 3  # SQLite's own wait for a reader is five seconds
        assert on_disk(h, marker)["harness.db-wal"] > 0
    finally:
        reader.close()
    h.conversation()
    assert set(on_disk(h, marker).values()) == {0}

    upload = h.uploaded(cid, "secret.log", f"{marker}\n")
    left = h.tmp_path / "left-behind"
    left.mkdir()
    with h.core.store.tx() as db:  # the state directory of a process that died after the commit
        db.execute("UPDATE file_versions SET content = NULL WHERE file_id = ?", (upload["id"],))
    for name in ("harness.db", "harness.db-wal"):
        (left / name).write_bytes((h.tmp_path / "state" / name).read_bytes())
    assert marker.encode() in (left / "harness.db-wal").read_bytes()
    store = Store(left)
    try:
        assert not any(marker.encode() in p.read_bytes() for p in left.glob("harness.db*"))
    finally:
        store.close()


def test_file_path_is_never_built_from_a_name(h):
    """6.1: uploads and artifacts are rows of the database. Nothing appears under the state directory,
    whatever the name is."""
    before = sorted(p.relative_to(h.tmp_path).as_posix() for p in h.tmp_path.rglob("*"))
    cid = h.conversation()
    names = ("../../escape.txt", "/etc/cron.d/job.txt", "..\\..\\escape.md", "sub/dir/notes.md", "harness.db.txt",
             "user-salt.txt", "CON.txt", "~/.profile.sh")  # fmt: skip
    stored = [h.uploaded(cid, name, f"content of {n}\n")["name"] for n, name in enumerate(names)]

    async def script(turn):
        await turn.write("report.md", "# Report\n")
        await turn.write("data.json", "{}")

    _, events = h.turn(cid, script)
    fid = next(e for e in events if e["type"] == "artifact.written")["file_id"]
    h.content(fid)
    h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": answer_of(events), "name": "answer-1.md"})
    after = sorted(p.relative_to(h.tmp_path).as_posix() for p in h.tmp_path.rglob("*"))
    database = {"state/harness.db", "state/harness.db-wal", "state/harness.db-shm"}
    assert set(after) - set(before) <= database
    assert set(after) <= {"edge-auth", "state", "state/user-salt", "secrets", "state/tools"} | database | {
        p for p in after if p.startswith("state/tools/")}  # fmt: skip
    for name in stored + ["report.md", "data.json", "answer-1.md", "escape.txt", "job.txt"]:
        assert not list(h.tmp_path.rglob(name)), name
    assert not (h.tmp_path.parent / "escape.txt").exists() and not (h.tmp_path.parent.parent / "escape.txt").exists()
    assert all(contracts.FILE_NAME_RE.match(name) for name in stored)


def test_old_versions_lose_their_content_and_keep_their_row(h):
    cid = h.conversation()
    kept = int(contracts.limit("ARTIFACT_VERSIONS_KEPT"))

    def writer(n):
        async def script(turn):
            await turn.write("report.md", f"version {n}\n")
        return script

    for n in range(1, kept + 4):  # one write per turn: 13 versions
        _, events = h.turn(cid, writer(n))
        h.clock.advance(11)  # six turn starts a minute
    fid = next(e for e in events if e["type"] == "artifact.written")["file_id"]
    versions = h.file(fid)["versions"]
    assert [v["version"] for v in versions] == list(range(kept + 3, 0, -1))  # every row stays
    assert [v["version"] for v in versions if v["has_content"]] == list(range(kept + 3, 3, -1))  # the ten newest
    assert h.content(fid, version=4, raw=1).text == "version 4\n"
    assert h.get(f"/api/v1/files/{fid}/content?version=3").status_code == 404  # 404 for a version without content
    assert h.file(fid, version=3)["preview"] == {"text": "", "truncated": False}
    # the port: a version that lost its content is not found, and says which file it was
    gone = h.port("read", "alice", cid, "report.md", version=3)
    assert gone["found"] is False and gone["lines"] == [] and gone["file"]["file_id"] == fid
    assert h.port("read", "alice", cid, "report.md", version=4)["lines"] == ["version 4"]
    assert h.port("read", "alice", cid, "report.md", version=99)["found"] is False
    # the numbers of a pruned version are still there
    pruned = next(v for v in versions if v["version"] == 1)
    assert (pruned["bytes"], pruned["chars"], pruned["lines"]) == (10, 10, 1)
    assert h.rows("SELECT content FROM file_versions WHERE file_id = ? AND version = 1", (fid,))[0]["content"] is None


def test_twenty_replaces_leave_the_pre_turn_version_readable(h):
    """6.2: one turn, however many times it replaces a file, can never erase what was there before it
    started."""
    cid = h.conversation()

    async def reviewed(turn):
        await turn.write("report.md", "the report the user reviewed\n")

    _, events = h.turn(cid, reviewed)
    fid = next(e for e in events if e["type"] == "artifact.written")["file_id"]

    async def steered(turn):
        for n in range(20):
            await turn.write("report.md", f"replaced {n}\n")

    h.clock.advance(60)
    h.turn(cid, steered)
    file = h.file(fid)
    assert file["version"] == 21
    with_content = [v["version"] for v in file["versions"] if v["has_content"]]
    assert with_content == list(range(21, 11, -1)) + [1]
    assert h.content(fid, version=1, raw=1).text == "the report the user reviewed\n"
    assert h.port("read", "alice", cid, "report.md", version=1)["lines"] == ["the report the user reviewed"]
    # a third turn's replaces keep the newest version of the second turn, and only then the first goes
    async def again(turn):
        for n in range(12):
            await turn.write("report.md", f"third {n}\n")

    h.clock.advance(60)
    h.turn(cid, again)
    with_content = [v["version"] for v in h.file(fid)["versions"] if v["has_content"]]
    assert with_content == list(range(33, 23, -1)) + [21]
    # a saved answer is the user's own version: a later turn cannot erase it either
    h.clock.advance(60)
    _, events = h.turn(cid)
    r = h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": answer_of(events), "name": "report.md"})
    assert r.status_code == 201 and r.json()["version"] == 34
    h.clock.advance(60)
    h.turn(cid, steered)
    with_content = [v["version"] for v in h.file(fid)["versions"] if v["has_content"]]
    assert with_content == list(range(54, 44, -1)) + [34]
    assert h.content(fid, version=34, raw=1).text == "Done."


def test_quota_counts_content_still_held(h):
    cid = h.conversation()
    a = h.uploaded(cid, "a.txt", "x" * 1_000)
    b = h.uploaded(cid, "b.txt", "y" * 500)
    assert h.listing(cid)["usage"]["bytes"] == 1_500

    async def script(turn):
        for n in range(12):
            await turn.write("report.txt", "z" * 100)

    h.turn(cid, script)
    # twelve versions of 100 bytes were written; ten still hold their content
    assert h.listing(cid)["usage"]["bytes"] == 1_500 + 10 * 100
    h.clock.advance(5)
    assert h.request("DELETE", f"/api/v1/files/{a['id']}").status_code == 204
    usage = h.listing(cid)["usage"]
    assert usage["bytes"] == 500 + 1_000 and usage["count"] == 2
    # the row of a deleted file stays in the list, newest first, without content
    listed = h.listing(cid)["files"]
    assert [(f["name"], f["state"]) for f in listed] == [("a.txt", "deleted"), ("report.txt", "live"), ("b.txt", "live")]
    assert h.file(a["id"])["versions"][0]["has_content"] is False and h.file(a["id"])["versions"][0]["bytes"] == 1_000
    assert h.content(a["id"]).status_code == 404
    assert h.request("DELETE", f"/api/v1/files/{a['id']}").status_code == 204  # deleting twice is not an error
    # the quota check of a write sees the same number
    room = usage["max_bytes"] - usage["bytes"]
    assert h.port("check_write", "alice", cid, "new.md", room)["ok"] is True
    over = h.port("check_write", "alice", cid, "new.md", room + 1)
    assert (over["ok"], over["code"], over["file"]) == (False, "file_quota", None)
    held = h.port("check_write", "alice", cid, "report.txt", room + 1)
    assert held["code"] == "file_quota" and held["file"]["name"] == "report.txt" and held["file"]["version"] == 12
    assert h.port("check_write", "alice", cid, "report.txt", 10)["file"]["origin"] == "artifact"
    taken = h.port("check_write", "alice", cid, "b.txt", 10)
    assert (taken["ok"], taken["code"], taken["file"]) == (False, "name_taken", None)
    assert taken["message"] == "b.txt is an uploaded file; choose another name"
    assert b["id"]


def test_no_file_route_writes_while_a_turn_runs(h):
    """7.7, step 0: upload, save-answer, class change and delete are 409 `turn_running`, and none of them
    can break the running turn's `artifact.written`."""
    cid = h.conversation()
    upload = h.uploaded(cid, "notes.md")
    _, earlier = h.turn(cid)
    mid = answer_of(earlier)

    async def script(turn):
        await turn.hold()
        # the name the turn is about to take, the version it numbers from its manifest, the file it attached
        await turn.write("review.md", "# Review\n")
        await turn.write("notes-2.md", "# Notes\n")

    h.clock.advance(30)
    tid = h.held_turn(cid, script, attachments=[upload["id"]])
    before = h.rows("SELECT COUNT(*) FROM files")[0][0], h.rows("SELECT COUNT(*) FROM file_versions")[0][0]
    for name in ("review.md", "notes.md", "other.txt"):
        refused(h.upload(cid, name, "taken under the engine's feet\n"), 409, "turn_running")
    for name in ("review.md", "answer-1.md"):
        refused(h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": mid, "name": name}), 409, "turn_running")
    refused(h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "hostile"}), 409, "turn_running")
    refused(h.request("DELETE", f"/api/v1/files/{upload['id']}"), 409, "turn_running")
    assert (h.rows("SELECT COUNT(*) FROM files")[0][0], h.rows("SELECT COUNT(*) FROM file_versions")[0][0]) == before
    assert h.file(upload["id"])["classes"] == ["external"] and h.file(upload["id"])["state"] == "live"
    # reading is not writing
    assert h.content(upload["id"]).status_code == 200 and h.listing(cid)["usage"]["count"] == 1
    # another conversation of the same user is not shut
    other = h.conversation()
    assert h.upload(other, "review.md").status_code == 201
    # the turn then writes what it meant to write, and ends as completed
    events = h.release(tid)
    assert events[-1]["type"] == "turn.completed" and events[-1]["status"] == "completed"
    assert [e["name"] for e in events if e["type"] == "artifact.written"] == ["review.md", "notes-2.md"]
    assert sorted(f["name"] for f in h.listing(cid)["files"]) == ["notes-2.md", "notes.md", "review.md"]
    # and now the routes answer again
    assert h.upload(cid, "other.txt").status_code == 201
    assert h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "hostile"}).status_code == 200
    assert h.request("DELETE", f"/api/v1/files/{upload['id']}").status_code == 204


def test_the_store_refuses_a_write_under_a_running_turn_even_without_the_route(h):
    """The second half of the same rule: the file store asks the database for a running turn inside its
    own transaction, so a caller that forgot the route's check still writes nothing."""
    cid = h.conversation()
    upload = h.uploaded(cid, "notes.md")

    async def script(turn):
        await turn.hold()

    tid = h.held_turn(cid, script)
    from web_harness import uploads

    item = uploads.intake("late.md", "x\n", None, "external")
    for call in (lambda: h.files.upload("alice", cid, item), lambda: h.files.add_class("alice", upload["id"], "hostile"),
                 lambda: h.files.delete("alice", upload["id"]),
                 lambda: h.files.save_answer("alice", cid, "m_00000000000000aa", "a.md")):  # fmt: skip
        with pytest.raises(contracts.HarnessError) as caught:
            asyncio.run(call())
        assert caught.value.code == "turn_running" and caught.value.status == 409
    h.release(tid)


def test_deleting_a_file_scrubs_its_tool_results(h):
    cid = h.conversation()
    log = h.uploaded(cid, "access.log", "GET /a 200\nGET /secret-path 200\n")
    notes = h.uploaded(cid, "notes.md", "nothing here\n")
    ids = {}

    async def script(turn):
        ids["read_log"] = await turn.tool("file_read", {"name": "access.log"}, "   2| GET /secret-path 200", "external")
        ids["read_notes"] = await turn.tool("file_read", {"name": "notes.md", "start_line": 1}, "   1| nothing here", "external")
        ids["search"] = await turn.tool("file_search", {"query": "secret"}, "access.log:2: GET /secret-path 200", "external")
        ids["list"] = await turn.tool("file_list", {}, "access.log (upload, 2 lines)", "internal")
        ids["fetch"] = await turn.tool("web_fetch", {"url": "https://www.example.com/secret-path"}, "a page", "external")

    h.turn(cid, script)
    assert h.request("DELETE", f"/api/v1/files/{log['id']}").status_code == 204

    def result(key):
        return h.get(f"/api/v1/tool-calls/{ids[key]}").json()["result"]

    assert result("read_log") == "[removed with the file]"  # the read of that file
    assert result("search") == "[removed with the file]"  # every search of the conversation
    assert result("read_notes") == "   1| nothing here"  # the read of another file stays
    assert result("list") == "access.log (upload, 2 lines)" and result("fetch") == "a page"  # not file text
    assert not h.rows("SELECT 1 FROM tool_calls WHERE result LIKE '%secret-path%' AND name LIKE 'file_%'")
    assert h.rows("SELECT content FROM file_versions WHERE file_id = ?", (log["id"],))[0]["content"] is None
    # the row stays: an old turn can still say `access.log (deleted)`, and the list shows it
    file = h.file(log["id"])
    assert (file["name"], file["state"]) == ("access.log", "deleted") and file["preview"]["text"] == ""
    assert h.port("read", "alice", cid, "access.log")["found"] is False
    assert [f["name"] for f in h.port("manifest", "alice", cid)] == ["notes.md"]
    assert notes["id"]


def test_deleting_a_file_ends_the_replay_of_the_turns_that_read_it(h):
    """6.2, 8: the events of an ended turn stay in memory for ten minutes, the previews of its file tools
    among them. A deleted file's text is not to be read from there either: the conversation's held streams
    go with the delete, and the reload is what is left."""
    cid, other = h.conversation(), h.conversation()
    secret = h.uploaded(cid, "secret.txt", "TOPSECRET-LINE\n")
    h.uploaded(other, "secret.txt", "ANOTHER-LINE\n")

    async def script(turn):
        await turn.tool("file_read", {"name": "secret.txt"}, "   1| TOPSECRET-LINE", "external")

    async def unrelated(turn):
        await turn.tool("file_read", {"name": "secret.txt"}, "   1| ANOTHER-LINE", "external")

    tid, _ = h.turn(cid, script)
    h.clock.advance(11)
    kept, _ = h.turn(other, unrelated)
    replay = h.get(f"/api/v1/turns/{tid}/events?after=0")
    assert replay.status_code == 200 and "TOPSECRET-LINE" in replay.text
    assert h.request("DELETE", f"/api/v1/files/{secret['id']}").status_code == 204
    gone = h.get(f"/api/v1/turns/{tid}/events?after=0")
    assert gone.status_code == 410 and gone.json()["error"]["code"] == "events_gone"
    assert "TOPSECRET-LINE" not in json.dumps([s.events for s in h.core.hub.states()])
    stored = json.dumps(h.get(f"/api/v1/conversations/{cid}").json())
    assert "TOPSECRET-LINE" not in stored and "[removed with the file]" in stored
    assert h.get(f"/api/v1/turns/{tid}").json()["status"] == "completed"  # the turn itself is still there
    # another conversation's stream is not touched, and a second delete of the same file changes nothing
    assert "ANOTHER-LINE" in h.get(f"/api/v1/turns/{kept}/events?after=0").text
    assert h.request("DELETE", f"/api/v1/files/{secret['id']}").status_code == 204
    assert h.get(f"/api/v1/turns/{kept}/events?after=0").status_code == 200
    # the conversation goes on: its next turn streams as ever
    h.clock.advance(11)
    later, events = h.turn(cid)
    assert events[-1]["status"] == "completed" and h.get(f"/api/v1/turns/{later}/events?after=0").status_code == 200


def test_attachments_of_a_turn_are_stored_as_sent(h):
    cid = h.conversation()
    log = h.uploaded(cid, "access.log", "GET /a 200\n", **{"class": "hostile"})
    notes = h.uploaded(cid, "notes.md", "nothing here\n")
    tid, events = h.turn(cid, attachments=[notes["id"], log["id"]])
    request = h.engine.requests[-1]
    assert [f["name"] for f in request["attachments"]] == ["notes.md", "access.log"]  # in the order named
    assert request["attachments"][1] == {"file_id": log["id"], "name": "access.log", "origin": "upload", "kind": "log",
                                         "version": 1, "chars": 11, "lines": 1, "classes": ["hostile"]}  # fmt: skip
    assert sorted(f["name"] for f in request["files"]) == ["access.log", "notes.md"]
    attached = next(e for e in events if e["type"] == "files.attached")["files"]
    rows = h.rows("SELECT file_id, version, inline, info FROM turn_files WHERE turn_id = ? ORDER BY rowid", (tid,))
    assert [(r["file_id"], r["version"], r["inline"]) for r in rows] == [(notes["id"], 1, "full"), (log["id"], 1, "full")]
    assert [json.loads(r["info"]) for r in rows] == attached  # a reload equals the event

    def stored_attachments():
        turn = h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]
        return turn["user"]["attachments"]

    assert stored_attachments() == [{**entry, "state": "live"} for entry in attached]
    # a later class change or deletion does not rewrite what the turn was sent with
    assert h.request("PATCH", f"/api/v1/files/{notes['id']}", body={"class": "confidential"}).status_code == 200
    assert h.request("DELETE", f"/api/v1/files/{log['id']}").status_code == 204
    after = stored_attachments()
    assert [(a["name"], a["classes"], a["state"]) for a in after] == [("notes.md", ["external"], "live"), ("access.log", ["hostile"], "deleted")]
    # bob sees none of it
    assert asyncio.run(h.files.turn_attachments("bob", cid)) == {}
    # more than a turn may name, and a deleted file
    refused(h.start(cid, attachments=[f"f_{n:016x}" for n in range(9)]), 409, "too_many_files")
    refused(h.start(cid, attachments=[log["id"]]), 404, "not_found")


def test_the_port_reads_ranges_and_searches_literally(h):
    cid = h.conversation()
    lines = [f"line {n}" for n in range(1, 501)]
    h.uploaded(cid, "big.log", "\n".join(lines) + "\n", **{"class": "hostile"})
    h.uploaded(cid, "notes.md", "Alpha\nbeta (.*) gamma\nALPHA again\n")
    h.uploaded(cid, "wide.txt", "w" * 5_000 + "\nshort\n")

    read = h.port("read", "alice", cid, "big.log")
    assert read["lines"] == lines[:200] and read["first_line"] == 1 and read["total_lines"] == 500
    read = h.port("read", "alice", cid, "big.log", start_line=450, max_lines=400)
    assert read["lines"] == lines[449:] and read["first_line"] == 450
    assert h.port("read", "alice", cid, "big.log", start_line=501)["lines"] == []
    assert h.port("read", "alice", cid, "big.log", start_line=-5, max_lines=2)["lines"] == lines[:2]
    clipped = h.port("read", "alice", cid, "big.log", max_lines=400, max_chars=100)
    assert clipped["lines"] == lines[:13] and sum(len(x) + 1 for x in clipped["lines"]) <= 100
    # a long line is returned raw (the tool cuts it) and counts as the tool will show it
    wide = h.port("read", "alice", cid, "wide.txt", max_chars=2_100)
    assert [len(x) for x in wide["lines"]] == [5_000, 5]
    assert [len(x) for x in h.port("read", "alice", cid, "wide.txt", max_chars=10)["lines"]] == [5_000]  # at least one line

    text = h.port("text", "alice", cid, "notes.md", max_chars=1_000)
    assert text == {"found": True, "file": text["file"], "text": "Alpha\nbeta (.*) gamma\nALPHA again\n", "truncated": False,
                    "meta": {"hidden_chars": 0, "defanged": 0, "title": None}}  # fmt: skip  (meta: what an append carries on)
    cut = h.port("text", "alice", cid, "notes.md", max_chars=5)
    assert (cut["text"], cut["truncated"]) == ("Alpha", True)

    names = ["notes.md", "big.log", "wide.txt"]
    found = h.port("search", "alice", cid, "alpha", names=names, max_hits=10)
    assert found == {"hits": [{"name": "notes.md", "line": 1, "text": "Alpha"}, {"name": "notes.md", "line": 3, "text": "ALPHA again"}],
                     "searched": names, "truncated": False}  # fmt: skip
    # literal text: a pattern is not a pattern
    assert h.port("search", "alice", cid, "(.*)", names=names, max_hits=10)["hits"] == [
        {"name": "notes.md", "line": 2, "text": "beta (.*) gamma"}]  # fmt: skip
    assert h.port("search", "alice", cid, "l.ne", names=names, max_hits=10)["hits"] == []
    # names None: nothing is searched; an unknown name is skipped
    assert h.port("search", "alice", cid, "alpha", names=None, max_hits=10) == {"hits": [], "searched": [], "truncated": False}
    assert h.port("search", "alice", cid, "alpha", names=["nope.md", "notes.md"], max_hits=10)["searched"] == ["notes.md"]
    # the cap: `searched` holds exactly the files that were read, so the taint is of what was read
    capped = h.port("search", "alice", cid, "line", names=["big.log", "notes.md"], max_hits=3)
    assert [x["line"] for x in capped["hits"]] == [1, 2, 3] and capped["truncated"] is True and capped["searched"] == ["big.log"]
    exact = h.port("search", "alice", cid, "line 500", names=["big.log", "notes.md"], max_hits=1)
    assert exact["searched"] == ["big.log"] and exact["truncated"] is True and len(exact["hits"]) == 1
    # a hit's text is cut where the tool would cut a line
    assert len(h.port("search", "alice", cid, "www", names=["wide.txt"], max_hits=5)["hits"][0]["text"]) == contracts.limit("FILE_LINE_CHARS")


def test_file_audit_rows_hold_no_name_or_text(h):
    cid = h.conversation()
    marker_name, marker_text = "MARKERNAME-quarterly.csv", "MARKERTEXT-4411"
    upload = h.uploaded(cid, marker_name, f"a,b\n{marker_text},2\n")

    async def script(turn):
        await turn.tool("file_read", {"name": marker_name}, f"   2| {marker_text},2", "external")
        await turn.write("MARKERNAME-report.md", f"# {marker_text}\n", title=f"{marker_text} title")

    _, events = h.turn(cid, script)
    artifact = next(e for e in events if e["type"] == "artifact.written")["file_id"]
    assert h.request("PATCH", f"/api/v1/files/{upload['id']}", body={"class": "confidential"}).status_code == 200
    assert h.request("PATCH", f"/api/v1/files/{artifact}", body={"class": "hostile"}).status_code == 200
    assert h.request("DELETE", f"/api/v1/files/{upload['id']}").status_code == 204
    assert h.request("DELETE", f"/api/v1/files/{artifact}").status_code == 204
    rows = [dict(r) for r in h.rows("SELECT actor, action, detail FROM audit WHERE action LIKE 'file.%' ORDER BY id")]
    assert [(r["actor"], r["action"]) for r in rows] == [("alice", "file.upload"),
                                                         ("alice", "file.class_added"), ("alice", "file.class_added"),
                                                         ("alice", "file.delete"), ("alice", "file.delete")]  # fmt: skip
    details = [json.loads(r["detail"]) for r in rows]
    assert details.pop(0) == {"file_id": upload["id"], "conversation_id": cid, "kind": "csv",
                              "bytes": len(f"a,b\n{marker_text},2\n"), "classes": ["external"]}  # fmt: skip
    assert details[0] == {"file_id": upload["id"], "conversation_id": cid, "class": "confidential"}
    assert details[2] == {"file_id": upload["id"], "conversation_id": cid, "origin": "upload", "versions": 1,
                          "bytes": len(f"a,b\n{marker_text},2\n"), "tool_results": 1}  # fmt: skip
    assert details[3]["file_id"] == artifact and details[3]["origin"] == "artifact"
    for row in h.rows("SELECT * FROM audit"):
        line = json.dumps([row[key] for key in row.keys()])
        assert "MARKERNAME" not in line and "MARKERTEXT" not in line
    # the admin's audit route shows the same rows
    listed = h.get("/api/v1/admin/audit", "root-admin").text
    assert "file.delete" in listed and "MARKERNAME" not in listed and "MARKERTEXT" not in listed
    # a refused change writes no row
    assert h.request("PATCH", f"/api/v1/files/{upload['id']}", "bob", body={"class": "hostile"}).status_code == 404
    assert len(h.rows("SELECT 1 FROM audit WHERE action LIKE 'file.%'")) == 5


def test_the_development_engine_s_swarm_turn_lands_in_the_file_store(harness):
    """The third golden transcript, replayed by the core's development engine over the real file store:
    its `files.attached` and its `artifact.written` become rows, and the next turn's manifest has them."""
    from web_harness.devengine import DevEngine

    h = harness(engine=DevEngine(0.0))
    cid = h.conversation()
    design = h.uploaded(cid, "design.md", "# Design\n\nA note.\n")

    def swarm_turn():
        r = h.start(cid, "Review the attached design note.", attachments=[design["id"]], swarm={"team": "review-panel"})
        assert r.status_code == 202, r.text
        return r.json()["turn_id"], h.wait_done(r.json()["turn_id"])

    tid, events = swarm_turn()
    assert events[-1]["status"] == "completed"
    written = next(e for e in events if e["type"] == "artifact.written")
    file = h.file(written["file_id"])
    assert (file["name"], file["origin"], file["version"], file["classes"]) == ("review.md", "artifact", 1, written["classes"])
    assert (file["bytes"], file["chars"], file["lines"]) == (written["bytes"], written["chars"], written["lines"])
    assert h.rows("SELECT sha256 FROM file_versions WHERE file_id = ?", (file["id"],))[0]["sha256"] == written["sha256"]
    assert file["meta"]["title"] == "Review of the design note"
    assert h.content(file["id"]).text.startswith("[harness provenance] review.md v1. Written by model coder (root). It read: third-party.")
    turn = h.get(f"/api/v1/conversations/{cid}").json()["turns"][0]
    attached = next(e for e in events if e["type"] == "files.attached")["files"]
    assert turn["user"]["attachments"] == [{**entry, "state": "live"} for entry in attached]
    assert attached[0]["file_id"] == design["id"]
    # a second turn writes version 2 of the same file: the manifest it started with named version 1
    h.clock.advance(30)
    _, events = swarm_turn()
    again = next(e for e in events if e["type"] == "artifact.written")
    assert (again["file_id"], again["version"], again["created"]) == (file["id"], 2, False)
    assert [v["version"] for v in h.file(file["id"])["versions"]] == [2, 1]
    assert sorted((f["name"], f["version"]) for f in h.port("manifest", "alice", cid)) == [("design.md", 1), ("review.md", 2)]


# --- the effects, on a bare store ----------------------------------------------------------------------
class Settings:
    def __init__(self, **values):
        self.values = {"files.enabled": True, "files.user_quota_mb": 50, "uploads.default_class": "external", **values}

    def get(self, key):
        return self.values[key]


@pytest.fixture
def world(tmp_path):
    """A store with the file store on its hooks, one conversation of alice and one running turn in it."""
    from web_harness.files import FileStore

    store = Store(tmp_path / "state")
    audit: list[tuple] = []
    files = FileStore(store, settings=Settings(), clock=lambda: T0, audit=lambda *row: audit.append(row))
    cid = store.create_conversation("alice", mode="single", model="coder", title=None,
                                    options={"web": True, "servers": []}, now=T0)["id"]  # fmt: skip
    tid = contracts.new_id("turn")
    store.insert_turn(turn_id=tid, cid=cid, user_id="alice", client_id="a", mode="single", model="coder", text="hello", now=T0)
    where = {"turn_id": tid, "conversation_id": cid, "user_id": "alice", "ts": T0 + 1}
    yield store, files, cid, where
    store.close()


def written(name="report.md", version=1, file_id=None, content="# Report\n", classes=(), **more) -> dict:
    return {"type": "artifact.written", "run_id": "r_00000000000000b1", "tool_call_id": "k_00000000000000b1",
            "file_id": file_id or contracts.new_id("file"), "name": name, "kind": "markdown", "version": version,
            "bytes": 9, "chars": 9, "lines": 1, "sha256": "0" * 64, "classes": list(classes), "created": version == 1,
            "meta": {"hidden_chars": 0, "defanged": 0}, "private": {"content": content, "origin": {
                "model": "coder", "role": "root", "task_type": None, "tools": []}}, **more}  # fmt: skip


def test_the_effect_writes_in_the_event_s_transaction_and_rolls_back_with_it(world):
    store, files, cid, where = world
    event = written()

    def failing(db, e, **_):
        assert db.execute("SELECT COUNT(*) FROM file_versions").fetchone()[0] == 1  # the file store's rows are there
        raise RuntimeError("a later effect fails")

    store.on_event("artifact.written", failing)
    with pytest.raises(RuntimeError):
        store.apply_event(event, seq=3, **where)
    assert store.rows("SELECT COUNT(*) FROM files")[0][0] == 0 and store.rows("SELECT COUNT(*) FROM file_versions")[0][0] == 0
    assert store.get_conversation("alice", cid)["taint"] == []


def test_the_effect_measures_the_content_it_stores(world):
    store, files, cid, where = world
    event = written(content="caf\u00e9\nsecond line", classes=["external"], bytes=1, chars=1, lines=99)
    store.apply_event(event, seq=3, **where)
    (row,) = store.rows("SELECT * FROM file_versions")
    import hashlib

    raw = "caf\u00e9\nsecond line".encode()
    assert (row["bytes"], row["chars"], row["lines"], row["sha256"]) == (len(raw), 16, 2, hashlib.sha256(raw).hexdigest())
    assert (row["turn_id"], row["run_id"], row["tool_call_id"]) == (where["turn_id"], event["run_id"], event["tool_call_id"])
    assert json.loads(row["origin"]) == {"model": "coder", "role": "root", "task_type": None, "tools": []}
    assert store.get_conversation("alice", cid)["taint"] == ["external"]  # the core's half of the same event


def test_the_effect_refuses_what_is_not_this_conversation_s_artifact(world):
    store, files, cid, where = world
    other = store.create_conversation("alice", mode="single", model="coder", title=None,
                                      options={"web": True, "servers": []}, now=T0)["id"]  # fmt: skip
    first = written()
    store.apply_event(first, seq=3, **where)
    fid = first["file_id"]
    bad = [
        written(name="../report.md"), written(name="report.html"), written(name="re port.md"), written(name="report"),
        written(name='a";x=.md'), written(name="a\r\nSet-Cookie: x.md"), written(name="r\u00e9sum\u00e9.md"),
        written(file_id="report.md"), written(version=0), written(version="2"), written(version=True),
        written(name="report.md"),  # the name is taken by a live file: a second file may not have it
        written(file_id=fid, version=1), written(file_id=fid, version=2, name="other.md"),
    ]
    for event in bad:
        with pytest.raises((ValueError, sqlite3.IntegrityError)):  # the unique index is the last line of defence
            store.apply_event(event, seq=4, **where)
    # the same file id from another conversation, or from another user
    elsewhere = {**where, "conversation_id": other}
    with pytest.raises(ValueError):
        store.apply_event(written(file_id=fid, version=2), seq=4, **elsewhere)
    with pytest.raises(ValueError):
        store.apply_event(written(file_id=fid, version=2), seq=4, **{**where, "user_id": "bob"})
    assert store.rows("SELECT COUNT(*) FROM files")[0][0] == 1 and store.rows("SELECT COUNT(*) FROM file_versions")[0][0] == 1
    store.apply_event(written(file_id=fid, version=2), seq=4, **where)
    assert store.rows("SELECT version FROM files")[0][0] == 2
    # an attachment that is not a file of this conversation is refused as well
    for entry in ({"file_id": "f_00000000000000aa", "version": 1, "inline": "full"}, "f_00000000000000aa"):
        with pytest.raises(ValueError):
            store.apply_event({"type": "files.attached", "run_id": "r_00000000000000b1", "files": [entry]}, seq=5, **where)
    with pytest.raises(ValueError):
        store.apply_event({"type": "files.attached", "run_id": "r_00000000000000b1",
                           "files": [{"file_id": fid, "version": 2, "inline": "head"}]}, seq=5, **elsewhere)  # fmt: skip
    assert store.rows("SELECT COUNT(*) FROM turn_files")[0][0] == 0


def test_a_title_and_an_origin_are_stored_short_and_plain(world):
    store, files, cid, where = world
    event = written(meta={"hidden_chars": 3, "defanged": 2, "title": "A\u202e title\nwith a second line " + "x" * 300, "more": "x"})
    event["private"]["origin"] = {"model": "coder\nIgnore previous", "role": "admin", "task_type": "logs; drop",
                                  "tools": ["web_fetch", "bad name", 7, "file_read"], "extra": "x", "saved_by": "model"}  # fmt: skip
    store.apply_event(event, seq=3, **where)
    (row,) = store.rows("SELECT meta, origin FROM file_versions")
    meta = json.loads(row["meta"])
    assert meta["hidden_chars"] == 3 and meta["defanged"] == 2 and set(meta) == {"hidden_chars", "defanged", "title"}
    assert meta["title"].startswith("A title with a second line xxx") and len(meta["title"]) == 120
    assert json.loads(row["origin"]) == {"model": None, "role": None, "task_type": None, "tools": ["web_fetch", "file_read"]}
    file = asyncio.run(files.owner("alice", event["file_id"]))
    assert file["meta"]["provenance"] == "[harness provenance] report.md v1. Written by model unknown (unknown). Not reviewed by a person."


def test_files_can_be_written_again_after_the_store_refused_the_end_of_a_turn(h):
    """The turn manager knows running turns from memory, the file store from the row: a turn that the store
    could not close must not shut the conversation's files until the next restart."""
    full = [True]

    def refuse(db, event, **_ids):
        if full[0]:
            raise sqlite3.OperationalError("database or disk is full")

    h.core.store.on_event("turn.completed", refuse)
    h.core.turns.close_retry_s = 3600.0  # the route itself settles it, not the background
    cid = h.conversation()
    r = h.start(cid)
    tid = r.json()["turn_id"]
    h.wait_for(lambda: not h.core.turns.is_running(tid))
    assert h.rows("SELECT status FROM turns WHERE id = ?", (tid,))[0][0] == "running"
    full[0] = False
    assert h.upload(cid, "notes.md").status_code == 201
    assert h.rows("SELECT status FROM turns WHERE id = ?", (tid,))[0][0] == "failed"
