"""The file store (sections 6.2, 7.7, 9.12): uploads and artifacts as rows of the database.

It opens no database of its own and builds no path from a name: everything goes through the store's hooks
(16.3). `files`, `file_versions` and `turn_files` are written here and nowhere else:

- by the effects of `artifact.written` and `files.attached`, in the event's own transaction;
- by the routes of `api_files.py` (an upload, a saved answer, a class added, a deletion), each of which the
  route runs under the turn manager's start lock and which refuse while the conversation has a running turn;
- by the effect that runs when a conversation is deleted.

The engine reads through `FileStore.port`, the `Files` port of 16.3, which has no write method. Classes are
only ever joined. Every query names the user and the conversation.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from typing import Any, Callable

from .contracts import (
    ARTIFACT_EXTENSIONS,
    DATA_CLASSES,
    DOWNLOAD_CSP,
    FILE_ID_RE,
    FILE_NAME_RE,
    ID_PREFIX,
    ID_RE,
    HarnessError,
    artifact_text,
    extract_urls,
    file_kind,
    limit,
    new_id,
    strip_invisible,
    untrusted,
)
from .uploads import Upload, free_name, measure, split_lines, storable, utf8

MIB = 1_048_576
MINUTE_S = 60.0
REMOVED_WITH_FILE = "[removed with the file]"
SAVE_EXTENSIONS = (".md", ".txt")  # what "save as file" may be named (9.12)
PROVENANCE_IN_BODY = ("markdown", "text")  # the kinds whose download starts with the provenance line
TITLE_MAX_CHARS = 120
ORIGIN_TOOLS_MAX = 50
CSV_DELIMITERS = (",", ";", "\t")  # what a spreadsheet program divides a table at, by file type and locale
CELL_BLANKS = " \t\r\u00a0"  # what a program may trim in front of a cell's value
READ_STATUSES_NOT = ("denied", "error")  # a file tool call with one of these gave the model no file text
CLASS_WORDS = {
    "confidential": "local-only", "private": "private", "hostile": "attacker-written", "external": "third-party",
    "internal": "internal",
}  # fmt: skip
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,95}\Z")
_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_FILE_SQL = (
    "SELECT f.*, v.bytes AS v_bytes, v.chars AS v_chars, v.lines AS v_lines, v.meta AS v_meta, v.origin AS v_origin "
    "FROM files f LEFT JOIN file_versions v ON v.file_id = f.id AND v.version = f.version "
)
# a file of this user in a conversation of this user that was not deleted: the `owned_file` of 7.7
_OWNED_SQL = (
    _FILE_SQL + "JOIN conversations c ON c.id = f.conversation_id "
    "WHERE f.id = ? AND f.user_id = ? AND c.user_id = ? AND c.deleted IS NULL"
)

Query = Callable[..., list]


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _load(text: Any, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def class_set(value: Any) -> set[str]:
    """The data classes in a stored or reported value; anything that is not a class is dropped."""
    if isinstance(value, str):
        value = _load(value, [])
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {c for c in value if isinstance(c, str) and c in DATA_CLASSES}


def class_list(classes) -> list[str]:
    return sorted(class_set(classes))


def not_found() -> HarnessError:
    return HarnessError("not_found", "not found")


def turn_running() -> HarnessError:
    return HarnessError("turn_running", "the conversation has a running turn; files change when it has ended")


# --- what a download is (7.7, 9.12) ------------------------------------------------------------------
def provenance(name: str, version: int, origin: Any, classes) -> str:
    """The provenance line of an artifact: one ASCII line, built from the stored origin (model id, role, task
    type), the version and the classes in words. Never from the content or the title."""
    origin = origin if isinstance(origin, dict) else {}
    model = origin.get("model")
    model = model if isinstance(model, str) and _MODEL_RE.match(model) else "unknown"
    role = origin.get("role") if origin.get("role") in ("root", "worker") else "unknown"
    task = origin.get("task_type")
    who = f"{role}, task {task}" if isinstance(task, str) and _WORD_RE.match(task) else role
    safe_name = name if FILE_NAME_RE.match(name) else "file"
    parts = [f"[harness provenance] {safe_name} v{int(version)}.", f"Written by model {model} ({who})."]
    words = [CLASS_WORDS[c] for c in DATA_CLASSES if c in class_set(classes)]
    if words:
        parts.append("It read: " + ", ".join(words) + ".")
    parts.append("Saved from an answer by the user." if origin.get("saved_by") == "user" else "Not reviewed by a person.")
    return " ".join(parts)


def _cells_re(delimiter: str) -> re.Pattern:
    stop = re.escape(delimiter) + r"\n"
    # One cell and what ends it, in the server's own grammar: a cell whose first character is a quote runs to
    # its closing quote ("" is a quote; without one, to the end of the text) and takes whatever stands behind
    # that up to the delimiter; any other cell is the text up to the delimiter. Every text parses.
    return re.compile(rf'(?:"((?:[^"]|"")*)(?:"|\Z)([^{stop}]*)|([^{stop}]*))({re.escape(delimiter)}|\n|\Z)')


_CELLS = {delimiter: _cells_re(delimiter) for delimiter in CSV_DELIMITERS}
_SEP_LINE_RE = re.compile(r"[ \t\"']*sep[ \t]*=([^\n]?)[^\n]*(?:\n|\Z)", re.IGNORECASE)  # a program's own directive
_PIECE_RE = re.compile(r"([,;\t\n\r])")


def _inert_piece(piece: str) -> str:
    seen = piece.lstrip(CELL_BLANKS)
    return piece if not seen or seen[0].isalnum() or seen[0] == "'" else "'" + piece


def _inert(cell: str) -> str:
    """A cell as no spreadsheet program runs it. An allow-list, so that what a program takes for the start of
    a formula is not guessed: a value stays as it is when, behind its blanks, it is empty or starts with a
    letter, a digit or an apostrophe; any other value gets an apostrophe in front (`-3` too: a minus starts
    a formula). The same holds for every part of the cell behind a comma, a semicolon, a tab or a line end
    inside it: to a program that divides the table at another character than the server did, or that does
    not know the quotes, that part is a cell of its own."""
    if not _PIECE_RE.search(cell):
        return _inert_piece(cell)
    parts = _PIECE_RE.split(cell)
    parts[::2] = map(_inert_piece, parts[::2])
    return "".join(parts)


def _delimiter(text: str, name: str) -> tuple[str, str]:
    """(the delimiter the file is read with, the text without its leading `sep=` lines). A `.tsv` file's
    cells are divided by tabs. Any other file's by what its `sep=` line names, when that is a comma, a
    semicolon or a tab, and else by the one of comma and semicolon that its first line holds more of."""
    named = None
    found = _SEP_LINE_RE.match(text)
    while found:  # every one of them: the second would be the first line of what is sent
        named, text = named or found.group(1), text[found.end() :]
        found = _SEP_LINE_RE.match(text)
    if name.lower().endswith(".tsv"):
        return "\t", text
    if named in CSV_DELIMITERS:
        return named, text
    first = text.partition("\n")[0]
    return (";" if first.count(";") > first.count(",") else ","), text


def neutralise(text: str, name: str = "") -> str:
    """A table as no spreadsheet program runs any of it (7.7). The text is not patched where a formula is
    suspected: it is read once, with the server's own grammar (`_delimiter`, `_cells_re`), and written again
    in one canonical form. Every cell is quoted, nothing stands outside the quotes but the delimiter and the
    line end, a leading `sep=` line (which tells a program to divide at a character of the writer's choice)
    is left out, and every value is made inert by an allow-list (`_inert`). However a program then divides
    the text, at commas, semicolons or tabs, whatever it trims and whether or not it knows the quotes, each
    of its cells starts where one of the server's values or parts starts, and none of those starts a formula.
    An empty line stays an empty line; a text that is already in this form comes back as it is."""
    delimiter, text = _delimiter(text, name)
    out: list[str] = []
    row: list[str] = []
    pos, size = 0, len(text)
    cells = _CELLS[delimiter]
    while pos < size:
        found = cells.match(text, pos)
        quoted, behind, bare, end = found.groups()
        cell = bare if quoted is None else quoted.replace('""', '"') + behind
        row.append('"' + _inert(cell).replace('"', '""') + '"')
        pos = found.end()
        if end == delimiter:
            if pos < size:
                continue
            row.append('""')  # the empty cell behind a last delimiter
        blank = quoted is None and not bare and len(row) == 1
        out.append("" if blank else delimiter.join(row))
        row = []
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def download_body(*, origin: str, kind: str, name: str, classes, text: str, raw: bool, line: str | None) -> str:
    """What `GET .../content` sends, by origin and kind (the table of 7.7). `raw` never switches a
    protection off for model-written content: for an artifact it only leaves out the provenance line."""
    if origin == "artifact":
        if kind == "csv" and untrusted(classes):
            return neutralise(text, name)
        if kind in PROVENANCE_IN_BODY and not raw and line:
            return f"{line}\n\n{text}"
        return text
    if kind == "csv" and untrusted(classes) and not raw:
        return neutralise(text, name)
    return text  # any other upload, and a raw one: the user's own bytes


# --- shapes ------------------------------------------------------------------------------------------
def file_info(row: sqlite3.Row) -> dict:
    """The FileInfo of 16.3."""
    return {
        "file_id": row["id"], "name": row["name"], "origin": row["origin"], "kind": row["kind"],
        "version": int(row["version"]), "chars": int(row["v_chars"] or 0), "lines": int(row["v_lines"] or 0),
        "classes": class_list(row["classes"]),
    }  # fmt: skip


def _meta(stored: Any) -> dict:
    meta = stored if isinstance(stored, dict) else _load(stored, {})
    meta = meta if isinstance(meta, dict) else {}
    title = meta.get("title")
    return {
        "hidden_chars": int(meta.get("hidden_chars") or 0), "defanged": int(meta.get("defanged") or 0),
        "title": title if isinstance(title, str) and title else None,
    }  # fmt: skip


def file_object(row: sqlite3.Row) -> dict:
    """The File object of 7.7: the file with the numbers of its current version. An artifact's `meta` also
    carries the provenance line, the same words the download sends, so nothing depends on reading a header."""
    meta = _meta(row["v_meta"])
    if row["origin"] == "artifact":
        meta["provenance"] = provenance(row["name"], row["version"], _load(row["v_origin"], {}), row["classes"])
    return {
        "id": row["id"], "conversation_id": row["conversation_id"], "origin": row["origin"], "name": row["name"],
        "kind": row["kind"], "classes": class_list(row["classes"]), "version": int(row["version"]),
        "bytes": int(row["v_bytes"] or 0), "chars": int(row["v_chars"] or 0), "lines": int(row["v_lines"] or 0),
        "state": row["state"], "meta": meta, "created": row["created"], "updated": row["updated"],
    }  # fmt: skip


def _clean_meta(meta: Any) -> dict:
    """An event's meta as it is stored: the two counts and a one-line title."""
    meta = meta if isinstance(meta, dict) else {}
    out = {"hidden_chars": 0, "defanged": 0}
    for key in out:
        value = meta.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            out[key] = value
    title = meta.get("title")
    if isinstance(title, str):
        title = " ".join(strip_invisible(title)[0].split())[:TITLE_MAX_CHARS]
        if title:
            out["title"] = storable(title)
    return out


def _clean_origin(origin: Any) -> dict:
    """An event's origin as it is stored: `{"model", "role", "task_type", "tools"}`, each a short string."""
    origin = origin if isinstance(origin, dict) else {}
    model, role, task = origin.get("model"), origin.get("role"), origin.get("task_type")
    tools = origin.get("tools") if isinstance(origin.get("tools"), (list, tuple)) else []
    out = {
        "model": model if isinstance(model, str) and _MODEL_RE.match(model) else None,
        "role": role if role in ("root", "worker") else None,
        "task_type": task if isinstance(task, str) and _WORD_RE.match(task) else None,
        "tools": [t for t in tools if isinstance(t, str) and _WORD_RE.match(t)][:ORIGIN_TOOLS_MAX],
    }  # fmt: skip
    if origin.get("saved_by") == "user":
        out["saved_by"] = "user"
    return out


class FilePort:
    """The `Files` port of 16.3: how the engine reads. No write method; a file is found by user,
    conversation and name, and a foreign, deleted or unknown one is simply not found."""

    def __init__(self, files: "FileStore"):
        self._files = files

    async def manifest(self, user_id: str, conversation_id: str) -> list[dict]:
        return await asyncio.to_thread(self._files.manifest_now, user_id, conversation_id)

    async def read(self, user_id: str, conversation_id: str, name: str, *, version: int | None = None,
                   start_line: int = 1, max_lines: int = 200, max_chars: int = 16_000) -> dict:  # fmt: skip
        return await asyncio.to_thread(
            self._files.read_now, user_id, conversation_id, name, version, start_line, max_lines, max_chars
        )

    async def text(self, user_id: str, conversation_id: str, name: str, *, max_chars: int) -> dict:
        return await asyncio.to_thread(self._files.text_now, user_id, conversation_id, name, max_chars)

    async def search(self, user_id: str, conversation_id: str, query: str, *, names: list[str] | None,
                     max_hits: int) -> dict:  # fmt: skip
        return await asyncio.to_thread(self._files.search_now, user_id, conversation_id, query, names, max_hits)

    async def check_write(self, user_id: str, conversation_id: str, name: str, new_bytes: int) -> dict:
        return await asyncio.to_thread(self._files.check_write_now, user_id, conversation_id, name, new_bytes)


class FileStore:
    def __init__(self, store, *, settings, clock: Callable[[], float], audit: Callable[[str, str, dict], None]):
        self.store, self.settings, self.clock, self._audit = store, settings, clock, audit
        self.port = FilePort(self)
        store.on_event("artifact.written", self._on_artifact_written)
        store.on_event("files.attached", self._on_files_attached)
        store.on_delete_conversation(self._on_delete_conversation)

    # --- settings and limits -------------------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.settings.get("files.enabled"))

    def quota_bytes(self) -> int:
        return int(self.settings.get("files.user_quota_mb")) * MIB

    def _require_enabled(self) -> None:
        if not self.enabled():
            raise HarnessError("files_disabled", "files are switched off on this deployment")

    # --- reads shared by everything ------------------------------------------------------------------
    @staticmethod
    def _in(db: sqlite3.Connection) -> Query:
        """A query function over the connection of an open transaction."""
        return lambda sql, args=(): db.execute(sql, args).fetchall()

    @staticmethod
    def _held(q: Query, user_id: str) -> int:
        """The bytes of all content the user still holds: what the quota counts."""
        return int(q("SELECT COALESCE(SUM(bytes), 0) FROM file_versions WHERE user_id = ? AND content IS NOT NULL",
                     (user_id,))[0][0])  # fmt: skip

    @staticmethod
    def _live(q: Query, user_id: str, cid: str) -> list[sqlite3.Row]:
        return q(
            _FILE_SQL + "JOIN conversations c ON c.id = f.conversation_id WHERE f.conversation_id = ? AND f.user_id = ? "
            "AND c.user_id = ? AND c.deleted IS NULL AND f.state = 'live' ORDER BY f.created, f.rowid",
            (cid, user_id, user_id),
        )

    @staticmethod
    def _named(q: Query, user_id: str, cid: str, name: Any) -> sqlite3.Row | None:
        """The live file of that name in this conversation of this user, or None."""
        if not isinstance(name, str) or not FILE_NAME_RE.match(name):
            return None
        rows = q(
            _FILE_SQL + "JOIN conversations c ON c.id = f.conversation_id WHERE f.conversation_id = ? AND f.user_id = ? "
            "AND c.user_id = ? AND c.deleted IS NULL AND f.state = 'live' AND f.name = ?",
            (cid, user_id, user_id, name),
        )
        return rows[0] if rows else None

    @staticmethod
    def _owned(q: Query, user_id: str, file_id: Any) -> sqlite3.Row | None:
        if not isinstance(file_id, str) or not FILE_ID_RE.match(file_id):
            return None
        rows = q(_OWNED_SQL, (file_id, user_id, user_id))
        return rows[0] if rows else None

    def _conversation(self, db: sqlite3.Connection, user_id: str, cid: str) -> None:
        """Inside a transaction of a state-changing route: the conversation is this user's and not deleted
        (404), and it has no running turn (409). No file is written while a turn runs (7.7, step 0)."""
        row = db.execute(
            "SELECT 1 FROM conversations WHERE id = ? AND user_id = ? AND deleted IS NULL", (cid, user_id)
        ).fetchone()
        if row is None:
            raise not_found()
        if self.store.running_turn(db, cid) is not None:
            raise turn_running()

    # --- the port, synchronous halves ----------------------------------------------------------------
    def manifest_now(self, user_id: str, cid: str) -> list[dict]:
        return [file_info(row) for row in self._live(self.store.rows, user_id, cid)]

    def _version_text(self, file_id: str, version: int) -> str | None:
        rows = self.store.rows("SELECT content FROM file_versions WHERE file_id = ? AND version = ?", (file_id, version))
        return rows[0]["content"] if rows else None

    def read_now(self, user_id: str, cid: str, name: str, version: int | None, start_line: int, max_lines: int,
                 max_chars: int) -> dict:  # fmt: skip
        """Raw lines of one version. `found` is false for an unknown, deleted or foreign file (`file` null),
        and for a version that does not exist or no longer has its content (`file` set)."""
        start = max(1, int(start_line)) if isinstance(start_line, int) else 1
        missing = {"found": False, "file": None, "lines": [], "first_line": start, "total_lines": 0}
        row = self._named(self.store.rows, user_id, cid, name)
        if row is None:
            return missing
        info = file_info(row)
        wanted = info["version"] if version is None else version
        text = self._version_text(row["id"], wanted) if isinstance(wanted, int) and not isinstance(wanted, bool) else None
        if text is None:
            return {**missing, "file": info}
        lines = split_lines(text)
        line_cap = int(limit("FILE_LINE_CHARS"))
        out: list[str] = []
        used = 0
        for line in lines[start - 1 : start - 1 + max(0, int(max_lines))]:
            used += min(len(line), line_cap) + 1  # as the tool will show it: a long line is cut there
            if out and used > max_chars:
                break
            out.append(line)
        return {"found": True, "file": info, "lines": out, "first_line": start, "total_lines": len(lines)}

    def text_now(self, user_id: str, cid: str, name: str, max_chars: int) -> dict:
        row = self._named(self.store.rows, user_id, cid, name)
        text = self._version_text(row["id"], int(row["version"])) if row is not None else None
        if row is None or text is None:
            return {"found": False, "file": None, "text": "", "truncated": False}
        cap = max(0, int(max_chars))
        # `meta`: what the current version says of itself, which an append carries on to the next one
        return {"found": True, "file": file_info(row), "text": text[:cap], "truncated": len(text) > cap,
                "meta": _meta(row["v_meta"])}  # fmt: skip

    def search_now(self, user_id: str, cid: str, query: str, names: list[str] | None, max_hits: int) -> dict:
        """A literal, case-insensitive search of the current versions of the named files, in the order
        named. `searched` holds exactly the files that were read, with or without a hit: a file the search
        did not reach before `max_hits` is not in it. No regular expression is ever built from the query."""
        out: dict = {"hits": [], "searched": [], "truncated": False}
        if names is None or not isinstance(query, str) or not query:
            return out
        needle = query.lower()
        line_cap = int(limit("FILE_LINE_CHARS"))
        cap = max(0, int(max_hits))
        for name in dict.fromkeys(names):
            row = self._named(self.store.rows, user_id, cid, name)
            text = self._version_text(row["id"], int(row["version"])) if row is not None else None
            if text is None:
                continue
            if len(out["hits"]) >= cap:
                out["truncated"] = True  # this file was not read: it is not among the searched
                break
            out["searched"].append(row["name"])
            if needle not in text.lower():
                continue
            for number, line in enumerate(split_lines(text), start=1):
                if needle in line.lower():
                    if len(out["hits"]) >= cap:
                        out["truncated"] = True
                        break
                    out["hits"].append({"name": row["name"], "line": number, "text": line[:line_cap]})
        return out

    def _check_write(self, q: Query, user_id: str, cid: str, name: str, new_bytes: int) -> dict:
        row = self._named(q, user_id, cid, name)
        if row is not None and row["origin"] != "artifact":
            return {"ok": False, "code": "name_taken", "file": None,
                    "message": f"{row['name']} is an uploaded file; choose another name"}  # fmt: skip
        info = file_info(row) if row is not None else None
        if row is None:
            cap = int(limit("FILES_PER_CONVERSATION"))
            if len(self._live(q, user_id, cid)) >= cap:
                return {"ok": False, "code": "too_many_files", "file": None,
                        "message": f"this conversation already holds {cap} files; delete one first"}  # fmt: skip
        if self._held(q, user_id) + max(0, int(new_bytes)) > self.quota_bytes():
            return {"ok": False, "code": "file_quota", "file": info,
                    "message": f"your stored files would pass {int(self.settings.get('files.user_quota_mb'))} MB; "
                               "delete a file first"}  # fmt: skip
        return {"ok": True, "code": None, "message": "", "file": info}

    def check_write_now(self, user_id: str, cid: str, name: str, new_bytes: int) -> dict:
        return self._check_write(self.store.rows, user_id, cid, name, new_bytes)

    # --- what the core calls (16.3) ------------------------------------------------------------------
    async def manifest(self, user_id: str, cid: str) -> list[dict]:
        return await asyncio.to_thread(self.manifest_now, user_id, cid)

    def resolve_now(self, user_id: str, cid: str, file_ids: list[str]) -> list[dict]:
        ids = list(dict.fromkeys(file_ids))
        if not ids:
            return []
        out = []
        for file_id in ids:  # ownership before any other answer: a foreign, deleted or unknown id is 404
            row = self._owned(self.store.rows, user_id, file_id)
            if row is None or row["conversation_id"] != cid or row["state"] != "live":
                raise not_found()
            out.append(file_info(row))
        if len(ids) > limit("FILES_PER_TURN"):
            raise HarnessError("too_many_files", f"a turn may name at most {int(limit('FILES_PER_TURN'))} files")
        self._require_enabled()
        return out

    async def resolve(self, user_id: str, cid: str, file_ids: list[str]) -> list[dict]:
        """[FileInfo] for a turn's attachments, in the order named. HarnessError not_found,
        too_many_files, files_disabled."""
        return await asyncio.to_thread(self.resolve_now, user_id, cid, file_ids)

    def turn_attachments_now(self, user_id: str, cid: str) -> dict[str, list[dict]]:
        rows = self.store.rows(
            "SELECT tf.turn_id, tf.info, f.state FROM turn_files tf JOIN files f ON f.id = tf.file_id "
            "JOIN turns t ON t.id = tf.turn_id WHERE t.conversation_id = ? AND t.user_id = ? AND f.user_id = ? "
            "ORDER BY tf.rowid",
            (cid, user_id, user_id),
        )
        out: dict[str, list[dict]] = {}
        for row in rows:
            info = _load(row["info"], {})
            if isinstance(info, dict):
                out.setdefault(row["turn_id"], []).append({**info, "state": row["state"]})
        return out

    async def turn_attachments(self, user_id: str, cid: str) -> dict[str, list[dict]]:
        """turn id -> the entries of `files.attached` as stored, each with the file's state of this moment."""
        return await asyncio.to_thread(self.turn_attachments_now, user_id, cid)

    # --- what the routes read ------------------------------------------------------------------------
    def owner_now(self, user_id: str, file_id: str) -> dict | None:
        row = self._owned(self.store.rows, user_id, file_id)
        return file_object(row) if row is not None else None

    async def owner(self, user_id: str, file_id: str) -> dict | None:
        """The File of this id when it is this user's, in a conversation that still exists; else None."""
        return await asyncio.to_thread(self.owner_now, user_id, file_id)

    def list_now(self, user_id: str, cid: str) -> dict:
        rows = self.store.rows(
            _FILE_SQL + "JOIN conversations c ON c.id = f.conversation_id WHERE f.conversation_id = ? AND f.user_id = ? "
            "AND c.user_id = ? AND c.deleted IS NULL ORDER BY f.updated DESC, f.rowid DESC",
            (cid, user_id, user_id),
        )
        usage = {
            "bytes": self._held(self.store.rows, user_id), "max_bytes": self.quota_bytes(),
            "count": sum(1 for row in rows if row["state"] == "live"), "max_count": int(limit("FILES_PER_CONVERSATION")),
        }  # fmt: skip
        return {"files": [file_object(row) for row in rows], "usage": usage}

    async def listing(self, user_id: str, cid: str) -> dict:
        """`{"files": [File], "usage"}` of a conversation: newest first, deleted ones included."""
        return await asyncio.to_thread(self.list_now, user_id, cid)

    def _versions(self, q: Query, file_id: str) -> list[sqlite3.Row]:
        return q("SELECT * FROM file_versions WHERE file_id = ? ORDER BY version DESC", (file_id,))

    def describe_now(self, user_id: str, file_id: str, version: int | None) -> dict:
        row = self._owned(self.store.rows, user_id, file_id)
        if row is None:
            raise not_found()
        versions = self._versions(self.store.rows, row["id"])
        wanted = int(row["version"]) if version is None else version
        chosen = next((v for v in versions if v["version"] == wanted), None)
        if chosen is None:
            raise not_found()
        text = chosen["content"] or ""
        cap = int(limit("FILE_PREVIEW_CHARS"))
        out = file_object(row)
        if wanted != int(row["version"]):
            # `meta` is of the version that is shown: its title, its counts and the line its download starts with
            out["meta"] = _meta(chosen["meta"])
            if row["origin"] == "artifact":
                name = row["name"] if FILE_NAME_RE.match(row["name"]) else "file.txt"
                out["meta"]["provenance"] = provenance(name, wanted, _load(chosen["origin"], {}), row["classes"])
        out["versions"] = [{
            "version": v["version"], "bytes": v["bytes"], "chars": v["chars"], "lines": v["lines"],
            "classes": class_list(v["classes"]), "run_id": v["run_id"], "turn_id": v["turn_id"],
            "created": v["created"], "has_content": v["content"] is not None,
        } for v in versions]  # fmt: skip
        out["preview"] = {"text": text[:cap], "truncated": len(text) > cap}
        return out

    async def describe(self, user_id: str, file_id: str, version: int | None = None) -> dict:
        """The File with its versions and the preview of one version (the current one unless named)."""
        return await asyncio.to_thread(self.describe_now, user_id, file_id, version)

    def content_now(self, user_id: str, file_id: str, version: int | None, raw: bool) -> tuple[bytes, dict[str, str]]:
        row = self._owned(self.store.rows, user_id, file_id)
        if row is None:
            raise not_found()
        wanted = int(row["version"]) if version is None else version
        rows = self.store.rows("SELECT * FROM file_versions WHERE file_id = ? AND version = ?", (row["id"], wanted))
        if not rows or rows[0]["content"] is None:
            raise not_found()
        name = row["name"] if FILE_NAME_RE.match(row["name"]) else "file.txt"
        headers = {
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Security-Policy": DOWNLOAD_CSP,
            "X-Content-Type-Options": "nosniff",
        }
        line = None
        if row["origin"] == "artifact":
            line = provenance(name, wanted, _load(rows[0]["origin"], {}), row["classes"])
            headers["X-Harness-Provenance"] = line.encode("ascii", "replace").decode("ascii")
        body = download_body(origin=row["origin"], kind=row["kind"], name=name, classes=class_set(row["classes"]),
                             text=rows[0]["content"], raw=raw, line=line)  # fmt: skip
        return utf8(body), headers

    async def content(self, user_id: str, file_id: str, version: int | None = None, raw: bool = False) -> tuple[bytes, dict[str, str]]:
        """(the body, the download headers) of one version; not_found for a version without content."""
        return await asyncio.to_thread(self.content_now, user_id, file_id, version, raw)

    # --- writes of the routes: each under the start lock, none while a turn runs ---------------------
    def _insert_version(self, db: sqlite3.Connection, *, file_id: str, version: int, user_id: str, turn_id: str | None,
                        run_id: str | None, tool_call_id: str | None, text: str, classes: list[str],
                        origin: dict | None, meta: dict, now: float) -> dict:  # fmt: skip
        numbers = measure(text)
        db.execute(
            "INSERT INTO file_versions (file_id, version, user_id, turn_id, run_id, tool_call_id, bytes, chars, lines, "
            "sha256, classes, origin, meta, content, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (file_id, version, user_id, turn_id, run_id, tool_call_id, numbers["bytes"], numbers["chars"],
             numbers["lines"], numbers["sha256"], _dump(classes), _dump(origin) if origin is not None else None,
             _dump(meta), text, now),
        )  # fmt: skip
        return numbers

    def _write_artifact(self, db: sqlite3.Connection, *, user_id: str, cid: str, file_id: str, name: str, kind: str,
                        version: int, text: str, classes, origin: dict, meta: dict, turn_id: str | None,
                        run_id: str | None, tool_call_id: str | None, now: float) -> None:  # fmt: skip
        """One artifact version: the file row made or moved on, the version row, the old versions pruned.
        Both writers come through here: the effect of `artifact.written` and "save as file"."""
        row = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            joined = class_list(classes)
            db.execute(
                "INSERT INTO files (id, conversation_id, user_id, origin, name, kind, classes, version, state, "
                "created, updated) VALUES (?, ?, ?, 'artifact', ?, ?, ?, ?, 'live', ?, ?)",
                (file_id, cid, user_id, name, kind, _dump(joined), version, now, now),
            )
        else:
            if (row["conversation_id"], row["user_id"], row["origin"], row["state"], row["name"]) != (
                cid, user_id, "artifact", "live", name,
            ):  # fmt: skip
                raise ValueError("an artifact version for a file that is not this conversation's live artifact")
            if version <= int(row["version"]):
                raise ValueError("an artifact version that is not newer than the file's")
            joined = sorted(class_set(row["classes"]) | class_set(classes))  # classes are only ever joined
            db.execute("UPDATE files SET version = ?, classes = ?, updated = ? WHERE id = ?",
                       (version, _dump(joined), now, file_id))  # fmt: skip
        self._insert_version(db, file_id=file_id, version=version, user_id=user_id, turn_id=turn_id, run_id=run_id,
                             tool_call_id=tool_call_id, text=text, classes=joined, origin=origin, meta=meta, now=now)  # fmt: skip
        self._prune(db, file_id, version, turn_id)

    def _prune(self, db: sqlite3.Connection, file_id: str, current: int, turn_id: str | None) -> None:
        """6.2: the newest ARTIFACT_VERSIONS_KEPT versions keep their content, and so does the newest
        version that somebody else than the writing turn left (an earlier turn, or the user's "save as
        file", which is a version without a tool call). Older ones keep their row and lose `content`. One
        turn, however often it replaces a file, cannot erase what was there before it started."""
        oldest_kept = current - int(limit("ARTIFACT_VERSIONS_KEPT")) + 1
        if oldest_kept <= 1:
            return
        if turn_id is None:
            earlier = current
        else:
            row = db.execute(
                "SELECT MAX(version) FROM file_versions WHERE file_id = ? AND (turn_id IS NULL OR turn_id != ? "
                "OR tool_call_id IS NULL)",
                (file_id, turn_id),
            ).fetchone()
            earlier = row[0] if row and row[0] is not None else -1
        emptied = db.execute(
            "UPDATE file_versions SET content = NULL WHERE file_id = ? AND version < ? AND version != ? "
            "AND content IS NOT NULL",
            (file_id, oldest_kept, earlier),
        ).rowcount
        if emptied:
            self.store.erased()

    def upload_now(self, user_id: str, cid: str, item: Upload) -> dict:
        self._require_enabled()
        now = self.clock()
        with self.store.tx() as db:
            q = self._in(db)
            self._conversation(db, user_id, cid)
            recent = q("SELECT COUNT(*) FROM files WHERE user_id = ? AND origin = 'upload' AND created > ?",
                       (user_id, now - MINUTE_S))[0][0]  # fmt: skip
            if recent >= limit("UPLOADS_PER_USER_PER_MIN"):
                raise HarnessError("turn_rate", "too many uploads in a minute; wait a little")
            live = self._live(q, user_id, cid)
            cap = int(limit("FILES_PER_CONVERSATION"))
            if len(live) >= cap:
                raise HarnessError("too_many_files", f"this conversation already holds {cap} files; delete one first")
            if self._held(q, user_id) + item.bytes > self.quota_bytes():
                raise HarnessError(
                    "file_quota",
                    f"your stored files would pass {int(self.settings.get('files.user_quota_mb'))} MB; delete a file first",
                )
            name = free_name(item.name, {row["name"] for row in live})
            file_id = new_id("file")
            classes = class_list([item.data_class])
            db.execute(
                "INSERT INTO files (id, conversation_id, user_id, origin, name, kind, classes, version, state, "
                "created, updated) VALUES (?, ?, ?, 'upload', ?, ?, ?, 1, 'live', ?, ?)",
                (file_id, cid, user_id, name, item.kind, _dump(classes), now, now),
            )
            self._insert_version(db, file_id=file_id, version=1, user_id=user_id, turn_id=None, run_id=None,
                                 tool_call_id=None, text=item.text, classes=classes, origin=None,
                                 meta={"hidden_chars": item.hidden_chars, "defanged": 0}, now=now)  # fmt: skip
            out = file_object(q(_OWNED_SQL, (file_id, user_id, user_id))[0])
        self._audit(user_id, "file.upload", {"file_id": out["id"], "conversation_id": cid, "kind": out["kind"],
                                             "bytes": out["bytes"], "classes": out["classes"]})  # fmt: skip
        return out

    async def upload(self, user_id: str, cid: str, item: Upload) -> dict:
        """Store one upload (steps 0 and 7 of 7.7; `uploads.intake` did the rest). Returns the File."""
        return await asyncio.to_thread(self.upload_now, user_id, cid, item)

    def save_answer_now(self, user_id: str, cid: str, message_id: str, name: str) -> dict:
        self._require_enabled()
        now = self.clock()
        with self.store.tx() as db:
            q = self._in(db)
            self._conversation(db, user_id, cid)
            message = None
            if isinstance(message_id, str) and ID_RE.match(message_id) and message_id[0] == ID_PREFIX["message"]:
                message = db.execute(
                    "SELECT * FROM messages WHERE id = ? AND conversation_id = ? AND user_id = ? AND role = 'assistant'",
                    (message_id, cid, user_id),
                ).fetchone()
            if message is None:
                raise not_found()
            # the name by the rules of artifact_write: refused, not cleaned
            if not isinstance(name, str) or not FILE_NAME_RE.match(name):
                raise HarnessError("bad_file_name", "a file name is 1 to 80 letters, digits, dots, dashes or underscores")
            kind = file_kind(name, {ext: ARTIFACT_EXTENSIONS[ext] for ext in SAVE_EXTENSIONS})
            if kind is None:
                raise HarnessError("bad_file_name", "an answer is saved as a .md or a .txt file")
            held = self._named(q, user_id, cid, name)
            if held is not None and held["origin"] != "artifact":
                raise HarnessError("bad_file_name", f"{name} is an uploaded file; choose another name")
            content = message["text"] or ""
            if not content.strip():
                raise HarnessError("bad_request", "the message has no text to save")
            if len(content) > limit("ARTIFACT_CHARS"):
                raise HarnessError("too_large", f"a file may hold at most {int(limit('ARTIFACT_CHARS')):,} characters")
            turn_id, run_id = message["turn_id"], message["run_id"]
            # the classes: rows of the message's turn, not memory and not the conversation's taint alone
            classes = class_set(self.store.turn_classes(db, turn_id))
            for attached in q("SELECT tf.info, f.classes FROM turn_files tf JOIN files f ON f.id = tf.file_id "
                              "WHERE tf.turn_id = ?", (turn_id,)):  # fmt: skip
                info = _load(attached["info"], {})
                classes |= class_set(info.get("classes") if isinstance(info, dict) else None)
                classes |= class_set(attached["classes"])
            if held is not None:
                classes |= class_set(held["classes"])
            asked = db.execute(
                "SELECT text FROM messages WHERE turn_id = ? AND user_id = ? AND role = 'user' ORDER BY seq LIMIT 1",
                (turn_id, user_id),
            ).fetchone()
            text, meta = artifact_text(content, kind=kind, classes=classes,
                                       known_urls=extract_urls(asked["text"] if asked else ""))  # fmt: skip
            text = storable(text)
            verdict = self._check_write(q, user_id, cid, name, len(utf8(text)))
            if not verdict["ok"]:
                raise HarnessError(verdict["code"] if verdict["code"] != "name_taken" else "bad_file_name", verdict["message"])
            run = db.execute("SELECT role, task_type FROM runs WHERE id = ? AND turn_id = ?", (run_id, turn_id)).fetchone()
            called = q("SELECT name FROM tool_calls WHERE run_id = ? AND turn_id = ? ORDER BY seq", (run_id, turn_id))
            origin = _clean_origin({
                "model": message["model"], "role": run["role"] if run else None,
                "task_type": run["task_type"] if run else None,
                "tools": list(dict.fromkeys(row["name"] for row in called)), "saved_by": "user",
            })  # fmt: skip
            file_id = held["id"] if held is not None else new_id("file")
            self._write_artifact(
                db, user_id=user_id, cid=cid, file_id=file_id, name=name, kind=kind,
                version=int(held["version"]) + 1 if held is not None else 1, text=text, classes=classes,
                origin=origin, meta=_clean_meta(meta), turn_id=turn_id, run_id=run_id, tool_call_id=None, now=now,
            )  # fmt: skip
            out = file_object(q(_OWNED_SQL, (file_id, user_id, user_id))[0])
        self._audit(user_id, "file.saved_answer",
                    {"file_id": out["id"], "conversation_id": cid, "message_id": message_id, "turn_id": turn_id,
                     "version": out["version"], "bytes": out["bytes"], "classes": out["classes"]})  # fmt: skip
        return out

    async def save_answer(self, user_id: str, cid: str, message_id: str, name: str) -> dict:
        """"Save as file" (9.12): an assistant message of this conversation becomes an artifact version,
        through `contracts.artifact_text`, with the classes of its turn's rows. Returns the File."""
        return await asyncio.to_thread(self.save_answer_now, user_id, cid, message_id, name)

    @staticmethod
    def _was_read(q: Query, row: sqlite3.Row) -> bool:
        """Has this file's text been in its conversation? An artifact always has: a model of the conversation
        wrote it, or it is an answer. An upload has when a turn was sent with it, or when a file tool call
        made since it exists read it: a `file_read` or a `file_search` that names it, a `file_search` that
        names no file, and a call whose arguments cannot be read."""
        if row["origin"] == "artifact":
            return True
        if q("SELECT 1 FROM turn_files WHERE file_id = ? LIMIT 1", (row["id"],)):
            return True
        calls = q(
            "SELECT name, arguments FROM tool_calls WHERE conversation_id = ? AND server IS NULL "
            "AND name IN ('file_read', 'file_search') AND status NOT IN (?, ?) AND started >= ?",
            (row["conversation_id"], *READ_STATUSES_NOT, row["created"]),
        )
        for call in calls:
            arguments = _load(call["arguments"])
            if not isinstance(arguments, dict) or arguments.get("name") == row["name"]:
                return True
            if call["name"] == "file_search" and arguments.get("name") is None:
                return True
        return False

    def add_class_now(self, user_id: str, file_id: str, data_class: str) -> dict:
        with self.store.tx() as db:
            q = self._in(db)
            row = self._owned(q, user_id, file_id)
            if row is None or row["state"] != "live":
                raise not_found()
            self._conversation(db, user_id, row["conversation_id"])
            if data_class not in DATA_CLASSES:
                raise HarnessError("bad_request", "class is not a data class")
            db.execute("UPDATE files SET classes = ?, updated = ? WHERE id = ?",
                       (_dump(sorted(class_set(row["classes"]) | {data_class})), self.clock(), row["id"]))  # fmt: skip
            for version in self._versions(q, row["id"]):
                db.execute("UPDATE file_versions SET classes = ? WHERE file_id = ? AND version = ?",
                           (_dump(sorted(class_set(version["classes"]) | {data_class})), row["id"], version["version"]))  # fmt: skip
            # What the conversation already holds of the file is of that class as well: its text is in the
            # stored messages and tool results that the next turn replays, so the class joins the
            # conversation's taint, which is what `check_turn` and a change of model are judged by. A file
            # that was never read leaves the taint alone; attaching or reading it later joins it then.
            if self._was_read(q, row):
                stored = db.execute("SELECT taint FROM conversations WHERE id = ?", (row["conversation_id"],)).fetchone()
                held = [c for c in _load(stored["taint"] if stored else None, []) or [] if isinstance(c, str)]
                if data_class not in held:
                    db.execute("UPDATE conversations SET taint = ? WHERE id = ?",
                               (_dump(sorted({*held, data_class})), row["conversation_id"]))  # fmt: skip
            out = file_object(self._owned(q, user_id, file_id))
        self._audit(user_id, "file.class_added",
                    {"file_id": out["id"], "conversation_id": out["conversation_id"], "class": data_class})  # fmt: skip
        return out

    async def add_class(self, user_id: str, file_id: str, data_class: str) -> dict:
        """Add a class to the file and to every version of it, and to the conversation's taint when the
        file's text is already in the conversation. Classes only grow. Audited, ids only."""
        return await asyncio.to_thread(self.add_class_now, user_id, file_id, data_class)

    def delete_now(self, user_id: str, file_id: str) -> None:
        now = self.clock()
        with self.store.tx() as db:
            q = self._in(db)
            row = self._owned(q, user_id, file_id)
            if row is None:
                raise not_found()
            if row["state"] != "live":
                return  # already deleted: nothing is left to remove
            self._conversation(db, user_id, row["conversation_id"])
            held = q("SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM file_versions WHERE file_id = ? AND content IS NOT NULL",
                     (row["id"],))[0]  # fmt: skip
            self.store.erased()
            db.execute("UPDATE file_versions SET content = NULL WHERE file_id = ?", (row["id"],))
            db.execute("UPDATE files SET state = 'deleted', deleted = ?, updated = ? WHERE id = ?", (now, now, row["id"]))
            # its excerpts in stored tool results go with it (6.2)
            scrubbed = self.store.scrub_tool_results(db, row["conversation_id"], file_name=row["name"], text=REMOVED_WITH_FILE)
            detail = {"file_id": row["id"], "conversation_id": row["conversation_id"], "origin": row["origin"],
                      "versions": int(held[0]), "bytes": int(held[1]), "tool_results": int(scrubbed)}  # fmt: skip
        self._audit(user_id, "file.delete", detail)

    async def delete(self, user_id: str, file_id: str) -> None:
        """Delete a file: the row stays (an old turn still says `<name> (deleted)`), every version loses
        its content, and the stored results of the file tools that held its text are replaced. Audited,
        ids and sizes."""
        await asyncio.to_thread(self.delete_now, user_id, file_id)

    # --- the effects (8.1): each runs in the event's transaction -------------------------------------
    def _on_artifact_written(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        """Insert or update `files`, insert `file_versions`, prune. The content and the origin are the
        event's private payload. A name outside FILE_NAME_RE or without an artifact extension is refused
        here as well: the name reaches a response header, so nothing downstream has to trust the engine."""
        file_id, name, version = e["file_id"], e["name"], e["version"]
        if not isinstance(file_id, str) or not FILE_ID_RE.match(file_id):
            raise ValueError("artifact.written: not a file id")
        kind = file_kind(name, ARTIFACT_EXTENSIONS) if isinstance(name, str) and FILE_NAME_RE.match(name) else None
        if kind is None:
            raise ValueError("artifact.written: not an artifact name")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError("artifact.written: not a version")
        private = e.get("private") if isinstance(e.get("private"), dict) else {}
        content = private.get("content")
        self._write_artifact(
            db, user_id=user_id, cid=cid, file_id=file_id, name=name, kind=kind, version=version,
            text=storable(content) if isinstance(content, str) else "", classes=e["classes"],
            origin=_clean_origin(private.get("origin")), meta=_clean_meta(e["meta"]), turn_id=turn_id,
            run_id=e["run_id"], tool_call_id=e["tool_call_id"], now=ts,
        )  # fmt: skip

    def _on_files_attached(self, db, e, *, seq, turn_id, cid, user_id, ts) -> None:
        """Insert `turn_files`: what the turn was sent with, each entry also as `info`, so that a reload
        equals the event whatever happens to the file later."""
        for entry in e["files"] or []:
            if not isinstance(entry, dict):
                raise ValueError("files.attached: an entry is not an object")
            file_id = entry.get("file_id")
            row = db.execute("SELECT 1 FROM files WHERE id = ? AND conversation_id = ? AND user_id = ?",
                             (file_id, cid, user_id)).fetchone()  # fmt: skip
            if row is None:
                raise ValueError("files.attached: not a file of this conversation")
            inline = entry.get("inline") if entry.get("inline") in ("full", "head", "none") else "none"
            db.execute(
                "INSERT INTO turn_files (turn_id, file_id, version, inline, info) VALUES (?, ?, ?, ?, ?)",
                (turn_id, file_id, int(entry.get("version") or 1), inline, _dump(entry)),
            )

    @staticmethod
    def _on_delete_conversation(db: sqlite3.Connection, cid: str, now: float) -> None:
        """In the transaction that deletes a conversation: its files lose their content (6.2)."""
        db.execute("UPDATE file_versions SET content = NULL WHERE file_id IN (SELECT id FROM files WHERE conversation_id = ?)",
                   (cid,))  # fmt: skip
        db.execute("UPDATE files SET state = 'deleted', deleted = ?, updated = ? WHERE conversation_id = ? AND state = 'live'",
                   (now, now, cid))  # fmt: skip
