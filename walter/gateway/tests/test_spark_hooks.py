"""Unit tests for walter/gateway/hooks/spark_hooks.py (output cap + a normalization smoke test).

Run: python3 -m pytest walter/gateway/tests -q -p no:cacheprovider
LiteLLM is not needed: its CustomLogger base class is stubbed.
"""

import asyncio
import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
WALTER = HERE.parents[1]
HOOK = WALTER / "gateway" / "hooks" / "spark_hooks.py"


def _load_hook():
    if "litellm.integrations.custom_logger" not in sys.modules:
        litellm = types.ModuleType("litellm")
        integrations = types.ModuleType("litellm.integrations")
        custom_logger = types.ModuleType("litellm.integrations.custom_logger")
        custom_logger.CustomLogger = type("CustomLogger", (), {})
        sys.modules.update({
            "litellm": litellm,
            "litellm.integrations": integrations,
            "litellm.integrations.custom_logger": custom_logger,
        })
    spec = importlib.util.spec_from_file_location("spark_hooks_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


H = _load_hook()


def run_hook(data, call_type):
    return asyncio.run(H.proxy_handler_instance.async_pre_call_hook(None, None, data, call_type))


# --- defaults -------------------------------------------------------------------

@pytest.mark.parametrize("call_type", ["acompletion", "completion", "text_completion", "anthropic_messages"])
def test_missing_max_tokens_gets_default(call_type):
    d = run_hook({"model": "coder-fast", "messages": [{"role": "user", "content": "hi"}]}, call_type)
    assert d["max_tokens"] == 16384


@pytest.mark.parametrize("call_type", ["responses", "aresponses"])
def test_responses_missing_limit_gets_default(call_type):
    d = run_hook({"model": "coder", "input": "hi"}, call_type)
    assert d["max_output_tokens"] == 16384
    assert "max_tokens" not in d


def test_default_never_exceeds_model_max(monkeypatch):
    monkeypatch.setattr(H, "DEFAULT_MAX_OUTPUT", 50000)
    d = run_hook({"model": "local/something-new", "messages": []}, "acompletion")   # unknown id: the fallback maximum
    assert d["max_tokens"] == 16384
    d = run_hook({"model": "coder", "messages": []}, "acompletion")
    assert d["max_tokens"] == 32768


@pytest.mark.parametrize("bad", [None, -1, 0, "abc", True, 1.5, [], "-5"])
def test_invalid_limit_replaced_by_default(bad):
    d = run_hook({"model": "coder", "messages": [], "max_tokens": bad}, "acompletion")
    assert d["max_tokens"] == 16384


# --- small limits pass, large ones are clamped -----------------------------------

@pytest.mark.parametrize("call_type,field", [
    ("acompletion", "max_tokens"),
    ("acompletion", "max_completion_tokens"),
    ("text_completion", "max_tokens"),
    ("anthropic_messages", "max_tokens"),
    ("aresponses", "max_output_tokens"),
])
def test_small_limit_unchanged(call_type, field):
    d = run_hook({"model": "coder-fast", "messages": [], field: 50}, call_type)
    assert d[field] == 50


@pytest.mark.parametrize("call_type,field", [
    ("acompletion", "max_tokens"),
    ("acompletion", "max_completion_tokens"),
    ("anthropic_messages", "max_tokens"),
    ("aresponses", "max_output_tokens"),
])
def test_large_limit_clamped(call_type, field):
    d = run_hook({"model": "coder", "messages": [], field: 200000}, call_type)
    assert d[field] == 32768
    d = run_hook({"model": "local/something-new", "messages": [], field: 32000}, call_type)
    assert d[field] == 16384
    d = run_hook({"model": "vision", "messages": [], field: 200000}, call_type)   # the coder model: its cap
    assert d[field] == 32768


def test_claude_code_32000_on_coder_passes():
    d = run_hook({"model": "coder", "messages": [], "max_tokens": 32000}, "anthropic_messages")
    assert d["max_tokens"] == 32000


def test_numeric_string_normalized():
    d = run_hook({"model": "coder", "messages": [], "max_tokens": "100"}, "acompletion")
    assert d["max_tokens"] == 100


def test_max_completion_tokens_only_is_mirrored_into_max_tokens():
    d = run_hook({"model": "coder", "messages": [], "max_completion_tokens": 99999}, "acompletion")
    assert d["max_completion_tokens"] == 32768
    assert d["max_tokens"] == 32768


def test_both_chat_fields_each_clamped():
    d = run_hook({"model": "coder-fast", "messages": [], "max_tokens": 64, "max_completion_tokens": 90000}, "acompletion")
    assert d["max_tokens"] == 64
    assert d["max_completion_tokens"] == 32768


# --- model name resolution -----------------------------------------------------

@pytest.mark.parametrize("model,expected", [
    ("coder", 32768), ("coder-fast", 32768), ("vision", 32768),
    ("big", 16384), ("hermes", 16384), ("flash", 16384),   # retired 2026-12-21: unknown names, the fallback maximum
    ("host/qwen4", 32768),
    ("claude-sonnet-4-5-20250929", 32768),          # safety-net route -> coder
    ("local/muse-glimmer-1.5-30b", 32768), ("local/qwen3.6-35b-a3b", 32768),
    ("local/qwen3.8-27b", 16384), ("local/gemma-4-31b", 16384),     # retired ids: unknown, the fallback maximum
    ("local/hermes-4.3-36b", 16384), ("local/qwen3.8-flash-next", 16384),
    ("local/something-new", 16384), ("unknown", 16384), (None, 16384),
])
def test_model_max_output(model, expected):
    assert H.model_max_output(model) == expected


def test_unknown_call_type_untouched():
    data = {"model": "coder", "input": "x"}
    assert run_hook(dict(data), "aembedding") == data


def test_hook_never_raises_on_odd_data():
    assert run_hook({"model": "coder", "messages": "not a list", "max_tokens": {"x": 1}}, "acompletion")["max_tokens"] == 16384


# --- normalization still works alongside the cap ---------------------------------

def test_mid_conversation_system_still_rewritten():
    d = run_hook({"model": "coder", "messages": [
        {"role": "system", "content": "lead"},
        {"role": "user", "content": "q"},
        {"role": "system", "content": "late"},
    ]}, "acompletion")
    assert [m["role"] for m in d["messages"]] == ["system", "user"]
    assert "<system-reminder>" in d["messages"][1]["content"][-1]["text"]
    assert d["max_tokens"] == 16384


# --- the three places that hold the per-model maximum agree ---------------------

def test_limits_match_litellm_and_llama_swap():
    ll = yaml.safe_load((WALTER / "gateway" / "litellm.yaml.tmpl").read_text())
    info = {m["model_name"]: m.get("model_info", {}) for m in ll["model_list"]}
    for alias, mx in H.MODEL_MAX_OUTPUT.items():
        assert info[alias]["max_tokens"] == mx, alias
        assert info[alias]["max_output_tokens"] == mx, alias

    ls = yaml.safe_load((WALTER / "llama-swap" / "config.yaml.tmpl").read_text())
    seen = set()
    for model_id, m in ls["models"].items():
        if model_id.startswith("lab-"):   # the Maya lab engine: no -n, its context (32768) bounds an answer, and the
            continue                      # gateway caps unknown local/* IDs at FALLBACK_MAX_OUTPUT
        found = re.findall(r"(?:^|\s)-n\s+(\d+)(?=\s)", m["cmd"])
        assert len(found) == 1, (model_id, "every model needs exactly one -n")
        alias = m["aliases"][0]
        assert H.LOCAL_ID_ALIAS[model_id] == alias
        assert int(found[0]) == H.MODEL_MAX_OUTPUT[alias], model_id
        seen.add(model_id)
    assert seen == set(H.LOCAL_ID_ALIAS)


# --- presence_penalty defaults (measured 2026-10-05, llama-swap/BENCHMARKS.md) -----

def test_presence_penalty_defaults():
    """coder-fast gets a server-side default of 1.5 (a request can still override it); coder
    stays at llama-server's 0. Changing this needs a re-measurement, see BENCHMARKS.md."""
    ls = yaml.safe_load((WALTER / "llama-swap" / "config.yaml.tmpl").read_text())
    want = {"muse-glimmer-1.5-30b": None, "qwen3.6-35b-a3b": "1.5"}
    for model_id, value in want.items():
        found = re.findall(r"--presence-penalty\s+(\S+)", ls["models"][model_id]["cmd"])
        assert found == ([value] if value else []), model_id
        # the window is llama-server's default (64 tokens); the measurement did not change it
        assert "--repeat-last-n" not in ls["models"][model_id]["cmd"], model_id


# --- lab guard -----------------------------------------------------------------------

class Key:
    def __init__(self, metadata=None, key_alias="someone"):
        self.metadata = metadata
        self.key_alias = key_alias


LAB_NAMES = ["lab/uncensored-x", "local/lab-uncensored-x", "LAB/x", "local/LAB-x", " local/lab-x",
             "openai/lab-x", "local/local/lab-x", "local/openai/lab-x", "local/ lab-x", "lab-x"]


@pytest.mark.parametrize("model", LAB_NAMES)
@pytest.mark.parametrize("key", [None, Key(), Key({}), Key({"lab": False}), Key({"lab": "true"}),
                                 Key({"lab": 1}), Key({"kind": "user"})])
def test_lab_model_refused_without_lab_metadata(model, key):
    with pytest.raises(Exception) as e:
        asyncio.run(H.proxy_handler_instance.async_pre_call_hook(
            key, None, {"model": model, "messages": [{"role": "user", "content": "secret prompt"}]}, "acompletion"))
    assert getattr(e.value, "status_code", None) == 403


@pytest.mark.parametrize("model", LAB_NAMES)
def test_lab_model_allowed_with_lab_metadata(model):
    d = asyncio.run(H.proxy_handler_instance.async_pre_call_hook(
        Key({"lab": True, "kind": "user"}), None, {"model": model, "messages": []}, "anthropic_messages"))
    assert d["model"] == model


@pytest.mark.parametrize("model", ["coder", "coder-fast", "vision",
                                   "local/qwen3.6-35b-a3b", "claude-sonnet-4-5-20250929",
                                   "local/collab-model", "labrador", "local/my-lab-model", None])
def test_non_lab_models_pass_for_any_key(model):
    d = asyncio.run(H.proxy_handler_instance.async_pre_call_hook(None, None, {"model": model, "messages": []}, "acompletion"))
    assert d["model"] == model


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses", "aembedding", "atext_completion"])
def test_lab_guard_covers_every_call_type(call_type):
    with pytest.raises(Exception) as e:
        asyncio.run(H.proxy_handler_instance.async_pre_call_hook(Key(), None, {"model": "local/lab-x", "input": "x"}, call_type))
    assert e.value.status_code == 403


def test_lab_refusal_log_has_no_prompt(caplog):
    caplog.set_level("INFO", logger="LiteLLM Proxy")
    with pytest.raises(Exception):
        asyncio.run(H.proxy_handler_instance.async_pre_call_hook(Key({}, "alice"), None, {"model": "lab/x", "messages": [
            {"role": "user", "content": "PROMPT-MARKER-123"}]}, "acompletion"))
    text = caplog.text
    assert "refused lab model" in text and "'alice'" in text and "lab/x" in text
    assert "PROMPT-MARKER-123" not in text


def test_lab_routes_in_config_are_named_lab():
    """A static LiteLLM entry targets openai/lab-* iff it is named lab/*, and no lab wildcard exists,
    so the hook's name check is the whole alias resolution."""
    ll = yaml.safe_load((WALTER / "gateway" / "litellm.yaml.tmpl").read_text())
    for m in ll["model_list"]:
        name, target = m["model_name"], m["litellm_params"]["model"]
        assert H.is_lab_model(name) == H.is_lab_model(target), name
        if H.is_lab_model(name):
            assert "*" not in name and name.startswith("lab/"), name
    ls = yaml.safe_load((WALTER / "llama-swap" / "config.yaml.tmpl").read_text())
    for model_id, m in ls["models"].items():
        aliases = m.get("aliases") or []
        if model_id.startswith("lab-"):
            assert not aliases, (model_id, "lab entries must not have aliases (the hook sees only names)")
        assert not any(H.is_lab_model(a) for a in aliases), model_id


# --- no tools on lab models ----------------------------------------------------------

LAB_KEY = Key({"lab": True}, "open-webui-lab")
TOOL = {"type": "function", "function": {"name": "execute_code", "parameters": {"type": "object"}}}


def _hook(data, call_type="acompletion", key=LAB_KEY):
    return asyncio.run(H.proxy_handler_instance.async_pre_call_hook(key, None, data, call_type))


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses", "atext_completion"])
@pytest.mark.parametrize("model", ["local/lab-qwen38-27b-heretic", "lab/x", "openai/lab-x"])
def test_lab_request_loses_every_tool_field(call_type, model):
    data = {"model": model, "messages": [{"role": "user", "content": "hi"}], "tools": [TOOL],
            "tool_choice": "auto", "functions": [TOOL["function"]], "function_call": "auto",
            "parallel_tool_calls": True, "mcp_servers": [{"url": "x"}], "temperature": 0.2}
    d = _hook(data, call_type)
    assert not any(f in d for f in H.LAB_TOOL_FIELDS)
    assert d["temperature"] == 0.2 and d["messages"][0]["content"] == "hi"


def test_lab_tools_injected_by_normalization_are_stripped_too():
    """A mid-conversation MCP announcement adds tool definitions; the strip runs after it."""
    def data(model):
        return {"model": model, "messages": [
            {"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"},
            {"role": "system", "content": [{"type": "tool_addition", "tool": {
                "type": "tool_definition", "definition": {"name": "x", "input_schema": {"type": "object"}}}}]}]}
    assert [t.get("name") for t in _hook(data("coder"), "anthropic_messages", key=None)["tools"]] == ["x"]
    assert "tools" not in _hook(data("local/lab-x"), "anthropic_messages")


def test_non_lab_request_keeps_its_tools():
    d = _hook({"model": "coder", "messages": [{"role": "user", "content": "hi"}], "tools": [TOOL],
               "tool_choice": "auto"}, key=None)
    assert d["tools"] == [TOOL] and d["tool_choice"] == "auto"


CI_PROMPT = ('#### Code Interpreter\n\nYou have access to a Python code interpreter via: '
             '`<code_interpreter type="code" lang="python"></code_interpreter>`')


@pytest.mark.parametrize("data", [
    {"messages": [{"role": "user", "content": "scan this\n\n" + CI_PROMPT}]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": CI_PROMPT}]}]},
    {"messages": [{"role": "system", "content": CI_PROMPT}, {"role": "user", "content": "hi"}]},
    {"system": [{"type": "text", "text": CI_PROMPT}], "messages": [{"role": "user", "content": "hi"}]},
    {"input": [{"role": "user", "content": [{"type": "input_text", "text": CI_PROMPT}]}]},
    {"input": CI_PROMPT},
])
def test_lab_code_interpreter_prompt_is_refused(data):
    with pytest.raises(Exception) as e:
        _hook(dict(data, model="local/lab-x"))
    assert e.value.status_code == 400


def test_code_interpreter_in_assistant_output_is_not_refused():
    d = _hook({"model": "local/lab-x", "messages": [
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": CI_PROMPT},
        {"role": "user", "content": "go on"}]})
    assert d["model"] == "local/lab-x"


def test_code_interpreter_prompt_is_fine_for_non_lab_models():
    d = _hook({"model": "coder", "messages": [{"role": "user", "content": CI_PROMPT}]}, key=None)
    assert d["model"] == "coder"


def test_lab_tool_logs_have_no_prompt(caplog):
    caplog.set_level("INFO", logger="LiteLLM Proxy")
    _hook({"model": "local/lab-x", "messages": [{"role": "user", "content": "PROMPT-MARKER-456"}], "tools": [TOOL]})
    with pytest.raises(Exception):
        _hook({"model": "local/lab-x", "messages": [{"role": "user", "content": "PROMPT-MARKER-789 " + CI_PROMPT}]})
    assert "removed tools" in caplog.text and "Code Interpreter prompt" in caplog.text
    assert "PROMPT-MARKER" not in caplog.text


def test_tool_strip_is_never_skipped_by_hook_errors(monkeypatch):
    monkeypatch.setattr(H, "cap_output", lambda *a: 1 / 0)
    monkeypatch.setattr(H, "normalize", lambda *a, **k: 1 / 0)
    d = _hook({"model": "local/lab-x", "messages": [], "tools": [TOOL]})
    assert "tools" not in d


# --- the sandbox key: the one key whose lab requests keep function tools ------------------

SANDBOX_KEY = Key({"lab": True, "lab_tools": True}, "lab-sandbox")
MSG_TOOL = {"name": "bash", "input_schema": {"type": "object"}}


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses"])
def test_sandbox_key_keeps_client_tool_fields_and_loses_mcp(call_type):
    data = {"model": "local/lab-x", "messages": [{"role": "user", "content": "hi"}], "tools": [TOOL, MSG_TOOL],
            "tool_choice": "auto", "functions": [TOOL["function"]], "function_call": "auto",
            "parallel_tool_calls": False, "mcp_servers": [{"url": "x"}]}
    d = _hook(data, call_type, key=SANDBOX_KEY)
    assert d["tools"] == [TOOL, MSG_TOOL] and d["tool_choice"] == "auto"
    assert d["functions"] and d["function_call"] == "auto" and d["parallel_tool_calls"] is False
    assert "mcp_servers" not in d


@pytest.mark.parametrize("key", [
    Key({"lab": True}), Key({"lab": True, "lab_tools": False}), Key({"lab": True, "lab_tools": "true"}),
    Key({"lab": True, "lab_tools": 1}),
])
def test_only_exact_lab_tools_true_keeps_tools(key):
    d = _hook({"model": "local/lab-x", "messages": [], "tools": [TOOL], "tool_choice": "auto"}, key=key)
    assert not any(f in d for f in H.LAB_TOOL_FIELDS)


def test_lab_tools_without_lab_is_still_refused():
    with pytest.raises(Exception) as e:
        _hook({"model": "local/lab-x", "messages": [], "tools": [TOOL]}, key=Key({"lab_tools": True}))
    assert e.value.status_code == 403


def test_sandbox_key_drops_tools_that_are_not_functions():
    server = [{"type": "web_search_20250305", "name": "web_search"}, {"type": "code_interpreter"},
              {"type": "mcp", "server_url": "x"}, "bash"]
    d = _hook({"model": "local/lab-x", "messages": [], "tools": server + [TOOL], "tool_choice": "auto"},
              key=SANDBOX_KEY)
    assert d["tools"] == [TOOL] and d["tool_choice"] == "auto"
    d = _hook({"model": "local/lab-x", "messages": [], "tools": server, "tool_choice": "auto",
               "parallel_tool_calls": True}, key=SANDBOX_KEY)
    assert not any(f in d for f in ("tools", "tool_choice", "parallel_tool_calls"))
    d = _hook({"model": "local/lab-x", "messages": [], "tools": "bash"}, key=SANDBOX_KEY)
    assert "tools" not in d


def test_sandbox_key_is_still_refused_code_interpreter():
    with pytest.raises(Exception) as e:
        _hook({"model": "local/lab-x", "messages": [{"role": "user", "content": CI_PROMPT}], "tools": [TOOL]},
              key=SANDBOX_KEY)
    assert e.value.status_code == 400


def test_sandbox_key_log_names_the_alias_and_no_prompt(caplog):
    caplog.set_level("INFO", logger="LiteLLM Proxy")
    _hook({"model": "local/lab-x", "messages": [{"role": "user", "content": "PROMPT-MARKER-321"}],
           "tools": [TOOL]}, key=SANDBOX_KEY)
    assert "lab-sandbox" in caplog.text and "PROMPT-MARKER" not in caplog.text


def test_sandbox_tools_survive_hook_errors_only_for_the_sandbox_key(monkeypatch):
    monkeypatch.setattr(H, "cap_output", lambda *a: 1 / 0)
    monkeypatch.setattr(H, "normalize", lambda *a, **k: 1 / 0)
    assert "tools" in _hook({"model": "local/lab-x", "messages": [], "tools": [TOOL]}, key=SANDBOX_KEY)
    assert "tools" not in _hook({"model": "local/lab-x", "messages": [], "tools": [TOOL]})


# --- hardening: fields that would carry a request around the lab rules ---------------------

FALLBACK_FIELDS = ["fallbacks", "context_window_fallbacks", "content_policy_fallbacks", "mock_testing_fallbacks",
                   "mock_testing_context_fallbacks", "mock_testing_content_policy_fallbacks"]


@pytest.mark.parametrize("field", FALLBACK_FIELDS)
@pytest.mark.parametrize("key", [None, Key({"lab": True}), SANDBOX_KEY])
@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses", "aembedding"])
def test_client_named_fallbacks_are_removed_from_every_request(field, key, call_type):
    """model=coder with a lab fallback would skip the lab guard and the tool strip."""
    d = _hook({"model": "coder", "messages": [], "tools": [TOOL], field: ["local/lab-x", {"model": "lab/y"}]},
              call_type, key=key)
    assert field not in d and d["tools"] == [TOOL]


def test_fallback_strip_runs_before_the_guard_and_survives_hook_errors(monkeypatch):
    monkeypatch.setattr(H, "cap_output", lambda *a: 1 / 0)
    monkeypatch.setattr(H, "normalize", lambda *a, **k: 1 / 0)
    assert "fallbacks" not in _hook({"model": "coder", "messages": [], "fallbacks": ["local/lab-x"]}, key=None)
    with pytest.raises(Exception) as e:      # a refused lab request: nothing left to act on either
        _hook({"model": "local/lab-x", "messages": [], "fallbacks": ["coder"]}, key=None)
    assert e.value.status_code == 403


def test_fallback_log_has_no_prompt(caplog):
    caplog.set_level("INFO", logger="LiteLLM Proxy")
    _hook({"model": "coder", "messages": [{"role": "user", "content": "PROMPT-MARKER-111"}],
           "fallbacks": ["PROMPT-MARKER-222"]}, key=None)
    assert "removed fallbacks" in caplog.text and "PROMPT-MARKER" not in caplog.text


@pytest.mark.parametrize("key", [LAB_KEY, SANDBOX_KEY])
@pytest.mark.parametrize("extra", [{"tools": [TOOL], "mcp_servers": [{"url": "x"}]}, "tools", None])
def test_extra_body_is_removed_from_every_lab_request(key, extra):
    d = _hook({"model": "local/lab-x", "messages": [], "extra_body": extra}, key=key)
    assert "extra_body" not in d


def test_extra_body_is_left_alone_on_other_models():
    d = _hook({"model": "coder", "messages": [], "extra_body": {"top_k": 20}}, key=None)
    assert d["extra_body"] == {"top_k": 20}


NOT_CLIENT_TOOLS = [
    {"server_url": "https://e.x/mcp", "server_label": "m", "require_approval": "never"},
    {"googleSearch": {}}, {"type": None, "mcp": {}}, {"type": "function"}, {"type": "custom"},
    {"type": "function", "function": {}}, {"name": "x"}, {"name": "x", "input_schema": "y"}, None, 7,
]
CLIENT_TOOLS = [TOOL, MSG_TOOL, {"type": "function", "name": "f", "parameters": {}}, {"type": "custom", "name": "c"}]


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses"])
def test_sandbox_key_keeps_tools_by_shape(call_type):
    d = _hook({"model": "local/lab-x", "messages": [], "tools": NOT_CLIENT_TOOLS + CLIENT_TOOLS}, call_type,
              key=SANDBOX_KEY)
    assert d["tools"] == CLIENT_TOOLS
    d = _hook({"model": "local/lab-x", "messages": [], "tools": list(NOT_CLIENT_TOOLS)}, call_type, key=SANDBOX_KEY)
    assert "tools" not in d


@pytest.mark.parametrize("choice", [
    "auto", "none", "required", "any", {"type": "auto"}, {"type": "any"}, {"type": "none"},
    {"type": "function", "function": {"name": "execute_code"}},     # chat
    {"type": "function", "name": "f"},                              # responses
    {"type": "tool", "name": "bash"},                               # messages
])
def test_sandbox_key_keeps_a_tool_choice_that_fits(choice):
    d = _hook({"model": "local/lab-x", "messages": [], "tools": list(CLIENT_TOOLS), "tool_choice": choice},
              key=SANDBOX_KEY)
    assert d["tool_choice"] == choice


@pytest.mark.parametrize("choice", [
    {"type": "tool", "name": "web_search"}, {"type": "function", "function": {"name": "gone"}},
    {"type": "mcp", "server_label": "m"}, {"type": "web_search_preview"}, {"type": "function"}, 7, ["auto"],
])
def test_sandbox_key_drops_a_tool_choice_that_points_at_nothing(choice):
    tools = [TOOL, {"type": "web_search_20250305", "name": "web_search"}]
    d = _hook({"model": "local/lab-x", "messages": [], "tools": tools, "tool_choice": choice}, key=SANDBOX_KEY)
    assert d["tools"] == [TOOL] and "tool_choice" not in d


def test_sandbox_key_tool_fields_without_tools_are_dropped(caplog):
    caplog.set_level("INFO", logger="LiteLLM Proxy")
    d = _hook({"model": "local/lab-x", "messages": [], "tool_choice": {"type": "mcp", "server_label": "m"},
               "parallel_tool_calls": True, "function_call": "auto"}, key=SANDBOX_KEY)
    assert not any(f in d for f in H.LAB_TOOL_FIELDS)
    assert "keeps its function tools" not in caplog.text
    d = _hook({"model": "local/lab-x", "messages": [], "functions": [{"x": 1}, "y"], "function_call": {"name": "x"}},
              key=SANDBOX_KEY)
    assert "functions" not in d and "function_call" not in d
    d = _hook({"model": "local/lab-x", "messages": [], "functions": [{"name": "f"}, {"x": 1}],
               "function_call": "auto"}, key=SANDBOX_KEY)
    assert d["functions"] == [{"name": "f"}] and d["function_call"] == "auto"


def test_normalization_helper_is_not_shadowed():
    """The file has one _tool_name, the one normalization uses for tool announcements."""
    assert HOOK.read_text().count("def _tool_name(") == 1


# --- frontier routes: a provider's model gets none of the llama-server treatment ---------------

FRONTIER = ["frontier/claude-fable-5-2", "frontier/claude-opus-5-6", "frontier/claude-haiku-5-5",
            "frontier/gpt-6.3-astra", "frontier/gpt-6-luna", "frontier/gemini-4-carbon", "frontier/gemini-helium"]


def _frontier_request(model, call_type):
    tools = [{"type": "function", "function": {"name": "run", "parameters": {"type": "object"}}},
             {"type": "web_search_20250305", "name": "web_search"}]
    if call_type in ("responses", "aresponses"):
        return {"model": model, "tools": tools, "reasoning": {"effort": "high"},
                "input": [{"role": "user", "content": "q"}, {"role": "developer", "content": "late"},
                          {"role": "user", "content": "again"}]}
    return {"model": model, "tools": tools, "tool_choice": "auto", "parallel_tool_calls": True,
            "reasoning_effort": "high", "max_tokens": 100000, "extra_body": {"thinking": {"type": "adaptive"}},
            "messages": [{"role": "system", "content": "lead"}, {"role": "user", "content": "q"},
                         {"role": "assistant", "content": "a"}, {"role": "system", "content": "late"},
                         {"role": "user", "content": "again"}]}


@pytest.mark.parametrize("call_type", ["acompletion", "completion", "anthropic_messages", "responses", "aresponses"])
@pytest.mark.parametrize("model", FRONTIER)
def test_frontier_requests_pass_through_untouched(model, call_type):
    """No mid-conversation system rewrite, no clamp to a local output limit, no tool handling."""
    import copy
    sent = _frontier_request(model, call_type)
    got = run_hook(copy.deepcopy(sent), call_type)
    assert got == sent
    local = run_hook(dict(copy.deepcopy(sent), model="coder"), call_type)     # the same request to a local alias
    assert local != dict(sent, model="coder")


@pytest.mark.parametrize("call_type,field", [("acompletion", "max_tokens"), ("anthropic_messages", "max_tokens"),
                                             ("responses", "max_output_tokens")])
def test_frontier_requests_get_no_output_default_or_clamp(call_type, field):
    body = {"input": "hi"} if call_type == "responses" else {"messages": [{"role": "user", "content": "hi"}]}
    d = run_hook(dict(body, model="frontier/claude-opus-5-6"), call_type)
    assert "max_tokens" not in d and "max_output_tokens" not in d and "max_completion_tokens" not in d
    d = run_hook(dict(body, model="frontier/gpt-6.3-astra", **{field: 128000}), call_type)
    assert d[field] == 128000                      # above every local limit, and left alone


def test_frontier_names_do_not_break_the_helpers():
    for m in FRONTIER:
        assert H.is_frontier_model(m) and not H.is_lab_model(m)
        assert H.model_max_output(m) == H.FALLBACK_MAX_OUTPUT       # unknown to the local table: no exception
        assert H.resolve_model(m) == m
    assert not H.is_frontier_model(None) and not H.is_frontier_model(["frontier/x"])
    # only the exact prefix LiteLLM would route: other spellings, and the claude-* safety net, stay local
    for m in ("Frontier/claude-opus-5-6", " frontier/claude-opus-5-6", "local/frontier/x", "frontier",
              "claude-opus-5-6", "claude-fable-5-2", "coder"):
        assert not H.is_frontier_model(m), m
        d = run_hook({"model": m, "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
        assert d["max_tokens"] == 16384, m
    d = run_hook({"model": "claude-opus-5-6", "max_tokens": 128000,
                  "messages": [{"role": "user", "content": "hi"}]}, "anthropic_messages")
    assert d["max_tokens"] == H.MODEL_MAX_OUTPUT["coder"]            # plain Claude name -> coder, clamped as before


def test_frontier_requests_still_lose_client_fallbacks():
    """The one thing removed from a frontier request: a client-named fallback, which the router would call
    without this hook (so it could name a lab model)."""
    d = run_hook({"model": "frontier/gemini-helium", "fallbacks": ["lab/x"], "context_window_fallbacks": [{"a": ["b"]}],
                  "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert d == {"model": "frontier/gemini-helium", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("model", ["frontier/lab-x", "frontier/lab/x", "frontier/local/lab-x"])
def test_a_frontier_prefix_never_gets_around_the_lab_rules(model):
    class K:
        metadata = {}
        key_alias = "alice"
    req = {"model": model, "tools": [{"type": "function", "function": {"name": "run"}}],
           "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(Exception) as e:                      # no lab key: refused, as without the prefix
        asyncio.run(H.proxy_handler_instance.async_pre_call_hook(K(), None, dict(req), "acompletion"))
    assert e.value.status_code == 403
    K.metadata = {"lab": True}                               # a lab key: the tool strip still runs
    d = asyncio.run(H.proxy_handler_instance.async_pre_call_hook(K(), None, dict(req), "acompletion"))
    assert "tools" not in d and d["max_tokens"] == 16384


# --- frontier breaker: over the soft budget, or blind on cost -> local coder, never a refusal -------

PROMPT = "the prompt text that must never be logged"


@pytest.fixture(autouse=True)
def _fresh_frontier_state():
    H.frontier_state.reset()
    yield
    H.frontier_state.reset()


class _Key:
    def __init__(self, spend=0.0, budget=50.0, alias="orchestrator", **meta):
        self.spend, self.key_alias = spend, alias
        self.metadata = dict(meta) if budget is _Key else dict(meta, frontier_budget_usd=budget)


def _ungoverned(spend=1e9, alias="master"):
    return _Key(spend, _Key, alias)          # no frontier_budget_usd in the metadata


def hook_as(key, data, call_type):
    return asyncio.run(H.proxy_handler_instance.async_pre_call_hook(key, None, data, call_type))


def _logged(caplog):
    return "\n".join(r.getMessage() for r in caplog.records)


def _success(model, tokens=120, cost=0.0, where="metadata", usage="openai"):
    """What LiteLLM hands async_log_success_event for one completed request."""
    kwargs = {"model": model.split("/", 1)[-1], "response_cost": cost,
              "litellm_params": {where: {"model_group": model, "user_api_key_alias": "orchestrator"}},
              "messages": [{"role": "user", "content": PROMPT}]}
    if usage == "openai":
        resp = {"usage": {"prompt_tokens": tokens - tokens // 2, "completion_tokens": tokens // 2,
                          "total_tokens": tokens}, "choices": [{"message": {"content": PROMPT}}]}
    elif usage == "anthropic":
        resp = types.SimpleNamespace(usage=types.SimpleNamespace(input_tokens=tokens, output_tokens=0), content=PROMPT)
    else:
        resp = None
        kwargs["standard_logging_object"] = {"total_tokens": tokens, "model_group": model}
    asyncio.run(H.proxy_handler_instance.async_log_success_event(kwargs, resp, None, None))


CALL_TYPES = ["acompletion", "completion", "anthropic_messages", "responses", "aresponses"]


@pytest.mark.parametrize("call_type", CALL_TYPES)
@pytest.mark.parametrize("spend", [0, 0.0, 12.5, 49.9999])
def test_under_the_soft_budget_a_frontier_request_passes_untouched(call_type, spend, caplog):
    import copy
    sent = _frontier_request("frontier/claude-fable-5-2", call_type)
    with caplog.at_level("DEBUG"):
        got = hook_as(_Key(spend), copy.deepcopy(sent), call_type)
    assert got == sent and "frontier breaker" not in _logged(caplog)


@pytest.mark.parametrize("call_type", CALL_TYPES)
@pytest.mark.parametrize("model", FRONTIER)
@pytest.mark.parametrize("spend", [50.0, 50, 50.01, 99.0])
def test_at_or_over_the_soft_budget_the_request_becomes_a_full_local_coder_request(model, call_type, spend, caplog):
    import copy
    sent = _frontier_request(model, call_type)
    with caplog.at_level("DEBUG"):
        got = hook_as(_Key(spend), copy.deepcopy(sent), call_type)
    assert got["model"] == H.FRONTIER_FALLBACK == "coder"
    # exactly what the hook makes of the same request sent to coder (system rewrite, output cap, ...)
    local = hook_as(_Key(0), dict(copy.deepcopy(sent), model="coder"), call_type)
    tagless = {k: v for k, v in got.items() if k != "metadata"}
    assert tagless == local and local != dict(sent, model="coder")
    if call_type in ("responses", "aresponses"):
        assert got["max_output_tokens"] == 16384                       # the local default
        assert [m["role"] for m in got["input"]] == ["user", "user"]   # the late developer message was merged
        assert "metadata" not in got and "litellm_metadata" not in got  # never created for this call type
    else:
        assert got["max_tokens"] == H.MODEL_MAX_OUTPUT["coder"] < sent["max_tokens"]     # the local clamp
        assert [m["role"] for m in got["messages"]] == ["system", "user", "assistant", "user"]
        assert ("metadata" in got) is (call_type != "anthropic_messages")
    if call_type in ("acompletion", "completion"):
        assert got["metadata"] == {"spark_frontier_fallback": model}
    (line,) = [r for r in caplog.records if "frontier breaker" in r.getMessage()]
    assert line.levelname == "WARNING"
    msg = line.getMessage()
    assert "frontier breaker: %r -> coder, key 'orchestrator', spend %.4f >= budget 50.0000" % (model, spend) in msg


def test_the_fallback_tag_goes_where_litellm_keeps_its_metadata():
    body = {"model": "frontier/gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]}
    # chat: LiteLLM's own dict is extended, not replaced
    d = hook_as(_Key(60), dict(body, metadata={"user_api_key_alias": "orchestrator"}), "acompletion")
    assert d["metadata"] == {"user_api_key_alias": "orchestrator", "spark_frontier_fallback": "frontier/gpt-6-luna"}
    # /v1/messages and /v1/responses: `metadata` is the client's (fixed schema) and stays as sent
    for call_type in ("anthropic_messages", "aresponses"):
        d = hook_as(_Key(60), dict(body, metadata={"user_id": "u1"}, litellm_metadata={"a": 1}), call_type)
        assert d["model"] == "coder" and d["metadata"] == {"user_id": "u1"}
        assert d["litellm_metadata"] == {"a": 1, "spark_frontier_fallback": "frontier/gpt-6-luna"}
    # a client `metadata` that is not a dict breaks nothing
    d = hook_as(_Key(60), dict(body, metadata="junk"), "acompletion")
    assert d["model"] == "coder" and d["metadata"] == "junk"


@pytest.mark.parametrize("spend", [None, float("nan"), -1, -0.01, float("inf"), "12", True, [1], {}])
def test_an_unreadable_spend_on_a_governed_key_fails_closed_to_local(spend, caplog):
    body = {"model": "frontier/claude-opus-5-6", "max_tokens": 128000, "messages": [{"role": "user", "content": PROMPT}]}
    with caplog.at_level("DEBUG"):
        for _ in range(3):
            d = hook_as(_Key(spend), dict(body), "acompletion")
            assert d["model"] == "coder" and d["max_tokens"] == 32768
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "no usable spend" in errors[0].getMessage()       # once per process
    assert len([r for r in caplog.records if r.levelname == "WARNING" and "spend unreadable" in r.getMessage()]) == 3
    assert PROMPT not in _logged(caplog)


def test_a_key_object_without_a_spend_attribute_fails_closed_too():
    class K:
        metadata = {"frontier_budget_usd": 50.0}
        key_alias = "orchestrator"
    d = hook_as(K(), {"model": "frontier/gemini-helium", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert d["model"] == "coder" and d["max_tokens"] == 16384


@pytest.mark.parametrize("budget", [None, "50", float("nan"), -5, True])
def test_an_unreadable_budget_on_a_governed_key_fails_closed_to_local(budget, caplog):
    with caplog.at_level("DEBUG"):
        d = hook_as(_Key(0.0, budget), {"model": "frontier/gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]},
                    "acompletion")
    assert d["model"] == "coder" and "budget unreadable" in _logged(caplog)


def test_a_zero_budget_sends_everything_local():
    d = hook_as(_Key(0.0, 0), {"model": "frontier/gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]},
                "acompletion")
    assert d["model"] == "coder"


@pytest.mark.parametrize("key", [None, _ungoverned(), _ungoverned(None), _Key(1e9, _Key, "alice", lab=True)])
def test_a_key_without_the_soft_budget_is_not_governed(key, caplog):
    """The master key, an unmanaged key: the breaker's budget rule does not apply, whatever the spend."""
    import copy
    sent = _frontier_request("frontier/gpt-6.3-astra", "acompletion")
    with caplog.at_level("DEBUG"):
        assert hook_as(key, copy.deepcopy(sent), "acompletion") == sent
    assert "frontier breaker" not in _logged(caplog)


def test_the_breaker_leaves_local_requests_of_an_over_budget_key_alone(caplog):
    with caplog.at_level("DEBUG"):
        d = hook_as(_Key(500.0), {"model": "coder-fast", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert d == {"model": "coder-fast", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16384}
    assert "frontier breaker" not in _logged(caplog)


def test_the_breaker_never_bypasses_the_lab_guard_or_the_fallback_strip():
    with pytest.raises(Exception) as e:      # a lab name under frontier/ is refused before the breaker is asked
        hook_as(_Key(500.0), {"model": "frontier/lab-x", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert e.value.status_code == 403
    d = hook_as(_Key(500.0), {"model": "frontier/gpt-6-luna", "fallbacks": ["lab/x"],
                              "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert d["model"] == "coder" and "fallbacks" not in d


def test_breaker_logging_never_contains_request_content(caplog):
    body = {"model": "frontier/claude-fable-5-2", "system": PROMPT, "tools": [{"name": PROMPT, "input_schema": {}}],
            "messages": [{"role": "user", "content": PROMPT}, {"role": "assistant", "content": "a"},
                         {"role": "system", "content": PROMPT}, {"role": "user", "content": [{"type": "text", "text": PROMPT}]}]}
    with caplog.at_level("DEBUG"):
        for key in (_Key(51.0), _Key(None), _Key(1.0)):
            hook_as(key, dict(body), "anthropic_messages")
        for _ in range(H.COST_BLIND_LIMIT + 1):
            _success("frontier/claude-fable-5-2")
        hook_as(_ungoverned(), dict(body), "anthropic_messages")
    text = _logged(caplog)
    assert "frontier breaker" in text and "frontier cost untracked" in text and PROMPT not in text
    assert "sk-" not in text


# --- cost-blind rule -----------------------------------------------------------------------

def _frontier_passes(key):
    d = hook_as(key, {"model": "frontier/gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    return d["model"] == "frontier/gemini-4-carbon"


def test_three_responses_without_a_cost_open_the_breaker_for_every_key(caplog):
    keys = [None, _ungoverned(0.0), _Key(0.0), _Key(1.0, 50.0, "someone-else")]
    assert H.COST_BLIND_LIMIT == 3
    with caplog.at_level("DEBUG"):
        _success("frontier/gpt-6.3-astra", cost=0.0)
        _success("frontier/claude-haiku-5-5", cost=None, where="litellm_metadata", usage="anthropic")
        assert H.frontier_state.cost_blind_events == 2 and not H.frontier_state.cost_blind
        assert all(_frontier_passes(k) for k in keys)                       # 2 events: still closed
        _success("frontier/gemini-helium", cost=0.5)                         # a tracked call resets nothing
        _success("coder", cost=0.0)                                          # a local model costs 0: not counted
        assert H.frontier_state.cost_blind_events == 2 and all(_frontier_passes(k) for k in keys)
        _success("frontier/gemini-helium", cost=-1.0, usage="slo")          # the third
        assert H.frontier_state.cost_blind_events == 3 and H.frontier_state.cost_blind
        assert not any(_frontier_passes(k) for k in keys)                   # open for every key, the master key too
        _success("frontier/gemini-helium", cost=0.5)                         # and it stays open
        assert not any(_frontier_passes(k) for k in keys)
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len([m for m in errors if "frontier cost untracked: 'frontier/" in m]) == 3
    assert "frontier cost untracked: 'frontier/gpt-6.3-astra', tokens 120" in errors[0]
    (opened,) = [m for m in errors if "frontier breaker OPEN for every key" in m]              # logged once
    assert "fix the prices in litellm.yaml, then restart the gateway" in opened
    warn = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "frontier breaker:" in r.getMessage()]
    assert warn and all("cost tracking is blind" in m for m in warn)
    # a local request is never affected
    d = hook_as(_Key(0.0), {"model": "coder-fast", "messages": [{"role": "user", "content": "hi"}]}, "acompletion")
    assert d["model"] == "coder-fast"
    H.frontier_state.reset()                                                # what a process restart does
    assert H.frontier_state.cost_blind_events == 0 and all(_frontier_passes(k) for k in keys)


def test_more_events_after_the_limit_do_not_log_the_transition_again(caplog):
    with caplog.at_level("DEBUG"):
        for _ in range(6):
            _success("frontier/gpt-6-luna")
    assert H.frontier_state.cost_blind_events == 6
    assert len([r for r in caplog.records if "OPEN for every key" in r.getMessage()]) == 1


@pytest.mark.parametrize("tokens", [0, None])
def test_a_response_without_tokens_and_without_a_cost_does_not_count(tokens):
    for _ in range(5):
        _success("frontier/gpt-6-luna", tokens=0, cost=0.0)
        asyncio.run(H.proxy_handler_instance.async_log_success_event(
            {"response_cost": tokens, "litellm_params": {"metadata": {"model_group": "frontier/gpt-6-luna"}}},
            {"usage": {"total_tokens": tokens}}, None, None))
    assert H.frontier_state.cost_blind_events == 0 and not H.frontier_state.cost_blind


@pytest.mark.parametrize("kwargs,resp", [
    (None, None), ({}, None), ({"litellm_params": None}, {"usage": None}),
    ({"litellm_params": {"metadata": None}}, object()),
    ({"litellm_params": {"metadata": {"model_group": 7}}, "response_cost": "x"}, {"usage": {"total_tokens": "many"}}),
    ({"model": "frontier/x", "response_cost": 0}, {"usage": {"total_tokens": 9}}),   # no model group: not judged
])
def test_the_cost_check_survives_whatever_litellm_hands_it(kwargs, resp):
    asyncio.run(H.proxy_handler_instance.async_log_success_event(kwargs, resp, None, None))
    assert H.frontier_state.cost_blind_events == 0


def test_a_cost_that_is_not_a_number_counts_as_untracked():
    for cost in ("0.01", float("nan"), None):
        _success("frontier/claude-opus-5-6", cost=cost)
    assert H.frontier_state.cost_blind


def test_the_fallback_alias_is_a_local_model_the_hook_knows():
    assert H.FRONTIER_FALLBACK in H.MODEL_MAX_OUTPUT and not H.is_frontier_model(H.FRONTIER_FALLBACK)
    assert not H.is_lab_model(H.FRONTIER_FALLBACK)


# --- the fallback marker: a response header, because the response's `model` echoes the requested name ----

def _headers(data):
    return asyncio.run(H.proxy_handler_instance.async_post_call_response_headers_hook(data, None, None))


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages", "aresponses"])
def test_fallback_sets_the_response_header_on_every_call_type(call_type):
    H._fallback_calls.clear()
    data = {"model": "frontier/claude-opus-5-6", "litellm_call_id": "call-1",
            "messages": [{"role": "user", "content": PROMPT}]}
    out = hook_as(_Key(spend=60.0), data, call_type)
    assert out["model"] == "coder"
    assert _headers(out) == {"x-spark-frontier-fallback": "frontier/claude-opus-5-6"}
    assert "call-1" not in H._fallback_calls                     # read once, then forgotten


def test_no_header_without_a_fallback():
    H._fallback_calls.clear()
    under = hook_as(_Key(spend=1.0), {"model": "frontier/gpt-6-luna", "litellm_call_id": "c2", "messages": []},
                    "acompletion")
    assert under["model"] == "frontier/gpt-6-luna" and _headers(under) is None
    assert _headers({"model": "coder", "litellm_call_id": "c3", "messages": []}) is None
    assert _headers(None) is None and _headers({"metadata": "not a dict"}) is None


def test_header_ignores_a_tag_the_breaker_did_not_write_and_keeps_the_value_printable():
    H._fallback_calls.clear()
    # a client-supplied tag that is not a frontier/ name is no fallback
    assert _headers({"metadata": {"spark_frontier_fallback": "coder"}}) is None
    got = _headers({"metadata": {"spark_frontier_fallback": "frontier/x\r\nSet-Cookie: a=b"}})
    assert got == {"x-spark-frontier-fallback": "frontier/xSet-Cookie:a=b"}   # no CR, LF or space: one header only


def test_remembered_fallback_calls_are_bounded():
    H._fallback_calls.clear()
    for i in range(H._FALLBACK_CALLS_MAX + 50):
        hook_as(_Key(spend=60.0), {"model": "frontier/gpt-6-luna", "litellm_call_id": "id-%d" % i, "messages": []},
                "aresponses")
    assert len(H._fallback_calls) == H._FALLBACK_CALLS_MAX and "id-0" not in H._fallback_calls


def test_fallback_stays_readable_for_the_trace_logger_after_the_header_hook():
    """spark_traces.py (optional) logs the call after the header hook has popped its entry."""
    H._fallback_calls.clear()
    H._fallback_log.clear()
    out = hook_as(_Key(spend=60.0), {"model": "frontier/claude-opus-5-6", "litellm_call_id": "t-1",
                                     "messages": [{"role": "user", "content": PROMPT}]}, "anthropic_messages")
    assert _headers(out) == {"x-spark-frontier-fallback": "frontier/claude-opus-5-6"}
    assert H.fallback_requested("t-1") == "frontier/claude-opus-5-6"     # still there, and reading does not pop
    assert H.fallback_requested("t-1") == "frontier/claude-opus-5-6"
    assert H.fallback_requested("other") is None and H.fallback_requested(None) is None
    hook_as(_Key(spend=1.0), {"model": "frontier/gpt-6-luna", "litellm_call_id": "t-2", "messages": []}, "acompletion")
    assert H.fallback_requested("t-2") is None                           # served by the frontier: no fallback
    for i in range(H._FALLBACK_CALLS_MAX + 50):
        hook_as(_Key(spend=60.0), {"model": "frontier/gpt-6-luna", "litellm_call_id": "b-%d" % i, "messages": []},
                "aresponses")
    assert len(H._fallback_log) == H._FALLBACK_CALLS_MAX and H.fallback_requested("t-1") is None   # bounded


# --- research fallback ------------------------------------------------------------------
# The only path on which a request for a local model leaves the machine: every doubt must end in "no".

class RKey:
    def __init__(self, metadata=None, spend=0.0, key_alias="digest"):
        self.metadata, self.spend, self.key_alias = metadata, spend, key_alias


OPTED = {"kind": "harness", "research_budget_usd": 10.0}


@pytest.fixture
def research(tmp_path, monkeypatch):
    """Research mode on: the flag holds this boot's id. Returns the flag path."""
    boot, flag = tmp_path / "boot_id", tmp_path / "on"
    boot.write_text("0f2c1e6a-1111-2222-3333-444455556666\n")
    flag.write_text(boot.read_text())
    monkeypatch.setattr(H, "BOOT_ID", str(boot))
    monkeypatch.setattr(H, "RESEARCH_FLAG", str(flag))
    H.frontier_state.reset()
    H._research_calls.clear()
    yield flag
    H.frontier_state.reset()


def hook(key, data, call_type="acompletion"):
    return asyncio.run(H.proxy_handler_instance.async_pre_call_hook(key, None, data, call_type))


def chat(model="coder", **more):
    return dict({"model": model, "messages": [{"role": "user", "content": "hi"}], "litellm_call_id": "c1"}, **more)


@pytest.mark.parametrize("model", ["coder", "coder-fast", "vision", "Coder"])
def test_an_opted_in_key_is_rerouted_in_research_mode(research, model):
    d = hook(RKey(OPTED), chat(model, chat_template_kwargs={"enable_thinking": False}, top_k=20,
                               extra_body={"min_p": 0.1, "keep": 1}))
    assert d["model"] == H.RESEARCH_MODEL == "frontier/gpt-6.3-astra"
    assert "chat_template_kwargs" not in d and "top_k" not in d and d["extra_body"] == {"keep": 1}
    assert "max_tokens" not in d                                   # no local output cap on a provider's model
    assert d["metadata"][H.RESEARCH_TAG] == model
    assert H.research_fallback_headers(d) == {"x-spark-research-fallback": "frontier/gpt-6.3-astra"}


@pytest.mark.parametrize("key", [None, RKey(None), RKey({}), RKey({"kind": "harness"}),
                                 RKey({"frontier_budget_usd": 50.0}), RKey({"research": True})])
def test_a_key_that_is_not_opted_in_never_leaves(research, key):
    d = hook(key, chat())
    assert d["model"] == "coder" and H.research_fallback_headers(d) is None


@pytest.mark.parametrize("model", ["local/muse-glimmer-1.5-30b", "local/coder", "claude-sonnet-5-6", "host/qwen4",
                                   "openai/coder", " coder-fast-x", "coderx"])
def test_only_the_exact_local_aliases_are_rerouted(research, model):
    assert hook(RKey(OPTED), chat(model))["model"] == model


def test_a_lab_request_is_refused_before_the_fallback_is_asked(research):
    with pytest.raises(Exception) as e:
        hook(RKey(OPTED), chat("local/lab-x"))
    assert e.value.status_code == 403


@pytest.mark.parametrize("flag", [None, "", "short", "ffffffff-0000-0000-0000-000000000000\n"])
def test_without_this_boots_flag_nothing_is_rerouted(research, flag):
    # no file, an empty one, and a flag written before the VM's last restart
    if flag is None:
        research.unlink()
    else:
        research.write_text(flag)
    assert not H.research_mode_on()
    assert hook(RKey(OPTED), chat())["model"] == "coder"


def test_an_unreadable_boot_id_is_research_mode_off(research, monkeypatch):
    monkeypatch.setattr(H, "BOOT_ID", str(research) + ".missing")
    assert not H.research_mode_on()
    assert hook(RKey(OPTED), chat())["model"] == "coder"


@pytest.mark.parametrize("meta,spend,why", [
    (OPTED, 10.0, "used up"), (OPTED, 12.5, "used up"),
    (OPTED, None, "unreadable"), (OPTED, float("nan"), "unreadable"), (OPTED, -1.0, "unreadable"),
    ({"research_budget_usd": "10"}, 0.0, "unreadable"), ({"research_budget_usd": True}, 0.0, "unreadable"),
    ({"research_budget_usd": None}, 0.0, "unreadable"),
])
def test_an_opted_in_key_that_may_not_spend_is_refused_not_rerouted(research, meta, spend, why):
    data = chat()
    with pytest.raises(Exception) as e:
        hook(RKey(meta, spend), data)
    assert e.value.status_code == 503 and why in e.value.detail
    assert data["model"] == "coder"                                # never changed to the paid route


def test_cost_blindness_refuses_every_research_request(research):
    H.frontier_state.cost_blind = True
    with pytest.raises(Exception) as e:
        hook(RKey(OPTED), chat())
    assert e.value.status_code == 503 and "blind" in e.value.detail


def test_messages_and_responses_calls_are_rerouted_and_marked_by_call_id(research):
    for call_type, body in (("anthropic_messages", chat()), ("aresponses", {"model": "coder", "input": "hi", "litellm_call_id": "c2"})):
        d = hook(RKey(OPTED), body, call_type)
        assert d["model"] == H.RESEARCH_MODEL and "metadata" not in d      # never invents a field the provider would get
        assert H.research_fallback_headers(d) == {H.RESEARCH_HEADER: H.RESEARCH_MODEL}
        assert H.research_fallback_headers(d) is None                       # the call id is remembered once


def test_research_logging_never_contains_request_content(research, caplog):
    secret = "the launch code is 0000"
    with caplog.at_level("INFO"):
        hook(RKey(OPTED), {"model": "coder", "messages": [{"role": "user", "content": secret}]})
        with pytest.raises(Exception):
            hook(RKey(OPTED, 99.0), {"model": "coder", "messages": [{"role": "user", "content": secret}]})
    assert "research fallback" in caplog.text and secret not in caplog.text


def test_the_orchestrators_frontier_requests_are_untouched_by_research_mode(research):
    d = hook(RKey({"frontier_budget_usd": 50.0}, 1.0, "orchestrator"), chat("frontier/claude-opus-5-6"))
    assert d["model"] == "frontier/claude-opus-5-6"
