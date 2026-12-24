"""`web_fetch`: one page as text (ARCHITECTURE.md 11.5).

https only, the egress guard on every hop, redirects followed by hand, bounded in time and size, and
HTML reduced to text with the standard library.
"""

from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from ..contracts import EgressDenied, norm_url
from . import netguard
from .schema import clean_text
from .websearch import USER_AGENT, blocked

REDIRECTS_MAX = 3
FETCH_TOTAL_S = 20.0
FETCH_BODY_MAX_BYTES = 2 * 1024 * 1024
CONTENT_TYPES = ("text/html", "text/plain", "text/markdown", "application/json", "application/xml",
                 "application/xhtml+xml")  # fmt: skip
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_REDIRECTS = (301, 302, 303, 307, 308)
_CHARSET_RE = re.compile(r"charset\s*=\s*\"?([A-Za-z0-9._:-]{1,40})", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_SKIP = ("script", "style", "noscript", "template", "svg", "iframe", "object")
_VOID = ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr")
_BLOCK = ("p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "ul", "ol", "li", "table",
          "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "dl", "dt", "dd", "form", "figure",
          "figcaption", "details", "summary", "address", "hr", "br", "title")  # fmt: skip
TITLE_MAX = 300


class FetchError(Exception):
    """A fetch that failed. `message` is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class _Text(HTMLParser):
    """HTML to text: script, style and hidden elements dropped, links kept as `text (url)`."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False
        self._skip_tag: str | None = None
        self._skip_depth = 0
        self._links: list[tuple[str | None, int]] = []
        self._pre = 0

    @staticmethod
    def _hidden(tag: str, attrs: dict) -> bool:
        if "hidden" in attrs or (attrs.get("aria-hidden") or "").strip().lower() == "true":
            return True
        if tag == "input" and (attrs.get("type") or "").lower() == "hidden":
            return True
        return bool(_HIDDEN_STYLE_RE.search(attrs.get("style") or ""))

    def handle_starttag(self, tag, attrs):
        if self._skip_tag:
            if tag == self._skip_tag and tag not in _VOID:
                self._skip_depth += 1
            return
        attributes = dict(attrs)
        if tag == "title":
            self._in_title = True
            return
        if tag in _SKIP or self._hidden(tag, attributes):
            if tag not in _VOID:
                self._skip_tag, self._skip_depth = tag, 1
            return
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag == "pre":
            self._pre += 1
        if tag == "a":
            href = attributes.get("href")
            target = norm_url(urljoin(self._base, href.strip())) if isinstance(href, str) and href.strip() else None
            self._links.append((target, len(self.parts)))

    def handle_startendtag(self, tag, attrs):
        if not self._skip_tag and tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._skip_tag:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if self._skip_depth <= 0:
                    self._skip_tag = None
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a" and self._links:
            target, start = self._links.pop()
            label = "".join(self.parts[start:]).strip()
            if target and label != target:
                self.parts.append(f" ({target})")
        if tag == "pre" and self._pre:
            self._pre -= 1
        if tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_tag:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._pre:
            self.parts.append(data)
        else:
            self.parts.append(_SPACE_RE.sub(" ", data))  # a line break in the source is not one in the text


def html_to_text(html: str, base_url: str) -> tuple[str, str]:
    """(title, text) of an HTML document."""
    parser = _Text(base_url)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # the parser is lenient; whatever it got so far is the text
        pass
    title = " ".join("".join(parser.title_parts).split())
    lines = [" ".join(line.split()) for line in clean_text("".join(parser.parts), 10_000_000).split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return " ".join(clean_text(title, TITLE_MAX).split()), "\n".join(out).strip()


def _decode(body: bytes, content_type_header: str) -> str:
    match = _CHARSET_RE.search(content_type_header)
    for charset in ((match.group(1),) if match else ()) + ("utf-8",):
        try:
            return body.decode(charset, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")


async def fetch(http: httpx.AsyncClient, url: str, *, allow_private: frozenset[str],
                resolver: netguard.Resolver | None = None, blocked_domains=(), max_chars: int = 20_000,
                total_s: float = FETCH_TOTAL_S) -> dict:  # fmt: skip
    """Fetch one page. Returns {"text", "final_url", "title", "truncated"}.

    Raises FetchError, or contracts.EgressDenied when a hop is refused by the guard.
    """
    try:
        async with asyncio.timeout(total_s):
            return await _fetch(http, url, allow_private, resolver, blocked_domains, max_chars, total_s)
    except (TimeoutError, httpx.TimeoutException):
        raise FetchError("timeout", "the page did not answer in time") from None
    except httpx.HTTPError:
        raise FetchError("fetch_failed", "the page could not be reached") from None


async def _fetch(http, url, allow_private, resolver, blocked_domains, max_chars, total_s) -> dict:
    current = url.strip()
    for hop in range(REDIRECTS_MAX + 1):
        if blocked(current, blocked_domains):
            raise FetchError("blocked_domain", "this domain is blocked by the administrators")
        response, body, more = await netguard.request(
            http, "GET", current, allow_private=allow_private, resolver=resolver,
            headers={"Accept": "text/html, text/plain, text/markdown, application/json;q=0.9, application/xml;q=0.8",
                     "User-Agent": USER_AGENT},
            max_bytes=FETCH_BODY_MAX_BYTES, timeout_s=total_s)  # fmt: skip
        if response.status_code in _REDIRECTS:
            location = response.headers.get("location", "").strip()
            if not location:
                raise FetchError("fetch_failed", "the page redirects without a destination")
            if hop == REDIRECTS_MAX:
                raise FetchError("too_many_redirects", f"the page redirects more than {REDIRECTS_MAX} times")
            following = urljoin(current, location)
            if urlsplit(following).scheme.lower() not in ("http", "https"):
                raise EgressDenied("only https URLs are allowed")
            current = following
            continue
        if not 200 <= response.status_code < 300:
            raise FetchError("fetch_failed", f"the page answered {response.status_code}")
        header = response.headers.get("content-type", "")
        content_type = header.split(";")[0].strip().lower()
        if content_type not in CONTENT_TYPES:
            raise FetchError("content_type", "the page is not text (HTML, plain text, Markdown, JSON or XML)")
        raw = _decode(body, header)
        title = ""
        if content_type in _HTML_TYPES:
            title, text = html_to_text(raw, current)
        elif content_type == "application/json" and not more:
            try:
                text = json.dumps(json.loads(raw), ensure_ascii=False, indent=1)
            except (ValueError, RecursionError):
                text = raw
        else:
            text = clean_text(raw, 10_000_000)
        final_url = norm_url(current) or current
        truncated = more or len(text) > max_chars
        text = text[:max_chars]
        head = f"URL: {final_url}\nTitle: {title or '(none)'}\n\n"
        return {"text": head + text, "final_url": final_url, "title": title, "truncated": truncated}
    raise FetchError("too_many_redirects", f"the page redirects more than {REDIRECTS_MAX} times")
