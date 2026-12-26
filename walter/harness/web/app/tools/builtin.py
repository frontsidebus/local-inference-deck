"""What the harness itself knows about tools: the two web tools and the data classes of the built-in
MCP servers (ARCHITECTURE.md 11.1, 11.2, 11.5).

The class of a tool is decided here, never by what a server says about itself.
"""

from __future__ import annotations

from ..contracts import EXTERNAL, HOSTILE, INTERNAL, PRIVATE

WEB_SEARCH, WEB_FETCH = "web_search", "web_fetch"
SEARCH_QUERY_MAX = 400
FETCH_URL_MAX = 2000
FETCH_CHARS_MIN, FETCH_CHARS_MAX = 500, 20_000

RESERVED_SLUGS = ("web", "harness", "traces", "telemetry", "files")  # v2: `files` (11.1)
EXTERNAL_PREFIX = "ext-"
SELECTOR_WEB, SELECTOR_ONBOARDED, SELECTOR_EXTERNAL = "web", "mcp:onboarded", "mcp:external"

# server slug -> tool name -> class. A tool of a built-in server that is not listed here is `private`.
BUILTIN_CLASSES: dict[str, dict[str, str]] = {
    "traces": {
        "traces_indexes": INTERNAL, "traces_overview": INTERNAL, "traces_facets": INTERNAL,
        "traces_search_meta": INTERNAL,
        "traces_sessions": PRIVATE, "traces_search": PRIVATE, "traces_session": PRIVATE,
        "traces_get_document": PRIVATE,
    },
    "telemetry": {
        "telemetry_snapshot": INTERNAL, "metrics_catalogue": INTERNAL, "metrics_query": INTERNAL,
        "metrics_query_range": INTERNAL, "alerts": INTERNAL, "targets": INTERNAL, "log_sources": INTERNAL,
    },
}  # fmt: skip
UNKNOWN_BUILTIN_CLASS = PRIVATE


def data_class(kind: str, slug: str | None, tool: str) -> str:
    if kind == "builtin":
        return BUILTIN_CLASSES.get(slug or "", {}).get(tool, UNKNOWN_BUILTIN_CLASS)
    if kind == "external":
        return HOSTILE
    return EXTERNAL  # harness web tools and onboarded servers: third-party content


def open_world(kind: str) -> bool:
    """Whether a call's arguments leave our systems."""
    return kind in ("harness", "onboarded")


def selector(kind: str, slug: str | None) -> str:
    """The tool selector of the model index that admits tools of this source."""
    if kind == "harness":
        return SELECTOR_WEB
    if kind == "onboarded":
        return SELECTOR_ONBOARDED
    if kind == "external":
        return SELECTOR_EXTERNAL
    return f"mcp:{slug}"


def web_search_spec() -> dict:
    return {
        "name": WEB_SEARCH, "description": "Search the web. Returns titles, URLs and snippets.",
        "parameters": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string", "maxLength": SEARCH_QUERY_MAX},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
            "time_range": {"type": "string", "enum": ["day", "month", "year"]}}},
        "server": None, "kind": "harness", "data_class": EXTERNAL, "open_world": True, "policy": "auto",
    }  # fmt: skip


def web_fetch_spec() -> dict:
    return {
        "name": WEB_FETCH, "description": "Fetch one https page and return its text.",
        "parameters": {"type": "object", "required": ["url"], "properties": {
            "url": {"type": "string", "maxLength": FETCH_URL_MAX},
            "max_chars": {"type": "integer", "minimum": FETCH_CHARS_MIN, "maximum": FETCH_CHARS_MAX}}},
        "server": None, "kind": "harness", "data_class": EXTERNAL, "open_world": True, "policy": "auto",
    }  # fmt: skip
