"""
spark_hooks: LiteLLM pre-call hook for the Spark gateway.

Problem: clients (notably Claude Code >= 2.1 talking to an unrecognized model)
put system/developer-role messages in the middle of the conversation. The Qwen
chat templates served by llama-server either raise
"System message must be at the beginning." (Qwen3.8 -> HTTP 500) or silently
drop them (Qwen3.6). Only *leading* system messages are accepted.

Fix: every system/developer message that appears after the first non-system
message is rewritten as user-role text wrapped in <system-reminder> tags (the
same shape Claude Code itself uses when told the model can't take mid-conv
system messages) and merged into the adjacent user turn, so no two user turns
end up consecutive and the relative order of content is preserved:
  previous message is user  -> appended to it
  else (after skipping any tool-result messages/items that must stay
  attached to the preceding assistant tool call)
       next message is user -> prepended to it
  else                      -> standalone user message there
Leading system messages are left alone (the templates merge them).

Covers /v1/messages (anthropic_messages, incl. the native llama-server
passthrough), /v1/chat/completions and /v1/responses.

Second job: output cap. llama-server treats a request without max_tokens as
"generate until the context is full" (n_predict -1; one such request ran for
21 minutes to 131072 tokens). Every request therefore leaves the gateway with
an explicit output limit:
  no limit, or a non-positive / non-integer one -> DEFAULT_MAX_OUTPUT
  a limit above the model's maximum             -> clamped to that maximum
  a smaller limit                               -> passed through unchanged
Fields: max_tokens / max_completion_tokens (chat, text completion),
max_output_tokens (responses), max_tokens (messages). The per-model maxima
match model_info.max_tokens in litellm.yaml and the `-n` backstop in the
llama-swap config (llama-server's -n is only a default: a request that asks
for more gets more, so the clamp has to happen here).

Third job: lab guard (runs first, fails closed). Research models are named
lab/<name> in LiteLLM and lab-<name> in llama-swap. A request whose model,
after the gateway's own routing (local/<id> -> <id>, openai/<id>), is lab/...
or lab-... is refused with 403 unless the key's metadata has lab: true
(provision-keys.py sets it for LAB_KEY_ALIASES). This also closes the local/*
wildcard, which would otherwise reach any llama-swap ID (local/lab-x). The
refusal is logged with the model, call type and key alias, never the prompt.

Fourth job: no tools on lab models (runs last, fails closed). Lab models never
act through tools, whatever the client sends: every tool field (tools,
tool_choice, functions, function_call, parallel_tool_calls, mcp_servers) is
removed from a lab request, after the normalization above (which can add tool
definitions). That covers Open WebUI's native function calling, where Code
Interpreter, web search and memory arrive as tools. Its legacy mode instead
puts the Code Interpreter instructions into a user message and runs the
<code_interpreter> blocks the model writes; a lab request whose system or user
text carries that prompt is refused with 400. Logged without request content.

One exception: the sandbox key. A key whose metadata has lab: true AND
lab_tools: true (provision-keys.py sets both for the lab-sandbox key only, when
LAB_SANDBOX is on) keeps the tool fields a CLIENT executes: function tools,
tool_choice, functions, function_call, parallel_tool_calls. It is for an eval
harness that runs every tool call inside a sandbox without a network. The
gateway cannot see where a client runs its tools: holding that key is the whole
control, so it goes to that harness and nothing else. Still removed for it:
mcp_servers and every tool that is not a plain function (those would run on the
gateway or a provider, outside any sandbox), judged by shape; a tool_choice or
function_call left pointing at nothing goes too. The Code Interpreter refusal stays.

Two request fields would carry a request past the two lab jobs, so they go
before LiteLLM acts on them. Fallback models named by the client (fallbacks and
its variants) are removed from EVERY request: the router calls a fallback
without running this hook again, so model=coder with a lab fallback would skip
the guard and the strip. extra_body is removed from every lab request, sandbox
key included: LiteLLM merges it into the backend request after this hook.

Frontier routes (litellm.yaml, FRONTIER_GATEWAY): a request whose model is
frontier/<name> goes to a paid provider, not to llama-server, so none of the
llama-server jobs apply. After the two checks that hold for every request (the
client fallback fields are removed, the lab guard runs) and while the frontier
breaker below is closed, it is returned as it came: no system-message rewrite,
no output default or clamp to a local limit, no tool handling. Who may call
these routes is the key's allow-list (provision-keys.py: the orchestrator key
only), not this hook. A frontier/ name with a lab segment is no such route and
keeps the lab jobs.

Frontier breaker: when paid traffic must stop, a frontier/ request is not
refused. Its model is rewritten to FRONTIER_FALLBACK (coder, the most capable
local model) and it then gets the full local treatment above, exactly as if the
client had asked for coder. The breaker is open for a request when:
  1. cost tracking is blind (process-wide, every key, the master key included):
     COST_BLIND_LIMIT completed frontier/ responses in this process used tokens
     but came back without a cost (async_log_success_event counts them, each
     logged at ERROR). A budget that counts nothing protects nothing. It stays
     open until the process restarts; the remedy is to fix the prices of the
     frontier/ entries in litellm.yaml and restart the gateway.
  2. the key is governed and over its soft budget: its metadata carries
     frontier_budget_usd (provision-keys.py writes FRONTIER_MONTHLY_USD there,
     for the orchestrator key) and the key's spend has reached it. Spend comes
     from LiteLLM's key cache, so it can lag by a few requests.
  3. the key is governed and its spend or budget is not a usable number
     (missing, NaN, negative, not a number): fails closed to local, logged once
     per process at ERROR.
A key without frontier_budget_usd (the master key, an unmanaged key) is governed
by rule 1 only. Every fallback logs one WARNING line, "frontier breaker:
<requested model> -> coder, key <alias>, <reason>" (never request content), and
records the requested model as spark_frontier_fallback in LiteLLM's request
metadata: `metadata` for chat and text completions, the existing
`litellm_metadata` for /v1/messages and /v1/responses (there `metadata` is the
client's own field with a fixed schema, so it is never touched). The client
sees the fallback in the response header x-spark-frontier-fallback: <requested
model>. The response's `model` is NOT a sign: LiteLLM echoes the requested name
there even when coder answered (as it does for the claude-* safety net).
LiteLLM's hard key budget (2 x the soft budget, provision-keys.py) is the last
resort if this hook fails: it blocks the key outright.
"""

import logging
import math
import os

from litellm.integrations.custom_logger import CustomLogger

log = logging.getLogger("LiteLLM Proxy")

SYSTEM_ROLES = ("system", "developer")


def _wrap(text):
    text = text.strip("\n")
    if text.startswith("<system-reminder>") and text.endswith("</system-reminder>"):
        return text
    return "<system-reminder>\n" + text + "\n</system-reminder>"


def _tool_name(tool):
    if not isinstance(tool, dict):
        return None
    if tool.get("type") == "tool_definition":
        return (tool.get("definition") or {}).get("name")
    return tool.get("name")


def _text_of(content, tool_defs=None):
    """Plain text of a system message's content (str or list of parts).

    Anthropic tool_addition / tool_removal blocks (Claude Code's
    "mid_conv_tool_change": late MCP tools announced in a system message) are
    turned into a short text note; inline tool definitions are collected into
    tool_defs so the caller can add them to the request's tools[].
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif not isinstance(p, dict):
                continue
            elif isinstance(p.get("text"), str):
                parts.append(p["text"])
            elif p.get("type") in ("tool_addition", "tool_removal"):
                tool = p.get("tool") or {}
                name = _tool_name(tool)
                if not name:
                    continue
                if p["type"] == "tool_addition":
                    parts.append("The tool `%s` is now available." % name)
                    if tool.get("type") == "tool_definition" and tool_defs is not None:
                        tool_defs.append(tool["definition"])
                else:
                    parts.append("The tool `%s` is no longer available; do not call it." % name)
    return "\n\n".join(x for x in parts if x)


def _as_parts(content, part_type):
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": part_type, "text": content}] if content else []
    return list(content)


def _merge(user_msg, texts, part_type, prepend):
    """Return a copy of user_msg with the wrapped texts merged in."""
    new_parts = [{"type": part_type, "text": t} for t in texts]
    parts = _as_parts(user_msg.get("content"), part_type)
    if prepend:
        # Anthropic: tool_result blocks must stay first in the user turn after a tool_use
        k = 0
        while k < len(parts) and isinstance(parts[k], dict) and parts[k].get("type") == "tool_result":
            k += 1
        parts[k:k] = new_parts
    else:
        parts += new_parts
    merged = dict(user_msg)
    merged["content"] = parts
    return merged


def _chat_is_tool_result(m):
    return isinstance(m, dict) and m.get("role") == "tool"


def _responses_is_tool_item(m):
    # function_call / function_call_output / custom_tool_call(_output) / reasoning ... items
    return isinstance(m, dict) and "role" not in m and m.get("type", "message") != "message"


def normalize(
    messages, part_type="text", is_user=None, is_tool_item=_chat_is_tool_result, new_msg_extra=None, tool_defs=None
):
    """Rewrite mid-conversation system/developer messages. Returns (new_list, n_rewritten)."""
    if not isinstance(messages, list):
        return messages, 0
    if is_user is None:
        def is_user(m):
            return isinstance(m, dict) and m.get("role") == "user"

    def is_sys(m):
        return isinstance(m, dict) and m.get("role") in SYSTEM_ROLES

    # leading system messages are fine
    lead = 0
    while lead < len(messages) and is_sys(messages[lead]):
        lead += 1
    if not any(is_sys(m) for m in messages[lead:]):
        return messages, 0

    out = list(messages[:lead])
    n = 0
    i = lead
    while i < len(messages):
        m = messages[i]
        if not is_sys(m):
            out.append(m)
            i += 1
            continue
        # collect a run of consecutive system messages
        texts = []
        while i < len(messages) and is_sys(messages[i]):
            t = _text_of(messages[i].get("content"), tool_defs)
            if t.strip():
                texts.append(_wrap(t))
            n += 1
            i += 1
        if not texts:
            continue
        if out and is_user(out[-1]):
            out[-1] = _merge(out[-1], texts, part_type, prepend=False)
            continue
        # don't split an assistant tool call from its results: move past them first
        while i < len(messages) and is_tool_item(messages[i]):
            out.append(messages[i])
            i += 1
        if i < len(messages) and is_user(messages[i]):
            out.append(_merge(messages[i], texts, part_type, prepend=True))
            i += 1
        else:
            msg = dict(new_msg_extra or {})
            msg.update(role="user", content=[{"type": part_type, "text": t} for t in texts])
            out.append(msg)
    return out, n


def _responses_is_user(m):
    return (
        isinstance(m, dict)
        and m.get("role") == "user"
        and m.get("type", "message") == "message"
    )


# --- output cap -------------------------------------------------------------
# Default output limit for a request that sets none.
DEFAULT_MAX_OUTPUT = int(os.environ.get("SPARK_DEFAULT_MAX_OUTPUT", "16384"))
# Per-alias maximum = litellm.yaml model_info.max_tokens = llama-swap `-n`.
MODEL_MAX_OUTPUT = {
    "coder": 32768,
    "coder-fast": 32768,
    "vision": 32768,
}
# local/<llama-swap model ID> -> the alias that ID serves (an ID with several aliases: its first, so
# muse-glimmer-1.5-30b, which serves coder and vision, is listed as coder)
LOCAL_ID_ALIAS = {
    "muse-glimmer-1.5-30b": "coder",
    "qwen3.6-35b-a3b": "coder-fast",
}
# anything else (unknown names, unknown local/* IDs such as lab models): 16384, never above the smallest alias
# maximum. It was min(MODEL_MAX_OUTPUT.values()) while an alias with 16384 existed (hermes, retired 2026-12-21);
# the value is kept so that the limit for unknown IDs did not rise with that retirement.
FALLBACK_MAX_OUTPUT = min(16384, *MODEL_MAX_OUTPUT.values())
# Routes outside the alias contract (contracts/gateway.yaml), with their own -n. host/qwen4: the pilot model
# in the host's inference container (hypervisor/inference/llama-swap.yaml).
PILOT_MAX_OUTPUT = {"host/qwen4": 32768}

# call_type -> (field to set when missing, all fields that carry a limit)
_CAP_FIELDS = {
    "completion": ("max_tokens", ("max_tokens", "max_completion_tokens")),
    "acompletion": ("max_tokens", ("max_tokens", "max_completion_tokens")),
    "text_completion": ("max_tokens", ("max_tokens",)),
    "atext_completion": ("max_tokens", ("max_tokens",)),
    "anthropic_messages": ("max_tokens", ("max_tokens",)),
    "responses": ("max_output_tokens", ("max_output_tokens",)),
    "aresponses": ("max_output_tokens", ("max_output_tokens",)),
}


def model_max_output(model):
    """Maximum output tokens for a requested model name (alias, claude-*, local/<id>)."""
    if not isinstance(model, str):
        return FALLBACK_MAX_OUTPUT
    if model in MODEL_MAX_OUTPUT:
        return MODEL_MAX_OUTPUT[model]
    if model in PILOT_MAX_OUTPUT:
        return PILOT_MAX_OUTPUT[model]
    if model.startswith("claude-"):  # safety-net route -> coder
        return MODEL_MAX_OUTPUT["coder"]
    if model.startswith("local/"):
        alias = LOCAL_ID_ALIAS.get(model[len("local/"):])
        if alias:
            return MODEL_MAX_OUTPUT[alias]
    return FALLBACK_MAX_OUTPUT


def _as_limit(v):
    """A usable positive int limit, or None (missing, -1, 0, junk)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, float) and v.is_integer():
        return int(v) if v > 0 else None
    if isinstance(v, str) and v.strip().isdigit():
        n = int(v.strip())
        return n if n > 0 else None
    return None


def cap_output(data, call_type):
    """Give the request an explicit, bounded output limit. Returns a list of changes (for the log)."""
    spec = _CAP_FIELDS.get(call_type)
    if spec is None or not isinstance(data, dict):
        return []
    primary, fields = spec
    limit = model_max_output(data.get("model"))
    default = min(DEFAULT_MAX_OUTPUT, limit)
    changes = []
    have = False
    for f in fields:
        if f not in data or data[f] is None:
            if f in data:
                del data[f]
            continue
        n = _as_limit(data[f])
        if n is None:
            changes.append("%s=%r dropped" % (f, data[f]))
            del data[f]
            continue
        have = True
        if n > limit:
            changes.append("%s %d->%d" % (f, n, limit))
            n = limit
        if data[f] != n:
            data[f] = n
    if not have:
        data[primary] = default
        changes.append("%s=%d (default)" % (primary, default))
    elif primary not in data:
        # only max_completion_tokens was given: mirror it into max_tokens, which llama-server reads
        data[primary] = min(_as_limit(data[f]) for f in fields if f in data)
    return changes


# --- frontier routes ----------------------------------------------------------
# The paid provider routes of litellm.yaml (opt-in). Matched exactly as LiteLLM matches a model name
# (case-sensitive, no stripping): any other spelling is not one of those routes and gets the full treatment.
FRONTIER_PREFIX = "frontier/"


def is_frontier_model(model):
    return isinstance(model, str) and model.startswith(FRONTIER_PREFIX)


# --- frontier breaker ------------------------------------------------------------
# Where a frontier/ request goes while the breaker is open: the C3 alias `coder` (contracts/gateway.yaml), the
# most capable local model, and one the orchestrator key holds (provision-keys.py: its allow-list has every
# agent alias). An alias, not a llama-swap ID, so it follows the lineup when the model behind coder changes.
FRONTIER_FALLBACK = "coder"
# Key metadata field with the key's soft budget in USD (provision-keys.py: FRONTIER_MONTHLY_USD). A key that
# has it is "governed": its frontier/ requests go local once its spend reaches the value.
FRONTIER_BUDGET_META = "frontier_budget_usd"
# Request metadata field that records the model the client asked for when the breaker answered locally.
FRONTIER_FALLBACK_TAG = "spark_frontier_fallback"
# Response header that tells the client the breaker answered: its value is the frontier/ model it asked for.
FRONTIER_FALLBACK_HEADER = "x-spark-frontier-fallback"
# litellm_call_id -> requested model, for the response-header hook on the call types where no metadata dict can
# carry the tag (/v1/messages, /v1/responses). Bounded: the oldest entries go first.
_FALLBACK_CALLS_MAX = 2048
_fallback_calls = {}
# The same pairs for the trace logger (spark_traces.py, optional), which runs after the header hook has popped
# its entry: never popped, bounded the same way.
_fallback_log = {}
# Completed frontier/ responses with tokens but no cost (per process, not necessarily in a row) after which
# every frontier/ request of every key goes local until the process restarts.
COST_BLIND_LIMIT = 3
# call types whose `metadata` is LiteLLM's own request metadata; elsewhere (/v1/messages, /v1/responses) the
# proxy keeps its metadata in `litellm_metadata` and `metadata` belongs to the client
_LITELLM_METADATA_IN_METADATA = ("completion", "acompletion", "text_completion", "atext_completion")


class FrontierState:
    """Process-wide breaker state. Plain ints and bools: one event loop per worker process, and a lost update
    between threads would only delay the limit by one event."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.cost_blind_events = 0      # frontier responses with tokens and no cost
        self.cost_blind = False         # True: the breaker is open for every key
        self.bad_spend_logged = False   # the "spend unreadable" ERROR is logged once


frontier_state = FrontierState()


def _usd(v):
    """v as a finite, non-negative float, or None (missing, bool, str, NaN, inf, negative)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) and v >= 0 else None


def _fmt_usd(v):
    return "%.4f" % v


def frontier_breaker(user_api_key_dict):
    """Why this key's frontier/ request must be answered locally (a short text for the log), or None while it
    may go to the provider. Order: cost-blind (every key), then the governed key's soft budget. Any error in
    here opens the breaker: a request answered by a local model costs nothing."""
    try:
        if frontier_state.cost_blind:
            return "cost tracking is blind (%d frontier responses without a cost)" % frontier_state.cost_blind_events
        meta = getattr(user_api_key_dict, "metadata", None)
        if not isinstance(meta, dict) or FRONTIER_BUDGET_META not in meta:
            return None                     # not governed: the master key, an unmanaged key
        budget = _usd(meta[FRONTIER_BUDGET_META])
        spend = _usd(getattr(user_api_key_dict, "spend", None))
        if budget is None or spend is None:
            if not frontier_state.bad_spend_logged:
                frontier_state.bad_spend_logged = True
                log.error("spark_hooks: frontier breaker: key alias %r has no usable %s; its frontier requests go to "
                          "local %s (logged once per process)", getattr(user_api_key_dict, "key_alias", None),
                          "spend" if budget is not None else FRONTIER_BUDGET_META, FRONTIER_FALLBACK)
            return "spend unreadable" if budget is not None else "budget unreadable"
        if spend >= budget:
            return "spend %s >= budget %s" % (_fmt_usd(spend), _fmt_usd(budget))
        return None
    except Exception as e:                  # fail closed to local
        return "breaker error %s" % type(e).__name__


def frontier_fallback(data, call_type, user_api_key_dict, reason):
    """Turn a frontier/ request into a request for FRONTIER_FALLBACK. Logs the model names, the key alias and
    the reason, never request content. The caller then runs the local jobs on it."""
    requested = data.get("model")
    data["model"] = FRONTIER_FALLBACK
    try:
        if call_type in _LITELLM_METADATA_IN_METADATA:
            md = data.setdefault("metadata", {})
        else:                               # never create it: an unknown field could reach the backend
            md = data.get("litellm_metadata")
        if isinstance(md, dict):
            md[FRONTIER_FALLBACK_TAG] = requested
        call_id = data.get("litellm_call_id")
        if isinstance(call_id, str) and call_id and isinstance(requested, str):
            while len(_fallback_calls) >= _FALLBACK_CALLS_MAX:
                _fallback_calls.pop(next(iter(_fallback_calls)))
            _fallback_calls[call_id] = requested
            while len(_fallback_log) >= _FALLBACK_CALLS_MAX:
                _fallback_log.pop(next(iter(_fallback_log)))
            _fallback_log[call_id] = requested
    except Exception:
        pass
    log.warning("spark_hooks: frontier breaker: %r -> %s, key %r, %s (%s)",
                requested, FRONTIER_FALLBACK, getattr(user_api_key_dict, "key_alias", None), reason, call_type)


def fallback_requested(call_id):
    """The frontier/ model a call asked for when the breaker answered it locally, else None (for spark_traces)."""
    return _fallback_log.get(call_id) if isinstance(call_id, str) else None


def _get(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def frontier_fallback_headers(data):
    """{FRONTIER_FALLBACK_HEADER: requested model} when the breaker answered this request, else None. Reads the
    tag frontier_fallback() left in the request metadata, or the call id it remembered."""
    if not isinstance(data, dict):
        return None
    requested = None
    for field in ("metadata", "litellm_metadata"):
        md = data.get(field)
        if isinstance(md, dict) and isinstance(md.get(FRONTIER_FALLBACK_TAG), str):
            requested = md[FRONTIER_FALLBACK_TAG]
            break
    call_id = data.get("litellm_call_id")
    if isinstance(call_id, str):
        remembered = _fallback_calls.pop(call_id, None)
        requested = requested or remembered
    if not (isinstance(requested, str) and is_frontier_model(requested)):
        return None
    # a header value: printable ASCII only (the name passed LiteLLM's model matching, but never trust it here)
    safe = "".join(c for c in requested if 33 <= ord(c) <= 126)[:128]
    return {FRONTIER_FALLBACK_HEADER: safe} if safe else None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _logged_model_group(kwargs):
    """The model group (the client-facing model name) of a completed request, from LiteLLM's logging kwargs."""
    params = kwargs.get("litellm_params")
    if isinstance(params, dict):
        for field in ("metadata", "litellm_metadata"):
            md = params.get(field)
            if isinstance(md, dict) and isinstance(md.get("model_group"), str):
                return md["model_group"]
    slo = kwargs.get("standard_logging_object")
    if isinstance(slo, dict) and isinstance(slo.get("model_group"), str):
        return slo["model_group"]
    return None


def _logged_tokens(kwargs, response_obj):
    """Total tokens of a completed request: the response's usage, else LiteLLM's standard logging object."""
    usage = _get(response_obj, "usage")
    if usage is not None:
        total = _num(_get(usage, "total_tokens"))
        if total:
            return total
        for a, b in (("prompt_tokens", "completion_tokens"), ("input_tokens", "output_tokens")):
            n = (_num(_get(usage, a)) or 0) + (_num(_get(usage, b)) or 0)
            if n:
                return n
    slo = kwargs.get("standard_logging_object")
    if isinstance(slo, dict):
        return _num(slo.get("total_tokens")) or 0
    return 0


def note_frontier_cost(kwargs, response_obj):
    """Count a completed frontier/ response that used tokens but has no cost; at COST_BLIND_LIMIT open the
    breaker for every key. A response with a cost changes nothing (the counter is never reset by one).
    Returns True when this response was counted."""
    if not isinstance(kwargs, dict):
        return False
    model = _logged_model_group(kwargs)
    if not is_frontier_model(model):
        return False
    tokens = _logged_tokens(kwargs, response_obj)
    if not tokens or tokens <= 0:
        return False
    cost = kwargs.get("response_cost")
    if cost is None and isinstance(kwargs.get("standard_logging_object"), dict):
        cost = kwargs["standard_logging_object"].get("response_cost")
    cost = _num(cost)
    if cost is not None and cost > 0:
        return False
    frontier_state.cost_blind_events += 1
    log.error("spark_hooks: frontier cost untracked: %r, tokens %d (event %d, limit %d)",
              model, tokens, frontier_state.cost_blind_events, COST_BLIND_LIMIT)
    if frontier_state.cost_blind_events >= COST_BLIND_LIMIT and not frontier_state.cost_blind:
        frontier_state.cost_blind = True
        log.error("spark_hooks: frontier breaker OPEN for every key: %d frontier responses came back without a "
                  "cost, so no budget counts them. Every frontier/ request now goes to local %s until this "
                  "process restarts. Remedy: fix the prices in litellm.yaml, then restart the gateway",
                  frontier_state.cost_blind_events, FRONTIER_FALLBACK)
    return True


# --- research fallback -----------------------------------------------------------
# Research mode (hypervisor: gpu-mode research) takes both GPUs away from this VM: every local model is off.
# A key the operator opted in (provision-keys.py: RESEARCH_FALLBACK_KEYS) then has its requests for a local
# alias answered by ONE paid stand-in model, up to the key's own budget. Every other key sends nothing outside:
# its request goes to the local model and fails there. This is the only place where a request for a local model
# can leave the machine, so every doubt ends in "no": an unreadable flag is "research mode is off", and an
# unreadable budget or spend refuses the request.
#
# The flag: gpu-mode writes this VM's boot id to RESEARCH_FLAG once it has restarted it without a GPU. Leaving
# research mode always restarts the VM, and a flag from an earlier boot does not match, so a flag can never
# outlive the mode. The directory is mounted read-only into this container.
RESEARCH_FLAG = os.environ.get("SPARK_RESEARCH_FLAG", "/app/research/on")
BOOT_ID = os.environ.get("SPARK_BOOT_ID_FILE", "/proc/sys/kernel/random/boot_id")
# The stand-in: a frontier/ route of litellm.yaml (the tests check it exists there and in provision-keys.py).
RESEARCH_MODEL = "frontier/gpt-6.3-astra"
# The local aliases that are rerouted, by exact name. Not local/<id> (an eval asks for those bytes), not a lab
# model (lab_guard comes first), not claude-* (Claude Code's background tasks).
RESEARCH_LOCAL = ("coder", "coder-fast", "vision")
# Key metadata field with the key's research budget in USD; a key without it is never rerouted.
RESEARCH_BUDGET_META = "research_budget_usd"
RESEARCH_TAG = "spark_research_fallback"
# Response header on a rerouted request: its value is the stand-in model that answered.
RESEARCH_HEADER = "x-spark-research-fallback"
# Request fields only llama-server understands; a provider answers 400 to some of them.
RESEARCH_DROP_FIELDS = ("chat_template_kwargs", "top_k", "min_p", "typical_p", "repeat_penalty", "repetition_penalty",
                        "mirostat", "mirostat_tau", "mirostat_eta", "cache_prompt", "samplers", "grammar",
                        "id_slot", "n_probs", "reasoning_format")
_research_calls = {}


def _read_id(path):
    with open(path) as f:
        return f.read(128).strip()


def research_mode_on():
    """True only when the flag holds this boot's id. Any error is False."""
    try:
        flag = _read_id(RESEARCH_FLAG)
        return len(flag) >= 16 and flag == _read_id(BOOT_ID)
    except Exception:
        return False


def research_fallback(user_api_key_dict, data, call_type):
    """Reroute an opted-in key's request for a local alias to RESEARCH_MODEL while research mode is on.
    Returns True when it did. Raises 503 when the key is opted in but may not spend (budget used up or
    unreadable, cost tracking blind): the local model it asked for is off, so a clear refusal is the answer.
    Logs model names, the key alias and the reason, never request content."""
    if not isinstance(data, dict):
        return False
    requested = data.get("model")
    if not isinstance(requested, str) or requested.strip().lower() not in RESEARCH_LOCAL:
        return False
    meta = getattr(user_api_key_dict, "metadata", None)
    if not isinstance(meta, dict) or RESEARCH_BUDGET_META not in meta:
        return False                        # not opted in: nothing leaves
    if not research_mode_on():
        return False
    alias = getattr(user_api_key_dict, "key_alias", None)
    budget = _usd(meta[RESEARCH_BUDGET_META])
    spend = _usd(getattr(user_api_key_dict, "spend", None))
    if frontier_state.cost_blind:
        reason = "cost tracking is blind"
    elif budget is None or spend is None:
        reason = "the key's research budget or spend is unreadable"
    elif spend >= budget:
        reason = "the key's research budget is used up (%s of %s USD)" % (_fmt_usd(spend), _fmt_usd(budget))
    else:
        reason = None
    if reason:
        log.warning("spark_hooks: research fallback REFUSED: %r, key %r, %s (%s)", requested, alias, reason, call_type)
        raise _HTTPException(status_code=503, detail="Research mode: the local models are off, and this key gets "
                             "no external stand-in: %s." % reason)
    data["model"] = RESEARCH_MODEL
    for field in RESEARCH_DROP_FIELDS:
        data.pop(field, None)
    extra = data.get("extra_body")
    if isinstance(extra, dict):
        for field in RESEARCH_DROP_FIELDS:
            extra.pop(field, None)
    try:
        md = data.setdefault("metadata", {}) if call_type in _LITELLM_METADATA_IN_METADATA else data.get("litellm_metadata")
        if isinstance(md, dict):
            md[RESEARCH_TAG] = requested
        call_id = data.get("litellm_call_id")
        if isinstance(call_id, str) and call_id:
            while len(_research_calls) >= _FALLBACK_CALLS_MAX:
                _research_calls.pop(next(iter(_research_calls)))
            _research_calls[call_id] = requested
    except Exception:
        pass
    log.warning("spark_hooks: research fallback: %r -> %s, key %r (%s)", requested, RESEARCH_MODEL, alias, call_type)
    return True


def research_fallback_headers(data):
    """{RESEARCH_HEADER: RESEARCH_MODEL} when this request was rerouted, else None."""
    if not isinstance(data, dict):
        return None
    hit = False
    for field in ("metadata", "litellm_metadata"):
        md = data.get(field)
        if isinstance(md, dict) and isinstance(md.get(RESEARCH_TAG), str):
            hit = True
    call_id = data.get("litellm_call_id")
    if isinstance(call_id, str) and _research_calls.pop(call_id, None) is not None:
        hit = True
    return {RESEARCH_HEADER: RESEARCH_MODEL} if hit else None


# --- lab guard -----------------------------------------------------------------
try:
    from fastapi import HTTPException as _HTTPException
except ImportError:  # tests run without LiteLLM / FastAPI
    class _HTTPException(Exception):
        def __init__(self, status_code, detail=None):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

# route prefixes the gateway strips before llama-swap sees the ID (litellm.yaml: local/* -> openai/*)
_ROUTE_PREFIXES = ("local/", "openai/")


def resolve_model(model):
    """The name a request ends up at: lower-cased, route prefixes removed (repeatedly)."""
    if not isinstance(model, str):
        return ""
    m = model.strip().lower()
    changed = True
    while changed:
        changed = False
        for p in _ROUTE_PREFIXES:
            if m.startswith(p):
                m, changed = m[len(p):].lstrip(), True
    return m


def is_lab_model(model):
    """lab/<name> (LiteLLM) or lab-<name> (llama-swap), directly or through local/* / openai/*.

    Every path segment is checked, so no prefix spelling reaches a lab ID."""
    for seg in resolve_model(model).split("/"):
        seg = seg.strip()
        if seg == "lab" or seg.startswith("lab-"):
            return True
    return False


def key_has_lab(user_api_key_dict):
    meta = getattr(user_api_key_dict, "metadata", None)
    return isinstance(meta, dict) and meta.get("lab") is True


def key_has_lab_tools(user_api_key_dict):
    """The sandbox key: lab AND lab_tools, both exactly True. Anything else keeps the strip."""
    meta = getattr(user_api_key_dict, "metadata", None)
    return isinstance(meta, dict) and meta.get("lab") is True and meta.get("lab_tools") is True


def lab_guard(user_api_key_dict, data, call_type):
    """Raise 403 for a lab model without lab key metadata. Logs no request content."""
    if not isinstance(data, dict) or not is_lab_model(data.get("model")):
        return
    if key_has_lab(user_api_key_dict):
        return
    alias = getattr(user_api_key_dict, "key_alias", None)
    log.warning("spark_hooks: refused lab model %r for key alias %r (%s): key metadata lacks lab=true",
                data.get("model"), alias, call_type)
    raise _HTTPException(status_code=403, detail={"error": "model %r needs a lab-enabled key" % data.get("model")})


# --- no tools on lab models ------------------------------------------------------
LAB_TOOL_FIELDS = ("tools", "tool_choice", "functions", "function_call", "parallel_tool_calls", "mcp_servers")
# What the sandbox key never keeps: fields the gateway or a provider would act on itself.
LAB_SERVER_TOOL_FIELDS = ("mcp_servers",)
# Removed from a lab request for every key: LiteLLM merges extra_body into what the backend gets.
LAB_PASSTHROUGH_FIELDS = ("extra_body",)
# Open WebUI's legacy-mode Code Interpreter prompt (DEFAULT_CODE_INTERPRETER_PROMPT, v0.11.4)
CODE_INTERPRETER_MARKER = '<code_interpreter type="code"'
_INSTRUCTION_ROLES = ("system", "developer", "user")


def _texts(content):
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                yield part
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                yield part["text"]


def _instruction_texts(data):
    """System and user text of a chat, messages or responses request (not assistant output)."""
    yield from _texts(data.get("system"))
    yield from _texts(data.get("instructions"))
    items = data.get("messages")
    if not isinstance(items, list):
        items = data.get("input")
        if isinstance(items, str):
            yield items
            return
        if not isinstance(items, list):
            return
    for m in items:
        if isinstance(m, dict) and m.get("role") in _INSTRUCTION_ROLES:
            yield from _texts(m.get("content"))


def _named(t):
    """Name of a tool definition or of a tool_choice: chat {"function": {"name"}}, else {"name"}."""
    fn = t.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        return fn["name"]
    return t.get("name") if isinstance(t.get("name"), str) else None


def _is_client_tool(t):
    """A tool the CLIENT executes, by shape. Everything else (web search, code execution, computer
    use, MCP, provider-native entries, an explicit type null, an empty shell) is not."""
    if not isinstance(t, dict):
        return False
    if "type" not in t:        # messages: {"name", "input_schema"}
        return isinstance(t.get("name"), str) and isinstance(t.get("input_schema"), dict)
    if t["type"] == "function":   # chat: {"function": {"name"}}; responses: {"name"}
        return _named(t) is not None
    if t["type"] == "custom":
        return isinstance(t.get("name"), str)
    return False


def _choice_fits(choice, names):
    """A tool_choice that refers to nothing the hook removed: a mode, or a kept tool by name."""
    if isinstance(choice, str):                      # auto / none / required / any
        return True
    if not isinstance(choice, dict):
        return False
    if choice.get("type") in ("auto", "any", "none"):
        return True
    if choice.get("type") in ("function", "tool", "custom"):
        return _named(choice) in names
    return False


def _keep_client_tools(data):
    """For the sandbox key: drop the server-side fields, every tool that is not a client function
    tool, and every tool field left pointing at nothing. Returns what was removed."""
    removed = [f for f in LAB_SERVER_TOOL_FIELDS if f in data]
    for f in removed:
        del data[f]
    names = set()
    for field in ("tools", "functions"):
        if field not in data:
            continue
        items = data[field] if isinstance(data[field], list) else [None]
        if field == "tools":
            kept = [t for t in items if _is_client_tool(t)]
        else:                                        # legacy chat: a list of bare function definitions
            kept = [t for t in items if isinstance(t, dict) and isinstance(t.get("name"), str)]
        if len(kept) != len(items):
            removed.append("%s[%d not a function]" % (field, len(items) - len(kept)))
        if kept:
            data[field] = kept
            names.update(n for n in map(_named, kept) if n)
        else:
            del data[field]
            if "not a function" not in removed[-1]:
                removed.append(field)
    if "tools" not in data:
        gone = [f for f in ("tool_choice", "parallel_tool_calls") if f in data]
    else:
        gone = [f for f in ("tool_choice",) if f in data and not _choice_fits(data[f], names)]
    if "functions" not in data and "function_call" in data:
        gone.append("function_call")
    for f in gone:
        del data[f]
    return removed + gone


def lab_no_tools(data, call_type, user_api_key_dict=None):
    """Strip tool fields from a lab request; raise 400 for Open WebUI's legacy Code Interpreter.
    The sandbox key (key_has_lab_tools) keeps client-executed function tools. extra_body goes for
    every key: LiteLLM merges it into the backend request after this hook, so it would carry tools
    past the strip. Returns the removed field names."""
    if not isinstance(data, dict) or not is_lab_model(data.get("model")):
        return []
    if any(CODE_INTERPRETER_MARKER in t for t in _instruction_texts(data)):
        log.warning("spark_hooks: refused lab model %r (%s): Code Interpreter prompt in the request",
                    data.get("model"), call_type)
        raise _HTTPException(status_code=400, detail={
            "error": "lab models cannot use Code Interpreter or other tools; turn it off for this chat"})
    removed = [f for f in LAB_PASSTHROUGH_FIELDS if f in data]
    for f in removed:
        del data[f]
    if key_has_lab_tools(user_api_key_dict):
        removed += _keep_client_tools(data)
        if data.get("tools") or data.get("functions"):
            log.info("spark_hooks: lab request keeps its function tools for sandbox key alias %r (%s, model=%r)",
                     getattr(user_api_key_dict, "key_alias", None), call_type, data.get("model"))
    else:
        tools = [f for f in LAB_TOOL_FIELDS if f in data]
        for f in tools:
            del data[f]
        removed += tools
    if removed:
        log.warning("spark_hooks: removed %s from a lab request (%s, model=%r)",
                    ", ".join(removed), call_type, data.get("model"))
    return removed


# --- no client-chosen second model -------------------------------------------------
# LiteLLM lets a request name fallback models. The router calls them without running this hook
# again, so a request for an allowed model could reach a lab model through one, past the lab guard
# and the tool strip. The gateway config defines no fallbacks, so nothing legitimate sends these.
CLIENT_ROUTING_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks",
                         "mock_testing_fallbacks", "mock_testing_context_fallbacks",
                         "mock_testing_content_policy_fallbacks")


def strip_client_routing(data, call_type):
    """Remove client-supplied fallback fields from every request. Returns the removed field names."""
    if not isinstance(data, dict):
        return []
    removed = [f for f in CLIENT_ROUTING_FIELDS if f in data]
    for f in removed:
        del data[f]
    if removed:
        log.warning("spark_hooks: removed %s from a request (%s, model=%r): clients may not name fallback models",
                    ", ".join(removed), call_type, data.get("model"))
    return removed


class SparkHooks(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        strip_client_routing(data, call_type)           # first: the guard below reads data["model"] only
        lab_guard(user_api_key_dict, data, call_type)   # outside the try blocks: never skipped
        if research_fallback(user_api_key_dict, data, call_type):
            return data                                  # a provider's model now: nothing below applies
        if isinstance(data, dict) and is_frontier_model(data.get("model")) and not is_lab_model(data.get("model")):
            reason = frontier_breaker(user_api_key_dict)
            if reason is None:
                return data                              # a provider's model: nothing below applies
            # breaker open: from here on this is a request for local coder, with every local job below
            frontier_fallback(data, call_type, user_api_key_dict, reason)
        try:
            if call_type in ("anthropic_messages", "completion", "acompletion", "text_completion"):
                tool_defs = []
                new, n = normalize(data.get("messages"), "text", tool_defs=tool_defs)
                if n:
                    data["messages"] = new
                if tool_defs and call_type == "anthropic_messages":
                    tools = list(data.get("tools") or [])
                    have = {t.get("name") for t in tools if isinstance(t, dict)}
                    tools += [d for d in tool_defs if isinstance(d, dict) and d.get("name") not in have]
                    data["tools"] = tools
            elif call_type in ("responses", "aresponses"):
                n = 0
                inp = data.get("input")
                if isinstance(inp, list):
                    new, n = normalize(
                        inp, "input_text", _responses_is_user, _responses_is_tool_item, {"type": "message"}
                    )
                    if n:
                        data["input"] = new
            else:
                n = 0
            if n:
                log.info(
                    "spark_hooks: rewrote %d mid-conversation system message(s) as user <system-reminder> (%s, model=%s)",
                    n, call_type, data.get("model"),
                )
        except Exception as e:  # never break a request because of the hook
            log.warning("spark_hooks: normalization skipped: %r", e)
        try:
            changes = cap_output(data, call_type)
            if changes:
                log.info("spark_hooks: output cap %s (%s, model=%s)", ", ".join(changes), call_type, data.get("model"))
        except Exception as e:
            log.warning("spark_hooks: output cap skipped: %r", e)
        lab_no_tools(data, call_type, user_api_key_dict)   # last and outside the try blocks: never skipped
        return data

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        """Do not fail blind on cost: see note_frontier_cost. Never raises into LiteLLM's logging."""
        try:
            note_frontier_cost(kwargs, response_obj)
        except Exception as e:
            log.warning("spark_hooks: frontier cost check skipped: %r", e)


    async def async_post_call_response_headers_hook(self, data, user_api_key_dict, response,
                                                    request_headers=None, litellm_call_info=None):
        """Mark a breaker fallback on the response (success or failure). Never raises."""
        try:
            return research_fallback_headers(data) or frontier_fallback_headers(data)
        except Exception as e:
            log.warning("spark_hooks: fallback header skipped: %r", e)
            return None


proxy_handler_instance = SparkHooks()
