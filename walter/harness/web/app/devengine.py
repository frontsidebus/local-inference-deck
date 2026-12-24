"""The development engine (HARNESS_ENGINE=dev): an Engine that needs no gateway.

`run_turn` replays one of the two golden transcripts by the request's mode. Every id of the fixture is
mapped to a fresh one, the user message carries the request's text, approvals go through
`control.request_approval`, and a stop closes the turn as section 9.6 says. `DevToolbox` is the empty
toolbox the core falls back to when the `tools` package cannot be imported.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable

from .contracts import ID_PREFIX, ID_RE, USAGE_KEYS, ToolAdminError, check_event, closing_message, new_id

FIXTURES = Path(__file__).with_name("fixtures")
TRANSCRIPTS = {"single": "turn-single.jsonl", "orchestrator": "turn-orchestrator.jsonl"}
ID_KEYS = ("run_id", "parent_run_id", "message_id", "tool_call_id", "delegate_call_id", "child_run_id", "approval_id")
KIND_OF_PREFIX = {prefix: kind for kind, prefix in ID_PREFIX.items()}
DEFAULT_DELAY_S = 0.05
STOP_REASON = "stopped by the user"
DENIED_BY_USER = "denied: the user did not approve this call"
DENIED_BY_TIMEOUT = "denied: nobody answered the approval request in time"

MODELS = [
    {"id": "coder", "label": "coder (local)", "route": "local", "provider": "llamacpp",
     "roles": ["single", "worker"], "available": True, "reason": None, "price": None},
    {"id": "frontier/claude-fable-5-2", "label": "Claude Fable 5.2", "route": "frontier", "provider": "anthropic",
     "roles": ["single", "orchestrator", "worker"], "available": True, "reason": None,
     "price": {"input_per_mtok": 8.0, "output_per_mtok": 40.0}},
]  # fmt: skip
TASKS = [
    {"type": "logs", "model": "coder", "description": "Health of the stack from telemetry and trace metadata."},
    {"type": "research", "model": "coder-fast", "description": "Look something up on the web and report it."},
]


def load_transcript(mode: str) -> list[dict]:
    name = TRANSCRIPTS.get(mode, TRANSCRIPTS["single"])
    lines = (FIXTURES / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _zero() -> dict[str, int]:
    return {k: 0 for k in USAGE_KEYS}


def _add(total: dict[str, int], usage: dict) -> None:
    for k in USAGE_KEYS:
        total[k] += int(usage.get(k) or 0)


class DevEngine:
    def __init__(self, delay_s: float = DEFAULT_DELAY_S, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):  # fmt: skip
        self.delay_s = delay_s
        self._sleep = sleep
        self._transcripts = {mode: load_transcript(mode) for mode in TRANSCRIPTS}

    # --- Engine --------------------------------------------------------------------------------------
    def check_turn(self, request: dict) -> None:
        return None

    async def catalogue(self) -> dict:
        return {
            "models": [dict(m) for m in MODELS],
            "orchestrator": {"default": "frontier/claude-fable-5-2", "allow_local": False},
            "tasks": [dict(t) for t in TASKS],
            "budget": {"spend_usd": 0.0, "soft_usd": 0.0, "known": False},
        }

    def model_index(self) -> dict:
        return {
            "index": {
                "orchestrator": {"default": "frontier/claude-fable-5-2"},
                "tasks": {t["type"]: {"model": t["model"], "description": t["description"]} for t in TASKS},
            },
            "problems": ["development engine: this is not the model index file"],
        }

    async def aclose(self) -> None:
        return None

    async def _pause(self, index: int, event: dict, control) -> None:
        """Between events: DEV_DELAY_S, cut short by a stop. Tests override this to hold a turn."""
        if self.delay_s <= 0:
            await asyncio.sleep(0)
            return
        if self._sleep is not asyncio.sleep:
            await self._sleep(self.delay_s)
            return
        try:
            await asyncio.wait_for(control.cancelled.wait(), timeout=self.delay_s)
        except asyncio.TimeoutError:
            pass

    async def run_turn(self, request: dict, emit, control) -> dict:
        ids: dict[str, str] = {}

        def fresh(value: Any) -> Any:
            if isinstance(value, str) and ID_RE.match(value):
                if value not in ids:
                    ids[value] = new_id(KIND_OF_PREFIX[value[0]])
                return ids[value]
            return value

        base_taint = set(request.get("taint") or [])
        taint = set(base_taint)
        open_runs: list[str] = []
        root: str | None = None
        steps: dict[str, int] = {}
        usage: dict[str, dict[str, int]] = {}
        cost: dict[str, float] = {}
        open_tools: dict[str, str] = {}
        partial: dict[str, dict] = {}  # message_id -> {"run_id", "text", "reasoning"}
        denied: dict[str, str] = {}  # tool_call_id -> who denied it
        answered = False
        result: dict | None = None

        async def send(event: dict) -> None:
            check_event(event)
            await emit(event)

        async def close_cancelled() -> dict:
            for tool_call_id, run_id in list(open_tools.items()):
                await send({
                    "type": "tool.completed", "run_id": run_id, "tool_call_id": tool_call_id,
                    "status": "cancelled", "preview": "", "result_chars": 0, "truncated": False,
                    "data_class": None, "duration_ms": 0, "error": None, "child_run_id": None,
                    "private": {"result": ""},
                })  # fmt: skip
            for message_id, part in list(partial.items()):
                await send({
                    "type": "message.completed", "run_id": part["run_id"], "message_id": message_id,
                    "role": "assistant", "text": part["text"], "reasoning": part["reasoning"], "tool_calls": [],
                    "finish_reason": None, "usage": _zero(), "cost_usd": None, "model": part["model"],
                    "fallback_from": None, "synthetic": False, "replay": False,
                })  # fmt: skip
            if root is not None and not answered:
                await send({
                    "type": "message.completed", "run_id": root, "message_id": new_id("message"),
                    "role": "assistant", "text": closing_message(STOP_REASON)["content"], "reasoning": "",
                    "tool_calls": [], "finish_reason": None, "usage": _zero(), "cost_usd": None, "model": None,
                    "fallback_from": None, "synthetic": True, "replay": True,
                })  # fmt: skip
            total, spent = _zero(), 0.0
            for run_id in usage:
                _add(total, usage[run_id])
                spent += cost.get(run_id, 0.0)
            for run_id in reversed(list(open_runs)):
                await send({
                    "type": "run.completed", "run_id": run_id, "status": "cancelled", "reason": STOP_REASON,
                    "steps": steps.get(run_id, 0), "usage": dict(usage.get(run_id) or _zero()),
                    "cost_usd": cost.get(run_id, 0.0), "model_answered": None, "fallback": False,
                })  # fmt: skip
            final = {"status": "cancelled", "reason": STOP_REASON, "usage": total, "cost_usd": spent,
                     "cost_known": True, "fallback": False, "taint": sorted(taint)}  # fmt: skip
            await send({"type": "turn.completed", **final, "duration_ms": 0})
            return final

        models: dict[str, str | None] = {}
        events = self._transcripts.get(request.get("mode") or "single", self._transcripts["single"])
        for index, original in enumerate(events):
            kind = original["type"]
            if kind == "approval.resolved":
                continue  # request_approval emits it
            if index > 0:
                await self._pause(index, original, control)
            if control.cancelled.is_set() and kind != "turn.completed" and result is None:
                return await close_cancelled()
            event = {k: (fresh(v) if k in ID_KEYS else v) for k, v in original.items()}

            if kind == "approval.requested":
                answer = await control.request_approval(
                    run_id=event["run_id"], tool_call_id=event["tool_call_id"], name=event["name"],
                    server=event["server"], arguments=event["arguments"], reason=event["reason"],
                )
                if control.cancelled.is_set():
                    return await close_cancelled()
                if answer.get("decision") != "allow":
                    denied[event["tool_call_id"]] = str(answer.get("by"))
                continue

            if kind == "run.started":
                open_runs.append(event["run_id"])
                steps[event["run_id"]], usage[event["run_id"]], cost[event["run_id"]] = 0, _zero(), 0.0
                if event["role"] == "root":
                    root = event["run_id"]
            elif kind == "step.started":
                steps[event["run_id"]] = event["step"]
            elif kind == "model.info":
                models[event["message_id"]] = event["answered"]
            elif kind in ("text.delta", "reasoning.delta"):
                part = partial.setdefault(event["message_id"], {
                    "run_id": event["run_id"], "text": "", "reasoning": "", "model": models.get(event["message_id"]),
                })  # fmt: skip
                part["text" if kind == "text.delta" else "reasoning"] += event["text"]
            elif kind == "message.completed":
                partial.pop(event["message_id"], None)
                if event["role"] == "user":
                    event["text"] = request.get("text") or ""
                else:
                    _add(usage[event["run_id"]], event["usage"])
                    cost[event["run_id"]] += float(event["cost_usd"] or 0.0)
                    answered = answered or bool(event["replay"])
            elif kind == "tool.started":
                open_tools[event["tool_call_id"]] = event["run_id"]
            elif kind == "tool.completed":
                open_tools.pop(event["tool_call_id"], None)
                if event["tool_call_id"] in denied:
                    text = DENIED_BY_TIMEOUT if denied[event["tool_call_id"]] == "timeout" else DENIED_BY_USER
                    event.update({
                        "status": "denied", "preview": text, "result_chars": len(text), "truncated": False,
                        "data_class": None, "duration_ms": 0, "error": None, "private": {"result": text},
                    })  # fmt: skip
                elif event["data_class"]:
                    taint.add(event["data_class"])
            elif kind == "taint.changed":
                if taint == base_taint:
                    continue  # nothing entered the history (the call was denied)
                event["taint"] = sorted(taint)
            elif kind == "run.completed":
                if event["run_id"] in open_runs:
                    open_runs.remove(event["run_id"])
            elif kind == "turn.completed":
                event["taint"] = sorted(taint)
                result = {k: event[k] for k in ("status", "reason", "usage", "cost_usd", "cost_known", "fallback", "taint")}
            await send(event)
        assert result is not None
        return result


class DevToolbox:
    """An empty Toolbox: no tools, no servers, web off. The admin half refuses everything."""

    async def list_tools(self, ctx: dict) -> tuple[list[dict], list[dict]]:
        return [], []

    def decide(self, ctx: dict, name: str, arguments: dict) -> dict:
        return {"action": "deny", "reason": "this tool is not offered", "rule": "not_offered"}

    async def call(self, ctx: dict, name: str, arguments: dict) -> dict:
        return {"ok": False, "text": "", "data_class": "internal", "truncated": False, "chars": 0, "duration_ms": 0,
                "error": {"code": "not_offered", "message": "this tool is not offered"}, "urls": []}  # fmt: skip

    def frontier_block(self, taint: list[str]) -> str | None:
        return None

    async def status(self) -> list[dict]:
        return []

    def web_status(self) -> dict:
        return {"provider": "off", "fetch": False}

    async def servers(self) -> list[dict]:
        return []

    @staticmethod
    def _refuse() -> ToolAdminError:
        return ToolAdminError("bad_server", "the development toolbox has no servers")

    async def add_server(self, spec: dict, actor: str) -> dict:
        raise self._refuse()

    async def update_server(self, slug: str, patch: dict, actor: str) -> dict:
        raise self._refuse()

    async def remove_server(self, slug: str, actor: str) -> None:
        raise self._refuse()

    async def refresh_server(self, slug: str, actor: str) -> dict:
        raise self._refuse()

    async def set_tool(self, slug: str, tool: str, patch: dict, actor: str) -> dict:
        raise self._refuse()

    def set_search_secret(self, provider: str, key: str, actor: str) -> dict:
        raise ToolAdminError("no_secret", "the development toolbox stores no secrets")

    async def test_search(self, query: str) -> dict:
        return {"ok": False, "provider": "off", "results": [], "error": "web search is off"}

    def known_server(self, slug: str) -> bool:
        return False

    async def aclose(self) -> None:
        return None
