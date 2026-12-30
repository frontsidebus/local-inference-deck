"""Field catalogue of the two trace indexes, written here by hand from the index mappings
(walter/traces/indexes/*.yaml) and the two writers (walter/gateway/hooks/spark_traces.py,
clients/hermes/traces/spark-trace-hook.py; the voice assistant's source is private). It drives the query box's completion, the default
columns, the facets, what may be sorted on, and everything a model is told about the indexes when it
writes a query from a question (translate.py).

Nothing in this file was read from the store. The example values are configuration-like constants
of this repository (statuses, route classes, the default harness key names, hook event names):
never a value sampled from a recorded prompt, response or tool call. A test compares the names and
types with the index mappings.
"""

from __future__ import annotations

from typing import NamedTuple

from .config import AGENT_EVENTS, LLM_CALLS


class Field(NamedTuple):
    name: str
    kind: str  # keyword | text | integer | number | bool | datetime | stored
    about: str
    values: tuple[str, ...] = ()
    fast: bool = True  # usable in facets (terms aggregation)


# kind "keyword": the whole value matches, exactly as written. kind "text": tokenized into lower-cased
# words; a term or a quoted phrase matches words inside it. kind "stored": kept, not searchable.
CATALOGUE: dict[str, tuple[Field, ...]] = {
    LLM_CALLS: (
        Field("timestamp", "datetime", "end of the call"),
        Field("status", "keyword", "outcome of the call", ("success", "failure")),
        Field("key_alias", "keyword", "whose gateway key made the call (the key's name, never the key)",
              ("hermes", "claude-code", "codex", "opencode", "open-webui", "digest", "orchestrator")),
        Field("key_kind", "keyword", "class of that key", ("user", "harness", "orchestrator", "lab-sandbox")),
        Field("model_requested", "keyword", "the model name the client asked for",
              ("coder", "coder-fast", "vision", "frontier/<name>")),
        Field("model_group", "keyword", "the gateway route that answered", ("coder", "coder-fast", "vision")),
        Field("model_served", "keyword", "the upstream model behind that route"),
        Field("response_model", "keyword", "the model name in the response"),
        Field("route_class", "keyword", "where the call was answered: on this machine, by a paid provider, by a lab model, by the host",
              ("local", "frontier", "lab", "host", "other")),
        Field("provider", "keyword", "the gateway's provider name for the route"),
        Field("api_base", "keyword", "upstream URL that answered"),
        Field("frontier_fallback", "bool", "true when a paid frontier route was asked for and the local model answered instead (budget breaker)",
              ("true", "false")),
        Field("frontier_fallback_from", "keyword", "the frontier model that was asked for in that case"),
        Field("call_type", "keyword", "kind of API call", ("acompletion", "anthropic_messages", "aresponses")),
        Field("request_route", "keyword", "HTTP path the client called",
              ("/v1/chat/completions", "/v1/messages", "/v1/responses")),
        Field("stream", "bool", "whether the response was streamed", ("true", "false")),
        Field("cache_hit", "bool", "answered from the gateway cache", ("true", "false")),
        Field("end_user", "keyword", "end-user id the client sent, if any"),
        Field("user_agent", "text", "client software"),
        Field("prompt_tokens", "integer", "input tokens"),
        Field("completion_tokens", "integer", "output tokens"),
        Field("total_tokens", "integer", "input plus output tokens"),
        Field("cached_tokens", "integer", "input tokens read from the provider's cache"),
        Field("reasoning_tokens", "integer", "output tokens spent on reasoning"),
        Field("cost_usd", "number", "cost of the call in US dollars; 0 for local routes"),
        Field("duration_ms", "number", "how long the call took, in milliseconds (30 seconds is 30000)"),
        Field("ttft_ms", "number", "time to the first token in milliseconds, streamed calls only"),
        Field("tokens_per_s", "number", "output tokens per second"),
        Field("finish_reason", "keyword", "why the model stopped", ("stop", "length", "tool_calls")),
        Field("error_code", "keyword", "HTTP status or error code of a failed call", ("400", "401", "429", "500", "503")),
        Field("error_class", "keyword", "exception class of a failed call",
              ("RateLimitError", "Timeout", "BadRequestError", "APIConnectionError", "InternalServerError")),
        Field("error_message", "text", "error text of a failed call", fast=False),
        Field("message_count", "integer", "number of messages in the request"),
        Field("tools", "keyword", "names of the tools offered to the model in the request"),
        Field("tool_calls", "keyword", "names of the tools the model called in its response"),
        Field("truncated", "bool", "true when a text was too long and was cut", ("true", "false")),
        Field("request_text", "text", "the whole request as text: system prompt and every message", fast=False),
        Field("response_text", "text", "the model's answer as text", fast=False),
        Field("reasoning_text", "text", "the model's reasoning, when it was returned", fast=False),
        Field("call_id", "keyword", "the gateway's id of the call", fast=False),
        Field("trace_id", "keyword", "the gateway's trace id", fast=False),
        Field("request_json", "stored", "the structured request, stored but not searchable", fast=False),
        Field("response_json", "stored", "the structured response, stored but not searchable", fast=False),
    ),
    AGENT_EVENTS: (
        Field("timestamp", "datetime", "when the event happened"),
        Field("event_kind", "keyword", "group of the event", ("session", "tool", "llm", "delegation", "kanban", "turn", "other")),
        Field("event", "keyword", "the agent hook that fired",
              ("on_session_start", "on_session_end", "on_session_finalize", "post_tool_call", "post_api_request",
               "api_request_error", "subagent_start", "subagent_stop", "kanban_task_claimed", "kanban_task_completed",
               "kanban_task_blocked", "wisp_turn")),
        Field("profile", "keyword", "the agent profile that ran", ("default", "orchestrator", "wisp")),
        Field("session_id", "keyword", "the agent session"),
        Field("parent_session_id", "keyword", "on delegation events: the session that delegated"),
        Field("child_session_id", "keyword", "on delegation events: the session of the sub-agent"),
        Field("child_role", "keyword", "on delegation events: the sub-agent's role"),
        Field("tool_name", "keyword", "on tool events: the tool that was called", ("terminal", "read_file", "write_file", "patch")),
        Field("status", "keyword", "outcome: a tool call is `ok` or carries its error; sessions and tasks carry their state",
              ("ok", "error", "start", "end", "completed", "failed", "interrupted", "finalized", "blocked")),
        Field("error_type", "keyword", "class of the error, when there was one"),
        Field("error_message", "text", "error text", fast=False),
        Field("duration_ms", "number", "how long the tool call or model request took, in milliseconds"),
        Field("model", "keyword", "the model the agent was using"),
        Field("platform", "keyword", "where the agent ran (cli, gateway, ...); on wisp_turn events the device"),
        Field("agent", "keyword", "the agent software", ("hermes", "wisp")),
        Field("host", "keyword", "the machine the agent ran on"),
        Field("cwd", "text", "working directory"),
        Field("tool_input", "text", "the tool call's arguments: file paths, shell commands, search queries", fast=False),
        Field("summary", "text", "summary a sub-agent or task returned; on wisp_turn events what was spoken", fast=False),
        Field("goal", "text", "the goal given to a sub-agent; on wisp_turn events what was heard", fast=False),
        Field("reason", "text", "reason text of a kanban event", fast=False),
        Field("task_id", "keyword", "kanban task"),
        Field("board", "keyword", "kanban board"),
        Field("assignee", "keyword", "kanban assignee"),
        Field("turn_id", "keyword", "the agent turn", fast=False),
        Field("tool_call_id", "keyword", "id of the tool call", fast=False),
        Field("run_id", "keyword", "kanban worker run", fast=False),
        Field("event_id", "keyword", "id of this event", fast=False),
    ),
}  # fmt: skip

ABOUT: dict[str, str] = {
    LLM_CALLS: "One document per call to a language model through the gateway, successful or failed: who called "
               "(key alias), which model, tokens, cost, latency, and the full text of the request and the response.",
    AGENT_EVENTS: "One document per event of the Hermes coding agent: sessions starting and ending, every tool call "
                  "with its arguments and outcome, delegations to sub-agents, kanban task events. Also one "
                  "wisp_turn event per turn of the voice assistant WISP: what was heard and spoken, and timings.",
}  # fmt: skip

KNOWN_FIELDS: dict[str, tuple[str, ...]] = {i: tuple(f.name for f in fs) for i, fs in CATALOGUE.items()}
SEARCHABLE: dict[str, frozenset[str]] = {i: frozenset(f.name for f in fs if f.kind != "stored") for i, fs in CATALOGUE.items()}
TEXT_FIELDS: dict[str, tuple[str, ...]] = {i: tuple(f.name for f in fs if f.kind == "text") for i, fs in CATALOGUE.items()}

# The document's own id: what `doc` looks a whole document up by.
ID_FIELD: dict[str, str] = {LLM_CALLS: "call_id", AGENT_EVENTS: "event_id"}

# Long content. A result page carries the first HIT_TEXT_CHARS of each; the whole text comes with the document.
LONG_FIELDS: frozenset[str] = frozenset({
    "request_text", "response_text", "reasoning_text", "request_json", "response_json", "error_message",
    "tool_input", "tool_result", "summary", "goal", "reason",
})  # fmt: skip

DEFAULT_COLUMNS: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("timestamp", "status", "key_alias", "model_requested", "model_group", "duration_ms", "prompt_tokens",
                "completion_tokens", "cost_usd", "request_text"),
    AGENT_EVENTS: ("timestamp", "profile", "event", "tool_name", "status", "duration_ms", "session_id", "tool_input"),
}  # fmt: skip

# Fields offered in the facet sidebar: fast fields only, at most MAX_FACET_FIELDS per index.
FACET_FIELDS: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("model_requested", "model_group", "key_alias", "key_kind", "status", "route_class", "error_class",
                "error_code", "finish_reason", "request_route", "frontier_fallback", "tool_calls"),
    AGENT_EVENTS: ("event_kind", "event", "tool_name", "profile", "status", "error_type", "model", "host", "child_role",
                   "board", "session_id"),
}  # fmt: skip

# What a result may be ordered by: fast numeric fields, and time.
SORTABLE: dict[str, tuple[str, ...]] = {
    LLM_CALLS: ("timestamp", "duration_ms", "cost_usd", "total_tokens", "prompt_tokens", "completion_tokens", "ttft_ms",
                "tokens_per_s"),
    AGENT_EVENTS: ("timestamp", "duration_ms"),
}  # fmt: skip

# The orders a model may ask for, by name, and what each means per index (None: not available there).
ASK_SORTS: dict[str, dict[str, tuple[str, str] | None]] = {
    "newest": {LLM_CALLS: ("timestamp", "desc"), AGENT_EVENTS: ("timestamp", "desc")},
    "oldest": {LLM_CALLS: ("timestamp", "asc"), AGENT_EVENTS: ("timestamp", "asc")},
    "slowest": {LLM_CALLS: ("duration_ms", "desc"), AGENT_EVENTS: ("duration_ms", "desc")},
    "most_expensive": {LLM_CALLS: ("cost_usd", "desc"), AGENT_EVENTS: None},
    "most_tokens": {LLM_CALLS: ("total_tokens", "desc"), AGENT_EVENTS: None},
}


def model_catalogue(index: str) -> dict[str, object]:
    """What a model is told about one index: names, types, one line each, constant example values."""
    return {
        "index": index,
        "about": ABOUT[index],
        "fields": [
            {"name": f.name, "type": f.kind, "about": f.about, **({"values": list(f.values)} if f.values else {})}
            for f in CATALOGUE[index] if f.kind != "stored"
        ],
    }  # fmt: skip
