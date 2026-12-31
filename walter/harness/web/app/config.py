"""Configuration of the web harness: the environment of section 15.2, read once at start.

`load` raises SystemExit with a message that names the variable or the file that is wrong; it never prints
a value. Secrets are files: this module reads only the edge secret, and only through `read_edge_secret`.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .contracts import USER_ID_RE

EDGE_SECRET_MIN_CHARS = 32
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")
ENGINES = ("native", "dev")


@dataclass(frozen=True)
class Config:
    bind: str
    state_dir: Path
    secrets_dir: Path
    litellm_url: str
    litellm_key_file: Path
    fallback_model: str
    edge_auth_file: Path
    model_index_file: Path
    admin_group: str
    admin_users: frozenset[str]
    dev_identity: str | None
    engine: str  # "native" | "dev"
    dev_delay_s: float
    mcp_traces_url: str | None
    mcp_traces_token_file: Path | None
    mcp_telemetry_url: str | None
    mcp_telemetry_token_file: Path | None
    external_mcp: dict[str, str]  # slug -> url
    external_token_dir: Path  # /run/secrets
    egress_private_allow: frozenset[str]
    searxng_url: str | None = None  # the deployment's own SearXNG instance (11.5)
    metrics_token_file: Path | None = None  # METRICS_TOKEN_FILE: the scrape token of /metrics and /readyz (7.8)
    log_source_dir: Path | None = None  # source.toml, its profiles and the reader library (9.14)


def _words(value: str) -> list[str]:
    return [w for w in re.split(r"[\s,]+", value.strip()) if w]


def bind_host(bind: str) -> str:
    host, _, _port = bind.rpartition(":")
    return host.strip("[]")


def is_loopback_bind(bind: str) -> bool:
    """True when the host part of BIND is a loopback address. A name other than `localhost` is not."""
    host = bind_host(bind)
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def dev_identity(config: Config) -> tuple[str, bool] | None:
    """(name, is_admin) of DEV_IDENTITY, or None when development mode is off."""
    if not config.dev_identity:
        return None
    name, _, flag = config.dev_identity.partition(":")
    return name, flag == "admin"


def check(config: Config) -> None:
    """The rules a Config must meet however it was built. Raises SystemExit."""
    host, _, port = config.bind.rpartition(":")
    if not host or not (port.isascii() and port.isdigit()) or not 0 < int(port) < 65536:
        raise SystemExit("BIND must be host:port")
    if config.engine not in ENGINES:
        raise SystemExit("HARNESS_ENGINE must be native or dev")
    if config.dev_identity is not None:
        name, _, flag = config.dev_identity.partition(":")
        if not USER_ID_RE.match(name) or flag not in ("", "admin"):
            raise SystemExit("DEV_IDENTITY must be <name> or <name>:admin")
        if not is_loopback_bind(config.bind):
            raise SystemExit("DEV_IDENTITY is set: BIND must be a loopback address")
    if config.engine == "native" and not config.litellm_url:
        raise SystemExit("LITELLM_URL is not set")
    for user in config.admin_users:
        if not USER_ID_RE.match(user):
            raise SystemExit("ADMIN_USERS holds a name outside the user-id pattern")
    for slug in config.external_mcp:
        if not SLUG_RE.match(slug):
            raise SystemExit("EXTERNAL_MCP: a slug must be lower-case letters, digits and dashes")
    if config.searxng_url is not None and searxng_hostport(config.searxng_url) is None:
        raise SystemExit("SEARXNG_URL must be an http(s) URL of a host name or an IPv4 address, without "
                         "credentials, query or fragment")  # fmt: skip


def searxng_hostport(url: str) -> str | None:
    """`host:port` of a SEARXNG_URL as the egress guard spells it, or None when the URL is not acceptable."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower().rstrip("."), parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not host or ":" in host or "@" in parts.netloc
            or parts.query or parts.fragment or any(ord(c) < 0x21 or ord(c) > 0x7E for c in url)):  # fmt: skip
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return f"{host}:{port}" if 1 <= port <= 65535 else None


def read_edge_secret(config: Config) -> str:
    """The shared secret of section 5. The app does not start without it."""
    path = config.edge_auth_file
    try:
        secret = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise SystemExit(f"EDGE_AUTH_FILE: cannot read {path}") from None
    if len(secret) < EDGE_SECRET_MIN_CHARS:
        raise SystemExit(f"EDGE_AUTH_FILE: {path} holds fewer than {EDGE_SECRET_MIN_CHARS} characters")
    if any(ord(c) < 0x21 or ord(c) > 0x7E or c in ';,"\\' for c in secret):
        raise SystemExit(f"EDGE_AUTH_FILE: {path} must be printable ASCII without spaces, quotes, ';' or ','")
    return secret


def read_metrics_token(config: Config) -> str | None:
    """The bearer token of /metrics and /readyz (7.8), or None when the two routes are off: no
    METRICS_TOKEN_FILE, a file that cannot be read, or one shorter than the edge secret must be."""
    token = read_token(config.metrics_token_file)
    return token if len(token) >= EDGE_SECRET_MIN_CHARS else None


def read_token(path: Path | None) -> str:
    """A deployment token file; missing, unreadable or empty gives "" (the server shows as unconfigured)."""
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _external(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in _words(value):
        slug, sep, url = pair.partition("=")
        if not sep or not slug or not url:
            raise SystemExit("EXTERNAL_MCP must be slug=url pairs")
        out[slug] = url
    return out


def load(environ: Mapping[str, str]) -> Config:
    def text(name: str, default: str = "") -> str:
        return (environ.get(name) or default).strip()

    def path(name: str, default: str) -> Path:
        return Path(text(name, default))

    def optional_path(name: str) -> Path | None:
        value = text(name)
        return Path(value) if value else None

    try:
        delay = float(text("DEV_DELAY_S", "0.05"))
    except ValueError:
        raise SystemExit("DEV_DELAY_S must be a number") from None
    if not 0 <= delay <= 10:
        raise SystemExit("DEV_DELAY_S must be between 0 and 10")

    config = Config(
        bind=text("BIND", "127.0.0.1:3500"),
        state_dir=path("STATE_DIR", "/state"),
        secrets_dir=path("SECRETS_DIR", "/secrets"),
        litellm_url=text("LITELLM_URL").rstrip("/"),
        litellm_key_file=path("LITELLM_KEY_FILE", "/run/secrets/litellm-key"),
        fallback_model=text("FALLBACK_MODEL", "coder"),
        edge_auth_file=path("EDGE_AUTH_FILE", "/run/secrets/edge-auth"),
        model_index_file=path("MODEL_INDEX_FILE", "/config/model-index.toml"),
        admin_group=text("ADMIN_GROUP"),
        admin_users=frozenset(_words(text("ADMIN_USERS"))),
        dev_identity=text("DEV_IDENTITY") or None,
        engine=text("HARNESS_ENGINE", "native"),
        dev_delay_s=delay,
        mcp_traces_url=text("MCP_TRACES_URL") or None,
        mcp_traces_token_file=optional_path("MCP_TRACES_TOKEN_FILE"),
        mcp_telemetry_url=text("MCP_TELEMETRY_URL") or None,
        mcp_telemetry_token_file=optional_path("MCP_TELEMETRY_TOKEN_FILE"),
        external_mcp=_external(text("EXTERNAL_MCP")),
        external_token_dir=path("EXTERNAL_TOKEN_DIR", "/run/secrets"),
        egress_private_allow=frozenset(_words(text("EGRESS_PRIVATE_ALLOW"))),
        searxng_url=text("SEARXNG_URL").rstrip("/") or None,
        metrics_token_file=optional_path("METRICS_TOKEN_FILE"),
        log_source_dir=optional_path("LOG_SOURCE_DIR"),
    )
    check(config)
    read_edge_secret(config)
    return config
