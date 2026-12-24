"""Who is asking (section 5): the edge's shared secret, then the identity headers the edge sets.

The app authenticates nobody itself. Nothing but `X-Forwarded-User` and `X-Forwarded-Groups` decides
anything; the email is display only.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

from .config import Config, dev_identity
from .contracts import USER_ID_RE, HarnessError

EDGE_HEADER = "x-harness-edge-auth"
DEV_COOKIE = "harness_dev"
EMAIL_MAX_CHARS = 254
DISPLAY_MAX_CHARS = 64


@dataclass(frozen=True)
class Identity:
    user_id: str
    email: str | None
    display: str
    is_admin: bool


def same_secret(candidate: str | None, secret: str) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8", "surrogatepass"), secret.encode("utf-8"))


def cookie_value(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value
    return None


def edge_ok(headers, secret: str, *, dev: bool) -> bool:
    """The request carries the edge secret: as the header, or in development mode as the cookie."""
    values = headers.getlist(EDGE_HEADER)
    if len(values) == 1 and same_secret(values[0], secret):
        return True
    if dev and not values:
        return same_secret(cookie_value(headers.get("cookie"), DEV_COOKIE), secret)
    return False


def _clean(value: str | None, limit: int) -> str | None:
    if not value:
        return None
    text = "".join(c for c in value if c.isprintable()).strip()[:limit]
    return text or None


def _display(email: str | None, user_id: str) -> str:
    base = (email or "").partition("@")[0] or user_id.partition("@")[0] or user_id
    return (base[:1].upper() + base[1:])[:DISPLAY_MAX_CHARS]


def identify(headers, config: Config) -> Identity | None:
    """The user the edge named, the development user, or None. A malformed name is refused, never cleaned."""
    users = headers.getlist("x-forwarded-user")
    if not users:
        dev = dev_identity(config)
        if dev is None:
            return None
        return Identity(dev[0], None, _display(None, dev[0]), dev[1])
    if len(users) != 1 or not USER_ID_RE.match(users[0]):
        raise HarnessError("bad_identity", "the identity header is not acceptable")
    user_id = users[0]
    groups = {g.strip() for value in headers.getlist("x-forwarded-groups") for g in value.split(",")}
    groups.discard("")
    is_admin = bool(config.admin_group and config.admin_group in groups) or user_id in config.admin_users
    email = _clean(headers.get("x-forwarded-email"), EMAIL_MAX_CHARS)
    return Identity(user_id, email, _display(email, user_id), is_admin)


def pseudonym(salt: str, user_id: str) -> str:
    """What the gateway sees instead of the identity."""
    return "wh-" + hashlib.sha256((salt + user_id).encode("utf-8")).hexdigest()[:12]
