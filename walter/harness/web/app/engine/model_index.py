"""The model index (ARCHITECTURE.md, section 10): which models exist and which model runs which task type.

`load` parses and validates the TOML file. An invalid file raises `ModelIndexError` with every problem found;
`build_engine` turns that into the exit of the app.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

ROLES = ("single", "orchestrator", "worker")
ROUTES = ("frontier", "local")
PARALLEL_TOOL_CALLS = ("omit", "true", "false")

# Tool selectors. A task may draw from one of the first two groups only.
SELECTORS_OPEN_WORLD = frozenset({"web", "mcp:onboarded"})
SELECTORS_SENSITIVE = frozenset({"mcp:traces", "mcp:external"})
SELECTORS_EITHER = frozenset({"mcp:telemetry"})
SELECTORS = SELECTORS_OPEN_WORLD | SELECTORS_SENSITIVE | SELECTORS_EITHER

SUPPORTED_VERSION = 1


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

    @property
    def frontier(self) -> bool:
        return self.route == "frontier"


@dataclass(frozen=True)
class Task:
    type: str
    description: str
    model: str
    fallback: str | None
    tools: tuple[str, ...]
    prompt: str


@dataclass(frozen=True)
class ModelIndex:
    data: dict  # the parsed file, as shown by GET /api/v1/admin/model-index
    models: dict[str, Model]
    tasks: dict[str, Task]
    worker_default: str
    orchestrator_default: str
    orchestrator_candidates: tuple[str, ...]


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _str_list(value) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return None


def parse(data: dict) -> ModelIndex:
    """Validate a parsed index. Raises ModelIndexError with the full list of problems."""
    problems: list[str] = []
    if data.get("version") != SUPPORTED_VERSION:
        problems.append(f"version must be {SUPPORTED_VERSION}")

    profiles_in = data.get("profiles")
    profiles: dict[str, dict] = {}
    if not isinstance(profiles_in, dict) or not profiles_in:
        problems.append("profiles: at least one profile is required")
        profiles_in = {}
    for name, body in profiles_in.items():
        if not isinstance(body, dict):
            problems.append(f"profiles.{name}: must be a table")
            continue
        ptc = body.get("parallel_tool_calls", "omit")
        if ptc not in PARALLEL_TOOL_CALLS:
            problems.append(f"profiles.{name}: parallel_tool_calls must be one of {', '.join(PARALLEL_TOOL_CALLS)}")
        if not _is_int(body.get("max_tokens")) or body["max_tokens"] <= 0:
            problems.append(f"profiles.{name}: max_tokens must be a positive integer")
        headroom = body.get("reasoning_headroom", 0)
        if not _is_int(headroom) or headroom < 0:
            problems.append(f"profiles.{name}: reasoning_headroom must be a non-negative integer")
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
        models[mid] = Model(id=mid, label=label, profile=profile, route=route, roles=tuple(roles),
                            context_tokens=context, max_tokens=total, parallel_tool_calls=ptc,
                            forced_reasoning=forced)  # fmt: skip
    listed = set(models_in)  # a model with its own problems is still "in models" for the checks below

    def worker_model(where: str, mid) -> None:
        if not isinstance(mid, str) or mid not in listed:
            problems.append(f"{where}: {mid!r} is not in models")
        elif mid in models and "worker" not in models[mid].roles:
            problems.append(f"{where}: {mid!r} lacks the role worker")

    tasks_in = data.get("tasks")
    tasks: dict[str, Task] = {}
    if not isinstance(tasks_in, dict) or not tasks_in:
        problems.append("tasks: at least one task type is required")
        tasks_in = {}
    for name, body in tasks_in.items():
        where = f"tasks.{name}"
        if not isinstance(body, dict):
            problems.append(f"{where}: must be a table")
            continue
        description = body.get("description")
        if not isinstance(description, str) or not description.strip():
            problems.append(f"{where}: description is required")
            description = ""
        worker_model(f"{where}.model", body.get("model"))
        fallback = body.get("fallback")
        if fallback is not None:
            worker_model(f"{where}.fallback", fallback)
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
        tasks[name] = Task(type=name, description=description, model=str(body.get("model")),
                           fallback=fallback if isinstance(fallback, str) else None,
                           tools=tuple(selectors), prompt=prompt)  # fmt: skip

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

    if problems:
        raise ModelIndexError(problems)
    return ModelIndex(data=data, models=models, tasks=tasks, worker_default=worker_default,
                      orchestrator_default=default, orchestrator_candidates=tuple(candidates))  # fmt: skip


def load(path: Path) -> ModelIndex:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ModelIndexError([f"cannot read the model index file: {exc.__class__.__name__}"]) from None
    except tomllib.TOMLDecodeError as exc:
        raise ModelIndexError([f"not valid TOML: {exc}"]) from None
    return parse(data)
