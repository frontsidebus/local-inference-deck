import asyncio
import json
import stat
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from web_harness.contracts import ToolAdminError
from web_harness.tools import webfetch, websearch

SEARX = "https://searx.example.com"
RESULTS = [
    {"title": "First hit", "url": "https://one.example.com/a", "content": "snippet one " + "s" * 600,
     "publishedDate": "2026-05-01T00:00:00", "engine": "duck"},
    {"title": "Second", "url": "https://two.example.com/b?x=1", "content": "snippet\n two", "engine": "brave"},
    {"title": "No scheme", "url": "javascript:alert(1)", "content": "x"},
    {"title": "Blocked", "url": "https://sub.blocked.example.com/c", "content": "x"},
    {"title": "", "url": "https://three.example.com/", "content": None},
    "junk",
]


def searx(kit, results=RESULTS, status=200, host="searx.example.com"):
    seen = []

    def handler(request):
        seen.append(request)
        if status != 200:
            return httpx.Response(status, text="secret upstream body")
        return httpx.Response(200, json={"query": "q", "results": results})

    kit.serve(host, handler)
    kit.settings.set(search__provider="searxng", search__searxng_url=SEARX)
    return seen


def run_tool(kit, name, arguments, **ctx):
    toolbox = kit.toolbox or kit.build()
    context = kit.ctx(**ctx)

    async def go():
        await toolbox.list_tools(context)
        return await toolbox.call(context, name, arguments)

    return asyncio.run(go())


# ---- which tools exist ---------------------------------------------------------------------------------
def test_the_web_tools_exist_by_the_settings_and_the_conversation_can_switch_them_off(kit):
    toolbox = kit.build()
    names = lambda ctx: [t["name"] for t in asyncio.run(toolbox.list_tools(ctx))[0]]
    assert names(kit.ctx()) == [] and toolbox.web_status() == {"provider": "off", "fetch": False}
    kit.settings.set(search__fetch_enabled=True)
    assert names(kit.ctx()) == ["web_fetch"] and toolbox.web_status() == {"provider": "off", "fetch": True}
    kit.settings.set(search__provider="searxng", search__searxng_url=SEARX)
    assert names(kit.ctx()) == ["web_search", "web_fetch"]
    assert toolbox.web_status() == {"provider": "searxng", "fetch": True}
    offered, withheld = asyncio.run(toolbox.list_tools(kit.ctx(options={"web": False, "servers": []})))
    assert offered == [] and withheld == [{"name": "web_search", "reason": "disabled_by_user"},
                                          {"name": "web_fetch", "reason": "disabled_by_user"}]
    assert names(kit.ctx(selectors=["mcp:telemetry"])) == [] and names(kit.ctx(selectors=["web"])) == ["web_search", "web_fetch"]


def test_the_tools_as_the_model_sees_them(kit):
    kit.settings.set(search__provider="searxng", search__fetch_enabled=True)
    search, fetch = asyncio.run(kit.build().list_tools(kit.ctx()))[0]
    assert search == {
        "name": "web_search", "description": "Search the web. Returns titles, URLs and snippets.",
        "parameters": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string", "maxLength": 400},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
            "time_range": {"type": "string", "enum": ["day", "month", "year"]}}},
        "server": None, "kind": "harness", "data_class": "external", "open_world": True, "policy": "auto"}
    assert fetch == {
        "name": "web_fetch", "description": "Fetch one https page and return its text.",
        "parameters": {"type": "object", "required": ["url"], "properties": {
            "url": {"type": "string", "maxLength": 2000},
            "max_chars": {"type": "integer", "minimum": 500, "maximum": 20000}}},
        "server": None, "kind": "harness", "data_class": "external", "open_world": True, "policy": "auto"}


# ---- searxng -------------------------------------------------------------------------------------------
def test_searxng_request_mapping_and_urls(kit, public_ip):
    seen = searx(kit)
    kit.settings.set(search__blocked_domains=["blocked.example.com"])
    result = run_tool(kit, "web_search", {"query": "what is new?", "time_range": "month"})
    request = seen[0]
    assert request.method == "GET" and request.url.host == public_ip and request.url.path == "/search"
    assert request.headers["host"] == "searx.example.com" and request.extensions["sni_hostname"] == "searx.example.com"
    assert parse_qs(urlsplit(str(request.url)).query) == {"q": ["what is new?"], "format": ["json"], "time_range": ["month"]}
    assert "authorization" not in request.headers
    assert set(result) == {"ok", "text", "data_class", "truncated", "chars", "duration_ms", "error", "urls"}
    assert (result["ok"], result["data_class"], result["error"], result["truncated"]) == (True, "external", None, False)
    assert result["urls"] == ["https://one.example.com/a", "https://two.example.com/b?x=1", "https://three.example.com/"]
    assert result["chars"] == len(result["text"])
    lines = result["text"].split("\n")
    assert lines[0] == "1. First hit" and lines[1] == "   https://one.example.com/a"
    assert lines[2] == "   " + ("snippet one " + "s" * 600)[:500]  # snippets are cut at 500 characters
    assert lines[3] == "   published: 2026-05-01T00:00:00"
    assert "   snippet two" in lines and "javascript" not in result["text"] and "blocked" not in result["text"]
    assert "5." not in result["text"] and "3. https://three.example.com/" in result["text"]


def test_searxng_hit_shape_and_max_results():
    async def go(max_results):
        handler = lambda request: httpx.Response(200, json={"results": RESULTS})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            provider = websearch.SearxngProvider("http://127.0.0.1:8888/", http=http,
                                                 allow_private=frozenset({"127.0.0.1:8888"}))
            assert (provider.name, provider.paid) == ("searxng", False)
            return await provider.search("q", max_results=max_results, time_range=None)

    hits = asyncio.run(go(10))
    assert hits[0] == {"title": "First hit", "url": "https://one.example.com/a", "snippet": ("snippet one " + "s" * 600)[:500],
                       "published": "2026-05-01T00:00:00", "source": "duck"}
    assert hits[1]["published"] is None and len(hits) == 4
    assert len(asyncio.run(go(2))) == 2


def test_max_results_is_bounded_by_the_setting(kit):
    searx(kit, [{"title": f"t{n}", "url": f"https://r{n}.example.com/", "content": "c"} for n in range(12)])
    kit.settings.set(search__max_results=3)
    assert len(run_tool(kit, "web_search", {"query": "q"})["urls"]) == 3
    assert len(run_tool(kit, "web_search", {"query": "q", "max_results": 2})["urls"]) == 2
    assert len(run_tool(kit, "web_search", {"query": "q", "max_results": 10})["urls"]) == 3


@pytest.mark.parametrize("arguments", [
    {}, {"query": ""}, {"query": "   "}, {"query": "x" * 401}, {"query": 5}, {"query": "q", "max_results": 0},
    {"query": "q", "max_results": 11}, {"query": "q", "max_results": "3"}, {"query": "q", "max_results": True},
    {"query": "q", "time_range": "week"},
])
def test_bad_search_arguments_are_tool_errors_and_nothing_is_sent(arguments, kit):
    seen = searx(kit)
    result = run_tool(kit, "web_search", arguments)
    assert result["ok"] is False and result["error"]["code"] == "bad_arguments" and seen == []
    assert result["data_class"] == "internal" and result["urls"] == []


def test_search_failures_never_carry_the_upstream_body(kit):
    searx(kit, status=500)
    result = run_tool(kit, "web_search", {"query": "q"})
    assert (result["ok"], result["text"]) == (False, "the search provider answered 500")
    assert result["error"] == {"code": "search_failed", "message": "the search provider answered 500"}
    kit.router.add("searx.example.com", lambda r: httpx.Response(200, text="<html>no json here</html>"))
    assert run_tool(kit, "web_search", {"query": "q"})["text"] == "the search provider did not answer with results"
    kit.router.remove("searx.example.com")
    assert run_tool(kit, "web_search", {"query": "q"})["text"] == "the search provider could not be reached"


def test_a_private_searxng_instance_must_be_named_in_the_allow_list(kit):
    seen = searx(kit, host="searx.internal:8080")
    kit.resolver.table["searx.internal"] = ["10.0.0.7"]
    kit.settings.set(search__searxng_url="http://searx.internal:8080")
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["ok"] is False and result["error"]["code"] == "url_not_allowed" and seen == []
    kit.toolbox = None
    kit.allow = frozenset({"searx.internal:8080"})
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["ok"] is True and str(seen[0].url).startswith("http://10.0.0.7:8080/search?")
    kit.settings.set(search__searxng_url="")
    assert run_tool(kit, "web_search", {"query": "q"})["error"]["code"] == "not_configured"


# ---- the deployment's own instance (SEARXNG_URL) ----------------------------------------------------------
OWN = "http://127.0.0.1:3520"


def own_searx(kit, results=RESULTS, **answer):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"query": "q", "number_of_results": 0, "results": results, "answers": [],
                                         "corrections": [], "infoboxes": [], "suggestions": [],
                                         "unresponsive_engines": [], **answer})

    kit.serve("127.0.0.1:3520", handler, ip=None)
    kit.searxng_url = OWN
    kit.settings.set(search__provider="searxng", search__searxng_url="")
    return seen


def test_the_deployments_own_searxng_is_reached_on_loopback_without_an_allow_list_entry(kit):
    seen = own_searx(kit)
    assert kit.allow == frozenset()
    result = run_tool(kit, "web_search", {"query": "what is new?", "time_range": "day"})
    assert result["ok"] is True and result["urls"][0] == "https://one.example.com/a"
    request = seen[0]
    assert request.method == "GET" and str(request.url).startswith("http://127.0.0.1:3520/search?")
    assert request.headers["host"] == "127.0.0.1:3520" and request.headers["connection"] == "close"
    assert parse_qs(urlsplit(str(request.url)).query) == {"q": ["what is new?"], "format": ["json"], "time_range": ["day"]}
    assert kit.resolver.calls == []  # an address, vetted as written: nothing is resolved
    out = asyncio.run(kit.toolbox.test_search("what"))
    assert (out["ok"], out["provider"], len(out["results"])) == (True, "searxng", 3)


def test_the_own_instance_is_open_to_the_search_provider_only(kit, fake_mcp):
    seen = own_searx(kit, [{"title": "Inward", "url": f"{OWN}/search?q=x&format=json", "content": "c"},
                           {"title": "Inward too", "url": "https://127.0.0.1:3520/", "content": "c"}])
    kit.settings.set(search__fetch_enabled=True)
    found = run_tool(kit, "web_search", {"query": "q"})
    assert found["ok"] is True and len(seen) == 1
    # a result URL is fetched through the guard like any other URL, and the instance's address is not public
    for url in found["urls"] + [f"{OWN}/", f"{OWN}/config", "http://127.0.0.1:3520/search?q=x"]:
        fetched = run_tool(kit, "web_fetch", {"url": url}, known_urls=found["urls"])
        assert fetched["ok"] is False and fetched["error"]["code"] == "url_not_allowed", url
    assert len(seen) == 1
    # a URL entered in the admin UI is refused too: for the search setting ...
    kit.settings.set(search__searxng_url=OWN)
    assert run_tool(kit, "web_search", {"query": "q"})["error"]["code"] == "url_not_allowed"
    kit.settings.set(search__searxng_url="http://127.0.0.1:3521")
    assert run_tool(kit, "web_search", {"query": "q"})["error"]["code"] == "url_not_allowed"
    # ... and for an MCP server
    with pytest.raises(ToolAdminError) as info:
        asyncio.run(kit.toolbox.add_server({"name": "Inward", "url": f"{OWN}/mcp"}, "root"))
    assert info.value.code == "url_not_allowed" and len(seen) == 1


def test_a_url_entered_in_the_ui_wins_over_the_own_instance(kit):
    own = own_searx(kit)
    other = searx(kit)
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["ok"] is True and len(other) == 1 and own == []
    kit.settings.set(search__searxng_url="   ")
    assert run_tool(kit, "web_search", {"query": "q"})["ok"] is True and len(own) == 1


def test_without_an_own_instance_and_without_a_url_the_provider_is_not_configured(kit):
    kit.settings.set(search__provider="searxng")
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["error"] == {"code": "not_configured", "message": "no SearXNG URL is configured"}


def test_searxng_with_no_results_because_its_engines_failed_is_an_error(kit):
    own_searx(kit, [], unresponsive_engines=[["duckduckgo", "timeout"], ["brave", "too many requests"]])
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["ok"] is False and result["error"]["code"] == "search_failed"
    assert "engines did not answer" in result["text"] and "duckduckgo" not in result["text"]
    kit.toolbox = None
    own_searx(kit, [])  # no results and no failed engine: nothing was found
    assert run_tool(kit, "web_search", {"query": "q"})["text"] == "No results."
    kit.toolbox = None
    own_searx(kit, RESULTS[:1], unresponsive_engines=[["brave", "timeout"]])  # some engines failing is normal
    assert run_tool(kit, "web_search", {"query": "q"})["ok"] is True


def test_searxng_answer_in_the_shape_of_the_real_api():
    """The JSON of `GET /search?format=json` as SearXNG's result writer produces it, with the fields the
    provider does not read. Written from memory of its source, not captured from a live instance (section 22)."""
    answer = {
        "query": "llama.cpp", "number_of_results": 0,
        "results": [
            {"url": "https://example.com/llama.cpp", "title": "llama.cpp", "content": "LLM inference in C/C++",
             "publishedDate": None, "thumbnail": "", "engine": "duckduckgo", "template": "default.html",
             "parsed_url": ["https", "example.com", "/llama.cpp", "", "", ""], "img_src": "", "priority": "",
             "engines": ["duckduckgo", "brave"], "positions": [1, 2], "score": 4.0, "category": "general"},
            {"url": "https://news.example.com/a", "title": "Release", "content": "b9999 is out",
             "publishedDate": "2026-05-01T12:30:00", "engine": "brave", "engines": ["brave"], "positions": [3],
             "score": 0.33, "category": "general", "pubdate": "2026-05-01 12:30:00"},
        ],
        "answers": [], "corrections": [], "infoboxes": [{"infobox": "llama.cpp", "content": "x", "urls": []}],
        "suggestions": ["llama.cpp server"], "unresponsive_engines": [["mojeek", "timeout"]],
    }

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer))) as http:
            provider = websearch.SearxngProvider(OWN, http=http, allow_private=frozenset({"127.0.0.1:3520"}))
            return await provider.search("llama.cpp", max_results=5, time_range=None)

    assert asyncio.run(go()) == [
        {"title": "llama.cpp", "url": "https://example.com/llama.cpp", "snippet": "LLM inference in C/C++",
         "published": None, "source": "duckduckgo"},
        {"title": "Release", "url": "https://news.example.com/a", "snippet": "b9999 is out",
         "published": "2026-05-01T12:30:00", "source": "brave"}]


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:3520", "127.0.0.1:3520"), ("https://Search.Example.com/", "search.example.com:443"),
    ("http://searxng/", "searxng:80"), ("", None), ("127.0.0.1:3520", None), ("ftp://search.example.com", None),
    ("http://[::1]:3520", "::1:3520"),  # never matches: the guard refuses every IPv6 literal first
])
def test_hostport_spells_a_url_as_the_guard_does(url, expected):
    assert websearch.hostport(url) == expected


# ---- tavily, its key and the daily cap -------------------------------------------------------------------
def tavily(kit):
    seen = []

    def handler(request):
        seen.append(request)
        if request.headers.get("authorization") != "Bearer tvly-test-key":
            return httpx.Response(401, json={"detail": "secret upstream body"})
        return httpx.Response(200, json={"results": [
            {"title": "T1", "url": "https://t1.example.com/", "content": "c1", "published_date": "2026-01-02", "score": 0.9},
            {"title": "T2", "url": "https://t2.example.com/", "content": "c2"}]})

    kit.serve("api.tavily.com", handler)
    kit.settings.set(search__provider="tavily")
    return seen


def test_tavily_request_and_mapping(kit, public_ip):
    seen = tavily(kit)
    toolbox = kit.build()
    assert toolbox.set_search_secret("tavily", "tvly-test-key", "alice") == {"provider": "tavily", "has_secret": True}
    path = kit.secrets_dir / "search-tavily.key"
    assert path.read_text() == "tvly-test-key\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert kit.audit[-1] == ("alice", "search.secret.set", {"provider": "tavily"})
    result = run_tool(kit, "web_search", {"query": "news", "max_results": 2})
    request = seen[0]
    assert request.method == "POST" and request.url.host == public_ip and request.url.path == "/search"
    assert request.headers["host"] == "api.tavily.com" and request.headers["authorization"] == "Bearer tvly-test-key"
    assert json.loads(request.content) == {"query": "news", "max_results": 2}
    assert result["ok"] is True and result["urls"] == ["https://t1.example.com/", "https://t2.example.com/"]
    assert "published: 2026-01-02" in result["text"] and "tvly" not in json.dumps(result)


def test_tavily_without_its_key(kit):
    seen = tavily(kit)
    result = run_tool(kit, "web_search", {"query": "q"})
    assert result["ok"] is False and result["error"]["code"] == "no_secret" and seen == []
    with pytest.raises(ToolAdminError) as info:
        asyncio.run(kit.toolbox.test_search("q"))
    assert (info.value.code, info.value.status) == ("no_secret", 400)
    assert not (kit.state_dir / "tools" / "search-usage.json").exists()  # nothing was counted


@pytest.mark.parametrize("provider,key", [("searxng", "k"), ("off", "k"), ("nope", "k"), ("tavily", ""),
                                          ("tavily", "has space"), ("tavily", "x" * 4097), ("tavily", "k\n"), ("tavily", 5)])
def test_set_search_secret_refuses(provider, key, kit):
    with pytest.raises(ToolAdminError) as info:
        kit.build().set_search_secret(provider, key, "alice")
    assert info.value.code == "bad_request" and list(kit.secrets_dir.iterdir()) == []


def test_a_paid_provider_is_capped_per_utc_day_for_the_whole_app(kit):
    seen = tavily(kit)
    kit.settings.set(search__daily_calls=3)
    kit.build().set_search_secret("tavily", "tvly-test-key", "alice")
    kit.clock.now = 1_800_000_000.0 - 1_800_000_000.0 % 86400 + 86400 - 10  # ten seconds before midnight UTC
    for n in range(3):
        assert run_tool(kit, "web_search", {"query": "q"}, user_id=f"user{n}")["ok"] is True
    usage_file = kit.state_dir / "tools" / "search-usage.json"
    usage = json.loads(usage_file.read_text())
    assert usage["calls"] == 3 and stat.S_IMODE(usage_file.stat().st_mode) == 0o600
    result = run_tool(kit, "web_search", {"query": "q"}, user_id="bob")
    assert result["ok"] is False and result["error"]["code"] == "daily_cap" and "daily limit of 3" in result["text"]
    assert len(seen) == 3  # the fourth call never left
    assert asyncio.run(kit.toolbox.test_search("q"))["ok"] is False  # the admin's test counts as well
    asyncio.run(kit.toolbox.aclose())
    kit.toolbox = None  # the count is in the state directory: a restart does not reset it
    assert run_tool(kit, "web_search", {"query": "q"})["error"]["code"] == "daily_cap"
    kit.clock.advance(20)  # the next UTC day
    assert run_tool(kit, "web_search", {"query": "q"})["ok"] is True
    assert json.loads(usage_file.read_text())["calls"] == 1


def test_a_free_provider_is_not_counted(kit):
    searx(kit)
    kit.settings.set(search__daily_calls=1)
    for _ in range(3):
        assert run_tool(kit, "web_search", {"query": "q"})["ok"] is True
    assert not (kit.state_dir / "tools" / "search-usage.json").exists()


def test_the_search_test_of_the_admin_page(kit):
    toolbox = kit.build()
    assert asyncio.run(toolbox.test_search("q")) == {"ok": False, "provider": "off", "results": [],
                                                     "error": "web search is switched off"}
    searx(kit)
    out = asyncio.run(toolbox.test_search("what"))
    assert (out["ok"], out["provider"], out["error"]) == (True, "searxng", None)
    assert len(out["results"]) == 3 and set(out["results"][0]) == {"title", "url", "snippet", "published", "source"}
    searx(kit, status=503)
    assert asyncio.run(toolbox.test_search("what")) == {"ok": False, "provider": "searxng", "results": [],
                                                        "error": "the search provider answered 503"}
    for query in ("", "x" * 401, None):
        with pytest.raises(ToolAdminError):
            asyncio.run(toolbox.test_search(query))


# ---- web_fetch -----------------------------------------------------------------------------------------
PAGE = """<!doctype html><html><head><title> The  Page
 Title </title><style>body { color: red }</style><script>var secret = "script text";</script>
<meta name="x" content="meta text"></head>
<body><h1>Heading</h1><p>First <b>bold</b> paragraph with a <a href="/rel/link?a=1">relative link</a>
and an <a href="https://other.example.com/x">absolute one</a>, a <a href="javascript:alert(1)">bad one</a>
and <a href="https://bare.example.com/">https://bare.example.com/</a>.</p>
<div hidden>hidden attribute <p>nested hidden</p></div><div style="display: none">display none <div>inner</div> tail</div>
<span style="visibility:hidden">invisible</span><p aria-hidden="true">aria hidden</p>
<input type="hidden" value="x"><noscript>noscript text</noscript><template>template text</template>
<ul><li>one</li><li>two &amp; three</li></ul><p>Last<br>line</p><img src="x.png" alt="alt"></body></html>"""


def pages(kit, table, host="site.example.com"):
    seen = []

    def handler(request):
        seen.append(request)
        entry = table.get(request.url.path)
        if entry is None:
            return httpx.Response(404, text="secret upstream body")
        return entry(request) if callable(entry) else entry

    kit.serve(host, handler)
    kit.settings.set(search__fetch_enabled=True)
    return seen


def html(body=PAGE, content_type="text/html; charset=utf-8", status=200):
    return httpx.Response(status, headers={"content-type": content_type}, content=body.encode("utf-8"))


def redirect(to, status=302):
    return httpx.Response(status, headers={"location": to})


def test_html_to_text():
    title, text = webfetch.html_to_text(PAGE, "https://site.example.com/dir/page")
    assert title == "The Page Title"
    assert text.split("\n") == [
        "Heading", "",
        "First bold paragraph with a relative link (https://site.example.com/rel/link?a=1) and an absolute one "
        "(https://other.example.com/x), a bad one and https://bare.example.com/.", "",
        "one", "", "two & three", "", "Last", "line"]
    for gone in ("script text", "color: red", "hidden", "display none", "inner", "tail", "invisible", "noscript",
                 "template text", "meta text", "javascript"):
        assert gone not in text
    assert webfetch.html_to_text("<p>unclosed <b>tags <script>x", "https://a.example.com/") == ("", "unclosed tags")
    assert webfetch.html_to_text("plain \x00 text \u202e", "https://a.example.com/")[1] == "plain text"


def test_fetch_returns_the_final_url_the_title_and_the_text(kit, public_ip):
    seen = pages(kit, {"/dir/page": html()})
    result = run_tool(kit, "web_fetch", {"url": "https://Site.Example.com/dir/page?x=1#top"})
    assert (result["ok"], result["data_class"], result["urls"], result["error"]) == (True, "external", [], None)
    assert result["text"].startswith("URL: https://site.example.com/dir/page?x=1\nTitle: The Page Title\n\nHeading\n")
    request = seen[0]
    assert request.url.host == public_ip and request.headers["host"] == "site.example.com"
    assert request.extensions["sni_hostname"] == "site.example.com" and request.url.raw_path == b"/dir/page?x=1"
    assert "cookie" not in request.headers and "authorization" not in request.headers


@pytest.mark.parametrize("content_type,body,expected", [
    ("text/plain", "just text", "just text"),
    ("text/markdown; charset=utf-8", "# md", "# md"),
    ("application/json", '{"a":[1,2]}', '{\n "a": [\n  1,\n  2\n ]\n}'),
    ("application/json", "not json", "not json"),
    ("application/xml", "<a><b>x</b></a>", "<a><b>x</b></a>"),
    ("application/xhtml+xml", "<html><body><p>x<script>no</script></p></body></html>", "x"),
    ("TEXT/HTML", "<p>caps</p>", "caps"),
    ("text/plain; charset=latin-1", "caf\u00e9", None),
    ("text/plain; charset=no-such-charset", "ok", "ok"),
])
def test_fetch_content_types(content_type, body, expected, kit):
    raw = body.encode("latin-1") if "latin-1" in content_type else body.encode("utf-8")
    pages(kit, {"/x": httpx.Response(200, headers={"content-type": content_type}, content=raw)})
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/x"})
    assert result["ok"] is True
    assert result["text"].split("\n\n", 1)[1] == (expected if expected is not None else "caf\u00e9")
    assert result["text"].startswith("URL: https://site.example.com/x\nTitle: (none)\n\n")


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "application/octet-stream", "text/css",
                                          "application/javascript", "", "multipart/form-data"])
def test_fetch_refuses_other_content_types(content_type, kit):
    headers = {"content-type": content_type} if content_type else {}
    pages(kit, {"/x": httpx.Response(200, headers=headers, content=b"\x89PNG data")})
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/x"})
    assert result["ok"] is False and result["error"]["code"] == "content_type" and "PNG" not in result["text"]
    assert result["data_class"] == "internal"


def test_fetch_follows_at_most_three_redirects_by_hand(kit):
    seen = pages(kit, {"/a": redirect("/b", 301), "/b": redirect("https://site.example.com/c", 307),
                       "/c": redirect("d", 308), "/d": html("<title>D</title><p>done</p>"),
                       "/loop": redirect("/loop"), "/four": redirect("/a"), "/nowhere": httpx.Response(302)})
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/a"})
    assert result["ok"] is True and result["text"] == "URL: https://site.example.com/d\nTitle: D\n\ndone"
    assert [r.url.path for r in seen] == ["/a", "/b", "/c", "/d"]
    seen.clear()
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/four"})
    assert result["ok"] is False and result["error"]["code"] == "too_many_redirects"
    assert [r.url.path for r in seen] == ["/four", "/a", "/b", "/c"]
    seen.clear()
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/loop"})["error"]["code"] == "too_many_redirects"
    assert len(seen) == 4
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/nowhere"})["ok"] is False


@pytest.mark.parametrize("location,reaches", [
    ("https://inside.example.com/secret", False),      # resolves to a private address
    ("http://site.example.com/plain", False),          # plain http
    ("https://10.0.0.5/admin", False),                 # an IP literal
    ("https://169.254.169.254/latest/meta-data/", False),
    ("https://[::1]/", False),
    ("https://user:pw@site.example.com/x", False),
    ("file:///etc/passwd", False),
    ("//inside.example.com/x", False),
    ("https://blocked.example.com/x", False),
    ("https://friend.example.com/ok", True),
])
def test_every_redirect_is_vetted_again(location, reaches, kit):
    seen = pages(kit, {"/start": redirect(location)})
    inner = pages(kit, {"/secret": html("<p>internal page</p>"), "/x": html("<p>internal page</p>")},
                  host="inside.example.com")
    kit.resolver.table["inside.example.com"] = ["10.0.0.5"]
    friend = pages(kit, {"/ok": html("<p>fine</p>")}, host="friend.example.com")
    blocked = pages(kit, {"/x": html("<p>blocked page</p>")}, host="blocked.example.com")
    kit.settings.set(search__blocked_domains=["blocked.example.com"])
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/start"})
    assert result["ok"] is reaches and len(seen) == 1 and inner == [] and blocked == []
    assert len(friend) == (1 if reaches else 0)
    if not reaches:
        assert result["error"]["code"] in ("url_not_allowed", "blocked_domain") and "internal page" not in result["text"]


@pytest.mark.parametrize("url", [
    "http://site.example.com/x", "https://10.1.1.1/x", "https://127.0.0.1:8443/", "https://[::1]/x",
    "ftp://site.example.com/x", "https://u:p@site.example.com/x", "site.example.com/x", "https://nowhere.example.com/",
])
def test_fetch_refuses_urls_the_guard_refuses(url, kit):
    seen = pages(kit, {"/x": html()})
    result = run_tool(kit, "web_fetch", {"url": url})
    assert result["ok"] is False and result["error"]["code"] == "url_not_allowed" and seen == []
    assert result["text"].startswith("this URL may not be fetched: ")


def test_http_is_fetched_only_for_a_host_and_port_of_the_allow_list(kit):
    kit.allow = frozenset({"127.0.0.1:9000"})
    seen = pages(kit, {"/page": html("<p>local demo page</p>")}, host="127.0.0.1:9000")
    result = run_tool(kit, "web_fetch", {"url": "http://127.0.0.1:9000/page"})
    assert result["ok"] is True and "local demo page" in result["text"] and str(seen[0].url) == "http://127.0.0.1:9000/page"
    assert run_tool(kit, "web_fetch", {"url": "http://127.0.0.1:9001/page"})["error"]["code"] == "url_not_allowed"


def test_fetch_reads_at_most_2_mib(kit):
    sent = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                sent.append(1)
                yield b"word " * 13108  # 65,540 bytes

    pages(kit, {"/big": lambda r: httpx.Response(200, headers={"content-type": "text/plain"}, stream=Endless())})
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/big"})
    assert result["ok"] is True and result["truncated"] is True
    assert len(sent) == 32  # 2 MiB reached inside the 32nd chunk: nothing after it was read
    assert result["chars"] == len("URL: https://site.example.com/big\nTitle: (none)\n\n") + 20000


def test_max_chars_and_the_setting_bound_the_text(kit):
    pages(kit, {"/long": html("<p>" + "word " * 10000 + "</p>")})
    head = len("URL: https://site.example.com/long\nTitle: (none)\n\n")
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/long"})
    assert (result["chars"], result["truncated"]) == (head + 20000, True)
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/long", "max_chars": 500})
    assert (result["chars"], result["truncated"]) == (head + 500, True)
    kit.settings.set(search__fetch_max_chars=1000)
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/long", "max_chars": 20000})["chars"] == head + 1000
    for bad in (499, 20001, "500", 1.5, False):
        result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/long", "max_chars": bad})
        assert result["error"]["code"] == "bad_arguments"
    for bad in ({}, {"url": ""}, {"url": 5}, {"url": "https://site.example.com/" + "a" * 2000}):
        assert run_tool(kit, "web_fetch", bad)["error"]["code"] == "bad_arguments"


def test_fetch_failures(kit):
    pages(kit, {"/500": httpx.Response(500, text="secret upstream body")})
    result = run_tool(kit, "web_fetch", {"url": "https://site.example.com/500"})
    assert (result["ok"], result["text"]) == (False, "the page answered 500")
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/none"})["text"] == "the page answered 404"
    kit.settings.set(search__blocked_domains=["example.com"])
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/500"})["error"]["code"] == "blocked_domain"
    kit.settings.set(search__blocked_domains=[])
    kit.router.remove("site.example.com")
    assert run_tool(kit, "web_fetch", {"url": "https://site.example.com/x"})["text"] == "the page could not be reached"


def test_fetch_gives_up_after_its_total_time():
    async def hang(request):
        await asyncio.sleep(30)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(hang)) as http:
            await webfetch.fetch(http, "http://127.0.0.1:9000/", allow_private=frozenset({"127.0.0.1:9000"}), total_s=0.05)

    with pytest.raises(webfetch.FetchError) as info:
        asyncio.run(go())
    assert info.value.code == "timeout"


def test_a_tool_that_was_switched_off_after_the_run_got_its_list_is_refused(kit):
    pages(kit, {"/x": html()})
    searx(kit)
    toolbox = kit.build()
    ctx = kit.ctx()
    asyncio.run(toolbox.list_tools(ctx))
    kit.settings.set(search__fetch_enabled=False, search__provider="off")
    assert asyncio.run(toolbox.call(ctx, "web_fetch", {"url": "https://site.example.com/x"}))["error"]["code"] == "fetch_off"
    assert asyncio.run(toolbox.call(ctx, "web_search", {"query": "q"}))["error"]["code"] == "search_off"
