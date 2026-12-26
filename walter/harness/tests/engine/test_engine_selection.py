"""Section 9.10, selection: one pure function, one record; every why, every reason, every verdict."""

import copy
import tomllib

import pytest

FABLE = "frontier/claude-fable-5-2"
OPUS = "frontier/claude-opus-5-6"
HAIKU = "frontier/claude-haiku-5-5"


@pytest.fixture
def sel(kit):
    from web_harness import contracts
    from web_harness.engine import model_index, selection

    data = tomllib.loads(kit.INDEX_FILE.read_text(encoding="utf-8"))

    class Kit:
        module = selection

        def __init__(self):
            self.contracts = contracts
            self.data = copy.deepcopy(data)
            self.index = model_index.parse(self.data)
            self.allow_local = False  # the setting orchestrator.allow_local
            self.not_held: dict[str, str] = {}  # model -> "not_on_key" | "no_price"
            self.down: dict[str, str] = {}  # model -> "held" | "breaker_open" | "half_open_busy"
            self.blocked = ("confidential", "private", "hostile")
            self.loads: dict[str, int] = {}
            self.asked: list[list[str]] = []

        def reindex(self):
            self.index = model_index.parse(self.data)

        def roles(self, model):
            """The engine's _roles: the index roles, without "orchestrator" for a local model while
            orchestrator.allow_local is off."""
            return [r for r in model.roles if r != "orchestrator" or model.frontier or self.allow_local]

        def frontier_block(self, taint):
            self.asked.append(list(taint))
            return next((c for c in self.blocked if c in taint), None)

        def select(self, chain, role="worker", taint=(), **kw):
            record = selection.select(chain, index=self.index, role=role, roles=self.roles, taint=taint,
                                      unavailable=lambda m: self.not_held.get(m.id), usable=self.down.get,
                                      frontier_block=self.frontier_block, **kw)  # fmt: skip
            self.check(record)
            return record

        def check(self, record):
            """The record is the wire shape: model ids and codes only."""
            assert set(record) == {"policy", "index_version", "requested", "chosen", "reason", "needs", "candidates"}
            assert record["reason"] in contracts.SELECT_REASONS and record["index_version"] == 2
            assert len(record["candidates"]) <= 8
            for candidate in record["candidates"]:
                assert set(candidate) == {"model", "verdict", "why"}
                assert candidate["verdict"] in contracts.SELECT_VERDICTS and candidate["why"] in contracts.SELECT_WHY
                assert (candidate["verdict"] == "chosen") == (candidate["why"] == "ok")
                assert (candidate["verdict"] == "not_tried") == (candidate["why"] == "not_tried")
            chosen = [c["model"] for c in record["candidates"] if c["verdict"] == "chosen"]
            assert chosen == ([record["chosen"]] if record["chosen"] else [])
            assert (record["reason"] == "none") == (record["chosen"] is None)

    return Kit()


def verdicts(record):
    return [(c["model"], c["verdict"], c["why"]) for c in record["candidates"]]


def test_the_first_of_the_chain_is_chosen_and_the_rest_is_not_tried(sel):
    record = sel.select(["coder-fast", "coder"], needs=["tools"])
    assert record == {"policy": "chain", "index_version": 2, "requested": "coder-fast", "chosen": "coder-fast",
                      "reason": "first_choice", "needs": ["tools"],
                      "candidates": [{"model": "coder-fast", "verdict": "chosen", "why": "ok"},
                                     {"model": "coder", "verdict": "not_tried", "why": "not_tried"}]}  # fmt: skip
    assert sel.asked == []  # the privacy rule is only asked about a frontier candidate


def test_the_record_of_the_spec(sel):
    sel.down["coder-fast"] = "breaker_open"
    assert sel.select(["coder-fast", "coder"], needs=["tools"]) == {
        "policy": "chain", "index_version": 2, "requested": "coder-fast", "chosen": "coder",
        "reason": "fallback_down", "needs": ["tools"],
        "candidates": [{"model": "coder-fast", "verdict": "skipped", "why": "breaker_open"},
                       {"model": "coder", "verdict": "chosen", "why": "ok"}]}  # fmt: skip


@pytest.mark.parametrize("setup, why, reason", [
    (lambda k: k.down.update({"coder-fast": "held"}), "held", "fallback_down"),
    (lambda k: k.down.update({"coder-fast": "breaker_open"}), "breaker_open", "fallback_down"),
    (lambda k: k.down.update({"coder-fast": "half_open_busy"}), "half_open_busy", "fallback_down"),
    (lambda k: k.not_held.update({"coder-fast": "not_on_key"}), "not_on_key", "fallback_unavailable"),
    (lambda k: k.not_held.update({"coder-fast": "no_price"}), "no_price", "fallback_unavailable"),
    (lambda k: (k.data["models"]["coder-fast"].update(roles=["single"]),
                k.data["tasks"]["research"].update(models=["coder"]),
                k.data["tasks"]["summarise"].update(models=["coder"]), k.reindex()), "wrong_role", "fallback_unavailable"),
    (lambda k: (k.data["models"]["coder-fast"].update(capabilities=["reasoning"]), k.reindex()),
     "missing_capability", "fallback_capability"),
])  # fmt: skip
def test_every_why_of_a_skipped_first_candidate_and_its_reason(sel, setup, why, reason):
    setup(sel)
    record = sel.select(["coder-fast", "coder"], needs=["tools"])
    assert verdicts(record) == [("coder-fast", "skipped", why), ("coder", "chosen", "ok")]
    assert (record["requested"], record["chosen"], record["reason"]) == ("coder-fast", "coder", reason)


def test_the_checks_run_in_their_fixed_order(sel):
    # a candidate that fails every check reports the first of them
    fast = sel.data["models"]["coder-fast"]
    fast.update(roles=["single"], capabilities=["reasoning"])
    sel.data["tasks"]["research"]["models"] = sel.data["tasks"]["summarise"]["models"] = ["coder"]
    sel.reindex()
    sel.not_held["coder-fast"] = "not_on_key"
    sel.down["coder-fast"] = "held"
    order = []
    chain = ["coder-fast", "coder"]
    order.append(sel.select(chain, needs=["tools"], exclude=["coder-fast"])["candidates"][0]["why"])
    order.append(sel.select(chain, needs=["tools"])["candidates"][0]["why"])
    fast.update(roles=["single", "worker"])
    sel.reindex()
    order.append(sel.select(chain, needs=["tools"])["candidates"][0]["why"])
    sel.not_held.clear()
    order.append(sel.select(chain, needs=["tools"])["candidates"][0]["why"])
    fast.update(capabilities=["tools"])
    sel.reindex()
    order.append(sel.select(chain, needs=["tools"])["candidates"][0]["why"])
    assert order == ["excluded", "wrong_role", "not_on_key", "missing_capability", "held"]
    # a frontier candidate: the taint is judged before health
    sel.down[HAIKU] = "breaker_open"
    assert sel.select([HAIKU, "coder"], taint=["private"])["candidates"][0]["why"] == "taint_blocks_frontier"
    assert sel.select([HAIKU, "coder"], taint=[])["candidates"][0]["why"] == "breaker_open"
    assert set(sel.module.REASON_BY_WHY) | {"ok", "not_tried"} == set(sel.contracts.SELECT_WHY)
    assert set(sel.module.REASON_BY_WHY.values()) | {"first_choice", "user_choice", "none"} == set(sel.contracts.SELECT_REASONS)


def test_frontier_candidate_is_skipped_for_a_blocked_taint_and_a_local_one_chosen(sel):
    record = sel.select([HAIKU, "coder"], taint=["external", "private"])
    assert verdicts(record) == [(HAIKU, "skipped", "taint_blocks_frontier"), ("coder", "chosen", "ok")]
    assert record["reason"] == "fallback_taint" and sel.asked == [["external", "private"]]
    # a taint the settings do not block goes to the frontier model
    assert sel.select([HAIKU, "coder"], taint=["external", "internal"])["chosen"] == HAIKU
    # confidential is blocked first and for any settings (the toolbox says so); a local model takes anything
    assert sel.select([HAIKU, "coder"], taint=["confidential"])["chosen"] == "coder"
    assert sel.select(["coder"], taint=["confidential", "private", "hostile"])["reason"] == "first_choice"
    # when the chain is frontier only, nothing may run it
    record = sel.select([HAIKU, OPUS], taint=["hostile"])
    assert record["chosen"] is None and record["reason"] == "none"
    assert verdicts(record) == [(HAIKU, "skipped", "taint_blocks_frontier"), (OPUS, "skipped", "taint_blocks_frontier")]


def test_no_model_may_run_it(sel):
    sel.down.update({"coder-fast": "breaker_open", "coder": "held"})
    record = sel.select(["coder-fast", "coder"])
    assert record["chosen"] is None and record["reason"] == "none" and record["requested"] == "coder-fast"
    assert verdicts(record) == [("coder-fast", "skipped", "breaker_open"), ("coder", "skipped", "held")]
    empty = sel.select([])
    assert (empty["requested"], empty["chosen"], empty["reason"], empty["candidates"]) == (None, None, "none", [])


def test_a_root_run_on_the_model_the_user_picked(sel):
    record = sel.select(sel.module.root_chain(sel.index, "coder-fast"), role="single", user_choice=True)
    assert verdicts(record) == [("coder-fast", "chosen", "ok"), ("coder", "not_tried", "not_tried")]
    assert record["reason"] == "user_choice" and record["policy"] == "chain"
    # held down, with a usable fallback: the turn runs on the fallback and the record says why
    sel.down["coder-fast"] = "held"
    record = sel.select(sel.module.root_chain(sel.index, "coder-fast"), role="single", user_choice=True)
    assert (record["requested"], record["chosen"], record["reason"]) == ("coder-fast", "coder", "fallback_down")
    # a model without a fallback has nowhere to go
    sel.down["coder"] = "breaker_open"
    assert sel.module.root_chain(sel.index, "coder") == ["coder"]
    record = sel.select(["coder"], role="single", user_choice=True)
    assert record["chosen"] is None and verdicts(record) == [("coder", "skipped", "breaker_open")]
    assert sel.module.root_chain(sel.index, FABLE) == [FABLE]
    assert sel.module.root_chain(sel.index, "ghost") == ["ghost"]
    assert verdicts(sel.select(["ghost"], role="single")) == [("ghost", "skipped", "wrong_role")]


def test_wrong_role_a_fallback_without_the_role(sel):
    # The index holds a fallback to every role of the model it follows; select checks the role again at run
    # time, with orchestrator.allow_local applied: a local model is no orchestrator while the setting is off.
    sel.data["models"]["coder"]["roles"] = ["single", "orchestrator", "worker"]
    sel.data["models"][FABLE]["fallback"] = ["coder"]
    sel.reindex()
    sel.down[FABLE] = "breaker_open"
    chain = sel.module.root_chain(sel.index, FABLE)
    assert chain == [FABLE, "coder"]
    record = sel.select(chain, role="orchestrator", user_choice=True)
    assert verdicts(record) == [(FABLE, "skipped", "breaker_open"), ("coder", "skipped", "wrong_role")]
    assert record["chosen"] is None
    sel.allow_local = True
    record = sel.select(chain, role="orchestrator", user_choice=True)
    assert (record["chosen"], record["reason"]) == ("coder", "fallback_down")
    # single mode never needed the setting
    sel.allow_local = False
    assert sel.select(chain, role="single", user_choice=True)["chosen"] == "coder"


def test_wrong_role_a_local_model_as_orchestrator_while_allow_local_is_off(sel):
    sel.data["models"]["coder"]["roles"] = ["single", "orchestrator", "worker"]
    sel.reindex()
    record = sel.select(["coder"], role="orchestrator", user_choice=True)
    assert verdicts(record) == [("coder", "skipped", "wrong_role")] and record["reason"] == "none"
    sel.allow_local = True
    assert sel.select(["coder"], role="orchestrator", user_choice=True)["reason"] == "user_choice"
    # a model that simply lacks the role (haiku is no orchestrator)
    assert verdicts(sel.select([HAIKU], role="orchestrator"))[0] == (HAIKU, "skipped", "wrong_role")
    assert sel.select([HAIKU], role="worker")["chosen"] == HAIKU


def test_a_failover_excludes_the_model_that_failed(sel):
    record = sel.select(["coder-fast", "coder"], exclude=["coder-fast"])
    assert verdicts(record) == [("coder-fast", "skipped", "excluded"), ("coder", "chosen", "ok")]
    assert record["reason"] == "failover"
    # also when the run had started on the second of its chain
    sel.down["coder-fast"] = "breaker_open"
    record = sel.select(["coder-fast", "coder"], exclude=["coder"])
    assert record["chosen"] is None and record["reason"] == "none"
    sel.data["tasks"]["code"]["models"] = [HAIKU, OPUS, "coder"]
    sel.reindex()
    sel.down.clear()
    sel.down[HAIKU] = "breaker_open"
    record = sel.select([HAIKU, OPUS, "coder"], exclude=[OPUS])
    assert (record["chosen"], record["reason"]) == ("coder", "failover")


def test_the_candidate_cap(sel):
    frontier = [m for m, v in sel.index.models.items() if v.frontier]
    chain = [*frontier, "coder-fast", "coder"]
    assert len(chain) == 9
    record = sel.select(chain)
    assert len(record["candidates"]) == 8 and record["chosen"] == frontier[0]
    assert [c["model"] for c in record["candidates"]] == chain[:8]
    # the chosen one is always in the record, also when it is the ninth
    for model in chain[:8]:
        sel.down[model] = "breaker_open"
    record = sel.select(chain)
    assert len(record["candidates"]) == 8 and record["chosen"] == "coder"
    assert record["candidates"][-1] == {"model": "coder", "verdict": "chosen", "why": "ok"}
    assert [c["model"] for c in record["candidates"][:7]] == chain[:7]
    # a chain that names a model twice judges it once
    sel.down.clear()
    assert [c["model"] for c in sel.select(["coder", "coder", "coder-fast"])["candidates"]] == ["coder", "coder-fast"]


def test_chain_of_adds_nothing_to_a_version_2_chain(sel):
    from web_harness.engine import model_index

    tasks = sel.index.tasks
    assert sel.module.chain_of(sel.index, tasks["security"]) == ["coder"]
    assert sel.module.chain_of(sel.index, tasks["research"]) == ["coder-fast", "coder"]
    # no later change of worker_default can give the security task another model
    sel.data["worker_default"] = "coder-fast"
    sel.reindex()
    assert sel.module.chain_of(sel.index, sel.index.tasks["security"]) == ["coder"]
    assert all(sel.module.chain_of(sel.index, task) == list(task.models) for task in sel.index.tasks.values())
    sel.down["coder"] = "held"
    record = sel.select(sel.module.chain_of(sel.index, sel.index.tasks["security"]), needs=["tools"])
    assert record["chosen"] is None and verdicts(record) == [("coder", "skipped", "held")]
    # only an upgraded version 1 file has worker_default as the last resort: upgrade_v1 wrote it into the chain
    v1 = {"version": 1, "worker_default": "coder", "orchestrator": {"default": FABLE},
          "profiles": {"p": {"max_tokens": 1000}},
          "models": {FABLE: {"profile": "p", "route": "frontier", "roles": ["orchestrator", "worker"], "context_tokens": 9000},
                     "coder": {"profile": "p", "route": "local", "roles": ["worker"], "context_tokens": 9000}},
          "tasks": {"review": {"description": "Review.", "model": FABLE}}}  # fmt: skip
    old = model_index.parse(v1)
    assert sel.module.chain_of(old, old.tasks["review"]) == [FABLE, "coder"]
    record = sel.module.select([FABLE, "coder"], index=old, role="worker", roles=lambda m: m.roles, taint=[],
                               unavailable=lambda m: None, usable=lambda m: None, frontier_block=lambda t: None)  # fmt: skip
    assert record["index_version"] == 1


# --- spread ---------------------------------------------------------------------------------------------
def test_spread_divides_four_workers_two_and_two(sel):
    chain = sel.module.chain_of(sel.index, sel.index.tasks["research"])
    chosen, reasons = [], []
    for _ in range(4):  # four research members started together, both local models up
        record = sel.select(chain, needs=["tools"], spread=True, load=lambda m: sel.loads.get(m, 0))
        sel.loads[record["chosen"]] = sel.loads.get(record["chosen"], 0) + 1  # Scheduler.load counts it from now on
        chosen.append(record["chosen"])
        reasons.append(record["reason"])
        assert record["policy"] == "spread"
    assert chosen == ["coder-fast", "coder", "coder-fast", "coder"]
    assert reasons == ["first_choice", "spill_busy", "first_choice", "spill_busy"]
    # the one that was passed over is said to be busy, not down
    record = sel.select(chain, spread=True, load={"coder-fast": 3, "coder": 2}.get)
    assert verdicts(record) == [("coder-fast", "skipped", "busy"), ("coder", "chosen", "ok")]
    # a tie goes to chain order, and the later candidate was simply not needed
    record = sel.select(chain, spread=True, load=lambda m: 1)
    assert verdicts(record) == [("coder-fast", "chosen", "ok"), ("coder", "not_tried", "not_tried")]


def test_spread_weighs_the_load_by_the_slots(sel):
    sel.data["models"]["coder"]["slots"] = 4
    sel.reindex()
    chain = ["coder-fast", "coder"]
    # one worker on a one-slot model is a full model; two on a four-slot model are half of one
    assert sel.select(chain, spread=True, load={"coder-fast": 1, "coder": 2}.get)["chosen"] == "coder"
    assert sel.select(chain, spread=True, load={"coder-fast": 1, "coder": 4}.get)["chosen"] == "coder-fast"
    assert sel.select(chain, spread=True, load={"coder-fast": 0, "coder": 0}.get)["chosen"] == "coder-fast"


def test_spread_skips_what_fails_a_check(sel):
    chain = ["coder-fast", "coder"]
    sel.down["coder-fast"] = "breaker_open"
    record = sel.select(chain, spread=True, load={"coder-fast": 0, "coder": 5}.get)
    assert verdicts(record) == [("coder-fast", "skipped", "breaker_open"), ("coder", "chosen", "ok")]
    assert record["reason"] == "fallback_down"  # with coder-fast down everything is on coder
    sel.down["coder"] = "held"
    assert sel.select(chain, spread=True, load=lambda m: 0)["chosen"] is None
    # an excluded model is not spread onto either
    sel.down.clear()
    record = sel.select(chain, spread=True, load={"coder-fast": 0, "coder": 5}.get, exclude=["coder-fast"])
    assert (record["chosen"], record["reason"]) == ("coder", "failover")


def test_spread_never_crosses_locality(sel):
    sel.data["tasks"]["summarise"]["models"] = [HAIKU, OPUS, "coder-fast", "coder"]
    sel.reindex()
    chain = sel.module.chain_of(sel.index, sel.index.tasks["summarise"])
    # the frontier models are busy and the local ones idle: the work still stays on the route of the first
    # candidate that passes, and divides over that route only
    loads = {HAIKU: 3, OPUS: 2, "coder-fast": 0, "coder": 0}
    record = sel.select(chain, spread=True, load=loads.get)
    assert record["chosen"] == OPUS and record["reason"] == "spill_busy"
    assert verdicts(record) == [(HAIKU, "skipped", "busy"), (OPUS, "chosen", "ok"),
                                ("coder-fast", "not_tried", "not_tried"), ("coder", "not_tried", "not_tried")]  # fmt: skip
    # with a blocked taint the first candidate that passes is local, and the work stays local
    record = sel.select(chain, taint=["private"], spread=True, load={**loads, "coder-fast": 1}.get)
    assert record["chosen"] == "coder" and record["reason"] == "fallback_taint"
    assert verdicts(record)[:2] == [(HAIKU, "skipped", "taint_blocks_frontier"), (OPUS, "skipped", "taint_blocks_frontier")]
    assert verdicts(record)[2:] == [("coder-fast", "skipped", "busy"), ("coder", "chosen", "ok")]
    # a local chain can never reach a frontier model: the index refuses the chain itself
    sel.data["tasks"]["summarise"]["models"] = ["coder", HAIKU]
    with pytest.raises(ValueError):
        sel.reindex()


def test_select_is_pure(sel):
    chain = ["coder-fast", "coder"]
    taint = ["private"]
    before = copy.deepcopy(sel.data)
    first = sel.select(chain, taint=taint, needs=("tools",), spread=True, load=lambda m: 0)
    second = sel.select(chain, taint=taint, needs=("tools",), spread=True, load=lambda m: 0)
    assert first == second and chain == ["coder-fast", "coder"] and taint == ["private"] and sel.data == before
    # without a load function there is nothing to spread by: plain chain order
    assert sel.select(chain, spread=True)["policy"] == "chain"


def test_a_worker_with_nowhere_to_go_waits_for_a_trial_and_never_for_a_held_model(sel):
    def ask(under_way=False):
        record = sel.module.select_or_wait(["coder-fast", "coder"], index=sel.index, role="worker", roles=sel.roles, taint=(),
                                           unavailable=lambda m: None, usable=sel.down.get,
                                           frontier_block=sel.frontier_block, under_way=under_way)  # fmt: skip
        sel.check(record)
        return record

    # (coder-fast, coder) -> chosen for new work, chosen for work that is under way
    table = [
        (None, None, "coder-fast", "coder-fast"),
        ("half_open_busy", None, "coder", "coder"),  # a model that can run now goes first
        ("breaker_open", "half_open_busy", "coder", "coder"),  # then one whose trial is in flight
        ("breaker_open", "breaker_open", None, "coder-fast"),
        ("held", "breaker_open", None, "coder"),
        ("held", "held", None, None),
    ]
    for fast, coder, new, later in table:
        sel.down = {m: why for m, why in (("coder-fast", fast), ("coder", coder)) if why}
        assert (ask()["chosen"], ask(True)["chosen"]) == (new, later), (fast, coder)
    sel.down = {"coder-fast": "breaker_open", "coder": "half_open_busy"}
    record = ask()
    assert record["reason"] == "fallback_down" and verdicts(record) == [("coder-fast", "skipped", "breaker_open"), ("coder", "chosen", "ok")]
