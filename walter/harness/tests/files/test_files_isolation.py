"""Isolation (7.7, section 14): a user never reaches another user's file, by any route or through the port."""

import asyncio

IDS = {"fid": "f_00000000000000aa", "cid": "c_00000000000000aa", "mid": "m_00000000000000aa"}


def test_files_of_another_user_are_404_on_every_route(h):
    cid = h.conversation("alice")
    tid, events = h.turn(cid)
    mid = next(e["message_id"] for e in events if e["type"] == "message.completed" and e["role"] == "assistant")
    mine = h.uploaded(cid, "notes.md", "alice's own notes\n")
    bobs = h.conversation("bob")
    fid = mine["id"]

    def not_found(r):
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", r.text

    # bob, on every route that names alice's file or her conversation
    not_found(h.get(f"/api/v1/conversations/{cid}/files", "bob"))  # list
    not_found(h.get(f"/api/v1/files/{fid}", "bob"))  # get
    not_found(h.get(f"/api/v1/files/{fid}/content", "bob"))  # content
    not_found(h.get(f"/api/v1/files/{fid}/content?raw=1", "bob"))
    not_found(h.request("PATCH", f"/api/v1/files/{fid}", "bob", body={"class": "hostile"}))  # patch
    not_found(h.request("DELETE", f"/api/v1/files/{fid}", "bob"))  # delete
    not_found(h.upload(cid, "mine.md", "bob's text\n", "bob"))  # upload into her conversation
    not_found(h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": mid, "name": "answer-1.md"}, "bob"))  # save-answer
    not_found(h.start(bobs, user="bob", attachments=[fid]))  # attach her file in his conversation
    not_found(h.start(cid, user="bob", attachments=[fid]))  # or in hers
    # her message saved into his conversation: the message is not of that conversation
    not_found(h.post(f"/api/v1/conversations/{bobs}/artifacts", {"message_id": mid, "name": "answer-1.md"}, "bob"))
    # ownership is the first answer: a request that is wrong in every other way is still 404, not 400 or 409
    not_found(h.request("PATCH", f"/api/v1/files/{fid}", "bob", body={"class": "no-such-class", "more": 1}))
    not_found(h.get(f"/api/v1/files/{fid}?version=abc", "bob"))
    not_found(h.get(f"/api/v1/files/{fid}/content?raw=7", "bob"))
    # an unknown id and an id that is not one are the same answer, for both
    for user in ("alice", "bob"):
        for path in (f"/api/v1/files/{IDS['fid']}", f"/api/v1/files/{IDS['fid']}/content", "/api/v1/files/notes.md",
                     "/api/v1/files/c_00000000000000aa", f"/api/v1/conversations/{IDS['cid']}/files"):  # fmt: skip
            not_found(h.get(path, user))
        not_found(h.request("PATCH", f"/api/v1/files/{IDS['fid']}", user, body={"class": "hostile"}))
        not_found(h.request("DELETE", f"/api/v1/files/{IDS['fid']}", user))
        not_found(h.upload(IDS["cid"], "a.md", "text\n", user))
        not_found(h.post(f"/api/v1/conversations/{IDS['cid']}/artifacts", {"message_id": mid, "name": "a.md"}, user))
    not_found(h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": IDS["mid"], "name": "a.md"}, "alice"))
    # nothing of bob's attempts changed anything, and alice reaches all of it
    assert h.file(fid)["classes"] == ["external"] and h.file(fid)["state"] == "live"
    assert h.content(fid).text == "alice's own notes\n"
    assert [f["id"] for f in h.listing(cid)["files"]] == [fid]
    assert h.listing(bobs, "bob")["files"] == []
    assert h.request("PATCH", f"/api/v1/files/{fid}", "alice", body={"class": "hostile"}).status_code == 200
    assert h.post(f"/api/v1/conversations/{cid}/artifacts", {"message_id": mid, "name": "answer-1.md"}).status_code == 201
    assert h.start(cid, attachments=[fid]).status_code == 202


def test_an_admin_reads_no_other_user_s_file(h):
    cid = h.conversation("alice")
    fid = h.uploaded(cid)["id"]
    for path in (f"/api/v1/files/{fid}", f"/api/v1/files/{fid}/content", f"/api/v1/conversations/{cid}/files"):
        assert h.get(path, "root-admin").status_code == 404


def test_a_file_of_a_deleted_conversation_is_404(h):
    cid = h.conversation()
    fid = h.uploaded(cid)["id"]
    assert h.request("DELETE", f"/api/v1/conversations/{cid}").status_code == 204
    for r in (h.get(f"/api/v1/files/{fid}"), h.get(f"/api/v1/files/{fid}/content"),
              h.get(f"/api/v1/conversations/{cid}/files"), h.request("DELETE", f"/api/v1/files/{fid}"),
              h.request("PATCH", f"/api/v1/files/{fid}", body={"class": "hostile"})):  # fmt: skip
        assert r.status_code == 404


def test_the_port_finds_no_file_of_another_user_or_another_conversation(h):
    """16.3: `found: false` for another user's and another conversation's file alike, and for a deleted
    or unknown one: the same answer for all, so a tool can say one line for all (F3)."""
    cid, other = h.conversation("alice"), h.conversation("alice")
    bobs = h.conversation("bob")
    h.uploaded(cid, "access.log", "GET /index 200\nGET /admin 403\n", **{"class": "hostile"})
    gone = h.uploaded(cid, "gone.md", "soon deleted\n")
    assert h.request("DELETE", f"/api/v1/files/{gone['id']}").status_code == 204

    found = h.port("read", "alice", cid, "access.log")
    assert found["found"] is True and found["lines"] == ["GET /index 200", "GET /admin 403"]
    assert found["file"]["classes"] == ["hostile"] and found["total_lines"] == 2 and found["first_line"] == 1
    missing = {"found": False, "file": None, "lines": [], "first_line": 1, "total_lines": 0}
    for user, conversation, name in (
        ("bob", cid, "access.log"),  # another user, her conversation
        ("bob", bobs, "access.log"),  # another user, his own conversation
        ("alice", other, "access.log"),  # the same user, another conversation
        ("alice", cid, "gone.md"),  # deleted
        ("alice", cid, "unknown.md"),
        ("alice", cid, "../access.log"),  # not a name
        ("alice", bobs, "access.log"),
    ):
        assert h.port("read", user, conversation, name) == missing, (user, conversation, name)
        assert h.port("text", user, conversation, name, max_chars=100) == {
            "found": False, "file": None, "text": "", "truncated": False}  # fmt: skip
        assert h.port("search", user, conversation, "GET", names=[name], max_hits=10) == {
            "hits": [], "searched": [], "truncated": False}  # fmt: skip
    assert h.port("manifest", "bob", cid) == [] and h.port("manifest", "alice", other) == []
    assert [f["name"] for f in h.port("manifest", "alice", cid)] == ["access.log"]
    # a write check tells bob nothing of her file either: for him the name is free
    assert h.port("check_write", "bob", bobs, "access.log", 10) == {"ok": True, "code": None, "message": "", "file": None}
    assert h.port("check_write", "alice", cid, "access.log", 10)["code"] == "name_taken"


def test_resolve_answers_404_for_every_id_that_is_not_a_live_file_of_this_conversation(h):
    from web_harness.contracts import HarnessError

    cid, other = h.conversation("alice"), h.conversation("alice")
    mine = h.uploaded(cid, "notes.md")
    elsewhere = h.uploaded(other, "elsewhere.md")
    bobs = h.uploaded(h.conversation("bob"), "bob.md", user="bob")
    gone = h.uploaded(cid, "gone.md")
    assert h.request("DELETE", f"/api/v1/files/{gone['id']}").status_code == 204

    def resolve(user, conversation, ids):
        return asyncio.run(h.files.resolve(user, conversation, ids))

    assert [f["file_id"] for f in resolve("alice", cid, [mine["id"]])] == [mine["id"]]
    assert resolve("alice", cid, []) == []
    for ids in ([elsewhere["id"]], [bobs["id"]], [gone["id"]], ["f_00000000000000aa"], ["nonsense"], [mine["id"], bobs["id"]]):
        try:
            resolve("alice", cid, ids)
        except HarnessError as exc:
            assert exc.code == "not_found" and exc.status == 404, ids
        else:
            raise AssertionError(f"resolved {ids}")
