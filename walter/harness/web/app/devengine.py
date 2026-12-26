"""The development engine (HARNESS_ENGINE=dev): an Engine that needs no gateway.

`run_turn` replays one of the three golden transcripts: by the request's mode, or the swarm transcript
when the request carries a swarm. Every id of the fixture is mapped to a fresh one, the user message
carries the request's text and the request's attachments, approvals go through
`control.request_approval`, and a stop closes the turn as section 9.6 says (every member of an open swarm
first, then the swarm, then the turn). `DevToolbox` is the empty toolbox the core falls back to when the
`tools` package cannot be imported.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .contracts import (
    HOLD_KINDS,
    ID_PREFIX,
    ID_RE,
    SWARM_PATTERNS,
    USAGE_KEYS,
    HarnessError,
    ToolAdminError,
    check_event,
    closing_message,
    limit,
    new_id,
)

FIXTURES = Path(__file__).with_name("fixtures")
SWARM = "swarm"
TRANSCRIPTS = {"single": "turn-single.jsonl", "orchestrator": "turn-orchestrator.jsonl", SWARM: "turn-swarm.jsonl"}
ID_KEYS = ("run_id", "parent_run_id", "message_id", "tool_call_id", "delegate_call_id", "child_run_id", "approval_id",
           "swarm_id", "file_id")  # fmt: skip
KIND_OF_PREFIX = {prefix: kind for kind, prefix in ID_PREFIX.items()}
DEFAULT_DELAY_S = 0.05
STOP_REASON = "stopped by the user"
DENIED_BY_USER = "denied: the user did not approve this call"
DENIED_BY_TIMEOUT = "denied: nobody answered the approval request in time"
ROUTING_HOLDS = "routing.holds"
LOCAL_MODEL = "coder"

MODELS = [
    {"id": "coder", "label": "coder (local)", "route": "local", "provider": "llamacpp",
     "roles": ["single", "worker"], "available": True, "reason": None, "price": None,
     "capabilities": ["tools", "local"], "slots": 1},
    {"id": "frontier/claude-fable-5-2", "label": "Claude Fable 5.2", "route": "frontier", "provider": "anthropic",
     "roles": ["single", "orchestrator", "worker"], "available": True, "reason": None,
     "price": {"input_per_mtok": 8.0, "output_per_mtok": 40.0},
     "capabilities": ["tools", "reasoning", "long_context"], "slots": 3},
]  # fmt: skip
# the task types of the fixtures: the orchestrator transcript's two, and the swarm transcript's `review`
TASKS = [
    {"type": "logs", "model": "coder", "description": "Health of the stack from telemetry and trace metadata.",
     "models": ["coder"], "effective": "coder", "needs": ["tools"], "spread": False, "tools_group": "sensitive",
     "local_root_only": False},
    {"type": "research", "model": "coder-fast", "description": "Look something up on the web and report it.",
     "models": ["coder-fast", "coder"], "effective": "coder", "needs": ["tools"], "spread": True,
     "tools_group": "open_world", "local_root_only": False},
    {"type": "review", "model": "coder", "description": "Read something closely and judge it.",
     "models": ["coder"], "effective": "coder", "needs": [], "spread": False, "tools_group": None,
     "local_root_only": False},
]  # fmt: skip
# the team of the swarm transcript
REVIEW_PANEL = {
    "name": "review-panel", "origin": "index", "description": "Three reviewers read the same thing and vote.",
    "pattern": "panel", "rounds": 1, "runs_max": 3, "runs_at_once": 1,
    "members": [{"name": "reviewer", "role": "review", "count": 3, "lens": [], "model": "coder"}], "quorum": "majority",
    "takes_rounds": False, "needs_items": False, "local_root_only": False, "available": True, "reason": None,
}  # fmt: skip


def load_transcript(mode: str) -> list[dict]:
    name = TRANSCRIPTS.get(mode, TRANSCRIPTS["single"])
    lines = (FIXTURES / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _zero() -> dict[str, int]:
    return {k: 0 for k in USAGE_KEYS}


def _add(total: dict[str, int], usage: dict) -> None:
    for k in USAGE_KEYS:
        total[k] += int(usage.get(k) or 0)


def _whole(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


class DevEngine:
    def __init__(self, delay_s: float = DEFAULT_DELAY_S, *,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 settings: Any = None, clock: Callable[[], float] = time.time):  # fmt: skip
        self.delay_s = delay_s
        self._sleep = sleep
        self._clock = clock
        self._transcripts = {mode: load_transcript(mode) for mode in TRANSCRIPTS}
        # what build_engine does with the stored holds (16.3): applied at start, the expired ones dropped
        self._holds: dict[str, dict] = {}
        stored = settings.get(ROUTING_HOLDS) if settings is not None else {}
        for model, hold in (stored or {}).items():
            until = hold.get("until")
            if any(m["id"] == model for m in MODELS) and (until is None or until > clock()):
                self._holds[model] = {"kind": hold.get("kind"), "until": until}

    # --- Engine --------------------------------------------------------------------------------------
    def check_turn(self, request: dict) -> None:
        return None

    def _health(self, model_id: str) -> dict:
        hold = self._holds.get(model_id)
        if hold is not None and hold["until"] is not None and hold["until"] <= self._clock():
            hold = self._holds.pop(model_id, None) and None
        return {"state": "down" if hold else "up", "retry_in_s": None, "hold": hold["kind"] if hold else None}

    def _models(self) -> list[dict]:
        out = []
        for model in MODELS:
            health = self._health(model["id"])
            held = health["hold"] is not None
            out.append({**model, "available": not held, "reason": "down" if held else None, "health": health})
        return out

    async def catalogue(self) -> dict:
        return {
            "models": self._models(),
            "orchestrator": {"default": "frontier/claude-fable-5-2", "allow_local": False, "swarm_local_root": True},
            "tasks": [dict(t) for t in TASKS],
            "swarms": [json.loads(json.dumps(REVIEW_PANEL))],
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

    def routing(self) -> dict:
        """The object of GET /api/v1/admin/routing (7.2): fixed, both models up unless an admin holds one."""
        models = []
        for model in self._models():
            hold = self._holds.get(model["id"])
            models.append({
                "id": model["id"], "route": model["route"], "capabilities": list(model["capabilities"]),
                "slots": model["slots"], "intermittent": False, "available": model["available"],
                "reason": model["reason"],
                "health": {**model["health"], "failures": 0, "last_error": None,
                           "held_until": hold["until"] if hold else None,
                           "transitions": {"up": 0, "down": 0, "probing": 0}},
                "queue": {"in_flight": 0, "queued": 0, "oldest_wait_ms": 0, "runs": 0},
            })  # fmt: skip
        tasks = [{
            "type": t["type"], "needs": list(t["needs"]), "spread": t["spread"], "models": list(t["models"]),
            "effective": t["effective"],
            "selection": {"policy": "chain", "index_version": 2, "requested": t["models"][0], "chosen": t["effective"],
                          "reason": "first_choice" if t["models"][0] == t["effective"] else "fallback_unavailable",
                          "needs": list(t["needs"]),
                          "candidates": [{"model": m, "verdict": "chosen" if m == t["effective"] else "skipped",
                                          "why": "ok" if m == t["effective"] else "not_on_key"} for m in t["models"]]},
        } for t in TASKS]  # fmt: skip
        return {
            "index": {"version": 2, "warnings": ["development engine: this is not the model index file"]},
            "models": models, "tasks": tasks,
            "gateway": {"in_flight": 0, "limit": int(limit("GATEWAY_PARALLEL")), "prices_age_s": None,
                        "unreachable": False},
        }  # fmt: skip

    def hold_model(self, model_id: str, kind: str | None) -> dict:
        """Echo: the hold is kept in memory and shown by `routing()`; the core stores `holds`."""
        if not any(m["id"] == model_id for m in MODELS):
            raise HarnessError("bad_request", "the index lists no such model")
        if kind is None:
            self._holds.pop(model_id, None)
        elif kind in HOLD_KINDS:
            until = self._clock() + limit("HOLD_MAX_S") if kind == "down" else None
            self._holds[model_id] = {"kind": kind, "until": until}
        else:
            raise HarnessError("bad_request", "hold must be down or probe")
        entry = next(m for m in self.routing()["models"] if m["id"] == model_id)
        return {"model": entry, "holds": {model: dict(hold) for model, hold in self._holds.items()}}

    def describe_team(self, spec: dict) -> dict:
        """A catalogue entry (7.3) for any spec whose pattern is known; everything runs on the local model."""
        pattern, members = spec.get("pattern"), spec.get("members")
        if pattern not in SWARM_PATTERNS:
            raise HarnessError("bad_team", f"pattern must be one of {', '.join(SWARM_PATTERNS)}")
        if not isinstance(members, list) or not members or any(not isinstance(m, dict) for m in members):
            raise HarnessError("bad_team", "a team needs at least one member")
        counts = [_whole(m.get("count"), 1) for m in members]
        rounds = _whole(spec.get("rounds"), 1) if pattern == "refine" else 1
        runs_max = None if pattern == "map" else 1 + 2 * rounds if pattern == "refine" else sum(counts)
        return {
            "name": spec.get("name"), "origin": "user", "description": spec.get("description") or "",
            "pattern": pattern, "rounds": rounds, "runs_max": runs_max, "runs_at_once": 1,
            "members": [{"name": m.get("name"), "role": m.get("role"), "count": count,
                         "lens": list(m.get("lens") or []), "model": LOCAL_MODEL} for m, count in zip(members, counts)],
            "quorum": (spec.get("quorum") or "majority") if pattern == "panel" else None,
            "takes_rounds": pattern == "refine", "needs_items": pattern == "map", "local_root_only": False,
            "available": True, "reason": None,
        }  # fmt: skip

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

    @staticmethod
    def _artifact_plan(request: dict, original: dict) -> dict:
        """Where the transcript's one artifact goes in this conversation: a new version of the artifact of
        that name when the manifest holds one, a new file otherwise, and never the name of an upload."""
        manifest = {f.get("name"): f for f in request.get("files") or [] if isinstance(f, dict)}
        name = original["name"]
        held = manifest.get(name)
        if held is not None and held.get("origin") != "artifact":
            stem, dot, ext = name.rpartition(".")
            number = 2
            while f"{stem}-{number}{dot}{ext}" in manifest:
                number += 1
            name, held = f"{stem}-{number}{dot}{ext}", None
        if held is None:
            return {"file_id": new_id("file"), "name": name, "version": 1, "created": True}
        return {"file_id": held["file_id"], "name": name, "version": int(held.get("version") or 0) + 1, "created": False}

    async def run_turn(self, request: dict, emit, control) -> dict:
        ids: dict[str, str] = {}

        def fresh(value: Any) -> Any:
            if isinstance(value, str) and ID_RE.match(value):
                if value not in ids:
                    ids[value] = new_id(KIND_OF_PREFIX[value[0]])
                return ids[value]
            if isinstance(value, list):
                return [fresh(v) for v in value]
            return value

        swarm_turn = request.get("swarm") is not None
        attachments = [f for f in request.get("attachments") or [] if isinstance(f, dict)] if swarm_turn else []
        base_taint = set(request.get("taint") or [])
        taint = set(base_taint)
        announced = set(base_taint)  # what the page was last told the taint is
        open_runs: list[str] = []
        roles: dict[str, str] = {}
        root: str | None = None
        steps: dict[str, int] = {}
        usage: dict[str, dict[str, int]] = {}
        cost: dict[str, float] = {}
        open_tools: dict[str, str] = {}
        open_swarms: dict[str, dict] = {}  # swarm_id -> {"run_id", "round", "runs": [run_id]}
        partial: dict[str, dict] = {}  # message_id -> {"run_id", "text", "reasoning"}
        denied: dict[str, str] = {}  # tool_call_id -> who denied it
        artifact: dict | None = None
        answered = False
        result: dict | None = None

        async def send(event: dict) -> None:
            check_event(event)
            await emit(event)

        async def close_tools(of_root: bool) -> None:
            for tool_call_id, run_id in list(open_tools.items()):
                if (roles.get(run_id) == "root") != of_root:
                    continue
                open_tools.pop(tool_call_id, None)
                await send({
                    "type": "tool.completed", "run_id": run_id, "tool_call_id": tool_call_id,
                    "status": "cancelled", "preview": "", "result_chars": 0, "truncated": False,
                    "data_class": None, "duration_ms": 0, "error": None, "child_run_id": None,
                    "private": {"result": ""},
                })  # fmt: skip

        async def close_partial(of_root: bool) -> None:
            for message_id, part in list(partial.items()):
                if (roles.get(part["run_id"]) == "root") != of_root:
                    continue
                partial.pop(message_id, None)
                await send({
                    "type": "message.completed", "run_id": part["run_id"], "message_id": message_id,
                    "role": "assistant", "text": part["text"], "reasoning": part["reasoning"], "tool_calls": [],
                    "finish_reason": None, "usage": _zero(), "cost_usd": None, "model": part["model"],
                    "fallback_from": None, "synthetic": False, "replay": False,
                })  # fmt: skip

        async def close_runs(of_root: bool) -> None:
            for run_id in reversed(list(open_runs)):
                if (roles.get(run_id) == "root") != of_root:
                    continue
                open_runs.remove(run_id)
                await send({
                    "type": "run.completed", "run_id": run_id, "status": "cancelled", "reason": STOP_REASON,
                    "steps": steps.get(run_id, 0), "usage": dict(usage.get(run_id) or _zero()),
                    "cost_usd": cost.get(run_id, 0.0), "model_answered": None, "fallback": False,
                })  # fmt: skip

        async def close_cancelled() -> dict:
            """9.6, in the order of 8.2 and 8.3: what is open in the workers, every member run, then each
            open swarm, then the root run's own calls, its closing message, the root run and the turn."""
            await close_tools(of_root=False)
            await close_partial(of_root=False)
            await close_runs(of_root=False)
            for swarm_id, swarm in list(open_swarms.items()):
                open_swarms.pop(swarm_id, None)
                spent_usage, spent = _zero(), 0.0
                for run_id in swarm["runs"]:
                    _add(spent_usage, usage.get(run_id) or {})
                    spent += cost.get(run_id, 0.0)
                await send({
                    "type": "swarm.completed", "swarm_id": swarm_id, "run_id": swarm["run_id"],
                    "status": "cancelled", "stop_reason": "cancelled", "rounds": swarm["round"],
                    "runs": len(swarm["runs"]), "verdict": None, "tally": None, "usage": spent_usage,
                    "cost_usd": spent, "duration_ms": 0,
                })  # fmt: skip
            await close_tools(of_root=True)
            await close_partial(of_root=True)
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
            await close_runs(of_root=True)
            final = {"status": "cancelled", "reason": STOP_REASON, "usage": total, "cost_usd": spent,
                     "cost_known": True, "fallback": False, "taint": sorted(taint)}  # fmt: skip
            await send({"type": "turn.completed", **final, "duration_ms": 0})
            return final

        models: dict[str, str | None] = {}
        mode = SWARM if swarm_turn else request.get("mode") or "single"
        events = self._transcripts.get(mode, self._transcripts["single"])
        for index, original in enumerate(events):
            kind = original["type"]
            if kind == "approval.resolved":
                continue  # request_approval emits it
            if index > 0:
                await self._pause(index, original, control)
            if control.cancelled.is_set() and kind != "turn.completed" and result is None:
                return await close_cancelled()
            event = {k: (fresh(v) if k in ID_KEYS or k == "after" else v) for k, v in original.items()}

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

            if kind == "turn.started":
                # the request's: its trace id (the core stores it, so the stream says it too), and for a
                # swarm turn its swarm option and the taint the turn starts with, attachments included
                if request.get("trace_id") or "trace_id" in event:
                    event["trace_id"] = request.get("trace_id")  # never the transcript's
                if swarm_turn:
                    for info in attachments:
                        taint.update(c for c in info.get("classes") or [] if isinstance(c, str))
                    event.update({"swarm": request.get("swarm"), "taint": sorted(taint)})
            elif kind == "run.started":
                open_runs.append(event["run_id"])
                roles[event["run_id"]] = "root" if event["role"] == "root" else "worker"
                steps[event["run_id"]], usage[event["run_id"]], cost[event["run_id"]] = 0, _zero(), 0.0
                if event["role"] == "root":
                    root = event["run_id"]
                swarm = open_swarms.get(event.get("swarm_id") or "")
                if swarm is not None:
                    swarm["runs"].append(event["run_id"])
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
            elif kind == "files.attached":
                if not attachments:
                    continue  # the turn names no file
                event["files"] = [{
                    "file_id": info.get("file_id"), "name": info.get("name"), "version": info.get("version"),
                    "chars": info.get("chars"), "lines": info.get("lines"),
                    "classes": list(info.get("classes") or []), "inline": "full",
                } for info in attachments]  # fmt: skip
            elif kind == "tool.started":
                open_tools[event["tool_call_id"]] = event["run_id"]
                if event["name"] == SWARM:
                    # the forced first step (9.11): the goal is the user's text, the files are the turn's
                    arguments = json.loads(event["arguments"])
                    arguments["goal"] = (request.get("text") or "")[: int(limit("DELEGATE_GOAL_CHARS"))]
                    arguments["files"] = [info.get("name") for info in attachments]
                    event["arguments"] = json.dumps(arguments, ensure_ascii=False)[: int(limit("TOOL_ARGS_CHARS"))]
            elif kind == "swarm.started":
                open_swarms[event["swarm_id"]] = {"run_id": event["run_id"], "round": 0, "runs": []}
            elif kind == "swarm.progress":
                if event["swarm_id"] in open_swarms:
                    open_swarms[event["swarm_id"]]["round"] = event["round"]
            elif kind == "swarm.completed":
                open_swarms.pop(event["swarm_id"], None)
            elif kind == "artifact.written":
                artifact = self._artifact_plan(request, original)
                taint.update(event["classes"] or [])
                event.update({**artifact, "classes": sorted(taint)})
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
                if event.get("artifact") and artifact is not None:
                    text = f"wrote {artifact['name']} v{artifact['version']}: 103 chars, 5 lines"
                    event.update({
                        "artifact": {"file_id": artifact["file_id"], "name": artifact["name"], "version": artifact["version"]},
                        "preview": text, "result_chars": len(text), "private": {"result": text},
                    })  # fmt: skip
            elif kind == "taint.changed":
                if taint == announced:
                    continue  # nothing new entered the history (the call was denied, or it was said already)
                event["taint"] = sorted(taint)
                announced = set(taint)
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
