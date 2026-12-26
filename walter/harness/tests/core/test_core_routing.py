"""The admin routing routes (7.2), the hidden setting `routing.holds` (13), and what the core hands the
metrics registry at scrape time (9.13); and a hold that released itself, which the core takes out of the
setting (9.10)."""

import asyncio
import json

import pytest

from web_harness import contracts, settings_schema
from web_harness.main import gauge_source
from web_harness.settings_schema import SERVER_ACTOR

FRONTIER = "frontier/claude-fable-5-2"


def hold(h, model: str, kind: str, **who):
    if who:
        return h.request("POST", "/api/v1/admin/routing/hold", body={"model": model, "hold": kind}, **who)
    return h.admin("POST", "/api/v1/admin/routing/hold", {"model": model, "hold": kind})


def model_of(view: dict, model_id: str) -> dict:
    return next(m for m in view["models"] if m["id"] == model_id)


def test_the_routing_view_is_the_engine_s(h):
    r = h.admin("GET", "/api/v1/admin/routing")
    assert r.status_code == 200 and r.json() == h.engine.routing()
    view = r.json()
    assert set(view) == {"index", "models", "tasks", "gateway"} and set(view["index"]) == {"version", "warnings"}
    assert [m["id"] for m in view["models"]] == ["coder", FRONTIER]
    for model in view["models"]:
        assert set(model) == {"id", "route", "capabilities", "slots", "intermittent", "available", "reason", "health", "queue"}
        assert set(model["health"]) == {"state", "failures", "retry_in_s", "last_error", "hold", "held_until", "transitions"}
        assert set(model["queue"]) == {"in_flight", "queued", "oldest_wait_ms", "runs"}
        assert model["health"]["state"] == "up" and model["available"] is True  # both models up
    assert [t["type"] for t in view["tasks"]] == ["logs", "research", "review"]
    for task in view["tasks"]:
        assert set(task) == {"type", "needs", "spread", "models", "effective", "selection"}
        assert task["selection"]["reason"] in contracts.SELECT_REASONS
        assert all(c["verdict"] in contracts.SELECT_VERDICTS and c["why"] in contracts.SELECT_WHY
                   for c in task["selection"]["candidates"])  # fmt: skip
    assert set(view["gateway"]) == {"in_flight", "limit", "prices_age_s", "unreachable"}


def test_the_routing_routes_are_admin_only(h):
    for user in ("alice", "bob"):
        r = h.get("/api/v1/admin/routing", user)
        assert r.status_code == 403 and r.json()["error"]["code"] == "not_admin"
        r = hold(h, "coder", "down", user=user)
        assert r.status_code == 403 and r.json()["error"]["code"] == "not_admin"
    assert h.core.settings.get("routing.holds") == {} and h.core.store.rows("SELECT 1 FROM audit") == []
    assert model_of(h.engine.routing(), "coder")["health"]["hold"] is None  # nothing was held
    assert hold(h, "coder", "probe", user="carol", groups="harness-admins").status_code == 200  # an admin by group


def test_a_hold_is_stored_audited_and_released(h):
    r = hold(h, "coder", "down")
    assert r.status_code == 200
    entry = r.json()  # the model's entry of the routing view
    assert entry == model_of(h.admin("GET", "/api/v1/admin/routing").json(), "coder")
    until = h.clock() + contracts.limit("HOLD_MAX_S")
    assert entry["health"]["hold"] == "down" and entry["health"]["held_until"] == until and entry["available"] is False
    assert h.core.settings.get("routing.holds") == {"coder": {"kind": "down", "until": until}}
    # every user sees it in the catalogue, which is what the header pill reads
    shown = next(m for m in h.get("/api/v1/catalogue", "bob").json()["models"] if m["id"] == "coder")
    assert (shown["available"], shown["reason"], shown["health"]["hold"]) == (False, "down", "down")

    h.clock.advance(1)
    assert hold(h, FRONTIER, "probe").json()["health"]["hold"] == "probe"
    assert h.core.settings.get("routing.holds") == {"coder": {"kind": "down", "until": until},
                                                    FRONTIER: {"kind": "probe", "until": None}}  # fmt: skip
    h.clock.advance(1)
    released = hold(h, "coder", "off").json()
    assert released["health"]["hold"] is None and released["available"] is True
    assert h.core.settings.get("routing.holds") == {FRONTIER: {"kind": "probe", "until": None}}

    entries = h.admin("GET", "/api/v1/admin/audit").json()["entries"]
    holds = [(e["actor"], e["detail"]) for e in entries if e["action"] == "routing.hold"]
    assert holds == [("root-admin", {"model": "coder", "kind": "off"}), ("root-admin", {"model": FRONTIER, "kind": "probe"}),
                     ("root-admin", {"model": "coder", "kind": "down"})]  # fmt: skip
    # and the setting's own trail: key, old and new value, actor
    stored = [e["detail"]["key"] for e in entries if e["action"] == "settings.set"]
    assert stored == ["routing.holds"] * 3


@pytest.mark.parametrize("body", [
    {"model": "ghost", "hold": "down"},  # a model the index does not list
    {"model": "coder", "hold": "forever"}, {"model": "coder", "hold": "DOWN"}, {"model": "coder", "hold": True},
    {"model": "coder"}, {"hold": "down"}, {}, {"model": 5, "hold": "down"}, {"model": "has space", "hold": "down"},
    {"model": "coder", "hold": "down", "until": 9e9}, {"model": "coder", "hold": "down", "seconds": 5},
])  # fmt: skip
def test_a_bad_hold_is_400_and_changes_nothing(h, body):
    r = h.admin("POST", "/api/v1/admin/routing/hold", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", r.text
    assert h.core.settings.get("routing.holds") == {} and h.core.store.rows("SELECT 1 FROM audit") == []
    assert all(m["health"]["hold"] is None for m in h.engine.routing()["models"])


def test_hold_survives_a_restart(harness):
    """7.2: the route writes the setting `routing.holds`; the engine is handed the settings when it is
    built and applies the holds again. A hold whose time has passed is dropped."""
    h = harness(fakes=False, env={"DEV_IDENTITY": "ops:admin"})  # the app builds its own engine
    assert h.post("/api/v1/admin/routing/hold", {"model": "coder", "hold": "down"}, user=None).status_code == 200
    assert h.post("/api/v1/admin/routing/hold", {"model": FRONTIER, "hold": "probe"}, user=None).status_code == 200
    until = h.clock() + contracts.limit("HOLD_MAX_S")
    stored = h.core.store.rows("SELECT value FROM settings WHERE key = 'routing.holds'")
    assert json.loads(stored[0]["value"]) == {"coder": {"kind": "down", "until": until},
                                              FRONTIER: {"kind": "probe", "until": None}}  # fmt: skip
    h.close()

    h.clock.advance(3600)
    h2 = harness(path=h.tmp_path, clock=h.clock, fakes=False, env={"DEV_IDENTITY": "ops:admin"})
    assert h2.engine is not h.engine
    assert h2.core.settings.get("routing.holds") == {"coder": {"kind": "down", "until": until},
                                                     FRONTIER: {"kind": "probe", "until": None}}  # fmt: skip
    view = h2.get("/api/v1/admin/routing", user=None).json()
    assert model_of(view, "coder")["health"]["hold"] == "down" and model_of(view, "coder")["health"]["held_until"] == until
    assert model_of(view, FRONTIER)["health"]["hold"] == "probe"
    assert [m["available"] for m in h2.get("/api/v1/catalogue", user=None).json()["models"]] == [False, False]
    h2.close()

    h.clock.advance(contracts.limit("HOLD_MAX_S"))  # past the end of the `down` hold: the next start drops it
    h3 = harness(path=h.tmp_path, clock=h.clock, fakes=False, env={"DEV_IDENTITY": "ops:admin"})
    view = h3.get("/api/v1/admin/routing", user=None).json()
    assert model_of(view, "coder")["health"]["hold"] is None and model_of(view, FRONTIER)["health"]["hold"] == "probe"


def test_routing_holds_is_not_in_the_settings_form(h):
    body = h.admin("GET", "/api/v1/admin/settings").json()
    assert "routing.holds" not in body["settings"] and "routing.holds" not in body["schema"]
    r = h.admin("PUT", "/api/v1/admin/settings", {"routing.holds": {"coder": {"kind": "down", "until": None}}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_setting"
    assert r.json()["error"]["message"].startswith("routing.holds:")
    assert h.core.settings.get("routing.holds") == {}  # written only by the hold route
    h.core.settings.get("routing.holds")["coder"] = {"kind": "down"}
    assert h.core.settings.get("routing.holds") == {}  # the view hands out copies


@pytest.mark.parametrize("value", [
    [], "coder", {"coder": "down"}, {"coder": {"kind": "off", "until": None}}, {"coder": {"kind": "down", "until": "soon"}},
    {"coder": {"kind": "down", "until": True}}, {"has space": {"kind": "down", "until": None}},
    {"coder": {"kind": "down", "until": None, "by": "alice"}}, {"coder": {"until": None}},
    {f"m{i}": {"kind": "down", "until": None} for i in range(65)},
])  # fmt: skip
def test_a_stored_hold_outside_its_shape_is_not_a_hold(value):
    with pytest.raises(contracts.HarnessError) as refused:
        settings_schema.validate("routing.holds", value)
    assert refused.value.code == "bad_setting"


def test_a_stored_hold_of_its_shape_is_kept(harness):
    good = {"coder": {"kind": "down", "until": 1_900_000_000}, FRONTIER: {"kind": "probe", "until": None}}
    assert settings_schema.validate("routing.holds", good) == {"coder": {"kind": "down", "until": 1_900_000_000.0},
                                                               FRONTIER: {"kind": "probe", "until": None}}  # fmt: skip
    h = harness()
    h.core.store._db.execute("INSERT INTO settings (key, value, updated) VALUES ('routing.holds', '{\"coder\": 5}', 0)")
    h.close()
    assert harness(path=h.tmp_path).core.settings.get("routing.holds") == {}  # always a valid value


def test_an_engine_of_version_1_has_no_routing(harness, scripted_engine):
    class OldEngine(scripted_engine):
        routing = None
        hold_model = None

    h = harness(engine=OldEngine())
    assert h.admin("GET", "/api/v1/admin/routing").status_code == 404
    assert hold(h, "coder", "down").status_code == 404
    assert h.get("/api/v1/admin/routing").status_code == 403  # the role is asked first
    assert gauge_source(h.core.hub, h.core.turns, h.engine)()["turns_running"] == [({}, 0.0)]


def test_the_gauges_the_core_hands_the_metrics_registry(h):
    """9.13: read at scrape time from the hub and from `Engine.routing()`. A label is a role, a model id of
    the index or a state word, never an id or a text of a turn."""
    read = gauge_source(h.core.hub, h.core.turns, h.engine)
    idle = read()
    assert idle["turns_running"] == [({}, 0.0)] and idle["hub_turns_in_memory"] == [({}, 0.0)]
    assert idle["runs_running"] == [({"role": "root"}, 0.0), ({"role": "worker"}, 0.0)]
    assert idle["sse_clients"] == [({}, 0.0)]
    assert idle["model_up"] == [({"model": "coder"}, 1.0), ({"model": FRONTIER}, 1.0)]
    assert idle["model_held"] == [({"model": "coder"}, 0.0), ({"model": FRONTIER}, 0.0)]
    assert idle["gateway_in_flight"] == [({}, 0.0)] and idle["gateway_unreachable"] == [({}, 0.0)]
    assert len(idle["model_breaker_transitions_total"]) == 6
    assert {labels["to"] for labels, _ in idle["model_breaker_transitions_total"]} == set(contracts.MODEL_STATES)

    hold(h, "coder", "down")
    cid = h.conversation(mode="orchestrator", title="marker-title")
    h.engine.hold_when = lambda index, event: event["type"] == "run.tools" and index > 6  # three members started
    h.engine.gate.clear()
    r = h.start(cid, "marker-text", swarm={"team": "review-panel"})
    assert r.status_code == 202, r.text
    tid = r.json()["turn_id"]
    h.wait_for(lambda: sum(e["type"] == "run.waiting" for e in h.events(tid)) == 2)
    busy = read()
    assert busy["turns_running"] == [({}, 1.0)] and busy["hub_turns_in_memory"] == [({}, 1.0)]
    assert busy["runs_running"] == [({"role": "root"}, 1.0), ({"role": "worker"}, 3.0)]
    assert busy["model_up"][0] == ({"model": "coder"}, 0.0) and busy["model_held"][0] == ({"model": "coder"}, 1.0)
    text = json.dumps(busy)
    for secret in ("marker", "alice", tid, cid, tid[2:], cid[2:]):
        assert secret not in text
    h.engine.gate.set()
    h.wait_done(tid)
    after = read()
    assert after["turns_running"] == [({}, 0.0)] and after["hub_turns_in_memory"] == [({}, 1.0)]  # kept for a reload


def test_starts_and_refusals_are_counted(h):
    """`TurnManager.start` feeds two counters (9.13): the mode of a started turn, the code of a refusal."""

    class Counting:
        def __init__(self):
            self.calls: list[tuple] = []

        def inc(self, name, value=1, **labels):
            self.calls.append((name, value, labels))

    h.core.metrics = h.core.turns.metrics = counting = Counting()
    cid = h.conversation()
    h.run_swarm(cid, client_id="one")
    assert h.start(cid, "again", client_id="one", swarm={"team": "review-panel"}).status_code == 202  # the same turn
    h.clock.advance(1)
    h.run_turn(cid, "ordinary")
    h.engine.refuse = contracts.EngineRefusal("taint_blocks_model", "no")
    assert h.start(cid, "refused").status_code == 409
    assert h.start("c_00000000000000ff", "nobody's").status_code == 404  # the route's 404: no start was tried
    assert counting.calls == [("turns_started_total", 1, {"mode": "swarm"}), ("turns_started_total", 1, {"mode": "single"}),
                              ("turn_refusals_total", 1, {"code": "taint_blocks_model"})]  # fmt: skip


ADMIN = {"DEV_IDENTITY": "ops:admin"}
SWARM = {"team": "review-panel"}


def dev_hold(h, model: str, kind: str):
    """As the development identity, which is an admin here (the app builds its own engine)."""
    r = h.post("/api/v1/admin/routing/hold", {"model": model, "hold": kind}, user=None)
    assert r.status_code == 200, r.text
    return r.json()


def answered(engine, model_id: str) -> None:
    """What the breaker does when the first call of a `probe` hold is answered (health.py): the hold is
    released in memory, and no setting is written, since the engine writes none."""
    del engine._holds[model_id]


# --- a hold that released itself (9.10) -------------------------------------------------------------------
def test_a_probe_hold_that_released_itself_leaves_the_setting_when_a_turn_ends(harness):
    h = harness(fakes=False, env=ADMIN)  # the app builds its own engine, as a restart does
    dev_hold(h, "coder", "probe")
    dev_hold(h, FRONTIER, "down")
    until = h.clock() + contracts.limit("HOLD_MAX_S")
    assert h.core.settings.get("routing.holds") == {"coder": {"kind": "probe", "until": None},
                                                    FRONTIER: {"kind": "down", "until": until}}  # fmt: skip
    answered(h.engine, "coder")
    assert model_of(h.engine.routing(), "coder")["health"]["hold"] is None
    cid = h.conversation(user=None)
    tid = h.start(cid, "review", user=None, swarm=SWARM).json()["turn_id"]
    h.wait_done(tid)
    # the hold the admin still keeps stays; the one the first answer released is gone from the setting
    h.wait_for(lambda: h.core.settings.get("routing.holds") == {FRONTIER: {"kind": "down", "until": until}})
    stored = h.core.store.rows("SELECT value FROM settings WHERE key = 'routing.holds'")
    assert json.loads(stored[0]["value"]) == {FRONTIER: {"kind": "down", "until": until}}
    last = h.core.store.rows("SELECT actor, detail FROM audit WHERE action = 'settings.set' ORDER BY id DESC LIMIT 1")[0]
    assert last["actor"] == SERVER_ACTOR and not contracts.USER_ID_RE.match(SERVER_ACTOR)  # nobody's user id
    assert json.loads(last["detail"])["new"] == {FRONTIER: {"kind": "down", "until": until}}
    h.close()

    h2 = harness(path=h.tmp_path, clock=h.clock, fakes=False, env=ADMIN)
    view = h2.get("/api/v1/admin/routing", user=None).json()
    assert model_of(view, "coder")["health"]["hold"] is None and model_of(view, "coder")["available"] is True
    assert model_of(view, FRONTIER)["health"]["hold"] == "down"
    shown = next(m for m in h2.get("/api/v1/catalogue", user=None).json()["models"] if m["id"] == "coder")
    assert shown["available"] is True and shown["health"]["hold"] is None
    r = h2.post("/api/v1/conversations", {"mode": "single", "model": "coder"}, user=None)
    assert r.status_code == 201, r.text  # nobody had to switch the model back on


def test_a_released_hold_is_not_applied_again_when_no_turn_ended_before_the_restart(harness):
    """The process stops with the released hold still in the setting: the shutdown takes it out."""
    h = harness(fakes=False, env=ADMIN)
    dev_hold(h, "coder", "probe")
    answered(h.engine, "coder")
    assert h.core.settings.get("routing.holds") == {"coder": {"kind": "probe", "until": None}}
    h.close()
    h2 = harness(path=h.tmp_path, clock=h.clock, fakes=False, env=ADMIN)
    assert h2.core.settings.get("routing.holds") == {}
    assert model_of(h2.get("/api/v1/admin/routing", user=None).json(), "coder")["health"]["hold"] is None


def test_the_routing_view_does_not_show_a_stored_hold_the_engine_released(harness):
    h = harness(fakes=False, env=ADMIN)
    dev_hold(h, "coder", "probe")
    answered(h.engine, "coder")
    assert model_of(h.get("/api/v1/admin/routing", user=None).json(), "coder")["health"]["hold"] is None
    assert h.core.settings.get("routing.holds") == {}  # the admin's view and the setting agree


def test_a_hold_that_is_still_on_is_never_taken_out_of_the_setting(harness):
    h = harness(fakes=False, env=ADMIN)
    dev_hold(h, "coder", "probe")
    cid = h.conversation(user=None, model=FRONTIER)
    h.wait_done(h.start(cid, "review", user=None, swarm=SWARM).json()["turn_id"])
    assert h.get("/api/v1/admin/routing", user=None).status_code == 200
    assert h.core.settings.get("routing.holds") == {"coder": {"kind": "probe", "until": None}}
    assert len(h.core.store.rows("SELECT 1 FROM audit WHERE action = 'settings.set'")) == 1
    # a stored hold for a model this engine does not list is not the core's to judge: it stays
    h.on_loop(lambda: h.core.settings.put_holds({"coder": {"kind": "probe", "until": None},
                                                 "retired": {"kind": "down", "until": None}}, "ops"))  # fmt: skip
    h.close()
    h2 = harness(path=h.tmp_path, clock=h.clock, fakes=False, env=ADMIN)
    assert set(h2.core.settings.get("routing.holds")) == {"coder", "retired"}
    assert model_of(h2.engine.routing(), "coder")["health"]["hold"] == "probe"


def test_a_hold_set_while_a_release_is_being_stored_is_not_lost(h):
    """The admin's write and the server's own are one after the other, never interleaved."""
    core = h.core

    async def scenario():
        await core.settings.put_holds({"coder": {"kind": "probe", "until": None}}, "root-admin")
        put, entered, go = core.store.put_settings, asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        held = []

        def slow_put(changes, actor, now):  # the server's write waits in its thread
            if actor == SERVER_ACTOR and not held:
                held.append(1)
                loop.call_soon_threadsafe(entered.set)
                asyncio.run_coroutine_threadsafe(go.wait(), loop).result(5)
            return put(changes, actor, now)

        core.store.put_settings = slow_put
        try:
            release = asyncio.ensure_future(core.settings.release_holds(h.engine.routing))  # coder: not held
            await asyncio.wait_for(entered.wait(), 5)
            admin = asyncio.ensure_future(h.asgi("POST", "/api/v1/admin/routing/hold",
                                                 {"model": FRONTIER, "hold": "down"}, "root-admin"))  # fmt: skip
            await asyncio.sleep(0.05)
            assert not admin.done()  # it waits for the write that is under way
            go.set()
            await release
            status, _ = await admin
        finally:
            go.set()
            core.store.put_settings = put
        return status

    assert h.on_loop(scenario) == 200
    assert set(h.core.settings.get("routing.holds")) == {FRONTIER}
    assert model_of(h.engine.routing(), FRONTIER)["health"]["hold"] == "down"
