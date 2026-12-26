"""The egress guard (ARCHITECTURE.md 11.6).

Every outbound request to a URL that came from a user, an admin, a model or a remote server is vetted here:
https only, a public IPv4 address, and the connection pinned to the address that was vetted.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from ..contracts import EgressDenied

Resolver = Callable[[str, int], Awaitable[list[str]]]

MAX_URL_CHARS = 2000
_LABEL_RE = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)\Z")
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)\Z")
_DEFAULT_PORTS = {"https": 443, "http": 80}


async def system_resolver(host: str, port: int) -> list[str]:
    """The A records of a host, in the order the system returns them. No AAAA lookup is made."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []
    seen: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in seen:
            seen.append(address)
    return seen


def _ipv4(text: str) -> ipaddress.IPv4Address | None:
    try:
        return ipaddress.IPv4Address(text)
    except ValueError:
        return None


def is_public(address: ipaddress.IPv4Address) -> bool:
    """A global unicast address. `is_global` alone lets multicast (224.0.0.0/4) through, so the other
    properties are checked as well."""
    return address.is_global and not (address.is_multicast or address.is_reserved or address.is_loopback
                                      or address.is_link_local or address.is_unspecified or address.is_private)


async def vet(url: str, *, allow_private: frozenset[str], resolver: Resolver | None = None) -> dict:
    """Check a URL and resolve it once. Returns a Target; raises contracts.EgressDenied.

    Target = {"scheme", "host", "port", "ip", "path_and_query"}.
    """
    if not isinstance(url, str) or not url or len(url) > MAX_URL_CHARS:
        raise EgressDenied("the URL is missing or too long")
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in url):
        raise EgressDenied("the URL contains spaces, control or non-ASCII characters")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").lower()
        username, password = parts.username, parts.password
    except ValueError:
        raise EgressDenied("the URL is not valid") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise EgressDenied("only https URLs are allowed")
    if username is not None or password is not None or "@" in parts.netloc:
        raise EgressDenied("a URL with credentials is not allowed")
    if not host:
        raise EgressDenied("the URL has no host")
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    if not 1 <= port <= 65535:
        raise EgressDenied("the port is out of range")
    if ":" in host or parts.netloc.startswith("["):
        raise EgressDenied("IPv6 addresses are not allowed")
    host = host.rstrip(".")
    private_ok = f"{host}:{port}" in allow_private
    if scheme == "http" and not private_ok:
        raise EgressDenied("only https URLs are allowed")

    path_and_query = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    literal = _ipv4(host)
    labels = host.split(".")
    if literal is None and _NUMERIC_LABEL_RE.match(labels[-1] or "x"):
        # 2130706433, 0x7f.1, 127.1: forms that some resolvers read as an address
        raise EgressDenied("the host is not a valid name")
    if literal is not None:
        if not private_ok:
            raise EgressDenied("an IP address in place of a host name is not allowed")
        return {"scheme": scheme, "host": host, "port": port, "ip": str(literal), "path_and_query": path_and_query}
    if len(host) > 253 or not all(_LABEL_RE.match(label) for label in labels):
        raise EgressDenied("the host is not a valid name")

    try:
        answers = await (resolver or system_resolver)(host, port)
    except EgressDenied:
        raise
    except Exception:
        answers = []
    if not answers:
        raise EgressDenied("the host has no IPv4 address")
    addresses = []
    for answer in answers:
        address = _ipv4(answer) if isinstance(answer, str) else None
        if address is None:
            raise EgressDenied("the host resolves to something that is not an IPv4 address")
        addresses.append(address)
    if not private_ok and not all(is_public(a) for a in addresses):
        raise EgressDenied("the host resolves to an address that is not public")
    return {"scheme": scheme, "host": host, "port": port, "ip": str(addresses[0]), "path_and_query": path_and_query}


# A pinned request carries the address in its URL, and httpx keeps its connections by (scheme, address,
# port): the TLS server name is not part of that key. An idle connection that was opened, and whose
# certificate was checked, for one host would therefore take the next pinned request for any other host on
# the same address, with that host's secrets and without a look at a certificate. So no connection outlives
# a pinned request: `pin` asks for it with every request, and `pinned_client` keeps no idle connection.
PINNED_LIMITS = httpx.Limits(max_keepalive_connections=0)


def pinned_client(*, transport: httpx.AsyncBaseTransport | None = None,
                  timeout: httpx.Timeout | float | None = None) -> httpx.AsyncClient:  # fmt: skip
    """The client for pinned requests: no redirects, no proxy from the environment, and a new connection
    (so a new TLS handshake against the request's own host name) for every request."""
    return httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False, limits=PINNED_LIMITS,
                             timeout=timeout if timeout is not None else httpx.Timeout(20.0, connect=5.0))  # fmt: skip


def pin(target: dict) -> tuple[str, dict[str, str], dict]:
    """(url, headers, extensions) of a request that connects to the vetted address and nowhere else.

    The URL carries the IP; the host name is kept for `Host` and, for TLS, for SNI and the certificate
    check (the httpx request extension `sni_hostname`). `Connection: close` ends the connection with the
    response, whatever client sends the request: it is never there for another host to reuse.
    """
    scheme, host, port = target["scheme"], target["host"], target["port"]
    url = f"{scheme}://{target['ip']}:{port}{target['path_and_query']}"
    host_header = host if port == _DEFAULT_PORTS[scheme] else f"{host}:{port}"
    extensions = {"sni_hostname": host} if scheme == "https" else {}
    return url, {"Host": host_header, "Connection": "close"}, extensions


def origin(target: dict) -> str:
    return f"{target['scheme']}://{target['host']}:{target['port']}"


async def read_capped(response: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    """Read a streamed body in chunks: (the first max_bytes at most, whether there was more)."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        if size + len(chunk) > max_bytes:
            chunks.append(chunk[: max_bytes - size])
            return b"".join(chunks), True
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks), False


async def request(http: httpx.AsyncClient, method: str, url: str, *, allow_private: frozenset[str],
                  resolver: Resolver | None = None, headers: dict[str, str] | None = None,
                  content: bytes | None = None, max_bytes: int, timeout_s: float,
                  connect_timeout_s: float = 5.0) -> tuple[httpx.Response, bytes, bool]:  # fmt: skip
    """One vetted, pinned request without redirects: (response, body up to max_bytes, whether cut).

    `http` is a `pinned_client`. Raises contracts.EgressDenied, httpx.HTTPError or TimeoutError. A caller
    that follows a redirect calls this again with the new URL, which is then vetted like the first.
    """
    target = await vet(url, allow_private=allow_private, resolver=resolver)
    pinned_url, pinned_headers, extensions = pin(target)
    send = dict(headers or {})
    send.update(pinned_headers)
    built = http.build_request(method, pinned_url, headers=send, content=content, extensions=extensions,
                               timeout=httpx.Timeout(timeout_s, connect=connect_timeout_s))  # fmt: skip
    async with asyncio.timeout(timeout_s):
        response = await http.send(built, stream=True, follow_redirects=False)
        try:
            body, more = await read_capped(response, max_bytes)
        finally:
            await response.aclose()
    return response, body, more
