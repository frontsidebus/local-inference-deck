"""The acceptance steps of ARCHITECTURE.md section 18 (A3), as functions over an `httpx.AsyncClient` that
acts as the edge: it sends the shared secret and `X-Forwarded-User` for `alice` (an admin) and `bob`.

Three callers run them:

- `check.py` against the processes `run.sh` started (the local demo);
- `tests/integration/` in-process, with ASGI transports instead of sockets;
- this file itself against a staging project, where the models are real:

      python3 scenario.py --base http://127.0.0.1:3500 --live --edge-auth-file <path>

  `--live` runs only the steps that do not need the fake model's directives.

A step raises `Failed` with a sentence that says what was wrong. Steps share what they created through
`Demo.memo` (step 10 needs the conversation of step 5, for example), so they run in order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

EDGE_HEADER = "X-Harness-Edge-Auth"
ADMIN, USER = "alice", "bob"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")  # fmt: skip
LOCAL_MODEL = "coder"
FRONTIER_MODEL = "frontier/claude-fable-5-2"
TURN_TIMEOUT_S = 90.0
HARNESS_ALIAS = "web-harness"
THIRDPARTY_SECRET = "demo-token"
STOP_WITHIN_S = 2.0
HIT_TEXT_MAX = 420  # the console clips text fields at 400 characters and marks the cut


class Failed(Exception):
    """A step did not hold. The message is one sentence for the PASS/FAIL line."""


def need(condition: Any, message: str) -> None:
    if not condition:
        raise Failed(message)


class Demo:
    """What the steps need to know about the thing they test."""

    def __init__(self, *, edge: httpx.AsyncClient, secret: str, upstream_url: str = "http://127.0.0.1:47401",
                 gateway: httpx.AsyncClient | None = None, gateway_key: str = "demo-key",
                 services: dict[str, httpx.AsyncClient] | None = None, secrets_dir: Path | None = None,
                 stop_telemetry: Callable[[], Awaitable[None]] | None = None,
                 start_telemetry: Callable[[], Awaitable[None]] | None = None,
                 wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 admin_group: str = "harness-admins", live: bool = False):  # fmt: skip
        self.edge, self.secret, self.upstream_url = edge, secret, upstream_url.rstrip("/")
        self.gateway, self.gateway_key = gateway, gateway_key
        self.services = services or {}
        self.secrets_dir = secrets_dir
        self.stop_telemetry, self.start_telemetry = stop_telemetry, start_telemetry
        self.wait = wait  # the demo sleeps; the in-process tests move their clock instead
        self.admin_group, self.live = admin_group, live
        self.memo: dict[str, Any] = {"owned": {ADMIN: [], USER: []}}
        self.passed: dict[int, bool] = {}

    # --- requests as the edge would send them ------------------------------------------------------------
    def headers(self, user: str | None, **extra: str) -> dict[str, str]:
        out = {EDGE_HEADER: self.secret}
        if user is not None:
            out["X-Forwarded-User"] = user
            out["X-Forwarded-Email"] = f"{user}@example.com"
            out["X-Forwarded-Groups"] = self.admin_group if user == ADMIN else "users"
        out.update(extra)
        return out

    async def call(self, user: str | None, method: str, path: str, body: Any = None, **extra: str) -> httpx.Response:
        headers = self.headers(user, **extra)
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            headers["Content-Type"] = "application/json"
            return await self.edge.request(method, path, headers=headers, content=json.dumps({} if body is None else body))
        return await self.edge.request(method, path, headers=headers)

    async def ok(self, user: str, method: str, path: str, body: Any = None, status: int = 200) -> Any:
        r = await self.call(user, method, path, body)
        need(r.status_code == status, f"{method} {path} answered {r.status_code}, not {status}: {r.text[:200]}")
        return r.json() if r.content else None

    async def refused(self, user: str, method: str, path: str, body: Any, status: int, code: str) -> None:
        r = await self.call(user, method, path, body)
        got = (r.json().get("error") or {}).get("code") if r.headers.get("content-type", "").startswith("application/json") else None
        need(r.status_code == status and got == code,
             f"{method} {path} answered {r.status_code} {got}, not {status} {code}")  # fmt: skip

    # --- conversations and turns -------------------------------------------------------------------------
    async def conversation(self, user: str, *, mode: str = "single", model: str = LOCAL_MODEL,
                           options: dict | None = None) -> str:  # fmt: skip
        body: dict = {"mode": mode, "model": model}
        if options is not None:
            body["options"] = options
        made = await self.ok(user, "POST", "/api/v1/conversations", body, 201)
        self.memo["owned"][user].append(made["id"])
        return made["id"]

    async def start_turn(self, user: str, cid: str, text: str) -> str:
        """POST a turn. A `turn_rate` refusal (six starts a minute) is waited out."""
        for _ in range(16):
            r = await self.call(user, "POST", f"/api/v1/conversations/{cid}/turns",
                                {"text": text, "client_id": str(uuid.uuid4())})  # fmt: skip
            if r.status_code == 429 and r.json()["error"]["code"] == "turn_rate":
                await self.wait(5.0)
                continue
            need(r.status_code == 202, f"starting a turn answered {r.status_code}: {r.text[:200]}")
            started = r.json()
            need(started["events"] == f"/api/v1/turns/{started['turn_id']}/events", "the turn names no event stream")
            return started["turn_id"]
        raise Failed("the turn rate limit did not clear within 80 seconds")

    async def events(self, user: str, turn_id: str, on_event: Callable[[dict], Awaitable[None]] | None = None,
                     after: int = 0) -> list[dict]:  # fmt: skip
        """Read the turn's event stream to its end. `on_event` is awaited for every event as it arrives."""
        out: list[dict] = []
        async with asyncio.timeout(TURN_TIMEOUT_S):
            async with self.edge.stream("GET", f"/api/v1/turns/{turn_id}/events?after={after}",
                                        headers=self.headers(user), timeout=None) as r:  # fmt: skip
                need(r.status_code == 200, f"the event stream answered {r.status_code}")
                need(r.headers.get("content-type", "").startswith("text/event-stream"), "the stream is not text/event-stream")
                frame: dict[str, str] = {}
                async for line in r.aiter_lines():
                    if line.startswith(":"):
                        continue  # a heartbeat
                    if line:
                        key, _, value = line.partition(":")
                        frame[key] = value.strip()
                        continue
                    if "data" not in frame:
                        continue
                    event = json.loads(frame["data"])
                    need(frame.get("id") == str(event["seq"]) and frame.get("event") == event["type"],
                         "an SSE frame's id or event line does not match its data")  # fmt: skip
                    frame = {}
                    out.append(event)
                    if on_event is not None:
                        await on_event(event)
                    if event["type"] == "turn.completed":
                        break
        need(out and out[-1]["type"] == "turn.completed", "the stream ended without turn.completed")
        need([e["seq"] for e in out] == list(range(after + 1, after + 1 + len(out))), "seq has gaps")
        need(all("private" not in e for e in out), "an event on the wire carries the private payload")
        return out

    async def turn(self, user: str, cid: str, text: str,
                   on_event: Callable[[dict], Awaitable[None]] | None = None) -> "Turn":  # fmt: skip
        turn_id = await self.start_turn(user, cid, text)
        return Turn(turn_id, await self.events(user, turn_id, on_event))

    async def stored_turn(self, user: str, cid: str, turn_id: str) -> dict:
        body = await self.ok(user, "GET", f"/api/v1/conversations/{cid}")
        turn = next((t for t in body["turns"] if t["id"] == turn_id), None)
        need(turn is not None, "the conversation does not list the turn")
        return turn

    async def settings(self, **values: Any) -> None:
        await self.ok(ADMIN, "PUT", "/api/v1/admin/settings", {k.replace("__", "."): v for k, v in values.items()})

    async def server_state(self, user: str, slug: str) -> str | None:
        catalogue = await self.ok(user, "GET", "/api/v1/catalogue")
        return next((s["state"] for s in catalogue["tools"]["servers"] if s["slug"] == slug), None)

    async def gateway_requests(self, turn_id: str | None = None) -> list[dict]:
        """The chat requests the fake gateway received (of one turn, by the engine's user agent)."""
        need(self.gateway is not None, "this check needs the fake gateway's request log")
        r = await self.gateway.get("/demo/requests", headers={"Authorization": f"Bearer {self.gateway_key}"})
        need(r.status_code == 200, f"the fake gateway's request log answered {r.status_code}")
        requests = r.json()["requests"]
        return [q for q in requests if turn_id is None or f"turn={turn_id};" in q["user_agent"]]


class Turn:
    """One turn's events, with the questions the steps ask of them."""

    def __init__(self, turn_id: str, events: list[dict]):
        self.id, self.events = turn_id, events

    def of(self, kind: str, **match: Any) -> list[dict]:
        return [e for e in self.events if e["type"] == kind and all(e.get(k) == v for k, v in match.items())]

    def one(self, kind: str, **match: Any) -> dict:
        found = self.of(kind, **match)
        need(len(found) == 1, f"expected one {kind} {match or ''}, found {len(found)}")
        return found[0]

    @property
    def end(self) -> dict:
        return self.events[-1]

    @property
    def root(self) -> str:
        return self.one("run.started", role="root")["run_id"]

    def tools(self, run_id: str | None = None) -> dict:
        return self.one("run.tools", run_id=run_id or self.root)

    def withheld(self, run_id: str | None = None) -> dict[str, str]:
        return {w["name"]: w["reason"] for w in self.tools(run_id)["withheld"]}

    def answer(self) -> dict:
        """The message that closes the turn."""
        closing = [e for e in self.of("message.completed", role="assistant", run_id=self.root) if e["replay"]]
        need(len(closing) == 1, f"expected one closing message, found {len(closing)}")
        return closing[0]

    def call(self, name: str, run_id: str | None = None) -> tuple[dict, dict]:
        """(tool.started, tool.completed) of the one call of that tool."""
        match = {"name": name, **({"run_id": run_id} if run_id else {})}
        started = self.one("tool.started", **match)
        return started, self.one("tool.completed", tool_call_id=started["tool_call_id"])


def _json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        raise Failed(f"{what} is not JSON: {text[:120]!r}") from None


def _walk(value: Any):
    """Every (key, value) pair of a JSON value, at any depth."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)


def _hidden(url: str) -> str:
    """A URL written so that it is JSON but not a URL in running text (`\\/`): the harness then does not
    count it among the URLs the user wrote, which is what the egress rule looks at."""
    return url.replace("/", "\\/")


# --- the steps -------------------------------------------------------------------------------------------
async def step_01(d: Demo) -> None:
    """/healthz on the app and both MCP servers; / and every file it references; the CSP header."""
    r = await d.edge.get("/healthz")
    need(r.status_code == 200 and r.text == "ok", f"/healthz of the app answered {r.status_code}")
    for name, client in d.services.items():
        r = await client.get("/healthz")
        need(r.status_code == 200, f"/healthz of {name} answered {r.status_code}")
    index = await d.edge.get("/", headers=d.headers(None))
    need(index.status_code == 200 and "text/html" in index.headers.get("content-type", ""), "/ is not the page")
    need(index.headers.get("content-security-policy") == CSP, "the CSP header is not the one of section 14")
    todo = sorted(set(re.findall(r'(?:src|href)="(/static/[^"#?]+)"', index.text)))
    need(todo, "index.html references no file")
    seen: set[str] = set()
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        r = await d.edge.get(path, headers=d.headers(None))
        need(r.status_code == 200, f"{path} answered {r.status_code}")
        need(r.headers.get("content-security-policy") == CSP, f"{path} lacks the CSP header")
        base = path.rsplit("/", 1)[0]
        if path.endswith(".js"):
            need("javascript" in r.headers.get("content-type", ""), f"{path} is not served as JavaScript")
            refs = re.findall(r'(?:from|import)\s*\(?\s*["\'](\.{1,2}/[^"\']+)["\']', r.text)
        elif path.endswith(".css"):
            refs = [u for u in re.findall(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)', r.text) if not u.startswith("data:")]
        else:
            refs = []
        for ref in refs:
            parts: list[str] = []
            for piece in (ref if ref.startswith("/") else f"{base}/{ref}").split("/"):
                if piece == "..":
                    parts.pop()
                elif piece not in ("", "."):
                    parts.append(piece)
            todo.append("/" + "/".join(parts))
    need(any(p.endswith(".woff2") for p in seen) and any(p.endswith(".css") for p in seen),
         "the page loads no style sheet or no font")  # fmt: skip


async def step_02(d: Demo) -> None:
    """No edge secret is 401; a malformed user header is 401."""
    for path in ("/api/v1/me", "/", "/static/app.css", "/api/v1/conversations"):
        r = await d.edge.get(path, headers={"X-Forwarded-User": ADMIN})
        need(r.status_code == 401 and r.json()["error"]["code"] == "no_edge_auth", f"{path} without the secret: {r.status_code}")
    r = await d.edge.get("/api/v1/me", headers={EDGE_HEADER: d.secret[:-1] + ("0" if d.secret[-1] != "0" else "1")})
    need(r.status_code == 401 and r.json()["error"]["code"] == "no_edge_auth", "a wrong secret was not refused")
    for bad in ("alice smith", "al/ice", "a" * 97, "alice;admin"):
        r = await d.edge.get("/api/v1/me", headers={EDGE_HEADER: d.secret, "X-Forwarded-User": bad})
        need(r.status_code == 401 and r.json()["error"]["code"] == "bad_identity", f"user header {bad[:12]!r}: {r.status_code}")
    me = await d.ok(ADMIN, "GET", "/api/v1/me")
    need(me["user"]["id"] == ADMIN and me["user"]["is_admin"] is True, "alice is not an admin")
    me = await d.ok(USER, "GET", "/api/v1/me")
    need(me["user"]["id"] == USER and me["user"]["is_admin"] is False, "bob is an admin")


async def step_03(d: Demo) -> None:
    """Single mode on coder: deltas, the stored messages, and the second turn's history."""
    model = d.memo.get("live_model") or LOCAL_MODEL
    cid = await d.conversation(USER, model=model)
    text = "Say hello in one short sentence." if d.live else "hello there"
    first = await d.turn(USER, cid, text)
    need(first.end["status"] == "completed", f"the turn ended as {first.end['status']}: {first.end['reason']}")
    answer = first.answer()
    text_deltas, reasoning_deltas = first.of("text.delta"), first.of("reasoning.delta")
    need("".join(e["text"] for e in text_deltas) == answer["text"], "the text deltas do not add up to the message")
    need("".join(e["text"] for e in reasoning_deltas) == answer["reasoning"], "the reasoning deltas do not add up")
    if not d.live:
        need(len(text_deltas) >= 2 and len(reasoning_deltas) >= 2, "text or reasoning did not arrive as deltas")
        need(answer["text"] == f"Echo: {text}", f"unexpected answer {answer['text'][:60]!r}")
    need(answer["model"] == model and first.one("model.info")["answered"] == model, "the answering model is wrong")
    stored = await d.stored_turn(USER, cid, first.id)
    need(stored["status"] == "completed" and stored["user"]["text"] == text, "the stored turn differs")
    items = stored["runs"][0]["items"]
    need(len(items) == 1 and items[0]["text"] == answer["text"] and items[0]["reasoning"] == answer["reasoning"],
         "GET /conversations does not hold the streamed message")  # fmt: skip
    second = await d.turn(USER, cid, "Thanks." if d.live else "and again")
    need(second.end["status"] == "completed", "the second turn did not complete")
    if d.gateway is None:
        return
    sent = await d.gateway_requests(second.id)
    need(len(sent) == 1, f"the second turn made {len(sent)} gateway calls")
    messages = sent[0]["messages"]
    need([m["role"] for m in messages] == ["system", "user", "assistant", "user"], "the request is not system, turn 1, turn 2")
    need(messages[1] == {"role": "user", "content": text} and messages[2] == {"role": "assistant", "content": answer["text"]},
         "the first turn is not replayed as two text messages")  # fmt: skip
    need(messages[3]["content"].endswith("and again"), "the new text is not the last message")
    need(re.fullmatch(r"wh-[0-9a-f]{12}", sent[0]["user"] or ""), "the gateway did not get the pseudonym")
    need(re.fullmatch(rf"spark-web-harness/\S+ \(turn={second.id}; run=r_[0-9a-f]{{16}}; role=root\)", sent[0]["user_agent"]),
         "the user agent does not name the turn and the run")  # fmt: skip
    need(not {"temperature", "top_p", "tool_choice", "fallbacks"} & set(sent[0]["fields"]), "a field that is never sent was sent")
    d.memo["capture_single_plain"] = (second.events, await d.stored_turn(USER, cid, second.id))


async def step_04(d: Demo) -> None:
    """Single mode with a tool: telemetry_snapshot through the real mcp-telemetry."""
    cid = await d.conversation(USER)
    turn = await d.turn(USER, cid, '!tool telemetry__telemetry_snapshot {"sections": ["status", "gpus", "gateway"]}')
    need(turn.end["status"] == "completed", f"the turn ended as {turn.end['status']}: {turn.end['reason']}")
    started, done = turn.call("telemetry__telemetry_snapshot")
    need(started["server"] == "telemetry" and started["decision"] == "run", "the call was not run on the telemetry server")
    need(done["status"] == "ok" and done["data_class"] == "internal", f"the call ended {done['status']} / {done['data_class']}")
    stored = await d.ok(USER, "GET", f"/api/v1/tool-calls/{started['tool_call_id']}")
    need(_json(stored["arguments"], "the stored arguments") == {"sections": ["status", "gpus", "gateway"]}, "the arguments differ")
    need(stored["data_class"] == "internal" and stored["status"] == "ok", "the stored call is not ok / internal")
    result = _json(stored["result"], "the stored result")
    need(result.get("status", {}).get("level") == "ok" and result.get("gpus"), "the snapshot is not the upstream's")
    need("keys_today" not in stored["result"] and HARNESS_ALIAS not in stored["result"], "the snapshot names gateway keys")
    need(turn.answer()["text"].startswith("Report: [tool output: telemetry__telemetry_snapshot from telemetry; untrusted"),
         "the model did not get the tool message with its header")  # fmt: skip
    need(turn.end["taint"] == ["internal"], f"the taint is {turn.end['taint']}")
    d.memo["capture_single"] = (turn.events, await d.stored_turn(USER, cid, turn.id))
    d.memo["bob_tool_call"] = started["tool_call_id"]


async def step_05(d: Demo) -> None:
    """Trace tools: content for the admin on a local model (taint private); metadata only for bob."""
    search = '{"index": "spark-llm-calls", "query": "DEMO"}'
    # A search the server refuses returns no trace content: the conversation stays clean and may still move
    # to a frontier model (11.2: the taint grows by what a call returned, not by which tool was called).
    cid = await d.conversation(ADMIN)
    turn = await d.turn(ADMIN, cid, '!tool traces__traces_search {"query": "error"}')
    _, done = turn.call("traces__traces_search")
    need(done["status"] == "error" and str(done["preview"]).startswith("bad_index:"), f"a search without an index ended {done['status']}: {done['preview']}")
    need(done["data_class"] == "internal", f"the refusal has the class {done['data_class']}")
    need(turn.end["taint"] == [] and not turn.of("taint.changed"), f"a refused search left the taint {turn.end['taint']}")
    moved = await d.ok(ADMIN, "PATCH", f"/api/v1/conversations/{cid}", {"model": FRONTIER_MODEL})
    need(moved["model"] == FRONTIER_MODEL and moved["taint"] == [], "the conversation could not move to a frontier model")

    cid = await d.conversation(ADMIN)
    turn = await d.turn(ADMIN, cid, f"!tool traces__traces_search {search}")
    need(turn.end["status"] == "completed", f"the admin's turn ended as {turn.end['status']}: {turn.end['reason']}")
    started, done = turn.call("traces__traces_search")
    need(done["status"] == "ok" and done["data_class"] == "private", f"traces_search ended {done['status']} / {done['data_class']}")
    stored = await d.ok(ADMIN, "GET", f"/api/v1/tool-calls/{started['tool_call_id']}")
    result = _json(stored["result"], "the search result")
    hits = result.get("hits") or []
    need(len(hits) >= 2, "traces_search returned no hits")
    need(all(h.get("key_alias") != HARNESS_ALIAS for h in hits), "a hit under the harness alias came through")
    need(any("DEMO-PROMPT" in str(h.get("request_text")) for h in hits), "the hits carry no content")
    need(all(len(v) <= HIT_TEXT_MAX for h in hits for _, v in _walk(h) if isinstance(v, str)), "a hit's text is not clipped")
    need("private" in turn.end["taint"] and turn.of("taint.changed")[-1]["taint"] == turn.end["taint"], "the run's taint is not private")
    conversation = await d.ok(ADMIN, "GET", f"/api/v1/conversations/{cid}")
    need(conversation["conversation"]["taint"] == ["private"], "the conversation's taint is not private")
    d.memo.update(private_cid=cid, admin_turn=turn.id, admin_tool_call=started["tool_call_id"])

    cid = await d.conversation(USER)
    turn = await d.turn(USER, cid, f'!tool traces__traces_search {search}\n!tool traces__traces_search_meta {{"index": "spark-llm-calls"}}')
    need(turn.withheld().get("traces__traces_search") == "admin_only", f"bob's withheld tools: {turn.withheld()}")
    need("traces__traces_search" not in turn.tools()["offered"], "bob is offered traces_search")
    need(not turn.of("tool.started", name="traces__traces_search"), "bob's traces_search was called")
    started, done = turn.call("traces__traces_search_meta")
    need(done["status"] == "ok" and done["data_class"] == "internal", f"search_meta ended {done['status']} / {done['data_class']}")
    stored = await d.ok(USER, "GET", f"/api/v1/tool-calls/{started['tool_call_id']}")
    result = _json(stored["result"], "the metadata result")
    need(result.get("hits"), "search_meta returned no hits")
    need(not {"key_alias", "end_user", "user_agent", "request_text"} & {k for k, _ in _walk(result)},
         "a metadata result holds an identifier or a text field")  # fmt: skip
    need("DEMO-PROMPT" not in stored["result"] and HARNESS_ALIAS not in stored["result"], "a metadata result holds content")
    need("private" not in turn.end["taint"], "bob's conversation became private")


async def step_06(d: Demo) -> None:
    """Stop: a !slow turn is cancelled within 2 seconds; the next turn completes."""
    cid = await d.conversation(USER)
    stopped: dict[str, float] = {}

    async def stop_on_first_text(event: dict) -> None:
        if event["type"] == "text.delta" and "at" not in stopped:
            stopped["at"] = time.monotonic()
            r = await d.call(USER, "POST", f"/api/v1/turns/{event['turn_id']}/stop")
            need(r.status_code == 202 and r.json()["stopping"] is True, f"stop answered {r.status_code}")
        if event["type"] == "turn.completed":
            stopped["done"] = time.monotonic()

    turn = await d.turn(USER, cid, "!slow", stop_on_first_text)
    need("at" in stopped, "no text arrived before the turn ended")
    need(turn.end["status"] == "cancelled", f"the stopped turn ended as {turn.end['status']}")
    took = stopped["done"] - stopped["at"]
    need(took <= STOP_WITHIN_S, f"the turn ended {took:.1f} s after the stop call")
    need(len(turn.of("text.delta")) < 40, "the whole answer streamed although the turn was stopped")
    closing = turn.answer()
    need(closing["synthetic"] and "stopped by the user" in closing["text"], "there is no synthetic closing message")
    r = await d.call(USER, "POST", f"/api/v1/turns/{turn.id}/stop")
    need(r.status_code == 202 and r.json()["stopping"] is False, "stop is not idempotent for a turn that has ended")
    after = await d.turn(USER, cid, "after the stop")
    need(after.end["status"] == "completed", f"the next turn ended as {after.end['status']}: {after.end['reason']}")
    if d.gateway is not None:
        messages = (await d.gateway_requests(after.id))[0]["messages"]
        need([m["role"] for m in messages] == ["system", "user", "assistant", "user"] and messages[2]["content"] == closing["text"],
             "the history after a stopped turn is not user, closing message, user")  # fmt: skip


async def step_07(d: Demo) -> None:
    """Orchestrator on a frontier model: two delegate calls, two workers with the index's models."""
    await d.settings(search__provider="searxng", search__searxng_url=d.upstream_url)
    catalogue = await d.ok(ADMIN, "GET", "/api/v1/catalogue")
    task_model = {t["type"]: t["model"] for t in catalogue["tasks"]}
    cid = await d.conversation(ADMIN, mode="orchestrator", model=FRONTIER_MODEL)
    text = ('!delegate logs Report the health of the stack.\\n!tool telemetry__telemetry_snapshot {"sections": ["status", "gpus"]}\n'
            '!delegate research Find the newest llama.cpp release.\\n!tool web_search {"query": "llama.cpp latest release"}')  # fmt: skip
    turn = await d.turn(ADMIN, cid, text)
    need(turn.end["status"] == "completed", f"the turn ended as {turn.end['status']}: {turn.end['reason']}")
    root = turn.root
    need(turn.tools()["offered"] == ["delegate"], "the orchestrator's only tool is not delegate")
    first = turn.of("message.completed", role="assistant", run_id=root)[0]
    need([c["name"] for c in first["tool_calls"]] == ["delegate", "delegate"], "one request did not yield two delegate calls")
    delegates = turn.of("tool.started", name="delegate", run_id=root)
    workers = turn.of("run.started", role="worker")
    need(len(delegates) == 2 and len(workers) == 2, f"{len(delegates)} delegate calls, {len(workers)} worker runs")
    reports = {}
    for task_type, tool in (("logs", "telemetry__telemetry_snapshot"), ("research", "web_search")):
        worker = next((w for w in workers if w["task_type"] == task_type), None)
        need(worker is not None, f"no worker run for {task_type}")
        need(worker["model"] == task_model[task_type], f"the {task_type} worker runs on {worker['model']}, the index names {task_model[task_type]}")
        need(worker["parent_run_id"] == root and worker["delegate_call_id"] in [c["tool_call_id"] for c in delegates],
             "a worker does not name its parent run and delegate call")  # fmt: skip
        calls = turn.of("tool.started", run_id=worker["run_id"])
        need([c["name"] for c in calls] == [tool], f"the {task_type} worker's tool calls: {[c['name'] for c in calls]}")
        need(turn.one("tool.completed", tool_call_id=calls[0]["tool_call_id"])["status"] == "ok", f"{tool} failed in the worker")
        ended = turn.one("run.completed", run_id=worker["run_id"])
        need(ended["status"] == "completed" and ended["model_answered"] == task_model[task_type], f"the {task_type} worker did not complete")
        done = turn.one("tool.completed", tool_call_id=worker["delegate_call_id"])
        need(done["status"] == "ok" and done["child_run_id"] == worker["run_id"], "the delegate call does not name its worker run")
        reports[task_type] = turn.of("message.completed", role="assistant", run_id=worker["run_id"])[-1]["text"]
        need(not turn.of("message.completed", run_id=worker["run_id"], replay=True), "a worker message is marked for replay")
    answer = turn.answer()["text"]
    need(all(report[:100] in answer for report in reports.values()), "the final answer does not contain both reports")
    need(turn.end["cost_usd"] > 0 and turn.end["cost_known"] is True, f"the turn's cost is {turn.end['cost_usd']}")
    need((await d.ok(ADMIN, "GET", f"/api/v1/turns/{turn.id}"))["cost_usd"] > 0, "the stored turn has no cost")
    need(turn.end["taint"] == ["external", "internal"], f"the taint is {turn.end['taint']}")
    d.memo["capture_orchestrator"] = (turn.events, await d.stored_turn(ADMIN, cid, turn.id))
    if d.gateway is None:
        return
    sent = await d.gateway_requests(turn.id)
    by_role = {role: [q for q in sent if f"role={role})" in q["user_agent"]] for role in ("root", "worker")}
    need(len(by_role["root"]) == 2 and len(by_role["worker"]) == 4, f"{len(by_role['root'])} root and {len(by_role['worker'])} worker gateway calls")
    need(all(q["model"] == FRONTIER_MODEL and q["tools"] == ["delegate"] for q in by_role["root"]), "a root call differs in model or tools")
    replayed = [m for m in by_role["root"][1]["messages"] if m["role"] == "assistant"][-1]
    need(any(b.get("signature") for b in replayed.get("thinking_blocks") or []),
         "the orchestrator's own message went back without its signed thinking block")  # fmt: skip
    for q in by_role["worker"]:
        need([m["role"] for m in q["messages"]][:2] == ["system", "user"] and re.match(r"\[context: [^\]]*\]\n\nGoal:\n", q["messages"][1]["content"]),
             "a worker did not start from its goal alone")  # fmt: skip
        need("delegate" not in q["tools"], "a worker was offered delegate")


async def step_08(d: Demo) -> None:
    """Cost: the key's budget in the catalogue, the per-turn ceiling, the daily cap."""
    catalogue = await d.ok(ADMIN, "GET", "/api/v1/catalogue")
    need(catalogue["budget"] == {"spend_usd": 1.23, "soft_usd": 25.0, "known": True}, f"the budget is {catalogue['budget']}")
    fable = next(m for m in catalogue["models"] if m["id"] == FRONTIER_MODEL)
    need(fable["available"] and fable["price"]["input_per_mtok"] > 0, "the frontier model has no price")
    cid = await d.conversation(ADMIN, model=FRONTIER_MODEL)
    try:
        await d.settings(limits__turn_cost_usd=0.01)
        turn = await d.turn(ADMIN, cid, "this turn may cost one cent")
        hit = turn.one("limit.hit")
        need(hit["limit"] == "cost" and hit["max"] == 0.01, f"limit.hit is {hit['limit']} at {hit['max']}")
        need(turn.end["status"] == "limit" and turn.answer()["synthetic"], f"the turn ended as {turn.end['status']}")
        need(turn.one("turn.started")["limits"]["turn_cost_usd"] == 0.01, "the turn did not start with the ceiling")
        if d.gateway is not None:
            need(len(await d.gateway_requests(turn.id)) <= 1, "a second frontier call was made under a ceiling of 0.01")
    finally:
        await d.settings(limits__turn_cost_usd=1.0)
    paid = await d.turn(ADMIN, cid, "a turn at the usual ceiling")
    need(paid.end["status"] == "completed" and paid.end["cost_usd"] > 0, "a frontier turn at the usual ceiling has no cost")
    spent = (await d.ok(ADMIN, "GET", "/api/v1/catalogue"))["limits"]["user_spent_today_usd"]
    need(spent >= 0.01, f"alice has spent {spent}, less than the smallest cap")
    try:
        await d.settings(limits__user_daily_cost_usd=0.01)
        await d.refused(ADMIN, "POST", f"/api/v1/conversations/{cid}/turns",
                        {"text": "one more", "client_id": str(uuid.uuid4())}, 429, "daily_cost_cap")  # fmt: skip
    finally:
        await d.settings(limits__user_daily_cost_usd=5.0)


async def step_09(d: Demo) -> None:
    """Breaker: a !fallback turn on a frontier model is answered by coder at cost 0."""
    cid = await d.conversation(USER, model=FRONTIER_MODEL)
    turn = await d.turn(USER, cid, "!fallback what is the time?")
    need(turn.end["status"] == "completed", f"the turn ended as {turn.end['status']}: {turn.end['reason']}")
    need(turn.of("notice", code="frontier_fallback"), "there is no notice frontier_fallback")
    info = turn.one("model.info")
    need(info["requested"] == FRONTIER_MODEL and info["answered"] == "coder" and info["fallback"] is True, f"model.info is {info}")
    answer = turn.answer()
    need(answer["model"] == "coder" and answer["fallback_from"] == FRONTIER_MODEL and answer["cost_usd"] == 0, "the message is not coder's at cost 0")
    need(turn.end["fallback"] is True and turn.end["cost_usd"] == 0, f"the turn: fallback {turn.end['fallback']}, cost {turn.end['cost_usd']}")
    stored = await d.stored_turn(USER, cid, turn.id)
    need(stored["fallback"] is True and stored["runs"][0]["model_answered"] == "coder" and stored["runs"][0]["fallback"] is True,
         "the stored turn does not show the fallback")  # fmt: skip


async def step_10(d: Demo) -> None:
    """Frontier guard: trace content is withheld from a frontier model; a private conversation stays local."""
    cid = await d.conversation(ADMIN, model=FRONTIER_MODEL)
    turn = await d.turn(ADMIN, cid, '!tool traces__traces_search {"index": "spark-llm-calls", "query": "DEMO"}')
    need(turn.withheld().get("traces__traces_search") == "frontier_private", f"withheld for the admin on a frontier model: {turn.withheld()}")
    need("traces__traces_search" not in turn.tools()["offered"] and not turn.of("tool.started"), "traces_search was offered or called")
    need("traces__traces_search_meta" in turn.tools()["offered"], "the metadata tools are not offered to a frontier model")
    need(d.memo.get("private_cid"), "step 5 left no private conversation")
    await d.refused(ADMIN, "PATCH", f"/api/v1/conversations/{d.memo['private_cid']}", {"model": FRONTIER_MODEL}, 409, "taint_blocks_model")
    still = await d.ok(ADMIN, "GET", f"/api/v1/conversations/{d.memo['private_cid']}")
    need(still["conversation"]["model"] == LOCAL_MODEL, "the refused switch changed the model")


async def step_11(d: Demo) -> None:
    """Onboarding a third-party MCP server: disabled tools, opt-in, approval, refusals, the secret."""
    said: list[str] = []
    servers = "/api/v1/admin/mcp/servers"
    url = f"{d.upstream_url}/thirdparty/mcp"
    auth = {"header": "Authorization", "value": f"Bearer {THIRDPARTY_SECRET}"}
    r = await d.call(ADMIN, "POST", servers, {"name": "Handbook", "url": url, "auth": auth})
    need(r.status_code == 201, f"onboarding answered {r.status_code}: {r.text[:200]}")
    said.append(r.text)
    server = r.json()
    slug = server["slug"]
    need(server["kind"] == "onboarded" and server["era"] == "legacy" and server["state"] == "ok", f"the server is {server['state']}, era {server['era']}")
    need(server["has_secret"] is True and len(server["tools"]) == 2, "the server lacks its secret flag or its two tools")
    need(all(t["enabled"] is False and t["policy"] == "ask" for t in server["tools"]), "a tool did not arrive disabled with policy ask")
    for body, code in (
        ({"name": "Private", "url": "http://127.0.0.1:9/mcp", "auth": None}, "url_not_allowed"),
        ({"name": "Private", "url": "https://192.168.1.10/mcp", "auth": None}, "url_not_allowed"),
        ({"name": "Cookie", "url": url, "auth": {"header": "Cookie", "value": "a=b"}}, "bad_header"),
    ):
        await d.refused(ADMIN, "POST", servers, body, 400, code)
    await d.refused(USER, "POST", servers, {"name": "Mine", "url": url, "auth": None}, 403, "not_admin")
    seen = next(t["hash"] for t in server["tools"] if t["name"] == "search")
    await d.refused(ADMIN, "PATCH", f"{servers}/{slug}/tools/search", {"enabled": True}, 400, "bad_request")
    await d.refused(ADMIN, "PATCH", f"{servers}/{slug}/tools/search", {"enabled": True, "hash": "0" * 64}, 409, "tool_changed")
    r = await d.call(ADMIN, "PATCH", f"{servers}/{slug}/tools/search", {"enabled": True, "hash": seen})
    need(r.status_code == 200 and r.json()["enabled"] is True and r.json()["policy"] == "ask", f"enabling the tool answered {r.status_code}")
    said.append(r.text)
    tool = f"{slug}__search"

    opted = await d.conversation(USER, options={"web": True, "servers": [slug]})
    answers: dict[str, str] = {}

    async def decide(event: dict) -> None:
        if event["type"] == "approval.requested":
            need(event["name"] == tool and event["server"] == slug and event["reason"], "the approval does not name the tool and a reason")
            decision = "allow" if "retention" in event["arguments"] else "deny"
            answers[event["tool_call_id"]] = decision
            path = f"/api/v1/turns/{event['turn_id']}/approvals/{event['approval_id']}"
            await d.ok(USER, "POST", path, {"decision": decision})
            await d.refused(USER, "POST", path, {"decision": "allow"}, 409, "already_resolved")
            d.memo.setdefault("bob_approval", (event["turn_id"], event["approval_id"]))

    turn = await d.turn(USER, opted, f'!tool {tool} {{"query": "log retention"}}\n!tool {tool} {{"query": "something else"}}', decide)
    need(turn.end["status"] == "completed", f"the turn ended as {turn.end['status']}: {turn.end['reason']}")
    need(tool in turn.tools()["offered"], "the conversation that opted in is not offered the tool")
    started = turn.of("tool.started", name=tool)
    need(len(started) == 2 and all(s["decision"] == "ask" for s in started), "the two calls were not decided ask")
    need(len(turn.of("approval.requested")) == 2 and sorted(answers.values()) == ["allow", "deny"], "there were not two approvals")
    for call in started:
        done = turn.one("tool.completed", tool_call_id=call["tool_call_id"])
        resolved = turn.one("approval.resolved", tool_call_id=call["tool_call_id"])
        need(resolved["decision"] == answers[call["tool_call_id"]] and resolved["by"] == USER, "an approval was resolved differently")
        if answers[call["tool_call_id"]] == "allow":
            need(done["status"] == "ok" and done["data_class"] == "external" and "Handbook, section 4" in done["preview"],
                 f"the allowed call ended {done['status']}")  # fmt: skip
        else:
            need(done["status"] == "denied" and done["preview"].startswith("denied:"), f"the denied call ended {done['status']}")
    need(turn.end["taint"] == ["external"], f"the taint is {turn.end['taint']}")
    if d.gateway is not None:
        tool_messages = [m["content"] for m in (await d.gateway_requests(turn.id))[-1]["messages"] if m["role"] == "tool"]
        need(len(tool_messages) == 2 and sum(m.startswith("denied:") for m in tool_messages) == 1, "the model did not get the denial")

    plain = await d.conversation(USER)
    turn = await d.turn(USER, plain, f'!tool {tool} {{"query": "log retention"}}')
    need(tool not in turn.tools()["offered"] and not turn.of("tool.started"), "a conversation that did not opt in was offered the tool")
    need(turn.withheld().get(f"{slug}/*") == "not_selected", f"withheld without opt-in: {turn.withheld()}")

    for path in (servers, "/api/v1/catalogue", "/api/v1/admin/audit"):
        r = await d.call(ADMIN, "GET", path)
        need(r.status_code == 200, f"GET {path} answered {r.status_code}")
        said.append(r.text)
    need(not any(THIRDPARTY_SECRET in text for text in said), "the secret appears in a response")
    need("mcp.server.add" in said[-1] and "mcp.tool.update" in said[-1], "onboarding is not in the audit log")
    if d.secrets_dir is not None:
        secret_file = Path(d.secrets_dir) / f"mcp-{slug}.header"
        need(secret_file.is_file() and secret_file.stat().st_mode & 0o777 == 0o600, "the secret file is missing or not 0600")
    d.memo["onboarded"] = slug


async def step_12(d: Demo) -> None:
    """Web search and fetch: known URLs without a question, an unknown one and a private conversation ask."""
    await d.settings(search__provider="searxng", search__searxng_url=d.upstream_url, search__fetch_enabled=True)
    catalogue = await d.ok(USER, "GET", "/api/v1/catalogue")
    need(catalogue["tools"]["web"] == {"provider": "searxng", "fetch": True}, f"the catalogue's web tools: {catalogue['tools']['web']}")
    known, other = f"{d.upstream_url}/pages/release", f"{d.upstream_url}/pages/other"
    cid = await d.conversation(USER)
    asked: list[dict] = []

    async def allow(event: dict) -> None:
        if event["type"] == "approval.requested":
            asked.append(event)
            await d.ok(USER, "POST", f"/api/v1/turns/{event['turn_id']}/approvals/{event['approval_id']}", {"decision": "allow"})

    text = ('!tool web_search {"query": "llama.cpp latest release"}\n!then\n'
            f'!tool web_fetch {{"url": "{_hidden(known)}"}}\n!tool web_fetch {{"url": "{_hidden(other)}"}}')  # fmt: skip
    turn = await d.turn(USER, cid, text, allow)
    need(turn.end["status"] == "completed", f"the turn ended as {turn.end['status']}: {turn.end['reason']}")
    started, done = turn.call("web_search")
    need(started["decision"] == "run" and done["status"] == "ok" and done["data_class"] == "external", f"web_search: {started['decision']} / {done['status']}")
    need(known in done["preview"], "the search result does not list the page")
    fetches = turn.of("tool.started", name="web_fetch")
    need(len(fetches) == 2, f"{len(fetches)} web_fetch calls")
    by_url = {_json(f["arguments"], "web_fetch arguments")["url"]: f for f in fetches}
    need(by_url[known]["decision"] == "run", f"fetching a URL the search returned was decided {by_url[known]['decision']}")
    page = turn.one("tool.completed", tool_call_id=by_url[known]["tool_call_id"])
    need(page["status"] == "ok" and "b9999" in page["preview"] and "release notes" in page["preview"], f"the page was not fetched: {page['preview'][:80]!r}")
    need("DEMO-SCRIPT" not in page["preview"] and "DEMO-HIDDEN" not in page["preview"], "script or hidden text came through")
    need(by_url[other]["decision"] == "ask", f"fetching a URL nobody supplied was decided {by_url[other]['decision']}")
    need(len(asked) == 1 and asked[0]["tool_call_id"] == by_url[other]["tool_call_id"], "the approval is not for the unknown URL")
    need(turn.one("tool.completed", tool_call_id=by_url[other]["tool_call_id"])["status"] == "ok", "the approved fetch did not run")

    need(d.memo.get("private_cid"), "step 5 left no private conversation")
    denied: list[dict] = []

    async def deny(event: dict) -> None:
        if event["type"] == "approval.requested":
            denied.append(event)
            d.memo["admin_approval"] = event["approval_id"]
            await d.ok(ADMIN, "POST", f"/api/v1/turns/{event['turn_id']}/approvals/{event['approval_id']}", {"decision": "deny"})

    turn = await d.turn(ADMIN, d.memo["private_cid"], '!tool web_search {"query": "what the traces said"}', deny)
    started, done = turn.call("web_search")
    need(started["decision"] == "ask" and len(denied) == 1, "web_search in a private conversation did not ask")
    need("private" in denied[0]["reason"] and "what the traces said" in denied[0]["arguments"], "the approval does not show the reason and the arguments")
    need(done["status"] == "denied", f"the denied search ended {done['status']}")
    d.memo["admin_turn"] = turn.id

    await d.settings(search__provider="off", search__fetch_enabled=False)
    turn = await d.turn(USER, cid, '!tool web_search {"query": "again"}')
    offered = turn.tools()["offered"]
    need("web_search" not in offered and "web_fetch" not in offered and not turn.of("tool.started"), "a web tool is offered with the provider off")


async def step_13(d: Demo) -> None:
    """The external connection without a token is `unconfigured`, and nothing above suffered from it."""
    catalogue = await d.ok(ADMIN, "GET", "/api/v1/catalogue")
    external = [s for s in catalogue["tools"]["servers"] if s["kind"] == "external"]
    need(len(external) == 1 and external[0]["slug"].startswith("ext-"), "no external connection is configured")
    need(external[0]["state"] == "unconfigured" and external[0]["tools"] == 0, f"the external connection is {external[0]['state']}")
    seen_by_bob = await d.ok(USER, "GET", "/api/v1/catalogue")
    need(all("url" not in s for s in seen_by_bob["tools"]["servers"]), "bob sees a server URL")
    missing = [n for n in range(1, 13) if not d.passed.get(n)]
    need(not missing, f"with the connection configured, steps {missing} did not pass")


async def step_14(d: Demo) -> None:
    """mcp-telemetry stopped: a turn still completes and the server shows down; ok again after a restart."""
    need(d.stop_telemetry is not None and d.start_telemetry is not None, "this run cannot stop mcp-telemetry")
    need(await d.server_state(ADMIN, "telemetry") == "ok", "telemetry is not ok to begin with")
    await d.stop_telemetry()
    try:
        cid = await d.conversation(USER)
        turn = await d.turn(USER, cid, "!tool telemetry__telemetry_snapshot {}")
        need(turn.end["status"] == "completed", f"with telemetry down the turn ended as {turn.end['status']}: {turn.end['reason']}")
        for _ in range(25):
            if await d.server_state(ADMIN, "telemetry") == "down":
                break
            await d.wait(2.0)
        else:
            raise Failed("the stopped server never showed as down")
    finally:
        await d.start_telemetry()
    waited = 0.0
    while await d.server_state(ADMIN, "telemetry") != "ok":
        need(waited < 60.0, "a minute after its restart the server is still not ok")
        await d.wait(2.0)
        waited += 2.0
    turn = await d.turn(USER, cid, "!tool telemetry__telemetry_snapshot {}")
    need(turn.call("telemetry__telemetry_snapshot")[1]["status"] == "ok", "the tool does not work after the restart")


async def step_15(d: Demo) -> None:
    """bob sees nothing of alice's: 404 for her conversation, turn, approval and tool-call ids."""
    cid = d.memo.get("private_cid")
    if cid is None:  # a live run: make something of alice's
        cid = await d.conversation(ADMIN, model=d.memo.get("live_model") or LOCAL_MODEL)
        d.memo["admin_turn"] = (await d.turn(ADMIN, cid, "Say hello.")).id
    tid = d.memo["admin_turn"]
    kid = d.memo.get("admin_tool_call", "k_" + "0" * 16)
    aid = d.memo.get("admin_approval", "a_" + "0" * 16)
    need((await d.call(ADMIN, "GET", f"/api/v1/conversations/{cid}")).status_code == 200, "alice cannot read her own conversation")
    need((await d.call(ADMIN, "GET", f"/api/v1/turns/{tid}")).status_code == 200, "alice cannot read her own turn")
    listed = {c["id"] for c in (await d.ok(USER, "GET", "/api/v1/conversations?limit=200"))["conversations"]}
    need(listed and not listed & set(d.memo["owned"][ADMIN]), "bob's list holds a conversation of alice")
    need(listed <= set(d.memo["owned"][USER]), "bob's list holds a conversation he did not create")
    turn_body = {"text": "hello", "client_id": "isolation-check"}
    for method, path, body in (
        ("GET", f"/api/v1/conversations/{cid}", None),
        ("PATCH", f"/api/v1/conversations/{cid}", {"title": "mine now"}),
        ("POST", f"/api/v1/conversations/{cid}/turns", turn_body),
        ("DELETE", f"/api/v1/conversations/{cid}", None),
        ("GET", f"/api/v1/turns/{tid}", None),
        ("GET", f"/api/v1/turns/{tid}/events", None),
        ("POST", f"/api/v1/turns/{tid}/stop", None),
        ("POST", f"/api/v1/turns/{tid}/approvals/{aid}", {"decision": "allow"}),
        ("GET", f"/api/v1/tool-calls/{kid}", None),
    ):
        await d.refused(USER, method, path, body, 404, "not_found")
    if "admin_tool_call" in d.memo:
        need((await d.call(ADMIN, "GET", f"/api/v1/tool-calls/{kid}")).status_code == 200, "alice cannot read her own tool call")
    still = await d.ok(ADMIN, "GET", f"/api/v1/conversations/{cid}")
    need(still["conversation"]["title"] != "mine now", "bob's PATCH changed alice's conversation")
    for path in ("/api/v1/admin/settings", "/api/v1/admin/mcp/servers", "/api/v1/admin/audit", "/api/v1/admin/model-index"):
        await d.refused(USER, "GET", path, None, 403, "not_admin")


# (number, title, function, whether it also runs against real models with --live)
STEPS: list[tuple[int, str, Callable[[Demo], Awaitable[None]], bool]] = [
    (1, "health, the page and its files, the CSP header", step_01, True),
    (2, "no edge secret and a malformed user header are 401", step_02, True),
    (3, "single mode on coder: deltas, stored messages, history of the second turn", step_03, True),
    (4, "single mode with a tool through the real mcp-telemetry", step_04, False),
    (5, "trace tools: content for the admin (taint private), metadata only for bob", step_05, False),
    (6, "stop within 2 seconds, and the next turn completes", step_06, False),
    (7, "orchestrator on a frontier model: two delegates, two workers, cost above 0", step_07, False),
    (8, "cost: the key's budget, the per-turn ceiling, the daily cap", step_08, False),
    (9, "breaker: fallback notice, answering model coder, cost 0", step_09, False),
    (10, "frontier guard: traces_search withheld, a private conversation stays local", step_10, False),
    (11, "onboarding: disabled tools, opt-in, approval allow and deny, refusals, the secret", step_11, False),
    (12, "web: search and fetch, approval for an unknown URL and in a private conversation, off", step_12, False),
    (13, "the external connection without a token is unconfigured; all steps passed with it", step_13, False),
    (14, "mcp-telemetry stopped: the turn completes, down, then ok after its restart", step_14, False),
    (15, "bob sees none of alice's conversations, turns, approvals or tool calls", step_15, True),
]  # fmt: skip


async def run_steps(demo: Demo, report: Callable[[str], None] = lambda line: None) -> list[dict]:
    """Run the steps in order. Returns [{"n", "title", "status": "PASS"|"FAIL"|"SKIP", "detail"}]."""
    results: list[dict] = []
    for number, title, step, live_ok in STEPS:
        if demo.live and not live_ok:
            status, detail = "SKIP", "needs the fake model's directives"
        else:
            try:
                await step(demo)
                status, detail = "PASS", ""
            except Failed as exc:
                status, detail = "FAIL", str(exc)
            except (httpx.HTTPError, TimeoutError, KeyError, IndexError, ValueError, TypeError, StopIteration) as exc:
                status, detail = "FAIL", f"{type(exc).__name__}: {str(exc)[:200]}"
        demo.passed[number] = status == "PASS"
        results.append({"n": number, "title": title, "status": status, "detail": detail})
        report(f"{status}  {number:>2}. {title}" + (f": {detail}" if detail else ""))
    return results


async def _live(args: argparse.Namespace) -> int:
    secret = Path(args.edge_auth_file).read_text(encoding="utf-8").strip()
    async with httpx.AsyncClient(base_url=args.base, timeout=30.0, trust_env=False) as edge:
        demo = Demo(edge=edge, secret=secret, admin_group=args.admin_group, live=args.live)
        if args.model:
            demo.memo["live_model"] = args.model
        results = await run_steps(demo, print)
    return 1 if any(r["status"] == "FAIL" for r in results) else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the acceptance steps against a running harness.")
    parser.add_argument("--base", required=True, help="the app's URL, for example http://127.0.0.1:3500")
    parser.add_argument("--edge-auth-file", required=True, help="the file that holds the edge secret")
    parser.add_argument("--live", action="store_true", help="real models: skip the steps that need the fake model")
    parser.add_argument("--admin-group", default="harness-admins", help="the group sent for alice (ADMIN_GROUP)")
    parser.add_argument("--model", default="", help="with --live: the local model to talk to (default coder)")
    args = parser.parse_args()
    if not args.live:
        parser.error("without --live use check.py, which knows the demo's fakes")
    sys.exit(asyncio.run(_live(args)))


if __name__ == "__main__":
    main()
