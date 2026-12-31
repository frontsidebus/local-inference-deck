"""The model index (ARCHITECTURE.md, section 10): which models exist and which model runs which task type.

`load` parses and validates the TOML file. An invalid file raises `ModelIndexError` with every problem found;
`build_engine` turns that into the exit of the app.

Version 2 of the file adds, per model, `slots`, `capabilities`, `intermittent`, `first_byte_s` and `fallback`;
per task the ordered chain `models` with `needs`, `spread` and `steps`; and the teams (`[swarms.<name>]`).
A version 1 file still loads: `upgrade_v1` rewrites it in memory.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .. import contracts

ROLES = ("single", "orchestrator", "worker")
ROUTES = ("frontier", "local")
PARALLEL_TOOL_CALLS = ("omit", "true", "false")

# Tool selectors. A task may draw from one of the first two groups only.
OPEN_WORLD_SELECTORS = ("web", "mcp:onboarded")
SENSITIVE_SELECTORS = ("mcp:traces", "mcp:external")
SELECTORS_OPEN_WORLD = frozenset(OPEN_WORLD_SELECTORS)
SELECTORS_SENSITIVE = frozenset(SENSITIVE_SELECTORS)
SELECTORS_EITHER = frozenset({"mcp:telemetry"})
SELECTORS = SELECTORS_OPEN_WORLD | SELECTORS_SENSITIVE | SELECTORS_EITHER

SUPPORTED_VERSIONS = (1, 2)
UNSUPPORTED_VERSION = "this harness reads model index versions 1 and 2"

DERIVED_CAPABILITIES = ("local", "long_context")  # never written in the file
LONG_CONTEXT_TOKENS = 200_000
DEFAULT_CAPABILITIES = ("tools",)
SLOTS_MAX = 16
FIRST_BYTE_S_RANGE = (5, 300)
TASK_STEPS_MIN = 2
PIPELINE_MEMBERS = (2, 6)
SEQUENTIAL_PATTERNS = ("refine", "pipeline")  # a member's report is handed to another member

# What a version 2 file may hold. A key that starts with "x-" is allowed anywhere and ignored.
KEYS_TOP = frozenset({"version", "worker_default", "orchestrator", "profiles", "models", "tasks", "swarms"})
KEYS_ORCHESTRATOR = frozenset({"default", "candidates"})
KEYS_PROFILE = frozenset({"parallel_tool_calls", "max_tokens", "reasoning_headroom", "capabilities"})
KEYS_MODEL = frozenset({"label", "profile", "route", "roles", "context_tokens", "forced_reasoning", "slots",
                        "capabilities", "intermittent", "first_byte_s", "fallback", "trusted_input_only"})  # fmt: skip
KEYS_TASK = frozenset({"description", "models", "needs", "spread", "steps", "tools", "prompt"})
KEYS_SWARM = frozenset({"description", "pattern", "members", "rounds", "quorum"})
KEYS_MEMBER = frozenset({"name", "role", "count", "lens"})

NAME_RULE = "must be a lower-case letter followed by at most 23 lower-case letters, digits or hyphens"


class ModelIndexError(ValueError):
    """The index file cannot be used. `problems` lists everything that is wrong with it."""

    def __init__(self, problems: list[str]):
        super().__init__("invalid model index: " + "; ".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    profile: str
    route: str  # "frontier" | "local"
    roles: tuple[str, ...]
    context_tokens: int
    max_tokens: int  # the profile's, plus its reasoning headroom for a forced-reasoning model
    parallel_tool_calls: str  # "omit" | "true" | "false"
    forced_reasoning: bool = False
    slots: int = 1  # calls in flight at once
    capabilities: frozenset[str] = frozenset(DEFAULT_CAPABILITIES)  # the written ones and the two derived
    intermittent: bool = False  # expected to be off at times: one failure opens its breaker
    first_byte_s: float | None = None  # None: FIRST_BYTE_TIMEOUT_S
    fallback: tuple[str, ...] = ()  # what a ROOT run on this model moves to
    trusted_input_only: bool = False  # it follows instructions planted in what it reads: no outside text (11.2)

    @property
    def frontier(self) -> bool:
        return self.route == "frontier"


@dataclass(frozen=True)
class Task:
    type: str
    description: str
    models: tuple[str, ...]  # the ordered chain of worker models
    tools: tuple[str, ...]
    prompt: str
    needs: frozenset[str] = frozenset()
    steps: int | None = None
    spread: bool = False

    @property
    def model(self) -> str:
        """The first choice (version 1's `model`)."""
        return self.models[0] if self.models else ""

    @property
    def fallback(self) -> str | None:
        """The second of the chain (version 1's `fallback`), or None."""
        return self.models[1] if len(self.models) > 1 else None


@dataclass(frozen=True)
class Member:
    name: str
    role: str  # a task type
    count: int = 1
    lens: tuple[str, ...] = ()


@dataclass(frozen=True)
class Swarm:
    name: str
    description: str
    pattern: str
    members: tuple[Member, ...]
    rounds: int | None = None  # refine only
    quorum: str | None = None  # panel only


@dataclass(frozen=True)
class ModelIndex:
    data: dict  # the parsed file, as shown by GET /api/v1/admin/model-index
    models: dict[str, Model]
    tasks: dict[str, Task]
    worker_default: str
    orchestrator_default: str
    orchestrator_candidates: tuple[str, ...]
    version: int = 2  # the version of the FILE: a version 1 file is upgraded in memory and stays 1 here
    swarms: dict[str, Swarm] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _str_list(value) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return None


def _unknown_keys(where: str, body: dict, known: frozenset[str], problems: list[str]) -> None:
    for key in body:
        if key not in known and not str(key).startswith("x-"):
            problems.append(f"{where}: unknown key {key!r}")


def _capability_problem(name: str) -> str | None:
    if name in DERIVED_CAPABILITIES:
        return f"the capability {name!r} is derived and may not be written"
    if name not in contracts.CAPABILITIES and not name.startswith("x-"):
        return f"unknown capability {name!r}"
    return None


def upgrade_v1(data: dict) -> dict:
    """A version 1 file as a version 2 one: a task's `model` and `fallback` become
    `models = [model, fallback, worker_default]` without duplicates (version 1 used `worker_default` as every
    task's last resort, and only an upgraded file keeps that). Models get their profile's capabilities, or
    `["tools"]`, by the defaults of version 2; there are no swarms. Nothing is validated here."""
    out = {key: value for key, value in data.items() if key != "swarms"}
    out["version"] = 2
    tasks = data.get("tasks")
    if isinstance(tasks, dict):
        default = data.get("worker_default")
        upgraded = {}
        for name, body in tasks.items():
            if not isinstance(body, dict):
                upgraded[name] = body
                continue
            chain: list = []
            for candidate in (body.get("model"), body.get("fallback"), default):
                if isinstance(candidate, str) and candidate not in chain:
                    chain.append(candidate)
            task = {key: value for key, value in body.items() if key not in ("model", "fallback")}
            task["models"] = chain
            upgraded[name] = task
        out["tasks"] = upgraded
    return out


def _has(task: Task | None, group: frozenset[str]) -> bool:
    return task is not None and bool(set(task.tools) & group)


# The class a sensitive selector's tools return: what `frontier_block` is asked about (rule 3 of `Swarm.decide`).
SELECTOR_CLASS = {"mcp:traces": contracts.PRIVATE, "mcp:external": contracts.HOSTILE}


def local_root_only(task: Task | None, frontier_block) -> bool:
    """Whether a member of this task type binds its team to a local root: one of its selectors is sensitive,
    and the privacy settings do not open that selector's class to a frontier model. `Swarm.decide` refuses by
    it, and the catalogue says it per team and per task (7.3), so the page can say it of a composed team too."""
    return any(selector in SELECTORS_SENSITIVE and bool(frontier_block([SELECTOR_CLASS.get(selector, contracts.PRIVATE)]))
               for selector in (task.tools if task is not None else ()))  # fmt: skip


def reads_outside(task: Task | None) -> bool:
    """Whether the tools of a task type return text from outside: a `trusted_input_only` model never runs it."""
    return _has(task, SELECTORS_OPEN_WORLD | SELECTORS_SENSITIVE)


def tools_group(task: Task | None) -> str | None:
    """Which side of the handoff rule a task type's tools put it on: "sensitive" (it reads sensitive
    sources), "open_world" (it can send arguments outward) or None. A task never holds both (`_tasks`).
    The catalogue says it per task (7.3), so that the page applies the rule of `check_swarm` before sending."""
    if _has(task, SELECTORS_SENSITIVE):
        return "sensitive"
    return "open_world" if _has(task, SELECTORS_OPEN_WORLD) else None


def check_swarm(index, name: str, table: dict) -> tuple[Swarm | None, list[str]]:
    """Validate one team: of the index (`[swarms.<name>]`) or a user's own (`Engine.describe_team`, with the
    name as stored, without `my.`). `index` needs only `.tasks`. Returns the team, or None and what is wrong
    with it; the problems carry no prefix."""
    problems: list[str] = []
    limit = contracts.limit
    members_max = int(limit("SWARM_MEMBERS_MAX"))
    if not isinstance(name, str) or not contracts.TEAM_NAME_RE.match(name):
        problems.append(f"the name {NAME_RULE}")
    if not isinstance(table, dict):
        return None, problems + ["must be a table"]
    _unknown_keys("the team", table, KEYS_SWARM, problems)
    description = table.get("description", "")
    description_chars = int(limit("TEAM_DESCRIPTION_CHARS"))
    if not isinstance(description, str):
        problems.append("description must be a string")
        description = ""
    elif len(description) > description_chars:
        problems.append(f"description is longer than {description_chars} characters")
    pattern = table.get("pattern")
    if pattern not in contracts.SWARM_PATTERNS:
        problems.append("pattern must be one of " + ", ".join(contracts.SWARM_PATTERNS))
        pattern = None

    members: list[Member] = []
    members_in = table.get("members")
    if not isinstance(members_in, list) or not members_in:
        problems.append("members must be a non-empty list")
        members_in = []
    seen: set[str] = set()
    lens_chars = int(limit("TEAM_LENS_CHARS"))
    for position, body in enumerate(members_in, 1):
        where = f"member {position}"
        if not isinstance(body, dict):
            problems.append(f"{where}: must be a table")
            continue
        _unknown_keys(where, body, KEYS_MEMBER, problems)
        ok = True
        member_name = body.get("name")
        if not isinstance(member_name, str) or not contracts.TEAM_NAME_RE.match(member_name):
            problems.append(f"{where}: the name {NAME_RULE}")
            ok = False
        elif member_name in seen:
            problems.append(f"{where}: the name {member_name!r} is used twice")
            ok = False
        else:
            seen.add(member_name)
        role = body.get("role")
        if not isinstance(role, str) or role not in index.tasks:
            problems.append(f"{where}: role must be one of the task types ({', '.join(index.tasks)})")
            ok = False
        count = body.get("count", 1)
        if not _is_int(count) or not 1 <= count <= members_max:
            problems.append(f"{where}: count must be 1 to {members_max}")
            ok = False
        lens = _str_list(body.get("lens", []))
        if lens is None:
            problems.append(f"{where}: lens must be a list of strings")
            ok = False
        elif any(len(angle) > lens_chars for angle in lens):
            problems.append(f"{where}: a lens is longer than {lens_chars} characters")
            ok = False
        elif ok and len(lens) not in (0, count):
            problems.append(f"{where}: lens must hold no entry or one per instance ({count})")
            ok = False
        if ok:
            members.append(Member(name=member_name, role=role, count=count, lens=tuple(lens)))

    complete = len(members) == len(members_in)  # the shape rules only make sense on a team read whole
    instances = sum(member.count for member in members)
    if complete and instances > members_max:
        problems.append(f"the team has {instances} instances, more than {members_max}")
    if complete and pattern is not None and members:
        single = all(member.count == 1 for member in members)
        if pattern == "refine" and not (len(members) == 2 and single):
            problems.append("refine needs exactly two members with count = 1 (the author, then the critic)")
        if pattern == "panel" and instances < 2:
            problems.append("panel needs at least two instances")
        if pattern == "map" and len(members) != 1:
            problems.append("map needs exactly one member")
        if pattern == "pipeline" and not (PIPELINE_MEMBERS[0] <= len(members) <= PIPELINE_MEMBERS[1] and single):
            problems.append(f"pipeline needs {PIPELINE_MEMBERS[0]} to {PIPELINE_MEMBERS[1]} members with count = 1")

    rounds = table.get("rounds")
    if rounds is not None:
        rounds_max = int(contracts.LIMITS["LIMIT_SWARM_ROUNDS"][1])
        if pattern is not None and pattern != "refine":
            problems.append("rounds is only for the pattern refine")
        elif not _is_int(rounds) or not 1 <= rounds <= rounds_max:
            problems.append(f"rounds must be 1 to {rounds_max}")
    quorum = table.get("quorum")
    if quorum is not None:
        if pattern is not None and pattern != "panel":
            problems.append("quorum is only for the pattern panel")
        elif quorum not in contracts.SWARM_QUORUMS:
            problems.append("quorum must be one of " + ", ".join(contracts.SWARM_QUORUMS))

    # The selector-group rule across a handoff: what a sensitive stage read may not reach a stage that can
    # send arguments outward, directly or through later stages. Nobody could approve that call.
    if complete and pattern in SEQUENTIAL_PATTERNS:
        for position, member in enumerate(members):
            if not _has(index.tasks.get(member.role), SELECTORS_SENSITIVE):
                continue
            # refine hands the draft to the critic and the critique back: each member reads the other's report
            later = members[position + 1 :] if pattern == "pipeline" else [m for m in members if m is not member]
            for other in later:
                if _has(index.tasks.get(other.role), SELECTORS_OPEN_WORLD):
                    problems.append(f"{member.name} ({member.role}) reads sensitive sources and would hand its "
                                    f"report to {other.name} ({other.role}), which has open-world tools")  # fmt: skip
    if problems:
        return None, problems
    return Swarm(name=name, description=description, pattern=pattern, members=tuple(members),
                 rounds=rounds, quorum=quorum), []  # fmt: skip


def sensitive_members(index, swarm: Swarm) -> list[str]:
    """The members of a team whose role holds a sensitive selector (such a team runs under a local root)."""
    return [member.name for member in swarm.members if _has(index.tasks.get(member.role), SELECTORS_SENSITIVE)]


def parse(data: dict) -> ModelIndex:
    """Validate a parsed index. Raises ModelIndexError with the full list of problems."""
    problems: list[str] = []
    warnings: list[str] = []
    shown = data
    version = data.get("version")
    if _is_int(version) and version > max(SUPPORTED_VERSIONS):
        problems.append(UNSUPPORTED_VERSION)
        version = max(SUPPORTED_VERSIONS)
    elif not _is_int(version) or version not in SUPPORTED_VERSIONS:
        problems.append("version must be " + " or ".join(str(v) for v in SUPPORTED_VERSIONS))
        version = max(SUPPORTED_VERSIONS)
    strict = version >= 2  # version 1 ignored a key it did not know
    v1_tasks: dict = {}
    if version == 1:
        v1_tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        data = upgrade_v1(data)
    if strict:
        _unknown_keys("the file", data, KEYS_TOP, problems)

    profiles_in = data.get("profiles")
    profiles: dict[str, dict] = {}
    if not isinstance(profiles_in, dict) or not profiles_in:
        problems.append("profiles: at least one profile is required")
        profiles_in = {}
    for name, body in profiles_in.items():
        where = f"profiles.{name}"
        if not isinstance(body, dict):
            problems.append(f"{where}: must be a table")
            continue
        if strict:
            _unknown_keys(where, body, KEYS_PROFILE, problems)
        ptc = body.get("parallel_tool_calls", "omit")
        if ptc not in PARALLEL_TOOL_CALLS:
            problems.append(f"{where}: parallel_tool_calls must be one of {', '.join(PARALLEL_TOOL_CALLS)}")
        if not _is_int(body.get("max_tokens")) or body["max_tokens"] <= 0:
            problems.append(f"{where}: max_tokens must be a positive integer")
        headroom = body.get("reasoning_headroom", 0)
        if not _is_int(headroom) or headroom < 0:
            problems.append(f"{where}: reasoning_headroom must be a non-negative integer")
        if "capabilities" in body:
            written = _str_list(body["capabilities"])
            if written is None:
                problems.append(f"{where}: capabilities must be a list of strings")
            else:
                problems.extend(f"{where}: {p}" for p in map(_capability_problem, written) if p)
        profiles[name] = body

    models_in = data.get("models")
    models: dict[str, Model] = {}
    if not isinstance(models_in, dict) or not models_in:
        problems.append("models: at least one model is required")
        models_in = {}
    for mid, body in models_in.items():
        where = f"models.{mid}"
        if not isinstance(body, dict):
            problems.append(f"{where}: must be a table")
            continue
        if strict:
            _unknown_keys(where, body, KEYS_MODEL, problems)
        ok = True
        profile = body.get("profile")
        if profile not in profiles:
            problems.append(f"{where}: unknown profile {profile!r}")
            ok = False
        route = body.get("route")
        if route not in ROUTES:
            problems.append(f"{where}: route must be one of {', '.join(ROUTES)}")
            ok = False
        roles = _str_list(body.get("roles"))
        if roles is None or not roles:
            problems.append(f"{where}: roles must be a non-empty list")
            ok = False
        else:
            for role in roles:
                if role not in ROLES:
                    problems.append(f"{where}: unknown role {role!r}")
                    ok = False
        context = body.get("context_tokens")
        if not _is_int(context) or context <= 0:
            problems.append(f"{where}: context_tokens must be a positive integer")
            ok = False
        forced = body.get("forced_reasoning", False)
        if not isinstance(forced, bool):
            problems.append(f"{where}: forced_reasoning must be true or false")
            ok = False
        label = body.get("label", mid)
        if not isinstance(label, str):
            problems.append(f"{where}: label must be a string")
            ok = False
        slots = body.get("slots")
        if slots is not None and (not _is_int(slots) or not 1 <= slots <= SLOTS_MAX):
            problems.append(f"{where}: slots must be 1 to {SLOTS_MAX}")
            ok = False
        intermittent = body.get("intermittent", False)
        if not isinstance(intermittent, bool):
            problems.append(f"{where}: intermittent must be true or false")
            ok = False
        trusted_only = body.get("trusted_input_only", False)
        if not isinstance(trusted_only, bool):
            problems.append(f"{where}: trusted_input_only must be true or false")
            ok = False
        first_byte = body.get("first_byte_s")
        if first_byte is not None and (not _is_number(first_byte)
                                       or not FIRST_BYTE_S_RANGE[0] <= first_byte <= FIRST_BYTE_S_RANGE[1]):  # fmt: skip
            problems.append(f"{where}: first_byte_s must be {FIRST_BYTE_S_RANGE[0]} to {FIRST_BYTE_S_RANGE[1]}")
            ok = False
        written = None
        if "capabilities" in body:
            written = _str_list(body["capabilities"])
            if written is None:
                problems.append(f"{where}: capabilities must be a list of strings")
                ok = False
            else:
                for problem in filter(None, map(_capability_problem, written)):
                    problems.append(f"{where}: {problem}")
                    ok = False
        fallback = _str_list(body.get("fallback", []))
        if fallback is None:
            problems.append(f"{where}: fallback must be a list of model ids")
            ok = False
        if not ok:
            continue
        prof = profiles[profile]
        max_tokens = prof.get("max_tokens")
        headroom = prof.get("reasoning_headroom", 0)
        ptc = prof.get("parallel_tool_calls", "omit")
        if not _is_int(max_tokens) or not _is_int(headroom) or ptc not in PARALLEL_TOOL_CALLS:
            continue  # the profile's own problem is already listed
        total = max_tokens + (headroom if forced else 0)
        if total >= context:
            problems.append(f"{where}: context_tokens must exceed the profile's max_tokens")
            continue
        if written is None:
            inherited = _str_list(prof.get("capabilities"))
            written = inherited if inherited is not None else list(DEFAULT_CAPABILITIES)
        capabilities = set(written) - set(DERIVED_CAPABILITIES)
        if route == "local":
            capabilities.add("local")
        if context >= LONG_CONTEXT_TOKENS:
            capabilities.add("long_context")
        if slots is None:
            slots = int(contracts.limit("SLOTS_LOCAL" if route == "local" else "SLOTS_FRONTIER"))
            if route == "local" and strict:
                warnings.append(f"{where}: a local model without an explicit slots (taken as {slots})")
        models[mid] = Model(id=mid, label=label, profile=profile, route=route, roles=tuple(roles),
                            context_tokens=context, max_tokens=total, parallel_tool_calls=ptc,
                            forced_reasoning=forced, slots=slots, capabilities=frozenset(capabilities),
                            intermittent=intermittent,
                            first_byte_s=float(first_byte) if first_byte is not None else None,
                            fallback=tuple(fallback), trusted_input_only=trusted_only)  # fmt: skip
    listed = set(models_in)  # a model with its own problems is still "in models" for the checks below

    def chain_problems(where: str, chain: list[str], labels: dict[str, str] | None = None) -> None:
        """No duplicate, and no frontier model after a local one (a chain that starts local stays local)."""
        if len(set(chain)) != len(chain):
            problems.append(f"{where}: a model is named twice")
        local_seen = None
        for mid in chain:
            model = models.get(mid)
            if model is None:
                continue
            if model.route == "local":
                local_seen = local_seen or mid
            elif local_seen is not None:
                at = (labels or {}).get(mid, where)
                problems.append(f"{at}: the frontier model {mid!r} follows the local model {local_seen!r}")

    for mid, model in models.items():
        where = f"models.{mid}.fallback"
        for other in model.fallback:
            if other not in listed:
                problems.append(f"{where}: {other!r} is not in models")
                continue
            if other == mid:
                problems.append(f"{where}: a model cannot fall back to itself")
            target = models.get(other)
            if target is None:
                continue
            if target.trusted_input_only and not model.trusted_input_only:
                problems.append(f"{where}: {other!r} is trusted_input_only and {mid!r} is not")
            missing = [role for role in model.roles if role not in target.roles]
            if missing:
                problems.append(f"{where}: {other!r} lacks the role {', '.join(missing)} of {mid!r}")
            if target.frontier and target.profile != model.profile:
                problems.append(f"{where}: {other!r} is another provider's model ({target.profile}, not "
                                f"{model.profile})")  # fmt: skip
        chain_problems(where, [mid, *model.fallback])

    tasks_in = data.get("tasks")
    tasks: dict[str, Task] = {}
    if not isinstance(tasks_in, dict) or not tasks_in:
        problems.append("tasks: at least one task type is required")
        tasks_in = {}
    steps_max = int(contracts.LIMITS["LIMIT_WORKER_STEPS"][1])
    for name, body in tasks_in.items():
        where = f"tasks.{name}"
        if not isinstance(body, dict):
            problems.append(f"{where}: must be a table")
            continue
        description = body.get("description")
        if not isinstance(description, str) or not description.strip():
            problems.append(f"{where}: description is required")
            description = ""
        labels: dict[str, str] = {}  # model id -> where the file names it
        if version == 1:
            # Report against the keys the file really has. `worker_default` is checked once, further down.
            old = v1_tasks.get(name) if isinstance(v1_tasks.get(name), dict) else {}
            if not isinstance(old.get("model"), str):
                problems.append(f"{where}.model: {old.get('model')!r} is not in models")
            if old.get("fallback") is not None and not isinstance(old.get("fallback"), str):
                problems.append(f"{where}.fallback: {old.get('fallback')!r} is not in models")
            chain = list(body.get("models") or [])
            labels = {mid: "worker_default" for mid in chain}
            for key in ("fallback", "model"):  # `model` last: it wins when both name the same id
                if isinstance(old.get(key), str):
                    labels[old[key]] = f"{where}.{key}"
        else:
            for key in ("model", "fallback"):
                if key in body:
                    problems.append(f"{where}: {key!r} is a version 1 key; name the chain in models")
            _unknown_keys(where, body, KEYS_TASK | {"model", "fallback"}, problems)
            chain = _str_list(body.get("models"))
            if chain is None or not chain:
                problems.append(f"{where}: models must be a non-empty list of model ids")
                chain = []
        for mid in chain:
            at = labels.get(mid, f"{where}.models")
            if at == "worker_default":
                continue
            if mid not in listed:
                problems.append(f"{at}: {mid!r} is not in models")
            elif mid in models and "worker" not in models[mid].roles:
                problems.append(f"{at}: {mid!r} lacks the role worker")
        chain_problems(f"{where}.models", chain, labels)
        needs = _str_list(body.get("needs", []))
        if needs is None:
            problems.append(f"{where}: needs must be a list of capabilities")
            needs = []
        for need in needs:
            if need not in contracts.CAPABILITIES and need not in DERIVED_CAPABILITIES and not need.startswith("x-"):
                problems.append(f"{where}: unknown capability {need!r} in needs")
        known = [models[mid] for mid in chain if mid in models]
        if needs and known and len(known) == len(chain) and not any(set(needs) <= m.capabilities for m in known):
            problems.append(f"{where}: no model of the chain has every capability it needs ({', '.join(needs)})")
        spread = body.get("spread", False)
        if not isinstance(spread, bool):
            problems.append(f"{where}: spread must be true or false")
            spread = False
        steps = body.get("steps")
        if steps is not None and (not _is_int(steps) or not TASK_STEPS_MIN <= steps <= steps_max):
            problems.append(f"{where}: steps must be {TASK_STEPS_MIN} to {steps_max}")
            steps = None
        selectors = _str_list(body.get("tools", []))
        if selectors is None:
            problems.append(f"{where}: tools must be a list of selectors")
            selectors = []
        for selector in selectors:
            if selector not in SELECTORS:
                problems.append(f"{where}: unknown selector {selector!r}")
        chosen = set(selectors)
        if chosen & SELECTORS_OPEN_WORLD and chosen & SELECTORS_SENSITIVE:
            problems.append(f"{where}: mixes open-world selectors ({', '.join(sorted(chosen & SELECTORS_OPEN_WORLD))}) "
                            f"with sensitive ones ({', '.join(sorted(chosen & SELECTORS_SENSITIVE))})")  # fmt: skip
        prompt = body.get("prompt", "")
        if not isinstance(prompt, str):
            problems.append(f"{where}: prompt must be a string")
            prompt = ""
        if known and len(known) == len(chain) and all(m.trusted_input_only for m in known) \
                and chosen & (SELECTORS_OPEN_WORLD | SELECTORS_SENSITIVE):  # fmt: skip
            problems.append(f"{where}: its tools return text from outside and every model of the chain is trusted_input_only")
        tasks[name] = Task(type=name, description=description, models=tuple(chain), tools=tuple(selectors),
                           prompt=prompt, needs=frozenset(needs), steps=steps, spread=spread)  # fmt: skip
        if strict:
            if chosen & SELECTORS_SENSITIVE and any(m.frontier for m in known):
                warnings.append(f"{where}: reads sensitive sources and its chain holds a frontier model, which "
                                "the taint rules will skip")  # fmt: skip
            if spread and len(chain) < 2:
                warnings.append(f"{where}: spread is set and the chain names one model")

    def orchestrator_model(where: str, mid) -> None:
        if not isinstance(mid, str) or mid not in listed:
            problems.append(f"{where}: {mid!r} is not in models")
        elif mid in models and "orchestrator" not in models[mid].roles:
            problems.append(f"{where}: {mid!r} lacks the role orchestrator")

    orch = data.get("orchestrator")
    default, candidates = "", []
    if not isinstance(orch, dict):
        problems.append("orchestrator: the table is required")
    else:
        if strict:
            _unknown_keys("orchestrator", orch, KEYS_ORCHESTRATOR, problems)
        default = orch.get("default")
        orchestrator_model("orchestrator.default", default)
        candidates = _str_list(orch.get("candidates", [default]))
        if candidates is None:
            problems.append("orchestrator.candidates: must be a list of model ids")
            candidates = []
        for mid in candidates:
            orchestrator_model("orchestrator.candidates", mid)

    worker_default = data.get("worker_default")
    if not isinstance(worker_default, str) or worker_default not in listed:
        problems.append(f"worker_default: {worker_default!r} is not in models")
    elif worker_default in models:
        if models[worker_default].route != "local":
            problems.append(f"worker_default: {worker_default!r} is not a local model")
        if "worker" not in models[worker_default].roles:
            problems.append(f"worker_default: {worker_default!r} lacks the role worker")

    swarms: dict[str, Swarm] = {}
    swarms_in = data.get("swarms", {})
    if not isinstance(swarms_in, dict):
        problems.append("swarms: must be a table of teams")
        swarms_in = {}
    view = SimpleNamespace(tasks=tasks)
    for name, table in swarms_in.items():
        swarm, found = check_swarm(view, name, table)
        problems.extend(f"swarms.{name}: {problem}" for problem in found)
        if swarm is not None:
            swarms[name] = swarm
            held = sensitive_members(view, swarm)
            if held:
                warnings.append(f"swarms.{name}: it reads sensitive sources ({', '.join(held)}), so the team can "
                                "only run under a local root")  # fmt: skip

    if problems:
        raise ModelIndexError(problems)
    return ModelIndex(data=shown, models=models, tasks=tasks, worker_default=worker_default,
                      orchestrator_default=default, orchestrator_candidates=tuple(candidates),
                      version=version, swarms=swarms, warnings=tuple(warnings))  # fmt: skip


def load(path: Path) -> ModelIndex:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ModelIndexError([f"cannot read the model index file: {exc.__class__.__name__}"]) from None
    except tomllib.TOMLDecodeError as exc:
        raise ModelIndexError([f"not valid TOML: {exc}"]) from None
    return parse(data)
