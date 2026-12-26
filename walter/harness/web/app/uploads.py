"""Upload intake (section 7.7): pure functions, no database, no clock, no network.

An upload is JSON (`{"name", "text", "class"?}`), never multipart and never raw bytes; the browser's
content type is never read. What comes out of `intake` is what is stored: a cleaned name whose extension
fixes the kind, the text without invisible characters, and the class the user stated or the deployment's
default. Nothing here guesses a lower class, inflates anything or builds a path.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping

from .contracts import (
    FILE_NAME_RE,
    UPLOAD_CLASSES,
    UPLOAD_EXTENSIONS,
    HarnessError,
    clean_file_name,
    file_kind,
    limit,
    storable,
    strip_invisible,
)

NAME_MAX_CHARS = 80  # the length FILE_NAME_RE admits
RAW_NAME_MAX_CHARS = 1_024  # what a request may send as a name before it is cleaned
# How a file that is not text begins when a browser read it as text all the same: archives, compressed
# streams, PDF, executables and images. None of them is ever decoded (section 14, "upload bombs").
BINARY_MAGIC = (
    "PK\x03\x04", "PK\x05\x06", "PK\x07\x08", "\x1f\x8b", "\x1f\ufffd", "%PDF-", "\x7fELF", "\x89PNG", "\ufffdPNG",
    "GIF87a", "GIF89a", "\xff\xd8\xff", "Rar!\x1a", "7z\xbc\xaf", "BZh9", "\xfd7zXZ", "MZ\x90\x00",
)  # fmt: skip


@dataclass(frozen=True)
class Upload:
    """An upload as it will be stored."""

    name: str
    kind: str
    text: str
    data_class: str
    hidden_chars: int
    bytes: int
    chars: int
    lines: int
    sha256: str


def count_lines(text: str) -> int:
    """How many lines a text has: a last line without its newline counts, an empty text has none."""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def split_lines(text: str) -> list[str]:
    """The lines of a text without their newlines; `len(split_lines(t)) == count_lines(t)`."""
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def utf8(text: str) -> bytes:
    """The text as the bytes that are stored and served. A lone surrogate, which is no character, becomes
    a question mark: nothing a model or a browser sent can make a row that cannot be written."""
    return text.encode("utf-8", "replace")


def measure(text: str) -> dict[str, Any]:
    """The four numbers of a stored version: bytes as UTF-8, characters, lines and the SHA-256 of the bytes."""
    raw = utf8(text)
    return {"bytes": len(raw), "chars": len(text), "lines": count_lines(text), "sha256": hashlib.sha256(raw).hexdigest()}


def check_headers(headers: Mapping[str, str]) -> None:
    """Step 1 of the intake: a request with a Content-Encoding header is 415. Nothing is ever inflated."""
    if headers.get("content-encoding") is not None:
        raise HarnessError("unsupported_file", "a compressed request body is not accepted")


def upload_class(value: Any, default: str) -> str:
    """Step 6: the request's class, else the deployment's default. Never a guess, never a lower one."""
    if value is None:
        return default if default in UPLOAD_CLASSES else UPLOAD_CLASSES[0]
    if not isinstance(value, str) or value not in UPLOAD_CLASSES:
        raise HarnessError("bad_request", "class must be one of " + ", ".join(UPLOAD_CLASSES))
    return value


def intake(name: Any, text: Any, data_class: Any, default_class: str) -> Upload:
    """Steps 3 to 6 of section 7.7 for one upload. Raises HarnessError: `bad_request` (a field of the wrong
    type, an unknown class), `too_large` (413), `unsupported_file` (415), `bad_file_name` (400)."""
    if not isinstance(name, str) or not isinstance(text, str):
        raise HarnessError("bad_request", "name and text must be strings")
    chosen = upload_class(data_class, default_class)
    # the text: a string without NUL, inside both caps, and something a text file can be
    if len(text) > limit("UPLOAD_CHARS"):
        raise HarnessError("too_large", f"a file may hold at most {int(limit('UPLOAD_CHARS')):,} characters")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise HarnessError("unsupported_file", "the file is not text") from None
    if size > limit("UPLOAD_BYTES"):
        raise HarnessError("too_large", f"a file may be at most {int(limit('UPLOAD_BYTES')):,} bytes")
    if "\x00" in text or text.startswith(BINARY_MAGIC):
        raise HarnessError("unsupported_file", "the file is not text")
    # the name: cleaned first, and the extension is read from what is left
    if len(name) > RAW_NAME_MAX_CHARS:
        raise HarnessError("bad_file_name", "the file name is too long")
    cleaned = clean_file_name(name)
    if cleaned is None:
        raise HarnessError("bad_file_name", "the file name holds nothing usable")
    kind = file_kind(cleaned, UPLOAD_EXTENSIONS)
    if kind is None:
        raise HarnessError("unsupported_file", "only text files are accepted: " + " ".join(sorted(UPLOAD_EXTENSIONS)))
    # every line end becomes LF, the two Unicode separators too; then what does not show goes
    stored, hidden = strip_invisible(text.replace("\u2028", "\n").replace("\u2029", "\n"))
    return Upload(name=cleaned, kind=kind, text=stored, data_class=chosen, hidden_chars=hidden, **measure(stored))


def free_name(name: str, taken) -> str:
    """Step 4, last sentence: a name already live in the conversation gets `-2`, `-3`, ... before the
    extension. The result still matches FILE_NAME_RE (the stem is shortened when it has to be)."""
    if name not in taken:
        return name
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    number = 2
    while True:
        suffix = f"-{number}"
        candidate = stem[: max(1, NAME_MAX_CHARS - len(ext) - len(suffix))] + suffix + ext
        if candidate not in taken:
            if not FILE_NAME_RE.match(candidate):
                raise HarnessError("bad_file_name", "the file name cannot be made unique")
            return candidate
        number += 1
