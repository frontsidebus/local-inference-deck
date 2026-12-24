"""The demo's stand-in for the LiteLLM gateway (ARCHITECTURE.md, section 15.3).

A Starlette app with the three routes the engine calls: `POST /v1/chat/completions` (streaming, scripted
by the user's text), `GET /v1/model/info` (prices for the frontier routes of the model index) and
`GET /key/info` (spend 1.23, budget 25). Bearer key `demo-key`. No model, no network.

It also keeps the chat requests it received and shows them at `GET /demo/requests` (same key), which is how
the acceptance steps look at what the engine sent.

    python3 fake_gateway.py --port 47400 --index ../model-index.toml
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import re
import secrets
import time
import tomllib
from pathlib import Path
from typing import AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

DEMO_KEY = "demo-key"
FALLBACK_HEADER = "x-spark-frontier-fallback"
SPEND_USD, BUDGET_USD = 1.23, 25.0
SLOW_CHUNKS, SLOW_INTERVAL_S = 40, 0.1
REPORT_CHARS = 200
REQUESTS_KEPT = 500
THINKING_SIGNATURE = "demo-signature-0001"
THOUGHT_SIGNATURE = "demo-thought-signature-0001"
DEFAULT_INDEX = Path(__file__).resolve().parents[1] / "model-index.toml"
# USD per million tokens (input, output, cache read) by provider profile of the model index
PRICES = {"anthropic": (8.0, 40.0, 0.8), "openai": (5.0, 20.0, 0.5), "gemini": (2.0, 10.0, 0.2)}
DEFAULT_PRICE = (4.0, 16.0, 0.4)
CONTEXT_RE = re.compile(r"^\[context: [^\n]*\]\n\n")


def load_models(index_file: Path) -> dict[str, dict]:
    """id -> {"route", "profile"} for every model of the index."""
    with open(index_file, "rb") as handle:
        data = tomllib.load(handle)
    return {name: {"route": m.get("route", "local"), "profile": m.get("profile", "")}
            for name, m in (data.get("models") or {}).items()}  # fmt: skip


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def pieces(text: str, count: int) -> list[str]:
    """`text` in `count` fragments that join to it again (some may be empty)."""
    size = max(1, -(-len(text) // count))
    out = [text[i:i + size] for i in range(0, len(text), size)]
    return out + [""] * (count - len(out))


# --- the script ------------------------------------------------------------------------------------------
class Plan:
    """What one request is answered with."""

    def __init__(self) -> None:
        self.status = 200
        self.fallback = False
        self.deltas: list[dict] = []  # each a `delta` of one chunk
        self.finish = "stop"
        self.interval_s = 0.0


def directives(lines: list[str], tools: list[str], call_prefix: str) -> list[dict]:
    """The tool calls a stage of the user's text asks for: `!tool <name> <json>` and
    `!delegate <task_type> <goal>` lines whose tool is in the request's `tools`."""
    calls: list[dict] = []
    for line in lines:
        line = line.strip()
        if line.startswith("!tool "):
            name, _, arguments = line[len("!tool "):].strip().partition(" ")
            if name in tools:
                calls.append({"name": name, "arguments": arguments.strip() or "{}"})
        elif line.startswith("!delegate ") and "delegate" in tools:
            task_type, _, goal = line[len("!delegate "):].strip().partition(" ")
            goal = goal.strip().replace("\\n", "\n")  # a goal may hold lines of its own, written as \n
            calls.append({"name": "delegate", "arguments": json.dumps({"task_type": task_type, "goal": goal})})
    for call in calls:
        call["id"] = f"{call_prefix}{secrets.token_hex(6)}"
    return calls


def script(model: dict, model_id: str, messages: list[dict], tools: list[str]) -> Plan:
    """Decide from the last message, first match wins (the table of section 15.3)."""
    plan = Plan()
    frontier = model["route"] == "frontier"
    profile = model["profile"]
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    text = CONTEXT_RE.sub("", text_of(messages[last_user].get("content")), count=1) if last_user >= 0 else ""
    since = messages[last_user + 1:]
    # `!then` on a line of its own separates stages: stage n is obeyed after n assistant messages
    stages: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.strip() == "!then":
            stages.append([])
        else:
            stages[-1].append(line)
    stage = sum(1 for m in since if m.get("role") == "assistant")
    prefix = "toolu_" if profile == "anthropic" else "call_"
    calls = directives(stages[stage], tools, prefix) if stage < len(stages) else []
    last = messages[-1] if messages else {}

    def think(first: str, second: str) -> None:
        if profile == "anthropic":  # a thinking block: text, then its signature in a delta of its own
            plan.deltas.append({"reasoning_content": first + second,
                                "thinking_blocks": [{"type": "thinking", "thinking": first + second}]})
            plan.deltas.append({"thinking_blocks": [{"type": "thinking", "thinking": "",
                                                     "signature": THINKING_SIGNATURE}]})
        elif not frontier:
            plan.deltas += [{"reasoning_content": first}, {"reasoning_content": second}]

    def say(answer: str, count: int = 4) -> None:
        plan.deltas += [{"content": part} for part in pieces(answer, count) if part]

    if calls:
        think("The user names the tools to call. ", "I will call them.")
        if frontier:
            say("Calling " + ", ".join(c["name"] for c in calls) + ".", 2)
        for index, call in enumerate(calls):
            item: dict = {"index": index, "id": call["id"], "type": "function",
                          "function": {"name": call["name"], "arguments": ""}}
            if profile == "gemini":  # Gemini's thought signature travels on the tool-call item
                item["provider_specific_fields"] = {"thought_signature": THOUGHT_SIGNATURE}
            plan.deltas.append({"tool_calls": [item]})
            for fragment in pieces(call["arguments"], 3):
                plan.deltas.append({"tool_calls": [{"index": index, "function": {"arguments": fragment}}]})
        plan.finish = "tool_calls"
    elif last.get("role") == "tool":
        tail: list[str] = []
        for message in reversed(messages):
            if message.get("role") != "tool":
                break
            tail.append(text_of(message.get("content"))[:REPORT_CHARS])
        say("Report: " + "\n\n".join(reversed(tail)))
    elif "!slow" in text:
        plan.deltas = [{"content": f"slow {n} "} for n in range(1, SLOW_CHUNKS + 1)]
        plan.interval_s = SLOW_INTERVAL_S
    elif "!fallback" in text:
        plan.fallback = frontier  # the breaker only stands in for frontier routes
        say("Fallback answer from the local model: " + text.replace("!fallback", "").strip())
    elif "!fail" in text:
        plan.status = 500
    else:
        think("The user wants an echo. ", "I will repeat the text.")
        say("Echo: " + text)
    return plan


# --- the app ---------------------------------------------------------------------------------------------
def create_app(index_file: Path | None = None, key: str = DEMO_KEY) -> Starlette:
    models = load_models(Path(index_file or DEFAULT_INDEX))
    requests: list[dict] = []
    counter = {"n": 0}

    def authorised(request: Request) -> bool:
        given = request.headers.get("authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {key}".encode())

    def refuse() -> Response:
        return JSONResponse({"error": {"message": "invalid key", "type": "auth_error"}}, status_code=401)

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def model_info(request: Request) -> Response:
        if not authorised(request):
            return refuse()
        data = []
        for name, model in models.items():
            info: dict = {"id": name, "mode": "chat"}
            if model["route"] == "frontier":
                per_in, per_out, per_cache = PRICES.get(model["profile"], DEFAULT_PRICE)
                info.update(input_cost_per_token=per_in / 1e6, output_cost_per_token=per_out / 1e6,
                            cache_read_input_token_cost=per_cache / 1e6)  # fmt: skip
            data.append({"model_name": name, "litellm_params": {"model": name}, "model_info": info})
        return JSONResponse({"data": data})

    async def key_info(request: Request) -> Response:
        if not authorised(request):
            return refuse()
        return JSONResponse({"key": "demo", "info": {"key_alias": "web-harness", "spend": SPEND_USD,
                                                     "metadata": {"frontier_budget_usd": BUDGET_USD}}})  # fmt: skip

    async def seen(request: Request) -> Response:
        if not authorised(request):
            return refuse()
        after = request.query_params.get("after", "0")
        after = int(after) if after.isdigit() else 0
        return JSONResponse({"requests": [r for r in requests if r["n"] > after], "last": counter["n"]})

    async def chat(request: Request) -> Response:
        if not authorised(request):
            return refuse()
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return JSONResponse({"error": {"message": "the body is not a chat request"}}, status_code=400)
        model_id = body.get("model")
        model = models.get(model_id) if isinstance(model_id, str) else None
        if model is None:
            return JSONResponse({"error": {"message": "unknown model"}}, status_code=400)
        messages = [m for m in body["messages"] if isinstance(m, dict)]
        tools = [t["function"]["name"] for t in body.get("tools") or []
                 if isinstance(t, dict) and isinstance(t.get("function"), dict) and "name" in t["function"]]  # fmt: skip
        counter["n"] += 1
        requests.append({"n": counter["n"], "ts": time.time(), "model": model_id, "user": body.get("user"),
                         "user_agent": request.headers.get("user-agent", ""), "tools": tools,
                         "fields": sorted(body), "messages": messages})  # fmt: skip
        del requests[:-REQUESTS_KEPT]
        plan = script(model, model_id, messages, tools)
        if plan.status != 200:
            return JSONResponse({"error": {"message": "the fake model was told to fail"}}, status_code=plan.status)
        if not body.get("stream"):
            return JSONResponse({"error": {"message": "this fake only streams"}}, status_code=400)

        prompt_chars = sum(len(text_of(m.get("content"))) for m in messages)
        completion_id = f"chatcmpl-{secrets.token_hex(8)}"

        def chunk(delta: dict | None, finish: str | None = None, usage: dict | None = None) -> bytes:
            data: dict = {"id": completion_id, "object": "chat.completion.chunk", "created": int(time.time()),
                          "model": model_id,  # after a breaker fallback this still echoes the frontier name
                          "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}  # fmt: skip
            if usage is not None:
                data["usage"] = usage
            return f"data: {json.dumps(data, separators=(',', ':'))}\n\n".encode()

        async def stream() -> AsyncIterator[bytes]:
            out_chars = reasoning_chars = 0
            first = True
            for delta in plan.deltas:
                if plan.interval_s and not first:
                    await asyncio.sleep(plan.interval_s)
                out_chars += len(delta.get("content") or "")
                reasoning_chars += len(delta.get("reasoning_content") or "")
                for call in delta.get("tool_calls") or []:
                    out_chars += len((call.get("function") or {}).get("arguments") or "")
                yield chunk({"role": "assistant", **delta} if first else delta)
                first = False
            yield chunk({}, plan.finish)
            # usage: a quarter of the characters each way
            usage = {"prompt_tokens": max(1, prompt_chars // 4),
                     "completion_tokens": max(1, (out_chars + reasoning_chars) // 4),
                     "prompt_tokens_details": {"cached_tokens": 0},
                     "completion_tokens_details": {"reasoning_tokens": reasoning_chars // 4}}  # fmt: skip
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            yield chunk(None, usage=usage)
            yield b"data: [DONE]\n\n"

        headers = {"Cache-Control": "no-store", "x-litellm-key-spend": str(SPEND_USD)}
        if plan.fallback:
            headers[FALLBACK_HEADER] = model_id  # the breaker names the frontier model it stood in for
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    app = Starlette(routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/v1/chat/completions", chat, methods=["POST"]),
        Route("/v1/model/info", model_info, methods=["GET"]),
        Route("/key/info", key_info, methods=["GET"]),
        Route("/demo/requests", seen, methods=["GET"]),
    ])  # fmt: skip
    app.state.requests = requests
    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="The demo's fake gateway.")
    parser.add_argument("--port", type=int, default=47400)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    args = parser.parse_args()
    uvicorn.run(create_app(args.index), host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
