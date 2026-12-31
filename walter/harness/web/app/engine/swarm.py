"""The engine tool `swarm` (ARCHITECTURE.md, section 9.11): several worker runs in one of five fixed patterns.

A swarm is one tool call of a root run. Every member is an ordinary worker run (`orchestrator.spawn_worker`,
reached as `deps.spawn`): depth stays 1. Which members run, in which order, for how many rounds and when to
stop is decided here, from the spec and the limits; of a member's output the engine reads one thing, the
verdict line. A report that is handed on, and every section of the result, is framed with a code that is
drawn for that one frame or result when its text exists (`deps.nonce()`), so no member has ever been shown
the code of a frame it writes into.

Besides the `EngineTool` methods the tool has what the engine's start of a turn calls on it: `spec_for`,
`refusal`, `forced_call` and `describe` (16.3).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .. import contracts
from ..contracts import HarnessError, new_id
from . import model_index, prompts
from .assemble import add_usage, zero_usage
from .loop import (
    LIMIT_WORDS, Outcome, Planned, Run, Turn, release_delegations, reserve_delegations, together, visible_files)  # fmt: skip
from .orchestrator import Skipped, file_classes, first_call_worst, grant_block, outside_block, skip_reason, worker_selection
from .selection import chain_of

log = logging.getLogger("web_harness.engine")

PARALLEL_PATTERNS = ("fanout", "map", "panel")  # a member without a model is skipped and the others run
SEQUENTIAL_PATTERNS = ("refine", "pipeline")  # each stage needs the one before it
CUSTOM_PREFIX = "custom-"
FORCED_CALL_ID = "forced_1"
ITEM_LABEL_CHARS = 32  # of a map item in the head of its report frame
PIPELINE_EARLIER_CHARS = prompts.SWARM_SECTION_MIN_CHARS  # an earlier stage's report in a pipeline's result
ARGUMENT_KEYS = ("team", "pattern", "roles", "count", "rounds", "items")  # of the request's swarm option

DESCRIPTION = (
    "Run several worker agents on one goal in a fixed pattern and get their combined reports. Use it when "
    "the work splits into independent parts (fanout, map), needs independent opinions (panel), a draft "
    "improved by criticism (refine), or stages that build on each other (pipeline). For one task use delegate."
)
LOCAL_ONLY_TEXT = ("team {name} reads sources that may not go to a frontier model; start it in a conversation "
                   "on a local model")  # fmt: skip
VERDICT_NOTE = ("End your report with one line of its own that reads VERDICT: approve, VERDICT: reject or "
                "VERDICT: abstain.")  # fmt: skip
CRITIC_NOTE = ("The report above is the draft of another agent for this goal. Review it: say what is wrong "
               "or missing and how to fix it. " + VERDICT_NOTE + " Approve only a draft that needs no change.")  # fmt: skip
REVISE_NOTE = ("The first report above is your earlier draft for this goal, the second a critique of it by "
               "another agent. Write the complete revised text; where you do not follow the critique, say why.")  # fmt: skip
STAGE_NOTE = "The report above is the result of the stage before yours. Build on it."
STOP_WORDS = {"tokens": "the turn's token share for swarms is used up",
              "wall": "too little of the turn's time is left for another run",
              "time": "its time was up",
              "member": "a member reached a limit"}  # fmt: skip
OUTCOME_STATUS = {"completed": "ok", "limit": "ok", "cancelled": "cancelled", "failed": "error"}


@dataclass(frozen=True)
class Slot:
    """One planned instance of a member: `reviewer`, or `reviewer#2` of a member with a count above 1."""

    member: str
    role: str
    lens: str = ""
    item: str = ""


@dataclass
class Spec:
    """A swarm as it would run: a team of the index, a user's own, or one composed for this call."""

    team: model_index.Swarm  # name as in the events: <name>, my.<name> or custom-<pattern>
    rounds: int  # refine: the rounds really planned (clamped to limits.swarm_rounds); else 1
    items: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.team.name

    @property
    def pattern(self) -> str:
        return self.team.pattern

    @property
    def quorum(self) -> str:
        return self.team.quorum or "majority"

    def slots(self) -> list[Slot]:
        """The members that run, in start order (refine: the author, then the critic)."""
        out: list[Slot] = []
        if self.pattern == "map":
            member = self.team.members[0]
            return [Slot(f"{member.name}#{k}", member.role, item=item) for k, item in enumerate(self.items, 1)]
        for member in self.team.members:
            for k in range(1, member.count + 1):
                name = member.name if member.count == 1 else f"{member.name}#{k}"
                out.append(Slot(name, member.role, lens=member.lens[k - 1] if member.lens else ""))
        return out

    @property
    def runs_max(self) -> int:
        if self.pattern == "refine":
            return 1 + 2 * self.rounds
        return len(self.slots())

    def wire_members(self) -> list[dict]:
        return [{"name": m.name, "role": m.role, "count": m.count} for m in self.team.members]


@dataclass
class Plan:
    """What `decide` fixed for one call."""

    spec: Spec
    slots: list[Slot]
    goal: str
    context: str
    files: list[str]
    taint: set  # the root's taint at the moment of the call
    feeds: dict[str, bool]  # member -> its report reaches a member whose chain holds a frontier model
    runs_max: int


@dataclass
class _Entry:
    slot: Slot
    round: int
    out: Any = None  # Run | Skipped, once the member has ended


@dataclass
class _Call:
    """The state of one running swarm call."""

    turn: Turn
    parent: Run
    plan: Plan
    swarm_id: str
    call_id: str
    deadline: float
    cost_cap: float
    token_cap: int
    entries: list[_Entry] = field(default_factory=list)
    status: str = "completed"
    stop: str = "done"
    rounds: int = 1
    verdict: str | None = None
    tally: dict | None = None
    partial: str | None = None  # why the swarm ended before every planned run (a key of STOP_WORDS)
    handed: list[str] = field(default_factory=list)  # files the members so far created: they go on with the reports

    @property
    def runs(self) -> list[Run]:
        return [e.out for e in self.entries if isinstance(e.out, Run)]

    def end(self, status: str, stop: str, partial: str | None = None) -> None:
        self.status, self.stop, self.partial = status, stop, partial


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _setting(deps: Any, key: str, default: Any) -> Any:
    try:
        value = deps.settings.get(key)
    except Exception:  # noqa: BLE001 - the view promises a valid value; a broken one must not stop a turn
        return default
    return default if value is None else value


def _limit_setting(deps: Any, key: str) -> int:
    """An admin's limit (section 13): the setting, else the limit, never above its hard maximum."""
    name = contracts.SETTING_LIMITS[key]
    default, hard = deps.limits[name], contracts.LIMITS[name][1]
    value = _setting(deps, key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1:
        value = default
    return max(1, int(min(value, hard) if hard is not None else value))


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part and part.strip())


def _money(value: float) -> float:
    return round(value, 8)


def verdict_of(text: str) -> str:
    """The one thing the engine reads from a member's output: the last line that is a verdict line; anything
    else is `abstain`."""
    found = contracts.VERDICT_RE.findall(text or "")
    return found[-1].lower() if found else "abstain"


def quorum_verdict(quorum: str, approve: int, voters: int) -> str:
    """A panel's verdict over ALL its voters, the skipped ones included."""
    if quorum == "unanimous":
        passed = voters > 0 and approve == voters
    elif quorum == "any":
        passed = approve >= 1
    else:  # majority
        passed = approve * 2 > voters
    return "approve" if passed else "reject"


def standing_verdict(quorum: str, approve: int, unheard: int, voters: int) -> str | None:
    """The verdict of a panel that ended before `unheard` of its voters had voted: the one that holds
    whatever they would have said, else None."""
    verdict = quorum_verdict(quorum, approve, voters)
    return verdict if verdict == quorum_verdict(quorum, approve + unheard, voters) else None


def member_goal(goal: str, slot: Slot) -> str:
    """The goal of one member: the swarm's, with its angle or its item as one line of data."""
    out = goal
    if slot.lens:
        out += "\nYour angle: " + prompts._plain(slot.lens, int(contracts.limit("TEAM_LENS_CHARS")))
    if slot.item:
        out += "\nItem: " + slot.item
    return out


class Swarm:
    """The engine tool `swarm`. `decide` runs for every call of a batch, in order, before the batch starts."""

    def __init__(self, deps: Any):
        self.deps = deps
        self.spec = self._definition([])

    # --- the tool definition -------------------------------------------------------------------------------
    def _definition(self, own: list[str]) -> dict:
        """The tool as a root run sees it. Its arguments name teams and roles only: never a model, a tool
        selector or a prompt. A user's team is named and never described (its description is free text)."""
        index, limit = self.deps.index, contracts.limit
        teams = [*index.swarms, *own]
        listing = "; ".join(f"{t.name} ({t.pattern}): {t.description}" for t in index.swarms.values())
        tasks = "; ".join(f"{name}: {task.description}" for name, task in index.tasks.items())
        properties: dict = {}
        if teams:
            properties["team"] = {"type": "string", "enum": teams,
                                  "description": "A named team. " + listing if listing else "A named team."}  # fmt: skip
        properties.update({
            "pattern": {"type": "string", "enum": list(contracts.SWARM_PATTERNS),
                        "description": "Instead of a team: the pattern of a swarm composed for this call, with roles."},
            "roles": {"type": "array", "items": {"type": "string", "enum": list(index.tasks)}, "minItems": 1,
                      "maxItems": int(limit("SWARM_MEMBERS_MAX")),
                      "description": "The task type of each member of a composed swarm. " + tasks},
            "count": {"type": "integer", "minimum": 1, "maximum": int(limit("SWARM_MEMBERS_MAX")),
                      "description": "With one role in fanout or panel: how many members of it."},
            "items": {"type": "array", "items": {"type": "string"}, "maxItems": int(limit("SWARM_MAP_ITEMS")),
                      "description": "map only: one member runs per item."},
            "rounds": {"type": "integer", "minimum": 1, "maximum": int(contracts.LIMITS["LIMIT_SWARM_ROUNDS"][1]),
                       "description": "refine only: at most this many rounds of critique and revision."},
            "goal": {"type": "string", "description": "What every member works on, and what its report must contain."},
            "context": {"type": "string", "description": "Facts, constraints, earlier findings the members need."},
            "files": {"type": "array", "items": {"type": "string"}, "maxItems": int(limit("DELEGATE_FILES")),
                      "description": "Names of the uploads and artifacts every member may read."},
        })  # fmt: skip
        return {"name": "swarm", "description": DESCRIPTION,
                "parameters": {"type": "object", "required": ["goal"], "properties": properties}}  # fmt: skip

    def spec_for(self, turn: Turn) -> dict:
        """The tool definition with this turn's team enum: the index teams, then `my.<name>` for each of the
        user's own."""
        own = [name for name in turn.teams if isinstance(name, str) and name.startswith(contracts.USER_TEAM_PREFIX)
               and contracts.TEAM_WIRE_RE.match(name) and name not in self.deps.index.swarms]  # fmt: skip
        return self._definition(own)

    def offered(self, turn: Turn, run: Run) -> bool:
        """The root run of an orchestrator or swarm turn, when the index has a task to give a member."""
        return run.role == "root" and turn.mode in ("orchestrator", "swarm") and bool(self.deps.index.tasks)

    # --- from arguments to a spec ----------------------------------------------------------------------------
    def _user_team(self, name: str, spec: dict) -> tuple[model_index.Swarm | None, list[str]]:
        """A user's team through the one validator (section 10). `name` is `my.<name>` or the stored name."""
        prefix = contracts.USER_TEAM_PREFIX
        bare = name[len(prefix):] if isinstance(name, str) and name.startswith(prefix) else name
        if not isinstance(spec, dict):
            return None, ["a team must be an object"]
        table = {key: value for key, value in spec.items() if key != "name" and value is not None}
        if isinstance(table.get("members"), list):
            table["members"] = [{k: v for k, v in m.items() if v is not None} if isinstance(m, dict) else m
                                for m in table["members"]]  # fmt: skip
        team, problems = model_index.check_swarm(self.deps.index, bare, table)
        if team is None:
            return None, problems or ["the team is not valid"]
        return dataclasses.replace(team, name=prefix + team.name), []

    def _team(self, name, teams: dict) -> tuple[model_index.Swarm | None, str | None]:
        index = self.deps.index
        if not isinstance(name, str) or not name:
            return None, "team must be the name of a team"
        if name in index.swarms:
            return index.swarms[name], None
        if name.startswith(contracts.USER_TEAM_PREFIX) and name in teams:
            team, problems = self._user_team(name, teams[name])
            if team is None:
                return None, f"team {name} is no longer valid: {problems[0]}"
            return team, None
        known = ", ".join([*index.swarms, *(n for n in teams if isinstance(n, str))][:40]) or "none"
        return None, f"unknown team {prompts._plain(name, 64)}; the teams are: {known}"

    def _compose(self, pattern, roles, count) -> tuple[model_index.Swarm | None, str | None]:
        """The ad hoc form: a pattern and roles (9.11, the table's second column)."""
        index = self.deps.index
        most = int(contracts.limit("SWARM_MEMBERS_MAX"))
        if pattern not in contracts.SWARM_PATTERNS:
            return None, "pattern must be one of " + ", ".join(contracts.SWARM_PATTERNS)
        if not isinstance(roles, list) or not 1 <= len(roles) <= most \
                or not all(isinstance(r, str) and r in index.tasks for r in roles):
            return None, f"roles must be 1 to {most} of the task types ({', '.join(index.tasks)})"
        if count is not None and (not _is_int(count) or not 1 <= count <= most):
            return None, f"count must be an integer from 1 to {most}"
        if count is not None and (pattern not in ("fanout", "panel") or len(roles) != 1):
            return None, "count is only for a fanout or a panel with exactly one role"
        if pattern == "map" and len(roles) != 1:
            return None, "map needs exactly one role"
        if pattern == "refine" and len(roles) != 2:
            return None, "refine needs exactly two roles: the author, then the critic"
        if pattern == "pipeline" and len(roles) < 2:
            return None, "pipeline needs 2 to 6 roles, in order"
        if pattern == "panel" and len(roles) == 1 and (count or 1) < 2:
            return None, "panel needs one role and a count of at least 2, or 2 to 6 roles"
        members = []
        for position, role in enumerate(roles):
            base = role if contracts.TEAM_NAME_RE.match(role) else "member"
            name = base if base == role and roles.count(role) == 1 else f"{base[:21]}-{position + 1}"
            members.append({"name": name, "role": role, "count": count if count is not None else 1})
        team, problems = model_index.check_swarm(index, CUSTOM_PREFIX + pattern, {"pattern": pattern, "members": members})
        if team is None:
            return None, problems[0] if problems else "the swarm is not valid"
        return team, None

    def _spec(self, args: dict, teams: dict) -> tuple[Spec | None, str | None]:
        """(the swarm these arguments name, None) or (None, what is wrong with them). The same for a tool
        call and for the `swarm` option of a user's turn."""
        name, pattern = args.get("team"), args.get("pattern")
        if (name is None) == (pattern is None):
            return None, "give either team, or pattern with roles"
        if name is not None:
            if args.get("roles") is not None or args.get("count") is not None:
                return None, "roles and count belong to pattern, not to a team"
            team, problem = self._team(name, teams)
        else:
            team, problem = self._compose(pattern, args.get("roles"), args.get("count"))
        if team is None:
            return None, problem
        rounds = args.get("rounds")
        hard = int(contracts.LIMITS["LIMIT_SWARM_ROUNDS"][1])
        if rounds is not None:
            if team.pattern != "refine":
                return None, "rounds is only for the pattern refine"
            if not _is_int(rounds) or not 1 <= rounds <= hard:
                return None, f"rounds must be an integer from 1 to {hard}"
        planned = 1
        if team.pattern == "refine":  # above the setting it is clamped, silently
            planned = min(int(rounds or team.rounds or 1), _limit_setting(self.deps, "limits.swarm_rounds"))
        items = args.get("items")
        cleaned: list[str] = []
        if team.pattern == "map":
            most = int(contracts.limit("SWARM_MAP_ITEMS"))
            if not isinstance(items, list) or not 1 <= len(items) <= most or not all(isinstance(i, str) for i in items):
                return None, f"map needs items: a list of 1 to {most} strings"
            # Items are data: one line each, no brackets, cut to SWARM_ITEM_CHARS.
            cleaned = [prompts._plain(item, int(contracts.limit("SWARM_ITEM_CHARS"))) for item in items]
            if not all(cleaned):
                return None, "an item is empty"
        elif items:
            return None, "items is only for the pattern map"
        return Spec(team=team, rounds=planned, items=tuple(cleaned)), None

    def _files(self, turn: Turn, run: Run, value) -> tuple[list[str], str | None]:
        """(the granted names, None) or ([], what is wrong with `files`): the rule of `delegate`."""
        if value is None:
            return [], None
        most = int(self.deps.limits["DELEGATE_FILES"])
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            return [], "files must be a list of file names"
        if len(value) > most:
            return [], f"files names {len(value)} files, the limit is {most}"
        names = list(dict.fromkeys(value))
        unknown = [name for name in names if name not in turn.manifest]
        if unknown:
            known = [info["name"] for info in visible_files(turn, run)[0]]
            listing = ", ".join(prompts._plain(name, prompts.FILE_NAME_CHARS) for name in known[:50]) or "none"
            return [], (f"no such file: {prompts._plain(unknown[0], prompts.FILE_NAME_CHARS)}; "
                        f"the files of this conversation are: {listing}")  # fmt: skip
        return names, None

    # --- what a spec means for privacy and availability ---------------------------------------------------
    def _local_root_only(self, spec: Spec) -> bool:
        """Rule 3: a member's role holds a sensitive selector whose class the privacy settings do not open
        to a frontier model."""
        return any(model_index.local_root_only(self.deps.index.tasks.get(member.role), self.deps.toolbox.frontier_block)
                   for member in spec.team.members)  # fmt: skip

    def _chain_frontier(self, role: str) -> bool:
        index = self.deps.index
        return any(index.models[m].frontier for m in chain_of(index, index.tasks[role]) if m in index.models)

    def _feeds(self, spec: Spec, slots: list[Slot]) -> dict[str, bool]:
        """Per member: does its report reach, directly or through later stages, a member whose chain holds a
        frontier model. Computed from the spec before the first spawn."""
        if spec.pattern == "refine":  # the draft goes to the critic and the critique back, round after round
            both = any(self._chain_frontier(slot.role) for slot in slots)
            return {slot.member: both for slot in slots}
        if spec.pattern == "pipeline":
            return {slot.member: any(self._chain_frontier(later.role) for later in slots[position + 1:])
                    for position, slot in enumerate(slots)}  # fmt: skip
        return {slot.member: False for slot in slots}

    def _selections(self, spec: Spec, taint) -> dict[str, dict]:
        """role -> the selection a member of it would get now with this start taint."""
        deps = self.deps
        return {role: worker_selection(deps, deps.index.tasks[role], taint)
                for role in dict.fromkeys(member.role for member in spec.team.members)}  # fmt: skip

    def _unavailable(self, spec: Spec, records: dict[str, dict], taint) -> tuple[str, str] | None:
        """The one availability rule of 7.3: (rule, text) when the team cannot run, else None. A parallel
        pattern is unavailable only when NO member has a model, a sequential one when ANY member has none."""
        missing = [role for role, record in records.items() if not record.get("chosen")]
        if not missing:
            return None
        if spec.pattern in PARALLEL_PATTERNS and len(missing) < len(records):
            return None
        return skip_reason(self.deps, self.deps.index.tasks[missing[0]], records[missing[0]], taint)

    # --- decide ---------------------------------------------------------------------------------------------
    async def decide(self, turn: Turn, run: Run, planned: Planned) -> dict:
        deps, limits = self.deps, self.deps.limits
        if run.role != "root":  # depth 1, whatever the run's tool table holds (9.5)
            return {"action": "deny", "reason": "this tool was not offered to this run", "rule": "not_offered"}
        args = planned.args or {}
        goal, context = args.get("goal"), args.get("context", "")
        files: list[str] = []
        spec, problem = self._spec(args, turn.teams)
        if problem is None:
            if not isinstance(goal, str) or not goal.strip():
                problem = "goal is required"
            elif len(goal) > limits["DELEGATE_GOAL_CHARS"]:
                problem = f"goal has {len(goal)} characters, the limit is {int(limits['DELEGATE_GOAL_CHARS'])}"
            elif context is not None and not isinstance(context, str):
                problem = "context must be a string"
            elif context is not None and len(context) > limits["DELEGATE_CONTEXT_CHARS"]:
                problem = f"context has {len(context)} characters, the limit is {int(limits['DELEGATE_CONTEXT_CHARS'])}"
            else:
                files, problem = self._files(turn, run, args.get("files"))
        if problem:
            return {"action": "deny", "reason": f"invalid arguments: {problem}", "rule": "invalid_arguments",
                    "status": "error"}  # fmt: skip
        context = context or ""
        slots = spec.slots()
        feeds = self._feeds(spec, slots)
        # 3. What a member would read may not go to a frontier model, and the root is bound for one.
        if run.frontier_bound and self._local_root_only(spec):
            return {"action": "deny", "reason": LOCAL_ONLY_TEXT.format(name=spec.name), "rule": "frontier"}
        blocked = grant_block(turn, run, files, feeds_frontier=bool(slots) and all(feeds.values()))
        if blocked:  # a grant that no member could use is refused before it taints anything
            return {"action": "deny", "reason": blocked, "rule": "frontier"}
        blocked = outside_block(turn, run, [member.role for member in spec.team.members], files)
        if blocked:
            return {"action": "deny", "reason": blocked, "rule": "trusted_input"}
        # 4. The size is fixed here: the swarm reserves its runs at once and gives back what it did not use.
        runs_max = spec.runs_max
        left = max(0, turn.max_delegations - turn.delegations)
        if not reserve_delegations(turn, run, runs_max):
            return {"action": "deny", "rule": "limit",
                    "reason": f"this swarm needs {runs_max} runs and {left} are left in this turn"}  # fmt: skip
        taint = set(run.taint)
        start = taint | file_classes(turn, files)
        # 5. Is the team available for the root's taint as it is now.
        records = self._selections(spec, start)
        unavailable = self._unavailable(spec, records, start)
        if unavailable:
            release_delegations(turn, runs_max)
            rule, reason = unavailable
            return {"action": "deny", "reason": reason, "rule": rule,
                    "status": "denied" if rule == "frontier" else "error"}  # fmt: skip
        # 6. The members that would start on a frontier model must each be able to pay their first call.
        worst, paying = 0.0, 0
        for slot in slots:
            chosen = records[slot.role].get("chosen")
            model = deps.index.models.get(chosen) if chosen else None
            if model is not None and model.frontier:
                worst += first_call_worst(turn, deps.index.tasks[slot.role], model, member_goal(goal, slot), context)
                paying += 1
        # A member reserves against ceiling x SWARM_COST_SHARE of the turn's WHOLE spend (`Run.cost_cap`), so
        # what the members can still reserve is that cap less what the turn has spent and reserved. It is
        # never more than `remaining x share`, the bound 9.11 writes.
        share, ledger = float(limits["SWARM_COST_SHARE"]), turn.ledger
        room = min(ledger.remaining() * share, ledger.ceiling * share - (ledger.ceiling - ledger.remaining()))
        if paying and worst > room:
            release_delegations(turn, runs_max)
            return {"action": "deny", "rule": "limit",
                    "reason": f"the cost limit of this turn cannot cover the first call of each of the {paying} "
                              "runs that would start on a frontier model"}  # fmt: skip
        planned.plan = Plan(spec=spec, slots=slots, goal=goal, context=context, files=files, taint=taint,
                            feeds=feeds, runs_max=runs_max)  # fmt: skip
        return {"action": "run", "reason": "", "rule": "none"}

    # --- execute --------------------------------------------------------------------------------------------
    async def execute(self, turn: Turn, parent: Run, planned: Planned) -> Outcome:
        deps, limits = self.deps, self.deps.limits
        plan: Plan = planned.plan
        spec = plan.spec
        began = deps.clock()
        call = _Call(turn=turn, parent=parent, plan=plan, swarm_id=new_id("swarm"), call_id=planned.tool_call_id,
                     deadline=turn.deadline - float(limits["SWARM_SYNTH_RESERVE_S"]),
                     cost_cap=turn.ledger.ceiling * float(limits["SWARM_COST_SHARE"]),
                     token_cap=int(float(limits["SWARM_TOKEN_SHARE"]) * float(limits["LIMIT_TURN_TOKENS"])))  # fmt: skip
        try:
            await turn.emit({"type": "swarm.started", "swarm_id": call.swarm_id, "run_id": parent.id,
                             "tool_call_id": call.call_id, "name": spec.name, "pattern": spec.pattern,
                             "members": spec.wire_members(), "rounds_max": spec.rounds, "runs_max": plan.runs_max})  # fmt: skip
            try:
                await {"refine": self._refine, "pipeline": self._pipeline}.get(spec.pattern, self._parallel)(call)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a swarm that was announced is always closed
                log.error("swarm failed (%s)", exc.__class__.__name__)
                call.end("failed", "member_failed")
            if turn.control.cancelled.is_set() or any(r.status == "cancelled" for r in call.runs):
                call.end("cancelled", "cancelled")  # nothing follows the members' run.completed but swarm.completed
        finally:
            release_delegations(turn, plan.runs_max - len(call.runs))

        runs = call.runs
        usage = zero_usage()
        taint: set = set()
        for run in runs:
            add_usage(usage, run.usage)
            taint |= set(run.taint)
        if call.status == "limit" and call.partial:
            # The members of a parallel swarm are all started at once: what it got is the ones that completed.
            ended = len(runs) if spec.pattern in SEQUENTIAL_PATTERNS else sum(r.status == "completed" for r in runs)
            await turn.emit({"type": "notice", "level": "warn", "code": "swarm_partial", "run_id": parent.id,
                             "message": f"the swarm ended after {ended} of {plan.runs_max} planned runs: "
                                        f"{STOP_WORDS[call.partial]}"})  # fmt: skip
        await turn.emit({"type": "swarm.completed", "swarm_id": call.swarm_id, "run_id": parent.id,
                         "status": call.status, "stop_reason": call.stop, "rounds": call.rounds, "runs": len(runs),
                         "verdict": call.verdict, "tally": call.tally, "usage": usage,
                         "cost_usd": _money(sum(run.cost for run in runs)),
                         "duration_ms": max(0, int(round((deps.clock() - began) * 1000)))})  # fmt: skip

        sections = self._sections(call)
        share = max(prompts.SWARM_SECTION_MIN_CHARS, int(limits["SWARM_RESULT_CHARS"]) // max(1, len(sections)))
        truncated = any(cut or len(text) > share for (_, _, _, text), cut in sections)
        summary = {"name": spec.name, "pattern": spec.pattern, "runs": len(runs), "rounds": call.rounds,
                   "verdict": call.verdict, "stop": call.stop,
                   # a refine's tally is its critic round by round, for the page: to the root it would read
                   # as a vote of several agents, so its summary line keeps the one verdict
                   "tally": call.tally if spec.pattern == "panel" else None}  # fmt: skip
        # the result's own code, drawn now that every report exists: not the turn's (which frames the files)
        # and not one a handoff has shown to a member
        text = prompts.swarm_result(str(deps.nonce()), summary, [section for section, _ in sections])
        error = None
        if call.status == "failed":
            error = {"code": "member_failed", "message": "a member of the swarm could not run or failed"}
        return Outcome(status=OUTCOME_STATUS[call.status], result=text,
                       content=prompts.tool_content("swarm", None, text), data_class=contracts.worst_class(taint),
                       truncated=truncated, error=error, child_run_id=None, taint=frozenset(taint),
                       stopped=call.status == "cancelled")  # fmt: skip

    # --- the parts every pattern uses -------------------------------------------------------------------
    async def _progress(self, call: _Call, phase: str, round: int) -> None:
        await call.turn.emit({"type": "swarm.progress", "swarm_id": call.swarm_id, "run_id": call.parent.id,
                              "round": round, "phase": phase, "done": len(call.runs),
                              "total": call.plan.runs_max})  # fmt: skip

    def _halt(self, call: _Call, sequential: bool) -> bool:
        """Before each spawn: True (and the swarm's end is set) when no further run may start."""
        turn = call.turn
        if turn.control.cancelled.is_set():
            call.end("cancelled", "cancelled")
        elif turn.tokens >= call.token_cap:
            call.end("limit", "limit", "tokens")
        elif sequential and call.deadline - self.deps.clock() < float(self.deps.limits["SWARM_STAGE_MIN_S"]):
            call.end("limit", "limit", "wall")
        else:
            return False
        return True

    async def _spawn(self, call: _Call, slot: Slot, round: int, *, context: str, taint: set, after: tuple = ()):
        """One member, run to its end: the Run, or Skipped when no model may run it with this taint.

        A member that is given a report (`after`) is given the files of that report as well: the ones the
        members before it created in this swarm call. The worker prompt tells every member to put a long
        result in a file and to report its name, so a critic or a next stage that could not open that file
        would be handed a name and nothing else, and an author could not revise its own draft (its
        revision is a new run). Every run of a sequential pattern receives, directly or through the reports
        in between, the report of every run before it, and with it that run's taint, which holds the
        classes of what it wrote: the grant adds no class the member does not start with. Parallel members
        are given no report and no file of another member."""
        plan, turn = call.plan, call.turn
        entry = _Entry(slot, round)
        call.entries.append(entry)  # in spawn order, which is the order of the result's sections
        files = list(dict.fromkeys([*plan.files, *call.handed])) if after else plan.files
        try:
            entry.out = await self.deps.spawn(
                turn, call.parent, task=self.deps.index.tasks[slot.role], goal=member_goal(plan.goal, slot),
                context=context, taint=set(taint), call_id=call.call_id, files=files, swarm_id=call.swarm_id,
                member=slot.member, round=round, after=tuple(after), feeds_frontier=plan.feeds.get(slot.member, False),
                deadline=call.deadline, cost_cap=call.cost_cap, token_cap=call.token_cap)  # fmt: skip
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one member that could not be started does not end the others
            log.error("swarm member failed to start (%s)", exc.__class__.__name__)
            entry.out = Skipped("the member could not be started", {})
        if isinstance(entry.out, Run):
            call.handed += [name for name in sorted(entry.out.created) if name not in call.handed]
        return entry.out

    def _usable(self, call: _Call, out) -> bool:
        """Sequential patterns: may the next stage build on this member. Sets the swarm's end when not."""
        if isinstance(out, Run) and out.status == "completed" and not call.turn.control.cancelled.is_set():
            return True
        if call.turn.control.cancelled.is_set() or (isinstance(out, Run) and out.status == "cancelled"):
            call.end("cancelled", "cancelled")
        elif isinstance(out, Run) and out.status == "limit":
            call.end("limit", "limit", "member")  # the swarm returns what it has
        else:
            call.end("failed", "member_failed")
        return False

    def _frame(self, call: _Call, slot: Slot, run: Run) -> str:
        """A report as it is handed on: cut, escaped, in a frame with a code of its own. The reader of this
        frame is a member, and the code it reads here frames nothing else: not the result, not a later handoff."""
        return prompts.agent_report(str(self.deps.nonce()), slot.member,
                                    run.final_text[: int(self.deps.limits["SWARM_HANDOFF_CHARS"])])  # fmt: skip

    # --- the five patterns ----------------------------------------------------------------------------------
    async def _parallel(self, call: _Call) -> None:
        """fanout, map and panel: all members together on the same goal; none sees another's report."""
        plan = call.plan
        panel = plan.spec.pattern == "panel"
        if self._halt(call, False):
            return
        await self._progress(call, "spawn", 1)
        context = _join(plan.context, VERDICT_NOTE) if panel else plan.context
        await together(*(self._spawn(call, slot, 1, context=context, taint=plan.taint) for slot in plan.slots))
        if call.turn.control.cancelled.is_set() or any(r.status == "cancelled" for r in call.runs):
            return
        if not call.runs:  # every member lost its model between the decision and the start
            call.end("failed", "member_failed")
            return
        # The members start together and work as they are admitted, so each of them meets the swarm's own limits
        # itself: the token share before every call (`Run.token_cap`), the deadline at work or still queued for
        # admission. The ones that did say so for the swarm. A member that used up its OWN wall clock does not.
        cut_off = {r.id: "tokens" if r.reason == LIMIT_WORDS["tokens"] else "time" for r in call.runs
                   if r.status == "limit" and (r.reason == LIMIT_WORDS["tokens"]
                                               or (r.reason == LIMIT_WORDS["wall"] and r.deadline >= call.deadline))}  # fmt: skip
        if cut_off:
            call.end("limit", "limit", "tokens" if "tokens" in cut_off.values() else "time")
        if not panel:
            await self._progress(call, "collect", 1)
            return
        voters = []
        for entry in call.entries:
            run = entry.out if isinstance(entry.out, Run) else None
            verdict = verdict_of(run.final_text) if run is not None and run.status == "completed" else "abstain"
            voters.append({"member": entry.slot.member, "verdict": verdict,
                           "classes": sorted(run.taint) if run is not None else []})  # fmt: skip
        counts = {v: sum(1 for voter in voters if voter["verdict"] == v) for v in contracts.VERDICTS}
        # with the rule the verdict was made by: 2 of 3 approving is approve for one team and reject for another
        call.tally = {**counts, "voters": voters, "quorum": plan.spec.quorum}
        call.verdict = standing_verdict(plan.spec.quorum, counts["approve"], len(cut_off), len(voters))
        await self._progress(call, "vote", 1)

    async def _refine(self, call: _Call) -> None:
        """An author drafts; per round a critic reviews and, unless it approves, the author revises."""
        plan = call.plan
        author, critic = plan.slots
        if self._halt(call, True):
            return
        await self._progress(call, "spawn", 1)
        draft = await self._spawn(call, author, 1, context=plan.context, taint=plan.taint)
        if not self._usable(call, draft):
            return
        voters: list[dict] = []
        for round in range(1, plan.spec.rounds + 1):  # counted here, whatever a member writes
            if self._halt(call, True):
                return
            call.rounds = round  # a round counts once its critic may start
            await self._progress(call, "spawn", round)
            critique = await self._spawn(
                call, critic, round, context=_join(plan.context, self._frame(call, author, draft), CRITIC_NOTE),
                taint=plan.taint | set(draft.taint), after=(draft.id,))  # fmt: skip
            reviewed = self._usable(call, critique)
            # One voter per round, in round order: the page shows what each round ended with (6.1, 16.3).
            # A round whose critic did not complete is recorded too, without a verdict: the swarm's verdict
            # is the one of its last counted round, never an earlier round's for a draft nobody reviewed.
            call.verdict = verdict_of(critique.final_text) if reviewed else None
            voters.append({"member": critic.member, "verdict": call.verdict,
                           "classes": sorted(critique.taint) if isinstance(critique, Run) else []})  # fmt: skip
            call.tally = {**{v: sum(1 for voter in voters if voter["verdict"] == v) for v in contracts.VERDICTS},
                          "voters": list(voters)}  # fmt: skip
            if not reviewed:
                return
            if call.verdict == "approve":
                call.end("completed", "approved")
                return
            if self._halt(call, True):
                return
            await self._progress(call, "revise", round)
            revision = await self._spawn(
                call, author, round,
                context=_join(plan.context, self._frame(call, author, draft), self._frame(call, critic, critique),
                              REVISE_NOTE),
                taint=plan.taint | set(draft.taint) | set(critique.taint), after=(draft.id, critique.id))  # fmt: skip
            if not self._usable(call, revision):
                return
            same = _digest(revision.final_text) == _digest(draft.final_text)
            draft = revision
            if same:
                call.end("completed", "no_change")
                return
        call.end("completed", "round_limit")

    async def _pipeline(self, call: _Call) -> None:
        """One stage after the other; stage k gets the report of stage k - 1."""
        plan = call.plan
        before: tuple[Slot, Run] | None = None
        for slot in plan.slots:
            if self._halt(call, True):
                return
            await self._progress(call, "spawn", 1)
            context, taint, after = plan.context, set(plan.taint), ()
            if before is not None:
                context = _join(plan.context, self._frame(call, *before), STAGE_NOTE)
                taint |= set(before[1].taint)
                after = (before[1].id,)
            out = await self._spawn(call, slot, 1, context=context, taint=taint, after=after)
            if not self._usable(call, out):
                return
            before = (slot, out)

    # --- the result -------------------------------------------------------------------------------------------
    def _sections(self, call: _Call) -> list[tuple[tuple[str, str, str, str], bool]]:
        """((member, model answered, status, text), already cut) per member, in start order. refine: the last
        draft that stands and what the critic of the last round made of it; pipeline: every stage, the
        earlier ones clipped."""
        pattern = call.plan.spec.pattern
        entries = [e for e in call.entries if e.out is not None]
        if pattern == "refine":
            critic = call.plan.slots[1].member
            chosen: dict[str, _Entry] = {}
            for entry in entries:
                held = chosen.get(entry.slot.member)
                done = isinstance(entry.out, Run) and entry.out.status == "completed"
                # The last report that stands: a revision that did not complete does not replace the draft.
                # A critique stands only for the draft it read: a later critic that did not complete is
                # shown as that, not the earlier round's critique beside a draft it never saw.
                if held is None or done or entry.slot.member == critic \
                        or not (isinstance(held.out, Run) and held.out.status == "completed"):
                    chosen[entry.slot.member] = entry
            entries = list(chosen.values())
        out = []
        for position, entry in enumerate(entries):
            slot, result = entry.slot, entry.out
            label = slot.member
            if slot.item:  # a map report is labelled with its item, as data: one line, no separators
                label = f"{slot.member} ({slot.item[:ITEM_LABEL_CHARS].replace(';', ',')})"
            if isinstance(result, Run):
                text = result.final_text if result.status == "completed" else result.last_text
                if result.status != "completed":
                    text += ("\n" if text else "") + f"[member ended early: {result.reason}]"
                model, status = result.answered or result.model.id, result.status
            else:
                reason = str(getattr(result, "reason", "") or "no model may run it")
                reason = reason[len("error: "):] if reason.startswith("error: ") else reason
                text, model, status = f"[member skipped: {reason}]", "none", "skipped"
            cut = False
            if pattern == "pipeline" and position < len(entries) - 1 and len(text) > PIPELINE_EARLIER_CHARS:
                text, cut = text[:PIPELINE_EARLIER_CHARS], True
            out.append(((label, model, status, text), cut))
        return out

    # --- what the start of a turn calls (16.3) ---------------------------------------------------------------
    def refusal(self, request: dict, root_model) -> str | None:
        """The `swarm_unavailable` message for `check_turn`, or None: a swarm turn that would pass only to
        have its one tool call refused is refused before it starts."""
        option = request.get("swarm")
        if option is None:
            return None
        if not isinstance(option, dict):
            return "the swarm option must name a team, or a pattern with roles"
        teams = {t["name"]: t for t in request.get("teams") or []
                 if isinstance(t, dict) and isinstance(t.get("name"), str)}  # fmt: skip
        spec, problem = self._spec({key: option.get(key) for key in ARGUMENT_KEYS}, teams)
        if spec is None:
            return problem
        text = str(request.get("text") or "")
        most = int(self.deps.limits["DELEGATE_GOAL_CHARS"])
        if len(text) > most:
            return f"a team's goal may be at most {most:,} characters; this text has {len(text):,}"
        if not text.strip():
            return "a team needs a goal: write what it should work on"
        if bool(getattr(root_model, "frontier", False)) and self._local_root_only(spec):
            return LOCAL_ONLY_TEXT.format(name=spec.name)
        if getattr(root_model, "trusted_input_only", False) \
                and any(model_index.reads_outside(self.deps.index.tasks.get(m.role)) for m in spec.team.members):  # fmt: skip
            return (f"team {spec.name} reads text from outside, which {root_model.label} may not read; "
                    "choose another model for this conversation")  # fmt: skip
        allowed = _limit_setting(self.deps, "limits.delegations")
        if spec.runs_max > allowed:
            return f"team {spec.name} needs {spec.runs_max} runs and a turn may start {allowed}"
        taint = {c for c in request.get("taint") or [] if c in contracts.DATA_CLASSES}
        for info in request.get("attachments") or []:
            if isinstance(info, dict):
                taint |= {c for c in info.get("classes") or [] if c in contracts.DATA_CLASSES}
        unavailable = self._unavailable(spec, self._selections(spec, taint), taint)
        if unavailable:
            reason = unavailable[1]
            return reason[len("error: "):] if reason.startswith("error: ") else reason
        return None

    def forced_call(self, request: dict) -> dict:
        """The step-1 tool call of a swarm turn, written by the engine: the request's option, the user's
        text as the goal and the attachments' names as the files every member is granted."""
        option = request.get("swarm") if isinstance(request.get("swarm"), dict) else {}
        arguments: dict = {}
        for key in ("team", "pattern", "roles", "count"):
            if option.get(key) is not None:
                arguments[key] = option[key]
        arguments["goal"] = str(request.get("text") or "")
        for key in ("rounds", "items"):
            if option.get(key) is not None:
                arguments[key] = option[key]
        arguments["files"] = [info["name"] for info in request.get("attachments") or []
                              if isinstance(info, dict) and isinstance(info.get("name"), str)]  # fmt: skip
        return {"id": FORCED_CALL_ID, "name": "swarm", "arguments": json.dumps(arguments, ensure_ascii=False)}

    def describe(self, spec: dict | None = None, *, taint=()) -> "dict | list[dict]":
        """One catalogue entry of 7.3 for a team spec (a user's: `{"name": "my.<name>", "description",
        "pattern", "members", "rounds"?, "quorum"?}`; raises HarnessError("bad_team") with the validator's
        first problem), or, without a spec, the entries of the index teams. No I/O."""
        classes = [c for c in taint or () if c in contracts.DATA_CLASSES]
        if spec is None:
            return [self._entry(team, "index", classes) for team in self.deps.index.swarms.values()]
        if not isinstance(spec, dict):
            raise HarnessError("bad_team", "a team must be an object")
        team, problems = self._user_team(spec.get("name"), spec)
        if team is None:
            raise HarnessError("bad_team", problems[0])
        return self._entry(team, "user", classes)

    def _entry(self, team: model_index.Swarm, origin: str, taint: list[str]) -> dict:
        deps = self.deps
        refine, is_map = team.pattern == "refine", team.pattern == "map"
        rounds = min(int(team.rounds or 1), _limit_setting(deps, "limits.swarm_rounds")) if refine else 1
        spec = Spec(team=team, rounds=rounds)
        records = self._selections(spec, taint)
        available = self._unavailable(spec, records, taint) is None
        if team.pattern in SEQUENTIAL_PATTERNS:
            at_once = 1  # one member works at a time, whatever the models
        else:
            # The members are selected one after the other, as the engine spawns them, each seeing the ones
            # planned before it: a `spread` role therefore divides over its chain (9.10) and the others
            # stay on their effective model.
            on_model: dict[str, int] = {}
            for member in team.members:
                task = deps.index.tasks[member.role]
                count = int(contracts.limit("SWARM_MAP_ITEMS")) if is_map else member.count
                for _ in range(count if task.spread else 1):
                    record = worker_selection(deps, task, taint, lambda m: on_model.get(m, 0)) if task.spread \
                        else records[member.role]  # fmt: skip
                    chosen = record.get("chosen")
                    if chosen:
                        on_model[chosen] = on_model.get(chosen, 0) + (1 if task.spread else count)
            at_once = sum(min(count, max(1, int(deps.index.models[model].slots))) for model, count in on_model.items())
            at_once = min(at_once, _limit_setting(deps, "limits.workers_parallel"))
        return {"name": team.name, "origin": origin, "description": team.description, "pattern": team.pattern,
                "rounds": rounds, "runs_max": None if is_map else spec.runs_max, "runs_at_once": at_once,
                "members": [{"name": m.name, "role": m.role, "count": m.count,
                             "lens": list(m.lens),
                             "model": records[m.role].get("chosen")} for m in team.members],
                "quorum": spec.quorum if team.pattern == "panel" else None,
                "takes_rounds": refine, "needs_items": is_map, "local_root_only": self._local_root_only(spec),
                "available": available, "reason": None if available else "no_model"}  # fmt: skip


def _digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def build(deps: Any) -> dict[str, Swarm]:
    """{"swarm": Swarm(deps)}, in the shape of the other tool builders (16.3); {} when the index has no task."""
    return {"swarm": Swarm(deps)} if deps.index.tasks else {}
