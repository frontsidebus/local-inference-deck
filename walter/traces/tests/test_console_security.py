"""The traces console shows whatever was sent to a model or came back from one, to a signed-in user. These
tests pin the HTTP side (headers, request checks, identity headers) and the page side (no sink that parses a
string as markup or code, nothing loaded from another origin). Offline.
"""

from __future__ import annotations

import re

import pytest
from conftest import APP_DIR, LLM, console

STATIC = APP_DIR / "static"
JS_FILES = sorted(STATIC.rglob("*.js"))

BANNED = {
    "innerHTML": r"\binnerHTML\b",
    "outerHTML": r"\bouterHTML\b",
    "insertAdjacentHTML": r"\binsertAdjacentHTML\b",
    "document.write": r"\bdocument\s*\.\s*write(ln)?\b",
    "eval": r"\beval\s*\(",
    "Function constructor": r"\bnew\s+Function\b|\bFunction\s*\(",
    "string timers": r"\bset(Timeout|Interval)\s*\(\s*[\"'`]",
    "DOMParser": r"\bDOMParser\b|\bparseFromString\b",
    "createContextualFragment": r"\bcreateContextualFragment\b",
    "setHTML": r"\bsetHTML(Unsafe)?\b",
    "srcdoc": r"\bsrcdoc\s*=",
    "javascript: URL": r"javascript\s*:",
    "inline handler property": r"\.\s*on[a-z]+\s*=[^=]",
    "setAttribute with a handler or style": r"setAttribute\s*\(\s*[\"'`](on[a-z]+|style|href|src)[\"'`]",
    "cssText": r"\bcssText\b",
    "remote import": r"\bimport\s*\(|from\s+[\"'`](https?:)?//",
    "location assignment from data": r"\blocation\s*\.\s*(href|assign|replace)\b",
    "window.open": r"\bwindow\s*\.\s*open\b",
    "storage": r"\b(localStorage|sessionStorage|indexedDB)\b|document\s*\.\s*cookie",
}


def _code(path) -> str:
    """Source with comments removed, so prose about a sink does not trip the check."""
    text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    return re.sub(r"(^|[^:])//[^\n]*", r"\1", text)


# ---------------------------------------------------------------------------------------------- HTTP
@pytest.mark.parametrize("path", ["/", "/static/app.css", "/static/js/main.js", "/api/v1/me", "/api/v1/nope", "/healthz",
                                  "/api/v1/sessions/a%20b", "/static/fonts/inter-latin-wght-normal.woff2"])  # fmt: skip
def test_every_response_carries_the_security_headers(client, path):
    r = client.get(path)
    h = r.headers
    csp = h["content-security-policy"]
    assert "default-src 'self'" in csp and "script-src 'self';" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "http" not in csp and "*" not in csp
    assert "base-uri 'none'" in csp and "form-action 'none'" in csp and "connect-src 'self'" in csp
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY" and h["referrer-policy"] == "no-referrer"
    assert h["cross-origin-resource-policy"] == "same-origin" and "server" not in h


def test_trace_content_is_never_cacheable(fake, client):
    for r in (client.get("/api/v1/me"), client.get("/api/v1/overview"), client.get("/api/v1/sessions"),
              client.post("/api/v1/search", json={"index": LLM}), client.post("/api/v1/doc", json={"index": LLM, "id": "x"}),
              client.get("/api/v1/nope"), client.post("/api/v1/ask", json={"index": LLM, "text": "failed calls"})):  # fmt: skip
        assert r.headers["cache-control"] == "no-store" and r.headers["content-type"] == "application/json", r.url
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/static/js/main.js").headers["cache-control"] == "no-cache"
    assert "immutable" in client.get("/static/fonts/inter-latin-wght-normal.woff2").headers["cache-control"]


def test_posts_refuse_what_a_cross_site_form_could_send(fake, client):
    ok = {"index": LLM}
    assert client.post("/api/v1/search", json=ok).status_code == 200
    r = client.post("/api/v1/search", content='{"index":"spark-llm-calls"}', headers={"content-type": "text/plain"})
    assert r.status_code == 415
    r = client.post("/api/v1/search", data={"index": LLM})
    assert r.status_code == 415
    for site in ("cross-site", "same-site"):
        assert client.post("/api/v1/search", json=ok, headers={"sec-fetch-site": site}).status_code == 403
    assert client.post("/api/v1/search", json=ok, headers={"sec-fetch-site": "same-origin"}).status_code == 200
    big = client.post("/api/v1/search", json={"index": LLM, "query": "x" * 20_000})
    assert big.status_code == 413 and big.json()["error"]["code"] == "too_large"
    assert client.post("/api/v1/search", content="[1]", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/v1/search", content="{", headers={"content-type": "application/json"}).status_code == 400
    n = len(fake.searches())
    for path in ("/api/v1/search", "/api/v1/facets", "/api/v1/doc", "/api/v1/ask"):
        assert client.get(path).status_code == 405 and client.put(path, json=ok).status_code == 405
        assert client.delete(path).status_code == 405
    for path in ("/api/v1/overview", "/api/v1/sessions", "/api/v1/indexes", "/api/v1/me", "/"):
        assert client.post(path, json=ok).status_code == 405 and client.delete(path).status_code == 405
    assert len(fake.searches()) == n


def test_quickwits_own_paths_do_not_exist_here(fake, client):
    for method, path in (("POST", "/api/v1/spark-llm-calls/ingest"), ("POST", "/api/v1/spark-llm-calls/search"),
                         ("GET", "/api/v1/spark-llm-calls/search"), ("DELETE", "/api/v1/indexes/spark-llm-calls"),
                         ("PUT", "/api/v1/indexes/spark-llm-calls/clear"), ("POST", "/api/v1/_elastic/_bulk"),
                         ("GET", "/api/v1/indexes/spark-llm-calls"), ("GET", "/ui/search"), ("GET", "/metrics"),
                         ("POST", "/api/v1/spark-llm-calls/delete-tasks")):  # fmt: skip
        r = client.request(method, path, json={})
        assert r.status_code in (404, 405) and r.json()["error"]["code"] in ("not_found", "method_not_allowed"), path
    assert fake.requests == []


def test_identity_headers_are_display_only_and_sanitised(client):
    r = client.get("/api/v1/me", headers={"x-forwarded-user": "alice", "x-forwarded-email": "alice@example.com"})
    assert r.json()["user"] == "alice" and r.json()["email"] == "alice@example.com"
    r = client.get("/api/v1/me", headers={"x-forwarded-user": "<script>alert(1)</script>" + "a" * 200})
    assert r.json()["user"] == ("scriptalert1script" + "a" * 200)[:96]
    assert client.get("/api/v1/me").json()["user"] is None
    # the edge's own header names only: the oauth2-proxy originals are not read
    assert client.get("/api/v1/me", headers={"x-auth-request-user": "mallory", "x-user": "mallory"}).json()["user"] is None


def test_errors_do_not_leak_internals(fake, client, monkeypatch):
    svc = client.app.state.service

    async def boom(*a, **k):
        raise RuntimeError("secret detail /srv/traces/secrets")

    monkeypatch.setattr(svc.qw, "search", boom)
    r = client.post("/api/v1/search", json={"index": LLM})
    assert r.status_code == 500 and r.json() == {"error": {"code": "internal", "message": "internal error"}}


# ---------------------------------------------------------------------------------------------- the page
def test_javascript_is_shipped_and_wired():
    names = {p.relative_to(STATIC).as_posix() for p in JS_FILES}
    assert names == {"js/main.js", "js/dom.js", "js/api.js", "js/state.js", "js/fmt.js", "js/charts.js", "js/table.js",
                     "js/views/overview.js", "js/views/search.js", "js/views/sessions.js"}  # fmt: skip
    html = (STATIC / "index.html").read_text()
    for view in ("overview", "search", "sessions"):
        assert f'id="tab-{view}" href="#/{view}"' in html
    assert 'VIEWS = ["overview", "search", "sessions"]' in (STATIC / "js" / "state.js").read_text()
    for p in JS_FILES:                                             # every import resolves to a shipped file
        for rel in re.findall(r'from "(\.[^"]+)"', p.read_text()):
            assert (p.parent / rel).resolve() in {q.resolve() for q in JS_FILES}, (p.name, rel)


@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: p.relative_to(STATIC).as_posix())
def test_no_markup_or_code_sinks(path):
    code = _code(path)
    for name, pattern in BANNED.items():
        m = re.search(pattern, code)
        assert m is None, f"{path.name}: {name} is not allowed ({m.group(0)!r})"


def test_the_check_itself_catches_sinks():
    samples = ['x.innerHTML = a', 'el.insertAdjacentHTML("beforeend", s)', "document.write(s)", "node.onclick = f", 'n.setAttribute("onclick", s)',
               'n.setAttribute("href", u)', "eval(s)", 'setTimeout("x()", 1)', "new Function(s)", 'a.href = "javascript:alert(1)"', "location.href = u",
               'import("https://x.example.test/a.js")', "localStorage.setItem(k, v)"]  # fmt: skip
    for s in samples:
        assert any(re.search(p, s) for p in BANNED.values()), s
    for ok in ("node.textContent = s", "a.href = url.href", "if (a.onclick == null) {}", 'el("button", { type: "button" })', "row.replaceChildren(x)"):
        assert not any(re.search(p, ok) for p in BANNED.values()), ok


def test_href_is_only_assigned_in_the_two_vetted_places():
    """`.href =` appears only in dom.js `link()` (hash routes and https URLs) and for the export blob URL."""
    uses = {p.relative_to(STATIC).as_posix(): len(re.findall(r"\.href\s*=[^=]", _code(p))) for p in JS_FILES}
    assert {k: v for k, v in uses.items() if v} == {"js/dom.js": 2, "js/table.js": 1}


def test_dom_helper_blocks_dangerous_attributes():
    dom = (STATIC / "js" / "dom.js").read_text()
    m = re.search(r"const BLOCKED_ATTR = /(.+)/i;", dom)
    assert m, "dom.js must keep its attribute blocklist"
    blocked = re.compile(m.group(1), re.I)
    for attr in ("onclick", "onerror", "ONLOAD", "style", "href", "src", "srcdoc", "formaction", "xlink:href"):
        assert blocked.search(attr), attr
    for attr in ("class", "title", "aria-label", "role", "type", "colspan", "data-tab", "d", "viewBox", "hidden"):
        assert not blocked.search(attr), attr
    assert "protocol !== \"https:\"" in dom and 't.startsWith("#/")' in dom


def test_index_html_is_csp_clean_and_dark():
    html = (STATIC / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "no inline scripts"
    assert not re.search(r"<style\b", html) and not re.search(r"\sstyle\s*=", html), "no inline styles"
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "no inline event handlers"
    refs = re.findall(r"""(?:src|href)=["']([^"']+)["']""", html)
    assert refs and all(r.startswith(("/static/", "#", "data:image/svg+xml,")) for r in refs), refs
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", html), "no third-party origins"
    assert '<meta name="color-scheme" content="dark">' in html and "noindex" in html


def test_css_is_self_contained_and_uses_the_decks_theme():
    css = (STATIC / "app.css").read_text()
    assert "@import" not in css and "expression(" not in css and "http" not in css
    urls = re.findall(r"url\(([^)]+)\)", css)
    assert urls and all(u.strip("\"'").startswith("/static/fonts/") for u in urls)
    # the same tokens as the telemetry dashboard (walter/telemetry) and the digest
    telemetry = (APP_DIR.parents[2] / "telemetry" / "build" / "app" / "static" / "app.css").read_text()
    for token in ("--cp-bg", "--cp-panel", "--cp-panel-2", "--cp-border", "--cp-text", "--cp-muted", "--cp-cyan", "--cp-magenta",
                  "--cp-yellow", "--cp-green", "--cp-red", "--cp-purple"):  # fmt: skip
        ours = re.search(rf"{token}:\s*(#[0-9a-f]{{6}});", css)
        theirs = re.search(rf"{token}:\s*(#[0-9a-f]{{6}});", telemetry)
        assert ours and theirs and ours.group(1) == theirs.group(1), token
    assert "color-scheme: dark" in css and "prefers-reduced-motion" in css and "backdrop-filter:" not in css


def test_fonts_are_the_telemetry_apps_and_licences_are_shipped():
    ours, theirs = STATIC / "fonts", APP_DIR.parents[2] / "telemetry" / "build" / "app" / "static" / "fonts"
    assert sorted(p.name for p in ours.iterdir()) == sorted(p.name for p in theirs.iterdir())
    for p in ours.iterdir():
        assert p.read_bytes() == (theirs / p.name).read_bytes(), p.name
    assert {"LICENSE-inter.txt", "LICENSE-jetbrains-mono.txt", "LICENSE-orbitron.txt"} <= {p.name for p in ours.iterdir()}


def test_image_runs_unprivileged_from_pinned_inputs():
    root = APP_DIR.parent
    docker = (root / "Dockerfile").read_text()
    assert re.search(r"^ARG BASE=python:3\.13-alpine@sha256:[0-9a-f]{64}$", docker, re.M)
    assert "USER 10003:10003" in docker and "--require-hashes --only-binary=:all:" in docker
    digest = (root.parents[1] / "digest" / "build" / "Dockerfile").read_text()
    assert re.search(r"^ARG BASE=(.+)$", docker, re.M).group(1) == re.search(r"^ARG BASE=(.+)$", digest, re.M).group(1)
    reqs = (root / "requirements.txt").read_text()
    pins = re.findall(r"^([A-Za-z0-9_]+)==([\w.]+) \\\n    --hash=sha256:[0-9a-f]{64}$", reqs, re.M)
    assert len(pins) == len(re.findall(r"^[A-Za-z0-9_]+==", reqs, re.M)) == 10
    telemetry = (root.parents[1] / "telemetry" / "build" / "requirements.txt").read_text()
    assert sorted(f"{n}=={v}" for n, v in pins) == sorted(re.findall(r"^[A-Za-z0-9_]+==[\w.]+", telemetry, re.M))
    assert console().config.Settings().bind == "127.0.0.1:3400"
