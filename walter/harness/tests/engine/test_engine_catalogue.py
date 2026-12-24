"""check_turn, the catalogue, prices and the key's budget (sections 7.3, 9.3, 9.8), and build_engine."""

import asyncio

import pytest


def refusal(kit, h, **over):
    with pytest.raises(h.contracts.EngineRefusal) as caught:
        h.engine.check_turn(kit.request(**over))
    return caught.value


def loaded(kit, **kw):
    h = kit.Harness(**kw)
    catalogue = asyncio.run(h.engine.catalogue())
    return h, catalogue


def test_the_catalogue(kit):
    h, catalogue = loaded(kit)
    assert set(catalogue) == {"models", "orchestrator", "tasks", "budget"}
    models = {m["id"]: m for m in catalogue["models"]}
    assert len(models) == 9
    assert models[kit.FABLE] == {"id": kit.FABLE, "label": "Claude Fable 5.2", "route": "frontier",
                                 "provider": "anthropic", "roles": ["single", "orchestrator", "worker"],
                                 "available": True, "reason": None,
                                 "price": {"input_per_mtok": 8.0, "output_per_mtok": 40.0}}  # fmt: skip
    assert models["coder"] == {"id": "coder", "label": "coder (local)", "route": "local", "provider": "llamacpp",
                               "roles": ["single", "worker"], "available": True, "reason": None, "price": None}  # fmt: skip
    assert catalogue["orchestrator"] == {"default": kit.FABLE, "allow_local": False}
    assert catalogue["tasks"][0] == {"type": "research", "model": "coder-fast",
                                     "description": "Find and read sources on the web and report facts with their origin."}  # fmt: skip
    assert [t["type"] for t in catalogue["tasks"]] == ["research", "logs", "code", "review", "summarise", "security"]
    assert catalogue["budget"] == {"spend_usd": 1.23, "soft_usd": 25.0, "known": True}
    assert h.gateway.info_calls == ["/v1/model/info", "/key/info"]
    assert h.engine.model_index()["problems"] == []
    assert h.engine.model_index()["index"]["worker_default"] == "coder"


def test_models_the_key_does_not_hold_and_models_without_a_price(kit):
    info = kit.model_info(["coder", kit.FABLE, "frontier/gpt-6-luna"], prices={kit.FABLE: kit.PRICES[kit.FABLE]})
    h, catalogue = loaded(kit, gateway=kit.FakeGateway(info=info))
    models = {m["id"]: m for m in catalogue["models"]}
    assert (models["coder-fast"]["available"], models["coder-fast"]["reason"]) == (False, "not_on_key")
    assert (models["frontier/claude-opus-5-6"]["available"], models["frontier/claude-opus-5-6"]["reason"]) == (False, "not_on_key")
    assert (models["frontier/gpt-6-luna"]["available"], models["frontier/gpt-6-luna"]["reason"]) == (False, "no_price")
    assert models["frontier/gpt-6-luna"]["price"] is None and models[kit.FABLE]["available"] is True
    problems = h.engine.model_index()["problems"]
    assert "coder-fast: the gateway key does not hold this model" in problems
    assert "frontier/gpt-6-luna: the gateway states no price for this frontier model" in problems
    assert refusal(kit, h, model="coder-fast").code == "model_unavailable"
    assert refusal(kit, h, model="frontier/gpt-6-luna").code == "model_unavailable"
    h.engine.check_turn(kit.request(model=kit.FABLE))


def test_an_unreadable_gateway_leaves_local_models_and_says_unknown(kit):
    h, catalogue = loaded(kit, gateway=kit.FakeGateway(info_status=403, key_status=403))
    models = {m["id"]: m for m in catalogue["models"]}
    assert models["coder"]["available"] is True
    assert (models[kit.FABLE]["available"], models[kit.FABLE]["reason"]) == (False, "no_price")
    assert catalogue["budget"] == {"spend_usd": None, "soft_usd": None, "known": False}
    assert h.engine.model_index()["problems"][0].startswith("the gateway's model list could not be read")
    assert refusal(kit, h, model=kit.FABLE).code == "model_unavailable"


def test_prices_are_read_every_ten_minutes_and_the_budget_every_minute(kit):
    async def go():
        h = kit.Harness()
        await h.engine.catalogue()
        await h.engine.catalogue()
        assert h.gateway.info_calls == ["/v1/model/info", "/key/info"]
        h.clock.now += 61
        await h.engine.catalogue()
        assert h.gateway.info_calls.count("/key/info") == 2 and h.gateway.info_calls.count("/v1/model/info") == 1
        h.clock.now += 600
        h.gateway.info = kit.model_info(["coder"])
        catalogue = await h.engine.catalogue()
        assert h.gateway.info_calls.count("/v1/model/info") == 2
        assert {m["id"]: m["available"] for m in catalogue["models"]}[kit.FABLE] is False
        await h.engine.aclose()

    asyncio.run(go())


def test_orchestrator_allow_local(kit):
    h, catalogue = loaded(kit, settings={"orchestrator.allow_local": True})
    models = {m["id"]: m for m in catalogue["models"]}
    assert models["coder"]["roles"] == ["single", "orchestrator", "worker"]
    assert catalogue["orchestrator"]["allow_local"] is True
    h.engine.check_turn(kit.request(mode="orchestrator", model="coder"))
    h, _ = loaded(kit)
    error = refusal(kit, h, mode="orchestrator", model="coder")
    assert error.code == "model_unavailable" and "orchestrator.allow_local" in error.message


def test_check_turn_refuses_unknown_models_and_wrong_roles(kit):
    h, _ = loaded(kit)
    for over in ({"model": "ghost"}, {"model": None}, {"mode": "swarm"},
                 {"mode": "orchestrator", "model": "frontier/claude-haiku-5-5"}):  # fmt: skip
        error = refusal(kit, h, **over)
        assert (error.code, error.status) == ("model_unavailable", 409)
    h.engine.check_turn(kit.request())
    h.engine.check_turn(kit.request(mode="orchestrator", model=kit.FABLE, text=""))


def test_check_turn_before_the_gateway_was_ever_asked_judges_by_the_index_alone(kit):
    h = kit.Harness(gateway=kit.FakeGateway([kit.say("never")], info=kit.model_info(["coder"])))
    h.engine.check_turn(kit.request(model=kit.FABLE))  # nothing is known about the key yet
    assert refusal(kit, h, model="ghost").code == "model_unavailable"
    events = h.run(model=kit.FABLE)  # run_turn asks, checks again and ends the turn as failed
    kit.well_formed(events, h.contracts)
    assert h.result["status"] == "failed" and "does not hold" in h.result["reason"]
    assert h.gateway.calls == [] and h.of("run.tools") == []


def test_a_model_the_index_does_not_list_is_never_called(kit):
    h = kit.Harness([kit.say("never")])
    events = h.run(model="local/anything")
    kit.well_formed(events, h.contracts)
    assert h.gateway.calls == [] and h.result["status"] == "failed"
    assert h.one("run.started")["model"] == "local/anything"


def test_taint_blocks_a_frontier_model(kit):
    h, _ = loaded(kit)
    error = refusal(kit, h, model=kit.FABLE, taint=["external", "private"])
    assert (error.code, error.status) == ("taint_blocks_model", 409) and "private" in error.message
    h.engine.check_turn(kit.request(model=kit.FABLE, taint=["external", "internal"]))
    h.engine.check_turn(kit.request(model="coder", taint=["private", "hostile"]))
    assert refusal(kit, h, model=kit.FABLE, taint=["hostile"], text="").code == "taint_blocks_model"


def test_the_context_full_estimate(kit):
    from web_harness.engine import prompts

    h, _ = loaded(kit)
    room = 131_072 - (8192 + 4096)  # coder: context_tokens - max_tokens
    system = len(prompts.SINGLE_SYSTEM)
    fits = (room - 4000) * 3 - system  # ceil(chars / 3) + 4,000 == room
    history = [{"role": "user", "content": "a" * 100_000}, {"role": "assistant", "content": "b" * 100_000}]
    h.engine.check_turn(kit.request(history=history, text="c" * (fits - 200_000)))
    error = refusal(kit, h, history=history, text="c" * (fits - 200_000 + 1))
    assert (error.code, error.status) == ("context_full", 409)
    h.engine.check_turn(kit.request(model="coder-fast", history=history, text="c" * (fits - 200_000 + 1)))  # no headroom
    h.engine.check_turn(kit.request(model=kit.FABLE, history=history, text="c" * 2_000_000))
    assert refusal(kit, h, model=kit.FABLE, history=history, text="c" * 3_000_000).code == "context_full"


def test_build_engine_end_to_end(kit):
    from web_harness.engine import build_engine

    gateway = kit.FakeGateway([kit.fail(429), kit.say("Hello from the built engine.")])
    clock = kit.Clock()
    engine = build_engine(litellm_url=kit.GATEWAY_URL + "/", litellm_key=kit.GATEWAY_KEY, fallback_model="coder",
                          model_index_file=kit.INDEX_FILE, user_salt="pepper", toolbox=kit.FakeToolbox(),
                          settings=kit.Settings(), transport=gateway.transport, clock=clock, sleep=clock.sleep,
                          rng=lambda: 0.0)  # fmt: skip
    events = []

    async def emit(event):
        events.append(event)

    async def go():
        result = await engine.run_turn(kit.request(), emit, kit.Control())
        catalogue = await engine.catalogue()
        await engine.aclose()
        return result, catalogue

    result, catalogue = asyncio.run(go())
    assert result["status"] == "completed" and clock.sleeps == [1.0]
    assert catalogue["budget"]["known"] is True and events[-1]["type"] == "turn.completed"
    for name in ("run_turn", "check_turn", "catalogue", "model_index", "aclose"):
        assert callable(getattr(engine, name))
