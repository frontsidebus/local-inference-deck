"""The attachments of a turn (ARCHITECTURE.md, section 9.12): what of each file is put into the root run's
user message, and the `files` list of `files.attached`.

A file of at most UPLOAD_INLINE_CHARS that still fits the turn's budget is inlined in full; any other gets
its first UPLOAD_HEAD_LINES lines, at most UPLOAD_HEAD_CHARS. Every block is framed with the turn's nonce
(`prompts.file_block`), so file content cannot close its own block. Workers get no inlined content: they
read through the file tools.

The engine reads through the `Files` port only (16.3). Nothing here adds a URL of a file to the known URLs
of a run: `Turn.user_urls` is taken from the typed text alone.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from .. import contracts
from . import prompts

log = logging.getLogger("web_harness.engine")

FULL, HEAD, NONE = "full", "head", "none"  # contracts.INLINE_MODES
BUDGET_SHARE = 0.15  # of the model's prompt room, in characters at three per token
CHARS_PER_TOKEN = 3
ATTACHED_KEYS = ("file_id", "name", "version", "chars", "lines", "classes")  # of a files.attached entry, plus "inline"


def _limit(limits: Mapping[str, float] | None, name: str) -> int:
    value = limits.get(name) if limits is not None else None
    return int(value if value is not None else contracts.limit(name))


def _count(value) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


def budget(model, limits: Mapping[str, float] | None = None) -> int:
    """The characters a turn may inline in full: min(UPLOAD_INLINE_TOTAL_CHARS, 15 % of the model's prompt
    room). 0 for no model (one the index does not list is never called)."""
    if model is None:
        return 0
    room = int(BUDGET_SHARE * max(0, int(model.context_tokens) - int(model.max_tokens)) * CHARS_PER_TOKEN)
    return max(0, min(_limit(limits, "UPLOAD_INLINE_TOTAL_CHARS"), room))


def plan(attachments, model, limits: Mapping[str, float] | None = None) -> list[tuple[dict, str, int]]:
    """(FileInfo, inline mode, the characters it will take at most) per attachment, in the order attached.
    Pure: it judges by the sizes the request states. A file whose head is the whole file is inlined in full
    whatever is left of the budget: the head would be every line of it anyway."""
    inline_chars = _limit(limits, "UPLOAD_INLINE_CHARS")
    head_lines, head_chars = _limit(limits, "UPLOAD_HEAD_LINES"), _limit(limits, "UPLOAD_HEAD_CHARS")
    left = budget(model, limits)
    out: list[tuple[dict, str, int]] = []
    for info in attachments or []:
        if not isinstance(info, dict) or not isinstance(info.get("name"), str):
            continue
        if model is None:
            out.append((info, NONE, 0))
            continue
        chars, lines = _count(info.get("chars")), _count(info.get("lines"))
        if chars <= inline_chars and chars <= left:
            left -= chars
            out.append((info, FULL, chars))
        elif chars <= head_chars and lines <= head_lines:
            out.append((info, FULL, chars))
        else:
            out.append((info, HEAD, min(chars, head_chars)))
    return out


def inline_chars(request: dict, model, *, limits: Mapping[str, float] | None = None) -> int:
    """The characters of the attachments that will be inlined, for check_turn's context estimate. No I/O."""
    attachments = request.get("attachments") if isinstance(request, dict) else None
    return sum(chars for _, _, chars in plan(attachments if isinstance(attachments, list) else [], model, limits))


def _entry(info: dict, mode: str) -> dict:
    entry: dict[str, Any] = {key: info.get(key) for key in ATTACHED_KEYS}
    entry["classes"] = sorted(c for c in info.get("classes") or [] if c in contracts.DATA_CLASSES)
    entry["inline"] = mode
    return entry


def _head(text: str, total_lines: int, head_lines: int, head_chars: int, cut: bool) -> tuple[str, int]:
    """(the first `head_lines` lines of the text, at most `head_chars`; how many lines of the file are not
    shown whole). `cut`: the text is itself only the beginning of the file, so its last line may be a part."""
    lines = text.split("\n")
    ended = len(lines) > 1 and lines[-1] == ""
    if ended:
        lines.pop()  # the last line end opens no further line
    shown = lines[:head_lines]
    head = "\n".join(shown)
    complete = len(shown)
    if len(head) > head_chars:
        head = head[:head_chars]
        complete = head.count("\n")  # the line the cut fell into is not shown whole
    elif cut and not ended and len(lines) <= head_lines:
        complete = max(0, complete - 1)
    return head, max(0, max(total_lines, len(lines)) - complete)


async def inline(turn, model) -> tuple[str, list[dict]]:
    """(the blocks to append to the user's text, the `files` list of files.attached).

    `model` is the model the root run starts on (None: no model, nothing is inlined). A file the port does
    not find, or cannot read, is attached with `inline: "none"`; a file that turns out longer than its
    FileInfo said is cut to its head. Never raises for a file."""
    limits = turn.deps.limits
    files = turn.deps.files
    head_lines, head_chars = _limit(limits, "UPLOAD_HEAD_LINES"), _limit(limits, "UPLOAD_HEAD_CHARS")
    full_chars = _limit(limits, "UPLOAD_INLINE_CHARS")
    user_id, conversation_id = turn.request.get("user_id"), turn.request.get("conversation_id")
    blocks: list[str] = []
    attached: list[dict] = []
    for info, mode, _ in plan(turn.attachments, model, limits):
        if mode == NONE or files is None:
            attached.append(_entry(info, NONE))
            continue
        try:
            found = await files.text(user_id, conversation_id, info["name"],
                                     max_chars=full_chars if mode == FULL else head_chars)  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - a file that cannot be read is not inlined; the turn goes on
            log.error("turn %s: an attachment could not be read (%s)", turn.turn_id, exc.__class__.__name__)
            found = None
        if not isinstance(found, dict) or not found.get("found") or not isinstance(found.get("text"), str):
            attached.append(_entry(info, NONE))
            continue
        text = found["text"]
        total = _count(info.get("lines"))
        cut = bool(found.get("truncated"))
        if mode == FULL and not cut and len(text) <= full_chars:
            more = 0
        else:
            mode = HEAD
            text, more = _head(text, total, head_lines, head_chars, cut)
            if not more and not cut:
                mode = FULL  # the head is every line of the file
        blocks.append(prompts.file_block(turn.nonce, info, text, more))
        attached.append(_entry(info, mode))
    return "\n\n".join(blocks), attached
