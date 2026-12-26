"""`/metrics` and `/readyz` (section 7.8): their own token, never the edge secret, 404 without the file."""

import logging

from web_harness import api_observe, contracts
from web_harness.metrics import CONTENT_TYPE


SAME_AS_EDGE = "METRICS_TOKEN_FILE holds the edge secret: /metrics and /readyz answer 401 until it holds a token of its own"


def value(samples, name, **labels) -> float:
    return samples.get((name, tuple(sorted(labels.items()))), 0.0)


def test_metrics_needs_its_own_token_and_refuses_the_edge_secret(kit):
    h = kit.harness()
    for path in ("/metrics", "/readyz"):
        ok = h.scrape(path)
        assert ok.status_code == 200, path
        assert h.scrape(path, token=None).status_code == 401  # no header at all
        # the edge secret is not the token, wherever it is presented, and no user header helps
        for headers in (
            {"Authorization": f"Bearer {kit.EDGE_SECRET}"},
            {"X-Harness-Edge-Auth": kit.EDGE_SECRET},
            {"X-Harness-Edge-Auth": kit.EDGE_SECRET, "X-Forwarded-User": "root-admin"},
            {"X-Harness-Edge-Auth": kit.EDGE_SECRET, "Authorization": f"Bearer {kit.EDGE_SECRET}",
             "X-Forwarded-User": "root-admin", "X-Forwarded-Groups": "harness-admins"},
            {"Authorization": f"Basic {kit.METRICS_TOKEN}"},
            {"Authorization": kit.METRICS_TOKEN},
            {"Authorization": f"Bearer {kit.METRICS_TOKEN}x"},
            {"Authorization": f"Bearer {kit.METRICS_TOKEN[:-1]}"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer caf\u00e9".encode("utf-8")},
        ):  # fmt: skip
            r = h.client.get(path, headers=headers)
            assert r.status_code == 401, (path, headers)
            assert r.json()["error"]["code"] == "no_edge_auth" and r.headers["www-authenticate"] == "Bearer"
            assert "harness_" not in r.text and kit.METRICS_TOKEN not in r.text
        # the token in a query string or a cookie is not the header
        assert h.client.get(f"{path}?token={kit.METRICS_TOKEN}").status_code == 401
        assert h.client.post(path, headers={"Authorization": f"Bearer {kit.METRICS_TOKEN}"}).status_code == 405
    ok = h.scrape("/metrics", **{"authorization": f"bearer {kit.METRICS_TOKEN}"})  # the scheme is case-insensitive
    assert ok.status_code == 200
    assert ok.headers["content-type"] == CONTENT_TYPE == "text/plain; version=0.0.4; charset=utf-8"
    assert ok.headers["cache-control"] == "no-store" and ok.headers["x-content-type-options"] == "nosniff"
    samples = kit.parse(ok.text)
    assert value(samples, "harness_build_info", version="0.2.0") == 1
    # the scrape token opens nothing else
    for path in ("/api/v1/me", "/api/v1/catalogue", "/", "/api/v1/turns/t_00000000000000aa/trace"):
        assert h.scrape(path).status_code == 401, path
    # the file is read when asked: a rotated token works at once, the old one no longer
    new = "rotated-" + kit.METRICS_TOKEN
    h.token_file.write_text(new + "\n", encoding="utf-8")
    assert h.scrape("/metrics").status_code == 401 and h.scrape("/metrics", token=new).status_code == 200


def test_a_token_file_that_holds_the_edge_secret_opens_nothing(kit, caplog):
    """7.8: a request that presents the edge secret is 401 like any wrong token, also when the token file
    was given the edge secret (or METRICS_TOKEN_FILE names the edge auth file). The log says so once."""
    with caplog.at_level(logging.INFO, logger="web_harness"):
        h = kit.harness()
        assert h.scrape("/metrics").status_code == 200
        assert not [r for r in caplog.records if r.getMessage() == SAME_AS_EDGE]
        h.token_file.write_text(kit.EDGE_SECRET + "\n", encoding="utf-8")  # the file is read when asked
        for _ in range(2):
            for path in ("/metrics", "/readyz"):
                for token in (kit.EDGE_SECRET, kit.METRICS_TOKEN):
                    r = h.scrape(path, token=token)
                    assert r.status_code == 401 and r.json()["error"]["code"] == "no_edge_auth", (path, token)
                    assert "harness_" not in r.text and kit.EDGE_SECRET not in r.text
        said = [r for r in caplog.records if r.getMessage() == SAME_AS_EDGE]
        assert len(said) == 1 and said[0].levelno == logging.ERROR
        assert kit.EDGE_SECRET not in caplog.text
        # a token of its own again: the routes answer, and a later mistake is logged again
        h.token_file.write_text(kit.METRICS_TOKEN + "\n", encoding="utf-8")
        assert h.scrape("/metrics").status_code == 200 and h.scrape("/readyz").status_code == 200
        h.token_file.write_text(kit.EDGE_SECRET + "\n", encoding="utf-8")
        assert h.scrape("/metrics", token=kit.EDGE_SECRET).status_code == 401
        assert len([r for r in caplog.records if r.getMessage() == SAME_AS_EDGE]) == 2
        caplog.clear()
        # METRICS_TOKEN_FILE pointing at the edge auth file: said at start, and 401 from the first request
        other = kit.harness(token=None, env={"METRICS_TOKEN_FILE": str(kit.tmp_path / "app0" / "edge-auth")})
        assert len([r for r in caplog.records if r.getMessage() == SAME_AS_EDGE]) == 1
        for path in ("/metrics", "/readyz"):
            assert other.scrape(path, token=kit.EDGE_SECRET).status_code == 401
        assert other.get("/api/v1/me").status_code == 200  # the app itself runs


def test_metrics_and_readyz_are_404_without_the_token_file(kit, caplog):
    with caplog.at_level(logging.INFO, logger="web_harness"):
        h = kit.harness(token=None)
        for path in ("/metrics", "/readyz"):
            for headers in ({}, {"Authorization": f"Bearer {kit.METRICS_TOKEN}"},
                            {"Authorization": f"Bearer {kit.EDGE_SECRET}"},
                            {"X-Harness-Edge-Auth": kit.EDGE_SECRET, "X-Forwarded-User": "root-admin"}):  # fmt: skip
                r = h.client.get(path, headers=headers)
                assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", (path, headers)
    said = [r for r in caplog.records if r.name == "web_harness.observe" and "METRICS_TOKEN_FILE" in r.getMessage()]
    assert len(said) == 1  # once, at start, however often the routes are asked

    # a file shorter than 32 characters is no token: an empty or short bearer must never match it
    for content in ("", "short", "x" * 31):
        short = kit.harness(token=None, env={"METRICS_TOKEN_FILE": str(kit.tmp_path / "short-token")})
        (kit.tmp_path / "short-token").write_text(content, encoding="utf-8")
        for token in (content, "", kit.METRICS_TOKEN):
            assert short.scrape("/metrics", token=token).status_code == 404
            assert short.scrape("/readyz", token=token).status_code == 404
    # a file that appears later switches the routes on without a restart
    (kit.tmp_path / "short-token").write_text(kit.METRICS_TOKEN, encoding="utf-8")
    assert short.scrape("/metrics").status_code == 200
    # /healthz stays a constant ok either way
    assert h.client.get("/healthz").status_code == 200


def test_metrics_shows_what_the_app_did(kit):
    h = kit.harness()
    cid = h.conversation(mode="orchestrator", model="frontier/claude-fable-5-2")
    h.run(cid, kit.script("turn-orchestrator"))
    h.run(cid, kit.script("turn-swarm"), swarm={"team": "review-panel"})

    def refuse(request):
        raise contracts.EngineRefusal("context_full", "the history no longer fits the model")

    h.engine.check_turn = refuse
    refused = h.request("POST", f"/api/v1/conversations/{cid}/turns", body={"text": "x", "client_id": "c1"})
    assert refused.status_code == 409
    del h.engine.check_turn
    samples = kit.parse(h.scrape().text)
    assert value(samples, "harness_turns_started_total", mode="orchestrator") == 1
    assert value(samples, "harness_turns_started_total", mode="swarm") == 1
    assert value(samples, "harness_turns_completed_total", mode="orchestrator", status="completed") == 1
    assert value(samples, "harness_turns_completed_total", mode="swarm", status="completed") == 1
    assert value(samples, "harness_turn_refusals_total", code="context_full") == 1
    assert value(samples, "harness_model_failovers_total", from_model="other", to_model="coder", reason="not_answering") == 1
    assert value(samples, "harness_metrics_errors_total") == 0
    # the gauges are read at scrape time: the core's own and the engine's routing view
    assert value(samples, "harness_turns_running") == 0 and value(samples, "harness_hub_turns_in_memory") == 2
    assert value(samples, "harness_sse_clients") == 0
    assert value(samples, "harness_runs_running", role="root") == 0
    for model in ("coder", "frontier/claude-fable-5-2"):
        assert value(samples, "harness_model_up", model=model) == 1
        assert value(samples, "harness_model_held", model=model) == 0
        assert ("harness_model_breaker_transitions_total", (("model", model), ("to", "down"))) in samples
    assert value(samples, "harness_gateway_unreachable") == 0
    # an admin's hold shows at the next scrape
    held = h.request("POST", "/api/v1/admin/routing/hold", "root-admin", body={"model": "coder", "hold": "down"})
    assert held.status_code == 200, held.text
    samples = kit.parse(h.scrape().text)
    assert value(samples, "harness_model_up", model="coder") == 0 and value(samples, "harness_model_held", model="coder") == 1


def test_readyz_reports_store_gateway_key_models_and_servers(kit):
    h = kit.harness()
    r = h.scrape("/readyz")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"store", "gateway", "key", "models", "servers"}
    assert body["store"] == "ok" and body["key"] == "present"
    assert body["gateway"] == "unknown"  # no price read yet
    assert body["models"] == {"coder": "up", "frontier/claude-fable-5-2": "up"}
    assert body["servers"] == {}

    view = h.engine.routing()
    view["gateway"] = {"in_flight": 0, "limit": 8, "prices_age_s": 12.5, "unreachable": False}
    view["models"][0]["health"]["state"] = "down"
    view["models"][1]["health"]["state"] = "probing"
    h.engine.view = view

    async def status():
        return [
            {"slug": "telemetry", "name": "Telemetry", "kind": "builtin", "state": "ok", "tools": 3, "detail": None},
            {"slug": "ext-sectel", "name": "External: sectel", "kind": "external", "state": "auth_failed", "tools": 0,
             "detail": "the server at https://sectel.example.com refused the token"},
            {"slug": "docs", "name": "Docs search", "kind": "onboarded", "state": "ok", "tools": 1, "detail": None},
        ]  # fmt: skip

    h.toolbox.status = status
    body = h.scrape("/readyz").json()
    assert body["gateway"] == "ok"
    assert body["models"] == {"coder": "down", "frontier/claude-fable-5-2": "probing"}  # a model down is not "not ready"
    assert body["servers"] == {"telemetry": "ok", "ext-sectel": "auth_failed"}  # built-in and external only, no detail
    assert h.scrape("/readyz").status_code == 200

    view["gateway"]["prices_age_s"] = 1_801.0
    assert h.scrape("/readyz").json()["gateway"] == "error"
    view["gateway"].update(prices_age_s=3.0, unreachable=True)
    r = h.scrape("/readyz")
    assert r.json()["gateway"] == "error" and r.status_code == 200  # only the store and the key make it 503

    # the gateway states, as a table
    for gateway, expected in (
        ({"prices_age_s": None, "unreachable": False}, "unknown"),
        ({"prices_age_s": 0.0, "unreachable": False}, "ok"),
        ({"prices_age_s": 1_800.0, "unreachable": False}, "ok"),
        ({"prices_age_s": 1_800.5, "unreachable": False}, "error"),
        ({"prices_age_s": None, "unreachable": True}, "error"),
        ({"prices_age_s": "soon", "unreachable": False}, "error"),
    ):
        assert api_observe.gateway_state({"gateway": gateway}) == expected, gateway
    assert api_observe.gateway_state({}) == "unknown"

    # a toolbox or an engine that raises never fails the probe
    async def broken():
        raise RuntimeError("no status")

    h.toolbox.status = broken
    h.engine.routing = lambda: 1 / 0
    r = h.scrape("/readyz")
    assert r.status_code == 200 and r.json()["servers"] == {} and r.json()["models"] == {}
    assert r.json()["gateway"] == "unknown"


def test_readyz_is_503_without_the_key_or_the_store(kit):
    key = kit.tmp_path / "litellm-key"
    h = kit.harness(env={"LITELLM_KEY_FILE": str(key)})
    # the development engine needs no key; the native engine does
    assert h.scrape("/readyz").status_code == 200
    object.__setattr__(h.core.config, "engine", "native")
    r = h.scrape("/readyz")
    assert r.status_code == 503 and r.json()["key"] == "missing" and r.json()["store"] == "ok"
    key.write_text("sk-CANARYKEY-not-a-real-key\n", encoding="utf-8")
    r = h.scrape("/readyz")
    assert r.status_code == 200 and r.json()["key"] == "present" and "CANARYKEY" not in r.text
    object.__setattr__(h.core.config, "engine", "dev")

    # a store that fails its SELECT 1 (here: one that raises) is "error", and the probe says 503
    rows = h.core.store.rows

    def failing(sql, args=()):
        if sql == "SELECT 1":
            raise RuntimeError("database is locked")
        return rows(sql, args)

    h.core.store.rows = failing
    r = h.scrape("/readyz")
    assert r.status_code == 503 and r.json()["store"] == "error" and "locked" not in r.text
    h.core.store.rows = rows
    assert h.scrape("/readyz").status_code == 200
    assert h.scrape("/readyz", token="wrong-" + kit.METRICS_TOKEN).status_code == 401


def test_an_idle_app_keeps_reading_the_prices(kit, monkeypatch):
    """7.8 and 9.8: nobody opens the page for a night, the gateway is well, and /readyz says so; when the
    gateway stops answering, the age of the last read passes the bound and it says that."""
    from web_harness import main

    monkeypatch.setattr(main, "PRICES_READ_S", 0.01)
    h = kit.harness()
    state = {"read_at": None, "answers": True, "asked": 0}

    async def catalogue():
        state["asked"] += 1
        if not state["answers"]:
            raise RuntimeError("no answer")
        state["read_at"] = h.clock()
        return {}

    def routing():
        age = None if state["read_at"] is None else h.clock() - state["read_at"]
        return {"gateway": {"in_flight": 0, "limit": 8, "prices_age_s": age, "unreachable": False}}

    h.engine.catalogue, h.engine.routing = catalogue, routing

    def after_a_quiet_time() -> str:
        h.clock.advance(1_900)
        asked = state["asked"]
        h.wait_for(lambda: state["asked"] >= asked + 2)
        return h.scrape("/readyz").json()["gateway"]

    assert after_a_quiet_time() == "ok" and after_a_quiet_time() == "ok"
    state["answers"] = False
    asked = state["asked"]
    h.wait_for(lambda: state["asked"] >= asked + 2)
    assert after_a_quiet_time() == "error"  # and a read that raises does not end the reading
