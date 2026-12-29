"""logs.reader_only: the log connection is in no run's list and answers no run (ARCHITECTURE.md, 9.14)."""

import asyncio

import pytest


def built(kit, fake_mcp, make_tool):
    for host in ("logs.example.com", "other.example.com"):
        kit.serve(host, fake_mcp(tools=[make_tool("search")]))
    entry = lambda slug, host: {"slug": slug, "name": slug, "url": f"https://{host}/mcp", "token": "t", "kind": "external"}  # noqa: E731
    return kit.build([entry("ext-logs", "logs.example.com"), entry("ext-other", "other.example.com")])


def names(result):
    offered, withheld = result
    return {t["name"] for t in offered}, {(w["name"], w["reason"]) for w in withheld}


def test_the_connection_is_closed_for_every_run(kit, fake_mcp, make_tool):
    async def go():
        box = built(kit, fake_mcp, make_tool)
        ctx = kit.ctx()
        off, _ = names(await box.list_tools(ctx))
        assert off == {"ext-logs__search", "ext-other__search"}
        kit.settings.set(**{"logs.reader_only": True})
        assert (await box.call(ctx, "ext-logs__search", {}))["error"]["code"] == "not_offered"  # a list from before
        assert names(await box.list_tools(ctx)) == (set(), {("ext-logs/*", "log_reader_only"), ("ext-other/*", "log_reader_only")})
        box.reserve_logs("ext-logs")
        assert names(await box.list_tools(ctx)) == ({"ext-other__search"}, {("ext-logs/*", "log_reader_only")})
        assert (await box.read_log("ext-logs", "search", {}))["ok"] is True
        assert (await box.read_log("ext-other", "search", {})) == {"ok": False, "text": ""}
        for slug in ("nobody", "", None):
            with pytest.raises(ValueError):
                box.reserve_logs(slug)
        await box.aclose()

    asyncio.run(go())
