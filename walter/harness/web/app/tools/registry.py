"""The MCP servers the harness knows: built-in, external first-party and onboarded (ARCHITECTURE.md 11.3, 11.4).

Onboarded servers and their approved tool definitions live in `state/tools/registry.json` (0600, no secrets);
their auth header values in `secrets_dir/mcp-<slug>.header` (0600), which no method here returns.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Callable

import httpx

from ..contracts import EXTERNAL, HarnessError, ToolAdminError, limit, worst_class
from . import builtin as builtin_mod
from . import netguard
from .mcp_client import McpCallError, McpClient, McpTimeout, McpUnavailable
from .schema import (DESCRIPTION_ADMIN_MAX, RESERVED_TOOL_NAMES, definition_hash, exposed_names, has_invisible,
                     unique_exposed)  # fmt: skip
from .websearch import write_private

log = logging.getLogger("web_harness.tools")

RETRY_S = 30.0  # a server that failed is tried again at most this often
STATUS_RECHECK_S = 30.0  # the status views re-check a server whose last check is older
SERVERS_MAX = 20
NAME_MAX = 80
SLUG_MAX = 24
HEADER_VALUE_MAX = 4096
_HEADER_NAMES = ("authorization", "x-api-key")
_HEADER_RE = re.compile(r"^X-[A-Za-z0-9-]{1,40}-(Key|Token)\Z", re.IGNORECASE)
_HEADER_VALUE_RE = re.compile(r"^[\x20-\x7e]{1,4096}\Z")
_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,22}[a-z0-9])?\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
POLICIES = ("auto", "ask")
ONBOARDED = "onboarded"
BUILTIN = "builtin"
EXTERNAL_SERVER = "external"  # a first-party connection of the deployment (12.4)
PROBE_FAILED = "the server did not answer as an MCP server"


def check_header(auth) -> tuple[str, str] | None:
    """Validate `{"header", "value"}` of an onboarding request. None means no authentication."""
    if auth is None:
        return None
    if not isinstance(auth, dict) or set(auth) != {"header", "value"}:
        raise ToolAdminError("bad_header", "auth must be null or an object with header and value")
    name, value = auth["header"], auth["value"]
    if not isinstance(name, str) or not (name.lower() in _HEADER_NAMES or _HEADER_RE.match(name)):
        raise ToolAdminError("bad_header", "the header name must be Authorization, X-API-Key or X-<name>-Key / "
                                           "X-<name>-Token")  # fmt: skip
    if not isinstance(value, str) or not _HEADER_VALUE_RE.match(value) or value != value.strip():
        raise ToolAdminError("bad_header", "the header value must be 1 to 4,096 printable ASCII characters "
                                           "without spaces at its ends")  # fmt: skip
    return name, value


def _probe_failed(detail: str | None) -> str:
    """What a refused onboarding says: that the probe failed, and the client's reason when it adds one."""
    if not detail or detail == PROBE_FAILED:
        return PROBE_FAILED
    return f"{PROBE_FAILED}: {detail}"


def derive_slug(name: str, taken) -> str:
    """`[a-z0-9-]`, at most 24 characters, unique, and never a reserved name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:SLUG_MAX].strip("-") or "server"
    if slug in builtin_mod.RESERVED_SLUGS or slug.startswith(builtin_mod.EXTERNAL_PREFIX):
        slug = f"mcp-{slug}"[:SLUG_MAX].strip("-")
    base, n = slug, 1
    while slug in taken:
        n += 1
        suffix = f"-{n}"
        slug = base[: SLUG_MAX - len(suffix)].strip("-") + suffix
    return slug


class _Server:
    def __init__(self, *, slug: str, name: str, kind: str, url: str, enabled: bool = True):
        self.slug, self.name, self.kind, self.url, self.enabled = slug, name, kind, url, enabled
        self.token = ""  # built-in and external: the bearer token ("" = unconfigured)
        self.auth_header: str | None = None  # onboarded: the header's name; its value is in the secret file
        self.tools: list[dict] = []  # onboarded: the persisted snapshot; others: what the server lists now
        self.created = 0.0
        self.probe_state: str | None = None  # "ok" | "down" | "auth_failed"; None: not tried yet
        self.detail: str | None = None
        self.last_checked: float | None = None
        self.cache_expires = 0.0
        self.client: McpClient | None = None
        self.lock = asyncio.Lock()


class Registry:
    def __init__(self, *, state_dir: Path, secrets_dir: Path, builtin: list[dict],
                 egress_private_allow: frozenset[str], audit: Callable[[str, str, dict], None],
                 http: httpx.AsyncClient, local_http: httpx.AsyncClient | None = None,
                 resolver: netguard.Resolver | None = None,
                 clock: Callable[[], float] = time.time, call_timeout_s: float | None = None):  # fmt: skip
        """`http` is a `netguard.pinned_client`, for every server that goes through the egress guard;
        `local_http` (default: the same client) is for the built-in servers, which are not pinned."""
        self._path = Path(state_dir) / "tools" / "registry.json"
        self._secrets_dir = Path(secrets_dir)
        self._allow_private = frozenset(a.lower() for a in egress_private_allow)
        self._audit, self._http, self._resolver, self._clock = audit, http, resolver, clock
        self._local_http = local_http if local_http is not None else http
        self._call_timeout_s = float(call_timeout_s if call_timeout_s is not None else limit("TOOL_TIMEOUT_S"))
        self._fixed: list[_Server] = []
        self._onboarded: dict[str, _Server] = {}
        stored = self._read()
        disabled = set(stored.get("disabled") or ())
        for item in builtin:
            server = _Server(slug=item["slug"], name=item.get("name") or item["slug"], kind=item["kind"],
                             url=item["url"], enabled=item["slug"] not in disabled)  # fmt: skip
            server.token = item.get("token") or ""
            self._attach(server)
            self._fixed.append(server)
        for item in stored.get("servers") or ():
            try:
                server = self._from_stored(item)
            except (KeyError, TypeError, ValueError):
                log.warning("registry: an entry of registry.json is not usable and was skipped")
                continue
            if server.slug not in self._onboarded and not self._is_fixed(server.slug):
                self._attach(server)
                self._onboarded[server.slug] = server

    # ---- persistence --------------------------------------------------------------------------------
    def _read(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.error("registry: registry.json cannot be read; starting without onboarded servers")
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _from_stored(item: dict) -> _Server:
        slug = item["slug"]
        if not isinstance(slug, str) or not _SLUG_RE.match(slug):
            raise ValueError("slug")
        server = _Server(slug=slug, name=str(item["name"]), kind=ONBOARDED, url=str(item["url"]),
                         enabled=bool(item.get("enabled", True)))  # fmt: skip
        header = item.get("auth_header")
        server.auth_header = header if isinstance(header, str) else None
        server.created = float(item.get("created") or 0.0)
        for tool in item.get("tools") or ():
            if tool.get("policy") not in POLICIES or tool.get("status") not in ("ok", "changed", "missing"):
                raise ValueError("tool")
            if str(tool["exposed_as"]) in RESERVED_TOOL_NAMES:  # only the harness and the engine own these (11.1)
                raise ValueError("reserved tool name")
            server.tools.append({
                "name": str(tool["name"]), "exposed_as": str(tool["exposed_as"]),
                "description": str(tool["description"]), "input_schema": dict(tool["input_schema"]),
                "hash": str(tool["hash"]), "enabled": tool["enabled"] is True, "policy": tool["policy"],
                "status": tool["status"], "read_only_hint": tool.get("read_only_hint"),
                "previous": tool.get("previous"), "previous_hash": tool.get("previous_hash")})  # fmt: skip
        return server

    def _save(self) -> None:
        data = {
            "version": 1,
            "disabled": sorted(s.slug for s in self._fixed if not s.enabled),
            "servers": [{"slug": s.slug, "name": s.name, "url": s.url, "auth_header": s.auth_header,
                         "enabled": s.enabled, "created": s.created, "tools": s.tools}
                        for s in sorted(self._onboarded.values(), key=lambda s: s.slug)],
        }  # fmt: skip
        write_private(self._path, json.dumps(data, indent=1, sort_keys=True) + "\n")

    # ---- secrets ------------------------------------------------------------------------------------
    def _secret_path(self, slug: str) -> Path:
        return self._secrets_dir / f"mcp-{slug}.header"

    def _read_secret(self, slug: str) -> str:
        try:
            return self._secret_path(slug).read_text(encoding="utf-8").strip("\r\n")
        except (OSError, ValueError):
            return ""

    def _attach(self, server: _Server) -> None:
        """Give the server its client. Credentials are read for every request, never copied into it."""
        if server.kind == ONBOARDED:
            def auth(server=server):
                value = self._read_secret(server.slug) if server.auth_header else ""
                return (server.auth_header, value) if value else None
        else:
            def auth(server=server):
                return ("Authorization", f"Bearer {server.token}") if server.token else None
        guard = None
        if server.kind != BUILTIN:  # built-in servers are configured by the deployment (11.6)
            async def guard(url: str) -> dict:
                return await netguard.vet(url, allow_private=self._allow_private, resolver=self._resolver)
        server.client = McpClient(server.url, http=self._http if guard is not None else self._local_http,
                                  auth=auth, vet=guard,
                                  call_timeout_s=self._call_timeout_s)  # fmt: skip

    # ---- lookup -------------------------------------------------------------------------------------
    def _is_fixed(self, slug: str) -> bool:
        return any(s.slug == slug for s in self._fixed)

    def fixed(self) -> list[_Server]:
        return list(self._fixed)

    def onboarded(self) -> list[_Server]:
        return sorted(self._onboarded.values(), key=lambda s: s.slug)

    def get(self, slug: str) -> _Server | None:
        if isinstance(slug, str) and slug in self._onboarded:
            return self._onboarded[slug]
        return next((s for s in self._fixed if s.slug == slug), None)

    def _require(self, slug: str) -> _Server:
        server = self.get(slug)
        if server is None:
            raise ToolAdminError("not_found", "no such server")
        return server

    def known_server(self, slug: str) -> bool:
        server = self._onboarded.get(slug) if isinstance(slug, str) else None
        return bool(server and server.enabled)

    # ---- state --------------------------------------------------------------------------------------
    def _precheck(self, server: _Server) -> tuple[str, str | None] | None:
        """A state that needs no request: disabled, or its credentials are not there."""
        if not server.enabled:
            return "disabled", None
        if server.kind != ONBOARDED:
            if not server.token:
                return "unconfigured", "no token is installed for this connection"
        elif server.auth_header and not self._read_secret(server.slug):
            return "unconfigured", "the stored secret is gone; enter it again"
        return None

    def state(self, server: _Server) -> tuple[str, str | None]:
        return self._precheck(server) or (server.probe_state or "down", server.detail)

    def _failed(self, server: _Server, state: str, detail: str) -> None:
        server.probe_state, server.detail = state, detail
        server.last_checked = self._clock()
        server.cache_expires = 0.0
        server.client.reset()  # the era is probed again after a failure
        if server.kind != ONBOARDED:
            server.tools = []
        log.info("mcp server=%s state=%s", server.slug, state)

    async def ensure(self, server: _Server, *, max_age: float | None = None, force: bool = False) -> str:
        """Bring the server's state and tool list up to date, within the cache and retry bounds."""
        pre = self._precheck(server)
        if pre:
            return pre[0]
        async with server.lock:
            now = self._clock()
            age = None if server.last_checked is None else now - server.last_checked
            if not force and age is not None and age >= 0:
                if server.probe_state == "ok" and now < server.cache_expires and (max_age is None or age < max_age):
                    return "ok"
                if server.probe_state in ("down", "auth_failed") and age < RETRY_S:
                    return server.probe_state
            try:
                tools, ttl_s = await server.client.list_tools()
            except McpUnavailable as exc:
                self._failed(server, exc.state, exc.detail)
            except McpCallError as exc:
                self._failed(server, "down", exc.message)
            except HarnessError as exc:  # the egress guard refused the URL (the DNS answer changed, say)
                self._failed(server, "down", exc.message)
            except (httpx.HTTPError, OSError, ValueError):
                self._failed(server, "down", "the server could not be reached")
            else:
                was = server.probe_state
                server.probe_state, server.detail = "ok", None
                server.last_checked = self._clock()
                server.cache_expires = server.last_checked + ttl_s
                if server.kind == ONBOARDED:
                    if self._reconcile(server, tools):
                        self._save()
                else:
                    server.tools = tools
                if was != "ok":
                    log.info("mcp server=%s state=ok era=%s tools=%d", server.slug, server.client.era, len(tools))
            return server.probe_state

    async def ensure_all(self, *, max_age: float | None = None) -> None:
        servers = self._fixed + list(self._onboarded.values())
        await asyncio.gather(*(self.ensure(s, max_age=max_age) for s in servers))

    # ---- the snapshot of an onboarded server ------------------------------------------------------------
    def _reconcile(self, server: _Server, listed: list[dict]) -> bool:
        """Compare what the server lists now with the snapshot. Returns whether the snapshot changed.

        A tool whose definition differs from the stored one is disabled and marked `changed`, with the
        approved definition kept as `previous`; a tool that is gone is `missing`; a new one arrives disabled.
        """
        by_name = {t["name"]: t for t in server.tools}
        taken = {t["exposed_as"] for t in server.tools}
        seen: set[str] = set()
        dirty = False
        for tool in listed:
            name = tool["name"]
            description = tool["description"][:DESCRIPTION_ADMIN_MAX]
            schema = tool["input_schema"]
            digest = definition_hash(name, description, schema)
            hint = tool["annotations"].get("readOnlyHint")
            hint = hint if isinstance(hint, bool) else None
            seen.add(name)
            record = by_name.get(name)
            if record is None:
                exposed = unique_exposed(server.slug, name, taken)
                taken.add(exposed)
                server.tools.append({"name": name, "exposed_as": exposed, "description": description,
                                     "input_schema": schema, "hash": digest, "enabled": False, "policy": "ask",
                                     "status": "ok", "read_only_hint": hint, "previous": None,
                                     "previous_hash": None})  # fmt: skip
                dirty = True
                continue
            if record["read_only_hint"] != hint:
                record["read_only_hint"], dirty = hint, True
            if record["hash"] == digest:
                if record["status"] == "missing":
                    record["status"], dirty = ("changed" if record["previous"] else "ok"), True
                continue
            if record["previous"] is not None and record["previous_hash"] == digest:
                # back to the definition that was approved: nothing to review, but it stays switched off
                record.update(description=description, input_schema=schema, hash=digest, status="ok",
                              previous=None, previous_hash=None)  # fmt: skip
                dirty = True
                continue
            if record["previous"] is None:
                record["previous"] = {"description": record["description"], "input_schema": record["input_schema"]}
                record["previous_hash"] = record["hash"]
            record.update(description=description, input_schema=schema, hash=digest, enabled=False, status="changed")
            dirty = True
            self._audit("system", "mcp.tool.changed", {"slug": server.slug, "tool": name})
        kept = []
        for record in server.tools:
            if record["name"] in seen:
                kept.append(record)
            elif record["enabled"] or record["previous"] is not None:
                if record["status"] != "missing":
                    record["status"], dirty = "missing", True
                    self._audit("system", "mcp.tool.missing", {"slug": server.slug, "tool": record["name"]})
                kept.append(record)
            else:
                dirty = True  # never approved and gone: nothing to keep
        server.tools = kept
        return dirty

    # ---- views --------------------------------------------------------------------------------------
    def tool_entries(self, server: _Server) -> list[dict]:
        """The tools of a server that may be offered: {"tool", "exposed", "description", "input_schema",
        "policy", "data_class"}. For an onboarded server: enabled tools with an approved definition."""
        if server.kind == ONBOARDED:
            entries = [{"tool": t["name"], "exposed": t["exposed_as"], "description": t["description"],
                        "input_schema": t["input_schema"], "policy": t["policy"], "data_class": EXTERNAL}
                       for t in server.tools if t["enabled"] and t["status"] == "ok"]  # fmt: skip
        else:
            names = exposed_names(server.slug, [t["name"] for t in server.tools])
            entries = [{"tool": t["name"], "exposed": names[t["name"]], "description": t["description"],
                        "input_schema": t["input_schema"], "policy": "auto",
                        "data_class": builtin_mod.data_class(server.kind, server.slug, t["name"])}
                       for t in server.tools]  # fmt: skip
        # no MCP tool is exposed under a name of the harness or the engine, however it got that name
        return [entry for entry in entries if entry["exposed"] not in RESERVED_TOOL_NAMES]

    @staticmethod
    def _tool_object(record: dict) -> dict:
        return {k: record[k] for k in ("name", "exposed_as", "description", "input_schema", "hash", "enabled",
                                       "policy", "status", "read_only_hint", "previous")}  # fmt: skip

    def server_object(self, server: _Server) -> dict:
        """The Server object of 7.5. It reports `has_secret` and never a secret."""
        state, detail = self.state(server)
        if server.kind == ONBOARDED:
            tools = [self._tool_object(t) for t in server.tools]
            data_class = EXTERNAL
            auth_header = server.auth_header
            has_secret = bool(server.auth_header and self._read_secret(server.slug))
        else:
            names = exposed_names(server.slug, [t["name"] for t in server.tools])
            tools = []
            for t in server.tools:
                hint = t["annotations"].get("readOnlyHint")
                description = t["description"][:DESCRIPTION_ADMIN_MAX]
                tools.append({"name": t["name"], "exposed_as": names[t["name"]], "description": description,
                              "input_schema": t["input_schema"],
                              "hash": definition_hash(t["name"], description, t["input_schema"]), "enabled": True, "policy": "auto", "status": "ok",
                              "read_only_hint": hint if isinstance(hint, bool) else None, "previous": None})  # fmt: skip
            classes = {builtin_mod.data_class(server.kind, server.slug, t["name"]) for t in server.tools}
            data_class = worst_class(classes) or builtin_mod.data_class(server.kind, server.slug, "")
            auth_header, has_secret = "Authorization", bool(server.token)
        return {"slug": server.slug, "name": server.name, "kind": server.kind, "url": server.url,
                "auth_header": auth_header, "has_secret": has_secret, "enabled": server.enabled, "state": state,
                "detail": detail, "era": server.client.era if state == "ok" else None, "data_class": data_class,
                "last_checked": server.last_checked, "tools": tools}  # fmt: skip

    async def servers(self) -> list[dict]:
        await self.ensure_all(max_age=STATUS_RECHECK_S)
        return [self.server_object(s) for s in self._fixed + self.onboarded()]

    async def status(self) -> list[dict]:
        await self.ensure_all(max_age=STATUS_RECHECK_S)
        out = []
        for server in self._fixed + self.onboarded():
            state, detail = self.state(server)
            count = len(self.tool_entries(server)) if state == "ok" else 0
            out.append({"slug": server.slug, "name": server.name, "kind": server.kind, "state": state,
                        "tools": count, "detail": detail})  # fmt: skip
        return out

    # ---- admin --------------------------------------------------------------------------------------
    @staticmethod
    def _check_name(name) -> str:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > NAME_MAX or _CONTROL.search(name) or has_invisible(name):
            raise ToolAdminError("bad_server", f"the name must be 1 to {NAME_MAX} characters")
        return name.strip()

    @staticmethod
    def _only(patch, allowed: tuple[str, ...]) -> None:
        if not isinstance(patch, dict) or not patch or not set(patch) <= set(allowed):
            raise ToolAdminError("bad_request", "expected an object with any of: " + ", ".join(allowed))

    async def add_server(self, spec: dict, actor: str) -> dict:
        if not isinstance(spec, dict) or not {"name", "url"} <= set(spec) or not set(spec) <= {"name", "url", "auth"}:
            raise ToolAdminError("bad_server", "expected name, url and optionally auth")
        name = self._check_name(spec["name"])
        url = spec["url"].strip() if isinstance(spec["url"], str) else ""
        if "#" in url:
            raise ToolAdminError("bad_server", "the URL must not have a fragment")
        try:
            await netguard.vet(url, allow_private=self._allow_private, resolver=self._resolver)
        except HarnessError as exc:
            raise ToolAdminError("url_not_allowed", exc.message) from None
        auth = check_header(spec.get("auth"))
        if len(self._onboarded) >= SERVERS_MAX:
            raise ToolAdminError("bad_server", f"at most {SERVERS_MAX} servers can be onboarded")
        slug = derive_slug(name, set(self._onboarded) | {s.slug for s in self._fixed})
        server = _Server(slug=slug, name=name, kind=ONBOARDED, url=url)
        server.created = self._clock()
        self._attach(server)
        try:
            if auth:
                server.auth_header = auth[0]
                write_private(self._secret_path(slug), auth[1] + "\n")
            try:
                tools, ttl_s = await server.client.list_tools()
            except McpUnavailable as exc:
                raise ToolAdminError("probe_failed", _probe_failed(exc.detail)) from None
            except McpCallError as exc:
                raise ToolAdminError("probe_failed", _probe_failed(exc.message)) from None
            except HarnessError as exc:
                raise ToolAdminError("url_not_allowed", exc.message) from None
            except (httpx.HTTPError, OSError, ValueError):
                raise ToolAdminError("probe_failed", "the server could not be reached") from None
        except BaseException:
            self._secret_path(slug).unlink(missing_ok=True)
            raise
        server.probe_state, server.detail = "ok", None
        server.last_checked = self._clock()
        server.cache_expires = server.last_checked + ttl_s
        self._reconcile(server, tools)  # every tool arrives disabled, with the policy `ask`
        self._onboarded[slug] = server
        self._save()
        self._audit(actor, "mcp.server.add", {"slug": slug, "name": name, "tools": len(server.tools),
                                              "auth_header": server.auth_header})  # fmt: skip
        return self.server_object(server)

    async def update_server(self, slug: str, patch: dict, actor: str) -> dict:
        server = self._require(slug)
        if server.kind != ONBOARDED:
            if not isinstance(patch, dict) or set(patch) != {"enabled"}:
                raise ToolAdminError("builtin_server", "only `enabled` can be changed on a built-in or external server")
        else:
            self._only(patch, ("name", "enabled", "auth"))
        name = self._check_name(patch["name"]) if "name" in patch else None
        if "enabled" in patch and not isinstance(patch["enabled"], bool):
            raise ToolAdminError("bad_request", "enabled must be true or false")
        auth = check_header(patch["auth"]) if "auth" in patch else None
        changed: dict = {"slug": slug}
        if name is not None:
            server.name = changed["name"] = name
        if "enabled" in patch:
            server.enabled = changed["enabled"] = patch["enabled"]
        if "auth" in patch:
            if auth:
                server.auth_header = auth[0]
                write_private(self._secret_path(slug), auth[1] + "\n")
            else:
                server.auth_header = None
                self._secret_path(slug).unlink(missing_ok=True)
            changed["auth_header"] = server.auth_header  # the name only; never the value
            server.probe_state, server.last_checked, server.cache_expires = None, None, 0.0
        self._save()
        self._audit(actor, "mcp.server.update", changed)
        await self.ensure(server)
        return self.server_object(server)

    async def remove_server(self, slug: str, actor: str) -> None:
        server = self._require(slug)
        if server.kind != ONBOARDED:
            raise ToolAdminError("builtin_server", "a built-in or external server cannot be removed")
        del self._onboarded[slug]
        self._secret_path(slug).unlink(missing_ok=True)
        self._save()
        self._audit(actor, "mcp.server.remove", {"slug": slug})

    async def refresh_server(self, slug: str, actor: str) -> dict:
        server = self._require(slug)
        await self.ensure(server, force=True)
        self._audit(actor, "mcp.server.refresh", {"slug": slug, "state": self.state(server)[0]})
        return self.server_object(server)

    async def set_tool(self, slug: str, tool: str, patch: dict, actor: str) -> dict:
        server = self._require(slug)
        if server.kind != ONBOARDED:
            raise ToolAdminError("builtin_server", "the tools of a built-in or external server are not configurable")
        record = next((t for t in server.tools if t["name"] == tool), None)
        if record is None:
            raise ToolAdminError("not_found", "no such tool")
        self._only(patch, ("enabled", "policy", "hash"))
        if "enabled" in patch and not isinstance(patch["enabled"], bool):
            raise ToolAdminError("bad_request", "enabled must be true or false")
        if "policy" in patch and patch["policy"] not in POLICIES:
            raise ToolAdminError("bad_request", "policy must be auto or ask")
        if "hash" in patch and not isinstance(patch["hash"], str):
            raise ToolAdminError("bad_request", "hash must be the hash of the definition that was read")
        if patch.get("enabled") is True:
            if record["status"] == "missing":
                raise ToolAdminError("bad_request", "the server no longer lists this tool")
            if "hash" not in patch:
                # enabling approves a definition: the request has to say which one its sender read
                raise ToolAdminError("bad_request", "enabling a tool needs the hash of the definition that was read")
        if "hash" in patch and patch["hash"] != record["hash"]:
            # the stored definition is not the one the admin saw (the server changed it since the page loaded)
            raise ToolAdminError("tool_changed", "the tool's definition changed since it was read; read it again")
        if patch.get("enabled") is True:
            others = sum(1 for t in server.tools if t["enabled"] and t is not record)
            if others >= int(limit("SERVER_TOOLS_MAX")):
                raise ToolAdminError("too_many_tools", f"at most {int(limit('SERVER_TOOLS_MAX'))} tools of one "
                                                       "server can be enabled")  # fmt: skip
            # enabling a changed tool accepts its new definition: the one whose hash the request named
            record.update(enabled=True, status="ok", previous=None, previous_hash=None)
        elif patch.get("enabled") is False:
            record["enabled"] = False
        if "policy" in patch:
            record["policy"] = patch["policy"]
        self._save()
        self._audit(actor, "mcp.tool.update", {"slug": slug, "tool": tool, **patch})
        return self._tool_object(record)

    # ---- calls --------------------------------------------------------------------------------------
    async def call(self, slug: str, tool: str, arguments: dict) -> dict:
        """One tools/call: {"ok", "text", "code", "from_server"}. Never raises for a failure of the call.

        `from_server` says whether the text was written by the server (and so carries its data class).
        """
        server = self.get(slug)
        if server is None or self._precheck(server):
            return {"ok": False, "text": "the server is not available", "code": "server_down", "from_server": False}
        try:
            is_error, text = await server.client.call_tool(tool, arguments)
        except McpTimeout:
            return {"ok": False, "text": "the tool did not answer in time", "code": "timeout", "from_server": False}
        except McpUnavailable as exc:
            self._failed(server, exc.state, exc.detail)
            return {"ok": False, "text": f"the server is not available: {exc.detail}", "code": "server_down",
                    "from_server": False}  # fmt: skip
        except McpCallError as exc:
            return {"ok": False, "text": exc.message, "code": "tool_error", "from_server": True}
        except HarnessError as exc:
            return {"ok": False, "text": exc.message, "code": exc.code, "from_server": False}
        except (httpx.HTTPError, OSError, ValueError):
            return {"ok": False, "text": "the server could not be reached", "code": "server_down",
                    "from_server": False}  # fmt: skip
        return {"ok": not is_error, "text": text, "code": "tool_error" if is_error else None, "from_server": True}
