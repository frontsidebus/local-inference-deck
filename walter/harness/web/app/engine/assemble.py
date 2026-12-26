"""Assembling a streamed chat completion into one message (ARCHITECTURE.md, section 9.2).

The rules follow the gateway's own chunk builder, with one deliberate difference: a signed thinking block
whose text is empty is kept.
"""

from __future__ import annotations

import json
import secrets

from ..contracts import USAGE_KEYS

THINKING_FIELDS = ("thinking_blocks", "reasoning_content", "provider_specific_fields")


def zero_usage() -> dict:
    return dict.fromkeys(USAGE_KEYS, 0)


def add_usage(total: dict, more: dict) -> None:
    for key in USAGE_KEYS:
        total[key] = total.get(key, 0) + int(more.get(key) or 0)


def _count(value) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


def normalise_usage(usage: dict | None) -> tuple[dict, float | None]:
    """The gateway's usage object as the four counts of the event protocol, and its `cost` when it has one."""
    out = zero_usage()
    if not isinstance(usage, dict):
        return out, None
    out["prompt_tokens"] = _count(usage.get("prompt_tokens"))
    out["completion_tokens"] = _count(usage.get("completion_tokens"))
    prompt_details = usage.get("prompt_tokens_details")
    cached = prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None
    if cached is None:
        cached = usage.get("cache_read_input_tokens")
    out["cached_tokens"] = min(_count(cached), out["prompt_tokens"])
    completion_details = usage.get("completion_tokens_details")
    if isinstance(completion_details, dict):
        out["reasoning_tokens"] = _count(completion_details.get("reasoning_tokens"))
    cost = usage.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
        cost = None
    return out, (float(cost) if cost is not None else None)


def parse_arguments(text: str, max_chars: int) -> tuple[dict | None, str | None]:
    """(arguments, None) or (None, why not). Called only when the stream has ended."""
    if len(text) > max_chars:
        return None, f"the argument text has {len(text)} characters, the limit is {max_chars}"
    if not text.strip():
        return {}, None
    try:
        value = json.loads(text)
    except ValueError as exc:
        return None, f"not valid JSON ({exc.__class__.__name__})"
    if not isinstance(value, dict):
        return None, "the arguments must be a JSON object"
    return value, None


def replayable_arguments(text: str) -> str:
    """The argument text to send back for a call. Text that is no JSON object would make a provider
    translation fail on the next request, so it is replaced by an empty object; the model still gets the
    `invalid arguments` error as that call's result."""
    try:
        return text if isinstance(json.loads(text), dict) else "{}"
    except ValueError:
        return "{}"


def strip_thinking(message: dict) -> dict:
    """The message without the fields that are valid only for the model that produced them."""
    return {k: v for k, v in message.items() if k not in THINKING_FIELDS}


def carries_thinking(messages: list[dict]) -> bool:
    return any(field in m for m in messages for field in THINKING_FIELDS)


class Assembler:
    """Feed it the chunks of one stream; read `text`, `reasoning`, `tool_calls()`, `raw()` at the end."""

    def __init__(self) -> None:
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._calls: dict[int, dict] = {}
        self._blocks: list[dict] = []
        self._parts: list[str] = []
        self._fields: dict = {}
        self.finish_reason: str | None = None
        self.usage: dict | None = None  # the gateway's usage object, as sent
        self.started = False  # a chunk carried text, reasoning or a tool-call delta: the first one ends the ttft (8.3)

    # --- input -----------------------------------------------------------------------------------------
    def feed(self, chunk: dict) -> list[tuple[str, str]]:
        """Take one chunk. Returns the display deltas it holds: ("reasoning" | "text", fragment)."""
        out: list[tuple[str, str]] = []
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return out
        choice = choices[0]
        if choice.get("finish_reason"):
            self.finish_reason = str(choice["finish_reason"])
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return out
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            self._reasoning.append(reasoning)
            self.started = True
            out.append(("reasoning", reasoning))
        content = delta.get("content")
        if isinstance(content, str) and content:
            self._text.append(content)
            self.started = True
            out.append(("text", content))
        blocks = delta.get("thinking_blocks")
        if isinstance(blocks, list):
            for item in blocks:
                if isinstance(item, dict):
                    self._thinking(item)
        fields = delta.get("provider_specific_fields")
        if isinstance(fields, dict):
            self._fields.update(fields)
        calls = delta.get("tool_calls")
        if isinstance(calls, list):
            for item in calls:
                if isinstance(item, dict):
                    self.started = True
                    self._tool_call(item)
        return out

    def _thinking(self, item: dict) -> None:
        if item.get("type") == "redacted_thinking":
            self._parts = []
            if item.get("data"):
                self._blocks.append({"type": "redacted_thinking", "data": item["data"]})
            return
        thinking = item.get("thinking")
        if isinstance(thinking, str) and thinking:
            self._parts.append(thinking)
        signature = item.get("signature")
        if isinstance(signature, str) and signature:
            # A block is closed by its signature and by nothing else; a signed block without text is kept.
            self._blocks.append({"type": "thinking", "thinking": "".join(self._parts), "signature": signature})
            self._parts = []

    def _tool_call(self, item: dict) -> None:
        index = item.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            ident = item.get("id")
            index = next((i for i, held in self._calls.items() if ident and held["id"] == ident), None)
            if index is None:
                index = max(self._calls) + (1 if ident else 0) if self._calls else 0
        held = self._calls.setdefault(index, {"id": "", "type": "", "function": {"name": "", "arguments": ""}})
        for key, value in item.items():
            if key == "index" or value is None:
                continue
            if key in ("id", "type"):
                if isinstance(value, str) and value and not held[key]:
                    held[key] = value
            elif key == "function":
                if not isinstance(value, dict):
                    continue
                name = value.get("name")
                if isinstance(name, str) and name and not held["function"]["name"]:
                    held["function"]["name"] = name
                arguments = value.get("arguments")
                if isinstance(arguments, str):
                    held["function"]["arguments"] += arguments
                inner = value.get("provider_specific_fields")
                if isinstance(inner, dict):
                    held.setdefault("provider_specific_fields", {}).update(inner)
            elif isinstance(value, dict):
                if isinstance(held.get(key), dict):
                    held[key].update(value)
                else:
                    held[key] = dict(value)
            else:
                held[key] = value

    # --- output ----------------------------------------------------------------------------------------
    @property
    def text(self) -> str:
        return "".join(self._text)

    @property
    def reasoning(self) -> str:
        return "".join(self._reasoning)

    @property
    def thinking_blocks(self) -> list[dict]:
        """The closed blocks. Text that never got a signature is not part of any block."""
        return [dict(b) for b in self._blocks]

    @property
    def output_chars(self) -> int:
        return (sum(map(len, self._text)) + sum(map(len, self._reasoning))
                + sum(len(c["function"]["arguments"]) for c in self._calls.values()))  # fmt: skip

    def tool_calls(self) -> list[dict]:
        """The accumulated calls in index order: ids and argument text verbatim, every other key kept."""
        out = []
        for index in sorted(self._calls):
            held = self._calls[index]
            if not held["id"]:
                held["id"] = "call_" + secrets.token_hex(8)
            call = {"id": held["id"], "type": held["type"] or "function",
                    "function": {"name": held["function"]["name"], "arguments": held["function"]["arguments"]}}  # fmt: skip
            call.update((k, v) for k, v in held.items() if k not in ("id", "type", "function"))
            out.append(call)
        return out

    def raw(self) -> dict:
        """The assistant message for replay within the turn."""
        message: dict = {"role": "assistant", "content": self.text or None}
        calls = self.tool_calls()
        if calls:
            for call in calls:
                call["function"]["arguments"] = replayable_arguments(call["function"]["arguments"])
            message["tool_calls"] = calls
        if self._blocks:
            message["thinking_blocks"] = self.thinking_blocks
        if self._reasoning:
            message["reasoning_content"] = self.reasoning
        if self._fields:
            message["provider_specific_fields"] = dict(self._fields)
        return message
