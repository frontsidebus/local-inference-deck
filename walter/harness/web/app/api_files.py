"""The file routes (section 7.7).

Ownership first, as everywhere: a file id of another user, of a deleted conversation, or an unknown one is
404 before any other check, and no admin route reads another user's file. Every state-changing route runs
inside the turn manager's start lock and answers 409 `turn_running` while the conversation has a running
turn: a turn is the only writer of its conversation's files while it runs.

A file name is never part of a path, a URL or a log line: routes name files by id.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from . import uploads
from .api import fields, handler, identity_of, json_response, path_id, read_body
from .contracts import FILE_ID_RE, HarnessError, limit
from .files import not_found, turn_running

PATCH_CLASSES = ("confidential", "hostile")  # what the owner may add to a file later; never removed
DOWNLOAD_TYPE = "text/plain; charset=utf-8"  # whatever the extension and the kind
VERSION_DIGITS_MAX = 9


def routes(core) -> list[Route]:
    store, turns = core.store, core.turns

    def file_store():
        """The file store, or 409 while the core runs with its stand-in (no `files` module)."""
        files = core.files
        if not hasattr(files, "upload"):
            raise HarnessError("files_disabled", "files are switched off on this deployment")
        return files

    async def owned_conversation(request: Request) -> tuple[str, str]:
        ident = identity_of(request)
        cid = path_id(request, "cid", "conversation")
        if await store.a.get_conversation(ident.user_id, cid) is None:
            raise not_found()
        return ident.user_id, cid

    async def owned_file(request: Request) -> tuple[str, dict]:
        """(the user, the File) of the id in the path, or 404: unknown, another user's, or of a deleted
        conversation, all the same answer and before any other check."""
        ident = identity_of(request)
        file_id = request.path_params["fid"]
        owner = getattr(core.files, "owner", None)
        found = await owner(ident.user_id, file_id) if owner is not None and FILE_ID_RE.fullmatch(file_id) else None
        if found is None:
            raise not_found()
        return ident.user_id, found

    def query_version(request: Request) -> int | None:
        raw = request.query_params.get("version")
        if raw is None or raw == "":
            return None
        if not (raw.isascii() and raw.isdigit()) or len(raw) > VERSION_DIGITS_MAX or int(raw) < 1:
            raise HarnessError("bad_request", "version must be a whole number")
        return int(raw)

    async def writable(user_id: str, cid: str) -> None:
        """Called with the start lock held: no file is written while the conversation's turn runs. A turn
        that ended while the store refused its end is closed there first: the file store asks the row."""
        if turns.active_turn(cid) is not None:
            raise turn_running()
        await turns.settle(user_id)

    # --- reads ---------------------------------------------------------------------------------------
    async def list_files(request: Request) -> Response:
        user_id, cid = await owned_conversation(request)
        listing = getattr(core.files, "listing", None)
        if listing is None:  # the stand-in: a conversation holds no file
            return json_response({"files": [], "usage": {
                "bytes": 0, "max_bytes": int(core.settings.get("files.user_quota_mb")) * 1_048_576, "count": 0,
                "max_count": int(limit("FILES_PER_CONVERSATION")),
            }})  # fmt: skip
        return json_response(await listing(user_id, cid))

    async def get_file(request: Request) -> Response:
        user_id, found = await owned_file(request)
        return json_response(await core.files.describe(user_id, found["id"], query_version(request)))

    async def get_content(request: Request) -> Response:
        user_id, found = await owned_file(request)
        raw = request.query_params.get("raw", "0")
        if raw not in ("0", "1"):
            raise HarnessError("bad_request", "raw must be 0 or 1")
        body, headers = await core.files.content(user_id, found["id"], query_version(request), raw == "1")
        return Response(body, media_type=DOWNLOAD_TYPE, headers=headers)

    # --- writes: each inside the start lock, none while a turn runs ----------------------------------
    async def upload(request: Request) -> Response:
        try:
            user_id, cid = await owned_conversation(request)
            files = file_store()
            if not files.enabled():
                raise HarnessError("files_disabled", "files are switched off on this deployment")
            uploads.check_headers(request.headers)
            # counted while it is read, refused at the cap before it is parsed; a Content-Length over the
            # cap is refused before any byte is read
            body = fields(await read_body(request, int(limit("UPLOAD_BODY_BYTES"))),
                          {"name": str, "text": str, "class": str}, required=("name", "text"))  # fmt: skip
            item = uploads.intake(body["name"], body["text"], body.get("class"), core.settings.get("uploads.default_class"))
            async with turns.start_lock:
                await writable(user_id, cid)
                created = await files.upload(user_id, cid, item)
        except HarnessError as exc:
            core.metrics.inc("uploads_total", outcome=exc.code)
            raise
        core.metrics.inc("uploads_total", outcome="ok")
        core.metrics.inc("upload_bytes_total", created["bytes"])
        return json_response(created, 201)

    async def save_answer(request: Request) -> Response:
        user_id, cid = await owned_conversation(request)
        files = file_store()
        body = fields(await read_body(request), {"message_id": str, "name": str}, required=("message_id", "name"))
        async with turns.start_lock:
            await writable(user_id, cid)
            created = await files.save_answer(user_id, cid, body["message_id"], body["name"])
        return json_response(created, 201)

    async def patch_file(request: Request) -> Response:
        user_id, found = await owned_file(request)
        body = fields(await read_body(request), {"class": str}, required=("class",))
        if body["class"] not in PATCH_CLASSES:
            raise HarnessError("bad_request", "class must be one of " + ", ".join(PATCH_CLASSES))
        async with turns.start_lock:
            await writable(user_id, found["conversation_id"])
            changed = await core.files.add_class(user_id, found["id"], body["class"])
        return json_response(changed)

    async def delete_file(request: Request) -> Response:
        user_id, found = await owned_file(request)
        fields(await read_body(request), {})
        async with turns.start_lock:
            await writable(user_id, found["conversation_id"])
            await core.files.delete(user_id, found["id"])
            # The stored results that held its text are replaced (6.2); the events of the conversation's
            # ended turns, which the hub keeps for a while, would still replay their previews.
            core.hub.forget(found["conversation_id"])
        return Response(status_code=204)

    def route(path: str, fn, methods: list[str]) -> Route:
        return Route(path, handler(core, fn), methods=methods)

    return [
        route("/api/v1/conversations/{cid}/files", list_files, ["GET"]),
        route("/api/v1/conversations/{cid}/files", upload, ["POST"]),
        route("/api/v1/conversations/{cid}/artifacts", save_answer, ["POST"]),
        route("/api/v1/files/{fid}", get_file, ["GET"]),
        route("/api/v1/files/{fid}/content", get_content, ["GET"]),
        route("/api/v1/files/{fid}", patch_file, ["PATCH"]),
        route("/api/v1/files/{fid}", delete_file, ["DELETE"]),
    ]
