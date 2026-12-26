"""The HTTP routes everyone in the group may use (section 7.1), and the helpers the admin routes share.

Every handler runs behind the guard of `main.py` (edge secret, identity, the checks on state-changing
requests). Ownership is checked before anything else an id could reveal: a foreign or unknown id is 404.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from .config import Config
from .contracts import (
    ERROR_CODES,
    FILE_ID_RE,
    ID_PREFIX,
    ID_RE,
    SWARM_PATTERNS,
    TEAM_NAME_RE,
    UPLOAD_EXTENSIONS,
    USER_TEAM_PREFIX,
    VERSION,
    HarnessError,
    limit,
)
from .hub import Hub, sse_frame
from .identity import DEV_COOKIE, Identity, same_secret
from .settings_schema import MODEL_ID_RE, Settings
from .store import DEFAULT_OPTIONS, Store
from .turns import NoFiles, NoMetrics, TurnManager

log = logging.getLogger("web_harness.api")

IDENTITY_KEY = "harness.identity"
MODES = ("single", "orchestrator")
TITLE_MAX_CHARS = 200
CLIENT_ID_MAX_CHARS = 64
OPTION_SERVERS_MAX = 32
SWARM_NAME_MAX_CHARS = 64  # a team name or a role in the swarm option of a turn (16.3)
SWARM_ROLES_MAX = 6
SWARM_TEAM_KEYS = ("team", "rounds", "items")
SWARM_COMPOSED_KEYS = ("pattern", "roles", "count", "rounds", "items")
TEAM_MEMBER_KEYS = ("name", "role", "count", "lens")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
LIST_DEFAULT, LIST_MAX = 50, 200
DELETE_STOP_ROUNDS = 3  # how often DELETE stops a turn that started under it before it answers 409
USER_TOUCH_S = 60.0
INTERNAL_MESSAGE = "something went wrong on the server"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json", ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".otf": "font/otf",
}  # fmt: skip
FONT_SUFFIXES = (".woff2", ".woff", ".ttf", ".otf")
STATIC_CACHE = "no-cache"
FONT_CACHE = "public, max-age=604800"


@dataclass
class Core:
    """Everything the handlers need. `app.state.core` holds it, which is also what tests reach into."""

    config: Config
    edge_secret: str
    store: Store
    settings: Settings
    hub: Hub
    turns: TurnManager
    engine: Any
    toolbox: Any
    clock: Callable[[], float]
    static_dir: Path
    dev: bool
    user_salt: str = ""
    seen: dict[str, tuple[float, str | None]] = field(default_factory=dict)
    # version 2 (16.3): the file store, the metrics registry and the journal. Until those modules exist the
    # core runs with a file store that resolves nothing, a registry that counts nothing and no journal.
    files: Any = field(default_factory=NoFiles)
    metrics: Any = field(default_factory=NoMetrics)
    journal: Any = None

    async def touch_user(self, ident: Identity) -> None:
        """Keep the users table current, at most once a minute per user."""
        now = self.clock()
        last = self.seen.get(ident.user_id)
        if last is not None and now - last[0] < USER_TOUCH_S and last[1] == ident.email:
            return
        self.seen[ident.user_id] = (now, ident.email)
        await self.store.a.upsert_user(ident.user_id, ident.email, ident.display, now)


# --- responses and errors ----------------------------------------------------------------------------
def json_response(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    return JSONResponse(body, status_code=status, headers=headers)


def error_response(code: str, message: str, status: int | None = None, headers: dict[str, str] | None = None) -> Response:
    status = status if status is not None else ERROR_CODES.get(code, 500)
    return json_response({"error": {"code": code, "message": message}}, status, headers)


def not_found() -> HarnessError:
    return HarnessError("not_found", "not found")


def bad_request(message: str) -> HarnessError:
    return HarnessError("bad_request", message)


def identity_of(request: Request) -> Identity:
    ident = request.scope.get(IDENTITY_KEY)
    if ident is None:
        raise HarnessError("no_identity", "the request names no user")
    return ident


def require_admin(request: Request) -> Identity:
    ident = identity_of(request)
    if not ident.is_admin:
        raise HarnessError("not_admin", "this needs the admin role")
    return ident


def handler(core: Core, fn: Callable[[Request], Awaitable[Response]], *, user: bool = True):
    """Wrap a route: HarnessError becomes its JSON error, anything else a fixed 500."""

    async def endpoint(request: Request) -> Response:
        try:
            if user:
                await core.touch_user(identity_of(request))
            return await fn(request)
        except HarnessError as exc:
            return error_response(exc.code, exc.message, exc.status)
        except Exception as exc:  # noqa: BLE001 - never a traceback or an upstream body to the client
            log.exception("unexpected %s on %s %s", type(exc).__name__, request.method, request.url.path)
            return error_response("internal", INTERNAL_MESSAGE)

    return endpoint


def path_id(request: Request, name: str, kind: str) -> str:
    value = request.path_params[name]
    if not ID_RE.fullmatch(value) or value[0] != ID_PREFIX[kind]:
        raise not_found()
    return value


async def read_body(request: Request, cap: int | None = None) -> dict:
    """The JSON object of a state-changing request, at most `cap` bytes (BODY_BYTES unless the route has
    a cap of its own: the upload route, 7.7). A Content-Length over the cap is refused before any byte is
    read, and the body is counted while it is read. An empty body is {}."""
    cap = int(limit("BODY_BYTES") if cap is None else cap)
    length = request.headers.get("content-length")
    if length is not None and (not (length.isascii() and length.isdigit()) or int(length) > cap):
        raise HarnessError("too_large", "the request body is too large")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > cap:
            raise HarnessError("too_large", "the request body is too large")
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise bad_request("the body is not valid JSON") from None
    if not isinstance(body, dict):
        raise bad_request("the body must be a JSON object")
    return body


def fields(body: dict, allowed: dict[str, type | tuple[type, ...]], required: tuple[str, ...] = ()) -> dict:
    """Refuse unknown and mistyped fields. `None` passes only where NoneType is listed."""
    for key, value in body.items():
        if key not in allowed:
            raise bad_request(f"unknown field {str(key)[:64]!r}")
        kinds = allowed[key]
        if isinstance(value, bool) and bool not in (kinds if isinstance(kinds, tuple) else (kinds,)):
            raise bad_request(f"field {key!r} has the wrong type")
        if not isinstance(value, kinds):
            raise bad_request(f"field {key!r} has the wrong type")
    for key in required:
        if key not in body:
            raise bad_request(f"field {key!r} is required")
    return body


def clean_title(value: str) -> str:
    title = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if not title or len(title) > TITLE_MAX_CHARS:
        raise bad_request(f"title must be 1 to {TITLE_MAX_CHARS} characters")
    return title


def clean_options(core: Core, value: Any) -> dict:
    if not isinstance(value, dict):
        raise bad_request("options must be an object")
    extra = set(value) - {"web", "servers"}
    if extra:
        raise bad_request("options has an unknown field")
    web = value.get("web", DEFAULT_OPTIONS["web"])
    servers = value.get("servers", [])
    if not isinstance(web, bool) or not isinstance(servers, list) or len(servers) > OPTION_SERVERS_MAX:
        raise bad_request("options: web is a boolean and servers a list of server slugs")
    out: list[str] = []
    for slug in servers:
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or not core.toolbox.known_server(slug):
            raise bad_request("options.servers names a server that is not available")
        if slug not in out:
            out.append(slug)
    return {"web": web, "servers": out}


def clean_mode(value: str) -> str:
    if value not in MODES:
        raise bad_request("mode must be single or orchestrator")
    return value


def clean_model(value: str) -> str:
    if not MODEL_ID_RE.match(value):
        raise bad_request("model is not a model id")
    return value


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_text(*values: Any) -> bool:
    """Every string among the values is Unicode text. A lone surrogate, as only a hand-made request can
    send it, is no character: it cannot be written to the database, so it is refused where the shape is
    checked, as it is in a turn's `text`."""
    for value in values:
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return False
    return True


def clean_swarm(value: Any) -> dict:
    """The shape check of a turn's `swarm` option (16.3): exactly one of the two forms of 7.1, with the
    types and sizes of its keys. What the values mean is the engine's to judge (`check_turn`)."""
    if not isinstance(value, dict):
        raise bad_request("swarm must be an object")
    if ("team" in value) == ("pattern" in value):
        raise bad_request("swarm names either a team or a pattern")
    allowed = SWARM_TEAM_KEYS if "team" in value else SWARM_COMPOSED_KEYS
    if set(value) - set(allowed):
        raise bad_request("swarm has an unknown field")
    out: dict[str, Any] = {}
    if "team" in value:
        team = value["team"]
        if not isinstance(team, str) or not 1 <= len(team) <= SWARM_NAME_MAX_CHARS or not is_text(team):
            raise bad_request(f"swarm.team must be 1 to {SWARM_NAME_MAX_CHARS} characters")
        out["team"] = team
    else:
        if not isinstance(value["pattern"], str) or value["pattern"] not in SWARM_PATTERNS:
            raise bad_request("swarm.pattern must be one of " + ", ".join(SWARM_PATTERNS))
        roles = value.get("roles")
        if (not isinstance(roles, list) or not 1 <= len(roles) <= SWARM_ROLES_MAX
                or any(not isinstance(r, str) or len(r) > SWARM_NAME_MAX_CHARS for r in roles)
                or not is_text(*roles)):  # fmt: skip
            raise bad_request(f"swarm.roles must be 1 to {SWARM_ROLES_MAX} task types")
        out["pattern"], out["roles"] = value["pattern"], list(roles)
    for key in ("count", "rounds"):
        if key in value:
            if not _whole(value[key]):
                raise bad_request(f"swarm.{key} must be a whole number")
            out[key] = value[key]
    if "items" in value:
        items = value["items"]
        if (not isinstance(items, list) or len(items) > limit("SWARM_MAP_ITEMS")
                or any(not isinstance(i, str) or len(i) > limit("SWARM_ITEM_CHARS") for i in items)
                or not is_text(*items)):  # fmt: skip
            raise bad_request(
                f"swarm.items must be at most {int(limit('SWARM_MAP_ITEMS'))} texts of at most "
                f"{int(limit('SWARM_ITEM_CHARS'))} characters"
            )
        out["items"] = list(items)
    return out


def clean_attachments(value: Any) -> list[str]:
    """The file ids a turn names (7.1). More than FILES_PER_TURN is 409; whether each is a live file of the
    conversation is the file store's to say, under the start lock."""
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise bad_request("attachments must be a list of file ids")
    ids = list(dict.fromkeys(value))
    if len(ids) > limit("FILES_PER_TURN"):
        raise HarnessError("too_many_files", f"a turn may name at most {int(limit('FILES_PER_TURN'))} files")
    if any(not FILE_ID_RE.fullmatch(v) for v in ids):
        raise not_found()
    return ids


def _bad_team(message: str) -> HarnessError:
    return HarnessError("bad_team", message)


def clean_team(body: dict) -> tuple[str, dict]:
    """(description, spec) of a PUT /teams body: the types and sizes only. Whether the definition is a
    team (the pattern, the roles, the counts, the handoff rule) is the engine's validator's to say."""
    description = " ".join("".join(c if c.isprintable() else " " for c in body.get("description", "")).split())
    if len(description) > limit("TEAM_DESCRIPTION_CHARS"):
        raise _bad_team(f"description may be at most {int(limit('TEAM_DESCRIPTION_CHARS'))} characters")
    members_max = int(limit("SWARM_MEMBERS_MAX"))
    members: list[dict] = []
    if not 1 <= len(body["members"]) <= members_max:
        raise _bad_team(f"a team has 1 to {members_max} members")
    for member in body["members"]:
        if not isinstance(member, dict) or set(member) - set(TEAM_MEMBER_KEYS):
            raise _bad_team("a member is an object with name, role, count and lens")
        name, role, count, lens = member.get("name"), member.get("role"), member.get("count", 1), member.get("lens", [])
        if (not isinstance(name, str) or not isinstance(role, str) or max(len(name), len(role)) > SWARM_NAME_MAX_CHARS
                or not is_text(name, role)):  # fmt: skip
            raise _bad_team("a member needs a name and a role")
        if not _whole(count):
            raise _bad_team("a member's count must be a whole number")
        if (not isinstance(lens, list) or len(lens) > members_max
                or any(not isinstance(v, str) or len(v) > limit("TEAM_LENS_CHARS") for v in lens)
                or not is_text(*lens)):  # fmt: skip
            raise _bad_team(f"a member's lens is a list of texts of at most {int(limit('TEAM_LENS_CHARS'))} characters")
        members.append({"name": name, "role": role, "count": count, "lens": list(lens)})
    if (len(body["pattern"]) > SWARM_NAME_MAX_CHARS or len(body.get("quorum") or "") > SWARM_NAME_MAX_CHARS
            or not is_text(body["pattern"], body.get("quorum"))):  # fmt: skip
        raise _bad_team("pattern or quorum is not a known name")
    spec = {"pattern": body["pattern"], "members": members, "rounds": body.get("rounds"), "quorum": body.get("quorum")}
    return description, spec


def invalid_team_entry(spec: dict) -> dict:
    """The catalogue entry of a user's team that the validator no longer accepts (7.3): listed, not usable."""
    return {
        "name": spec["name"], "origin": "user", "description": spec.get("description", ""),
        "pattern": spec.get("pattern"), "rounds": spec.get("rounds") or 1, "runs_max": None, "runs_at_once": 0,
        "members": [{"name": m.get("name"), "role": m.get("role"), "count": m.get("count"),
                     "lens": list(m.get("lens") or []), "model": None} for m in spec.get("members") or []],
        "quorum": (spec.get("quorum") or "majority") if spec.get("pattern") == "panel" else None,
        "takes_rounds": spec.get("pattern") == "refine", "needs_items": spec.get("pattern") == "map",
        "local_root_only": False, "available": False, "reason": "invalid",
    }  # fmt: skip


def query_int(request: Request, name: str, default: int, lo: int, hi: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 12:
        raise bad_request(f"{name} must be a whole number")
    return max(lo, min(hi, int(raw)))


# --- routes ------------------------------------------------------------------------------------------
def routes(core: Core) -> list[Route]:
    store, turns, hub = core.store, core.turns, core.hub

    async def owned_conversation(request: Request) -> tuple[Identity, dict]:
        ident = identity_of(request)
        cid = path_id(request, "cid", "conversation")
        conversation = await store.a.get_conversation(ident.user_id, cid)
        if conversation is None:
            raise not_found()
        return ident, conversation

    async def owned_turn(request: Request) -> tuple[Identity, dict]:
        ident = identity_of(request)
        tid = path_id(request, "tid", "turn")
        turn = await store.a.get_turn(ident.user_id, tid)
        if turn is None:
            raise not_found()
        return ident, turn

    async def check_with_engine(ident: Identity, conversation: dict) -> None:
        """POST and PATCH of a conversation: let the engine refuse the model for the mode and the taint."""
        cid = conversation.get("id")
        history = await store.a.history(cid) if cid else []
        spent = await turns.spent_today(ident.user_id)
        core.engine.check_turn(
            turns.build_request(ident, conversation, turn_id=None, text="", history=history, spent=spent)
        )

    # --- pages ---------------------------------------------------------------------------------------
    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    def static_file(relative: str) -> Response:
        parts = relative.split("/")
        if not relative or any(p in ("", ".", "..") or p.startswith(".") or "\\" in p or "\x00" in p for p in parts):
            raise not_found()
        root = core.static_dir.resolve()
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise not_found()
        suffix = path.suffix.lower()
        headers = {"Cache-Control": FONT_CACHE if suffix in FONT_SUFFIXES else STATIC_CACHE}
        return Response(path.read_bytes(), media_type=CONTENT_TYPES.get(suffix, "application/octet-stream"), headers=headers)

    async def index(request: Request) -> Response:
        return static_file("index.html")

    async def static(request: Request) -> Response:
        return static_file(request.path_params["path"])

    async def dev_login(request: Request) -> Response:
        if not same_secret(request.query_params.get("token"), core.edge_secret):
            raise HarnessError("no_edge_auth", "not authorised")
        return Response(status_code=303, headers={
            "Location": "/",
            "Set-Cookie": f"{DEV_COOKIE}={core.edge_secret}; HttpOnly; SameSite=Strict; Path=/",
        })  # fmt: skip

    # --- me and the catalogue ------------------------------------------------------------------------
    async def me(request: Request) -> Response:
        ident = identity_of(request)
        return json_response({
            "user": {"id": ident.user_id, "display": ident.display, "email": ident.email, "is_admin": ident.is_admin},
            "version": VERSION, "dev": core.dev,
        })  # fmt: skip

    async def catalogue(request: Request) -> Response:
        ident = identity_of(request)
        engine_part = await core.engine.catalogue()
        files_present = not isinstance(core.files, NoFiles)  # no file store: nothing can be uploaded or written
        servers = []
        for server in await core.toolbox.status():
            if not ident.is_admin:
                if server.get("kind") == "onboarded" and server.get("state") == "disabled":
                    continue
                server = {
                    "slug": server.get("slug"), "name": server.get("name"), "kind": server.get("kind"),
                    "state": server.get("state"), "tools": server.get("tools"), "detail": None,
                }  # fmt: skip
            servers.append(server)
        settings = core.settings
        # the index teams are the engine's; the user's own follow, each described by the engine's validator
        swarms = list(engine_part.get("swarms") or [])
        for spec, entry in await turns.user_teams(ident.user_id):
            swarms.append(entry if entry is not None else invalid_team_entry(spec))
        return json_response({
            "models": engine_part.get("models", []),
            "orchestrator": engine_part.get("orchestrator"),
            "tasks": engine_part.get("tasks", []),
            "swarms": swarms,
            "files": {
                "enabled": bool(settings.get("files.enabled")) and files_present, "upload_chars": int(limit("UPLOAD_CHARS")),
                "upload_bytes": int(limit("UPLOAD_BYTES")), "per_turn": int(limit("FILES_PER_TURN")),
                "per_conversation": int(limit("FILES_PER_CONVERSATION")), "extensions": list(UPLOAD_EXTENSIONS),
                "default_class": settings.get("uploads.default_class"),
            },
            "defaults": {"mode": settings.get("defaults.mode"), "model": settings.get("defaults.model")},
            "tools": {"web": core.toolbox.web_status(), "servers": servers},
            "budget": engine_part.get("budget"),
            "limits": {
                "turn_cost_usd": settings.get("limits.turn_cost_usd"),
                "user_daily_cost_usd": settings.get("limits.user_daily_cost_usd"),
                "user_spent_today_usd": round(await turns.spent_today(ident.user_id), 6),
                "steps": settings.get("limits.steps"),
                "turn_wall_s": limit("LIMIT_TURN_WALL_S"),
                "worker_steps": settings.get("limits.worker_steps"),
                "delegations": settings.get("limits.delegations"),
                "workers_parallel": settings.get("limits.workers_parallel"),
                "swarm_rounds": settings.get("limits.swarm_rounds"),
                "team_goal_chars": int(limit("DELEGATE_GOAL_CHARS")),
                "teams_per_user": int(limit("TEAMS_PER_USER")),
            },
        })  # fmt: skip

    # --- conversations -------------------------------------------------------------------------------
    async def list_conversations(request: Request) -> Response:
        ident = identity_of(request)
        count = query_int(request, "limit", LIST_DEFAULT, 1, LIST_MAX)
        before: float | None = None
        raw = request.query_params.get("before")
        if raw:
            try:
                before = float(raw)
            except ValueError:
                raise bad_request("before must be a time") from None
            if before != before:
                raise bad_request("before must be a time")
        rows, more = await store.a.list_conversations(ident.user_id, count, before)
        running = turns.running_conversations()
        for row in rows:
            row["running"] = row["id"] in running
        return json_response({"conversations": rows, "more": more})

    async def create_conversation(request: Request) -> Response:
        ident = identity_of(request)
        body = fields(await read_body(request), {"mode": str, "model": str, "title": str, "options": dict},
                      required=("mode", "model"))  # fmt: skip
        draft = {
            "id": None, "mode": clean_mode(body["mode"]), "model": clean_model(body["model"]), "taint": [],
            "options": clean_options(core, body.get("options", {})),
        }  # fmt: skip
        title = clean_title(body["title"]) if "title" in body else None
        await check_with_engine(ident, draft)
        conversation = await store.a.create_conversation(
            ident.user_id, mode=draft["mode"], model=draft["model"], title=title, options=draft["options"],
            now=core.clock(),
        )  # fmt: skip
        return json_response(conversation, 201)

    async def get_conversation(request: Request) -> Response:
        ident, conversation = await owned_conversation(request)
        active = turns.active_turn(conversation["id"])
        stored = await store.a.conversation_turns(ident.user_id, conversation["id"], active)
        # what each turn was sent with, as stored (turn_files.info), with the file's state of this moment
        attached = await core.files.turn_attachments(ident.user_id, conversation["id"])
        for turn in stored:
            if turn["user"] is not None:
                turn["user"]["attachments"] = list(attached.get(turn["id"]) or [])
        return json_response({"conversation": conversation, "turns": stored, "active_turn": active})

    async def patch_conversation(request: Request) -> Response:
        ident, conversation = await owned_conversation(request)
        body = fields(await read_body(request), {"title": str, "mode": str, "model": str, "options": dict})
        if not body:
            raise bad_request("nothing to change")
        changes: dict[str, Any] = {}
        if "title" in body:
            changes["title"] = clean_title(body["title"])
        if "mode" in body:
            changes["mode"] = clean_mode(body["mode"])
        if "model" in body:
            changes["model"] = clean_model(body["model"])
        if "options" in body:
            changes["options"] = clean_options(core, body["options"])
        cid = conversation["id"]
        if not set(changes) - {"title"}:
            updated = await store.a.update_conversation(ident.user_id, cid, changes, core.clock())
        else:
            # What a turn starts from changes: checked against the conversation as it is now (the row above
            # was read before the body, and a turn may have ended since and left a taint), and written
            # before a turn can start.
            async with turns.start_lock:
                conversation = await store.a.get_conversation(ident.user_id, cid)
                if conversation is None:
                    raise not_found()
                if turns.active_turn(cid) is not None:
                    raise HarnessError("turn_running", "the conversation has a running turn")
                if "mode" in changes or "model" in changes:
                    await check_with_engine(ident, {**conversation, **changes})
                updated = await store.a.update_conversation(ident.user_id, cid, changes, core.clock())
        if updated is None:
            raise not_found()
        return json_response(updated)

    async def delete_conversation(request: Request) -> Response:
        ident, conversation = await owned_conversation(request)
        cid = conversation["id"]
        # A turn is stopped outside the start lock (it may take the grace period, and other users' turns
        # start meanwhile) and the row is deleted inside it: a turn that was starting when the delete
        # arrived has its row and is running by the time the lock is free, so it is found and stopped, and
        # a start that comes later finds no conversation. No turn runs in a deleted conversation (6.2).
        for _ in range(DELETE_STOP_ROUNDS):
            active = turns.active_turn(cid)
            if active is not None:
                await turns.stop_and_wait(active)
            async with turns.start_lock:
                if turns.active_turn(cid) is None:
                    await store.a.delete_conversation(ident.user_id, cid, core.clock())
                    return Response(status_code=204)
        raise HarnessError("turn_running", "the conversation's turn did not stop; try again")

    # --- turns ---------------------------------------------------------------------------------------
    async def create_turn(request: Request) -> Response:
        ident, conversation = await owned_conversation(request)
        body = fields(await read_body(request),
                      {"text": str, "client_id": str, "attachments": list, "swarm": dict},
                      required=("text", "client_id"))  # fmt: skip
        text, client_id = body["text"], body["client_id"]
        attachments = clean_attachments(body["attachments"]) if "attachments" in body else []
        swarm = clean_swarm(body["swarm"]) if "swarm" in body else None
        if not 1 <= len(client_id) <= CLIENT_ID_MAX_CHARS or not client_id.isprintable():
            raise bad_request(f"client_id must be 1 to {CLIENT_ID_MAX_CHARS} characters")
        if not text:
            raise bad_request("text is empty")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            raise bad_request("text is not valid Unicode") from None
        if len(text) > limit("USER_TEXT_CHARS") or size > limit("USER_TEXT_BYTES"):
            raise HarnessError("too_large", "the message is too long")
        # by id: the manager reads the conversation again when the turn starts (the row above is from
        # before the body was read)
        turn_id = await turns.start(ident, conversation["id"], text, client_id, attachments=attachments, swarm=swarm)
        return json_response({"turn_id": turn_id, "events": f"/api/v1/turns/{turn_id}/events"}, 202)

    async def get_turn(request: Request) -> Response:
        _ident, turn = await owned_turn(request)
        return json_response(turn)

    async def turn_events(request: Request) -> Response:
        _ident, turn = await owned_turn(request)
        after = query_int(request, "after", 0, 0, 10**9)
        last = request.headers.get("last-event-id")
        if last is not None:
            if not (last.isascii() and last.isdigit()) or len(last) > 12:
                raise bad_request("Last-Event-ID must be a whole number")
            after = max(after, int(last))
        state = hub.get(turn["id"])
        if state is None:
            raise HarnessError("events_gone", "the events of this turn are no longer held; reload the conversation")

        async def stream():
            async for event in hub.subscribe(state, after):
                yield sse_frame(event)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})  # fmt: skip

    async def stop_turn(request: Request) -> Response:
        _ident, turn = await owned_turn(request)
        fields(await read_body(request), {})
        stopping = turns.stop(turn["id"])
        return json_response({"turn_id": turn["id"], "stopping": stopping}, 202)

    async def answer_approval(request: Request) -> Response:
        ident, turn = await owned_turn(request)
        approval_id = path_id(request, "aid", "approval")
        body = fields(await read_body(request), {"decision": str}, required=("decision",))
        if body["decision"] not in ("allow", "deny"):
            raise bad_request("decision must be allow or deny")
        turns.answer(turn["id"], approval_id, body["decision"], ident.user_id)
        return json_response({"approval_id": approval_id, "decision": body["decision"]})

    async def get_tool_call(request: Request) -> Response:
        ident = identity_of(request)
        item = await store.a.get_tool_call(ident.user_id, path_id(request, "kid", "tool_call"))
        if item is None:
            raise not_found()
        return json_response(item)

    # --- teams: a user's own (7.1, 9.11) ---------------------------------------------------------------
    def team_name(request: Request) -> str | None:
        name = request.path_params["name"]
        return name if TEAM_NAME_RE.match(name) else None

    async def list_teams(request: Request) -> Response:
        ident = identity_of(request)
        return json_response({"teams": await store.a.list_teams(ident.user_id)})

    async def put_team(request: Request) -> Response:
        ident = identity_of(request)
        name = team_name(request)
        body = fields(await read_body(request),
                      {"description": str, "pattern": str, "members": list, "rounds": int, "quorum": str},
                      required=("pattern", "members"))  # fmt: skip
        if name is None:
            raise bad_request("a team name is a lower-case letter followed by up to 23 letters, digits or dashes")
        description, spec = clean_team(body)
        describe = getattr(core.engine, "describe_team", None)
        if describe is None:
            raise _bad_team("this engine runs no teams")
        wire = {"name": USER_TEAM_PREFIX + name, "description": description, "pattern": spec["pattern"],
                "members": [dict(m) for m in spec["members"]]}  # fmt: skip
        wire.update({key: spec[key] for key in ("rounds", "quorum") if spec[key] is not None})
        describe(wire)  # HarnessError bad_team: the first problem, in words
        team = await store.a.put_team(ident.user_id, name, description=description, spec=spec,
                                      cap=int(limit("TEAMS_PER_USER")), now=core.clock())  # fmt: skip
        await store.a.audit(ident.user_id, "team.put", {"name": name, "pattern": spec["pattern"]}, core.clock())
        return json_response(team)

    async def delete_team(request: Request) -> Response:
        ident = identity_of(request)
        name = team_name(request)
        team = await store.a.delete_team(ident.user_id, name) if name is not None else None
        if team is None:
            raise not_found()
        await store.a.audit(ident.user_id, "team.delete", {"name": name, "pattern": team["pattern"]}, core.clock())
        return Response(status_code=204)

    def route(path: str, fn, methods: list[str], *, user: bool = True) -> Route:
        return Route(path, handler(core, fn, user=user), methods=methods)

    out = [
        Route("/healthz", healthz, methods=["GET"]),
        route("/", index, ["GET"], user=False),
        route("/static/{path:path}", static, ["GET"], user=False),
        route("/api/v1/me", me, ["GET"]),
        route("/api/v1/catalogue", catalogue, ["GET"]),
        route("/api/v1/conversations", list_conversations, ["GET"]),
        route("/api/v1/conversations", create_conversation, ["POST"]),
        route("/api/v1/conversations/{cid}", get_conversation, ["GET"]),
        route("/api/v1/conversations/{cid}", patch_conversation, ["PATCH"]),
        route("/api/v1/conversations/{cid}", delete_conversation, ["DELETE"]),
        route("/api/v1/conversations/{cid}/turns", create_turn, ["POST"]),
        route("/api/v1/turns/{tid}", get_turn, ["GET"]),
        route("/api/v1/turns/{tid}/events", turn_events, ["GET"]),
        route("/api/v1/turns/{tid}/stop", stop_turn, ["POST"]),
        route("/api/v1/turns/{tid}/approvals/{aid}", answer_approval, ["POST"]),
        route("/api/v1/tool-calls/{kid}", get_tool_call, ["GET"]),
        route("/api/v1/teams", list_teams, ["GET"]),
        route("/api/v1/teams/{name}", put_team, ["PUT"]),
        route("/api/v1/teams/{name}", delete_team, ["DELETE"]),
    ]
    if core.dev:
        out.append(route("/dev/login", dev_login, ["GET"], user=False))
    # The routes of the file store (7.7) and of the instrumentation (7.8) belong to modules that are built
    # after this one: each is imported here, where it is needed, and is simply absent until it exists.
    for module in ("api_files", "api_observe"):
        part = optional_module(module)
        if part is not None:
            out.extend(part.routes(core))
    return out


def optional_module(name: str):
    """A sibling module of a later wave (16.2), or None while it does not exist. A module that exists and
    fails to import is an error like any other."""
    full = f"{__package__}.{name}"
    try:
        return importlib.import_module(full)
    except ModuleNotFoundError as exc:
        if exc.name != full:
            raise
        return None
