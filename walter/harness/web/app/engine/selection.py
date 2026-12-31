"""Which model a run gets, and why (ARCHITECTURE.md, section 9.10): one pure function, one record.

`select` walks a chain of model ids and judges each candidate; everything it needs to know of the world
(prices, health, load, the privacy rule) is an argument. The record it returns is also the wire shape: the
`selection` of `run.started` and `model.failover`. It holds model ids and codes only.
"""

from __future__ import annotations

from typing import Callable, Collection, Iterable

from .. import contracts

CANDIDATES_MAX = 8
POLICY_CHAIN, POLICY_SPREAD = "chain", "spread"

# The reason of a selection that did not take the first of the chain, by the `why` of that first candidate.
REASON_BY_WHY = {
    "busy": "spill_busy",
    "held": "fallback_down", "breaker_open": "fallback_down", "half_open_busy": "fallback_down",
    "not_on_key": "fallback_unavailable", "no_price": "fallback_unavailable", "wrong_role": "fallback_unavailable",
    "missing_capability": "fallback_capability",
    "taint_blocks_frontier": "fallback_taint",
    "trusted_input_only": "fallback_trusted_input",
    "excluded": "failover",
}  # fmt: skip


def chain_of(index, task) -> list[str]:
    """Exactly the task's `models`: nothing is added to a chain. (A version 1 file had `worker_default` as
    every task's last resort; `upgrade_v1` writes it into the chain it builds.)"""
    return list(task.models)


def root_chain(index, model_id: str) -> list[str]:
    """The model, then its `fallback` list."""
    model = index.models.get(model_id)
    return [model_id, *(model.fallback if model is not None else ())]


def select_or_wait(chain: list[str], *, usable: Callable[[str], str | None], under_way: bool = False, **how) -> dict:
    """`select`, and when no model of the chain can run now, one whose breaker's trial the run can wait for: an
    open breaker makes a call wait, it does not fail it (9.1). A trial in flight always counts, for it is
    answered soon and the calls that arrive meanwhile queue behind it. A breaker whose open time has not passed
    counts only for work that is `under_way`; anything new is refused. A held model never counts."""
    record = select(chain, usable=usable, **how)
    waits: tuple[str, ...] = ()
    for why_not in ("half_open_busy", "breaker_open") if under_way else ("half_open_busy",):
        if record["chosen"] is not None:
            break
        waits += (why_not,)

        def patient(model_id: str) -> str | None:
            why = usable(model_id)
            return None if why in waits else why

        record = select(chain, usable=patient, **how)
    return record


def select(chain: list[str], *, index, role: str,
           roles: Callable[[object], Collection[str]],
           taint: Iterable[str], needs: Iterable[str] = (),
           unavailable: Callable[[object], str | None],
           usable: Callable[[str], str | None],
           frontier_block: Callable[[list[str]], str | None],
           exclude: Iterable[str] = (), outside: bool = False, user_choice: bool = False,
           spread: bool = False, load: Callable[[str], int] | None = None) -> dict:  # fmt: skip
    """Judge the candidates of `chain` and choose one. `role`: "worker" | "single" | "orchestrator", what the
    run needs of the model. Without `spread` the first candidate that passes every check is chosen; with it,
    the least loaded (`load(model) / slots`) of those that pass and have the route of the first that passes.
    `outside`: the run will be given text from outside whatever its taint is now (its tools return it), which
    no `trusted_input_only` model may read."""
    chain = list(dict.fromkeys(chain))
    excluded = set(exclude)
    classes = sorted(set(taint))
    wanted = set(needs)
    outside = outside or contracts.outside(classes)
    blocked = None  # frontier_block(classes), asked once and only when a frontier candidate gets that far

    def judge(model_id: str) -> str:
        nonlocal blocked
        if model_id in excluded:
            return "excluded"
        model = index.models.get(model_id)
        if model is None or role not in roles(model):
            return "wrong_role"
        reason = unavailable(model)
        if reason is not None:
            return reason
        if not wanted <= set(model.capabilities):
            return "missing_capability"
        if model.frontier:
            if blocked is None:
                blocked = frontier_block(classes) or ""
            if blocked:
                return "taint_blocks_frontier"
        if model.trusted_input_only and outside:
            return "trusted_input_only"
        return usable(model_id) or "ok"

    whys: dict[str, str] = {}
    chosen: str | None = None
    if spread and load is not None:
        for model_id in chain:
            whys[model_id] = judge(model_id)
        passing = [model_id for model_id in chain if whys[model_id] == "ok"]
        if passing:
            route = index.models[passing[0]].route
            same = [model_id for model_id in passing if index.models[model_id].route == route]
            chosen = min(same, key=lambda m: (load(m) / max(1, index.models[m].slots), chain.index(m)))
            for model_id in passing:
                if model_id != chosen:  # passed over for its load, or never in question (another route)
                    before = chain.index(model_id) < chain.index(chosen)
                    whys[model_id] = "busy" if before and model_id in same else "not_tried"
    else:
        for model_id in chain:
            if chosen is not None:
                whys[model_id] = "not_tried"
                continue
            whys[model_id] = judge(model_id)
            if whys[model_id] == "ok":
                chosen = model_id

    candidates = []
    for model_id in chain:
        why = whys[model_id]
        verdict = "chosen" if model_id == chosen else "not_tried" if why == "not_tried" else "skipped"
        candidates.append({"model": model_id, "verdict": verdict, "why": why})
    if len(candidates) > CANDIDATES_MAX:
        kept = candidates[:CANDIDATES_MAX]
        if chosen is not None and all(c["model"] != chosen for c in kept):
            kept[-1] = next(c for c in candidates if c["model"] == chosen)
        candidates = kept

    if chosen is None:
        reason = "none"
    elif excluded:
        reason = "failover"
    elif chosen == chain[0]:
        reason = "user_choice" if user_choice else "first_choice"
    else:
        reason = REASON_BY_WHY.get(whys[chain[0]], "fallback_unavailable")
    return {"policy": POLICY_SPREAD if spread and load is not None else POLICY_CHAIN,
            "index_version": int(getattr(index, "version", 2)),
            "requested": chain[0] if chain else None, "chosen": chosen, "reason": reason,
            "needs": sorted(wanted), "candidates": candidates}  # fmt: skip
