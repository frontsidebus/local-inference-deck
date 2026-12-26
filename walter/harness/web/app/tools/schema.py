"""Tool names, descriptions and input schemas as a model may see them (ARCHITECTURE.md 11.1)."""

from __future__ import annotations

import hashlib
import json
import re

from ..contracts import ENGINE_TOOLS, strip_invisible

NAME_MAX = 64
DESCRIPTION_MODEL_MAX = 1024
DESCRIPTION_ADMIN_MAX = 4096
REF_DEPTH_MAX = 8
NEST_DEPTH_MAX = 24
KEPT = ("type", "properties", "required", "items", "enum", "description", "minimum", "maximum",
        "minItems", "maxItems", "minLength", "maxLength")  # fmt: skip
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
_COMBINERS = ("oneOf", "anyOf", "allOf")
_NAME_BAD = re.compile(r"[^A-Za-z0-9_-]")
_LINE_SEPARATORS = {0x2028: "\n", 0x2029: "\n"}  # U+2028 and U+2029, which `strip_invisible` would drop
# names only the harness and the engine may give a model; no MCP tool is ever exposed under one (11.1)
RESERVED_TOOL_NAMES = tuple(dict.fromkeys(("web_search", "web_fetch", "delegate", *ENGINE_TOOLS)))


def _hashed(full: str, reduced: str, width: int = 6) -> str:
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    return f"{reduced[: NAME_MAX - width - 1]}_{digest[:width]}"


def exposed_name(slug: str, tool: str) -> str:
    """`<slug>__<tool>` reduced to [A-Za-z0-9_-], at most 64 characters."""
    full = f"{slug}__{tool}"
    name = _NAME_BAD.sub("_", full)
    if len(name) > NAME_MAX:
        digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:6]
        name = f"{name[: NAME_MAX - 7]}_{digest}"
    if name in RESERVED_TOOL_NAMES:  # `<slug>__<tool>` cannot spell one today; this holds if the form changes
        name = _hashed(full, name)
    return name


def unique_exposed(slug: str, tool: str, taken) -> str:
    """The exposed name of a tool that no other tool of the server has.

    Two tools whose names reduce to the same text (`a.b` and `a_b`) cannot both keep it: the one that came
    first does, the other ends with `_` + 6 (or more) hex of SHA-256 of its full name.
    """
    name = exposed_name(slug, tool)
    if name not in taken:
        return name
    full = f"{slug}__{tool}"
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    reduced = _NAME_BAD.sub("_", full)
    for width in range(6, 33):
        name = f"{reduced[: NAME_MAX - width - 1]}_{digest[:width]}"
        if name not in taken and name not in RESERVED_TOOL_NAMES:
            break
    return name


def exposed_names(slug: str, tools: list[str]) -> dict[str, str]:
    """tool -> exposed name, unique within the server, in the server's order."""
    out: dict[str, str] = {}
    for tool in tools:
        if tool not in out:
            out[tool] = unique_exposed(slug, tool, set(out.values()))
    return out


def clean_text(text, limit: int) -> str:
    """A third party's text for a model or the page: a string without the characters that do not show
    (`contracts.strip_invisible`; tab and newline stay, line ends become LF), cut at `limit`.
    The two Unicode line separators become LF as well: a line a third party starts with one is a line, and
    is seen as one by whatever reads the text by lines after this."""
    if not isinstance(text, str):
        return ""
    return strip_invisible(text.translate(_LINE_SEPARATORS))[0][:limit]


def has_invisible(text: str) -> bool:
    """Whether `clean_text` would change the text: a name that holds such a character is refused."""
    return strip_invisible(text.translate(_LINE_SEPARATORS))[0] != text


def definition_hash(name: str, description: str, input_schema) -> str:
    canonical = json.dumps({"name": name, "description": description, "input_schema": input_schema},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=True)  # fmt: skip
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve(ref, root: dict):
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    node = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if isinstance(node, dict) else None


def _note(out: dict, note: str) -> None:
    text = out.get("description")
    out["description"] = f"{text} {note}" if isinstance(text, str) and text else note


def _reduce(node, root: dict, ref_depth: int, depth: int) -> dict:
    if not isinstance(node, dict) or depth > NEST_DEPTH_MAX:
        return {}
    notes: list[str] = []
    hops = 0
    while "$ref" in node:
        target = _resolve(node["$ref"], root)
        hops += 1
        if target is None or ref_depth + hops > REF_DEPTH_MAX:
            return {}
        merged = dict(target)
        merged.update((k, v) for k, v in node.items() if k != "$ref")
        if "$ref" in target:
            merged["$ref"] = target["$ref"]
        node = merged
    ref_depth += hops
    for key in _COMBINERS:
        branches = node.get(key)
        if isinstance(branches, list) and branches:
            first = branches[0] if isinstance(branches[0], dict) else {}
            merged = dict(first)
            merged.update((k, v) for k, v in node.items() if k not in _COMBINERS)
            if len(branches) > 1:
                notes.append(f"(schema simplified: the first of {len(branches)} {key} alternatives is shown)")
            node = merged
            if "$ref" in node or any(isinstance(node.get(k), list) and node.get(k) for k in _COMBINERS):
                reduced = _reduce(node, root, ref_depth, depth + 1)
                for note in notes:
                    _note(reduced, note)
                return reduced
            break
    out: dict = {}
    kind = node.get("type")
    if isinstance(kind, list):
        kind = next((t for t in kind if t in _TYPES and t != "null"), None)
    if kind in _TYPES:
        out["type"] = kind
    props = node.get("properties")
    if isinstance(props, dict):
        out["properties"] = {str(k): _reduce(v, root, ref_depth, depth + 1) for k, v in props.items()}
    required = node.get("required")
    if isinstance(required, list):
        names = [r for r in required if isinstance(r, str) and (not isinstance(props, dict) or r in props)]
        if names:
            out["required"] = names
    items = node.get("items")
    if isinstance(items, list):
        items = items[0] if items else {}
    if isinstance(items, dict):
        out["items"] = _reduce(items, root, ref_depth, depth + 1)
    enum = node.get("enum")
    if isinstance(enum, list) and enum:
        out["enum"] = [v for v in enum if isinstance(v, (str, int, float, bool)) or v is None]
    if isinstance(node.get("description"), str):
        out["description"] = clean_text(node["description"], DESCRIPTION_MODEL_MAX)
    for key in ("minimum", "maximum"):
        value = node.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        value = node.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[key] = value
    for note in notes:
        _note(out, note)
    return out


def reduce_schema(schema) -> dict:
    """An input schema reduced to what every provider accepts. The MCP server still validates the call."""
    root = schema if isinstance(schema, dict) else {}
    out = _reduce(root, root, 0, 0)
    if out.get("type") != "object":
        out = {"type": "object", "properties": {}}
    out.setdefault("properties", {})
    return out
