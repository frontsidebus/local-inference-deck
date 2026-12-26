import json
import shutil
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[2]
STATIC = HARNESS / "web" / "app" / "static"
FIXTURES = HARNESS / "web" / "app" / "fixtures"
NODE_TESTS = Path(__file__).resolve().parent / "node"
TRANSCRIPTS = {"turn-single": "t_a0000000000000aa", "turn-orchestrator": "t_b0000000000000bb",
               "turn-swarm": "t_c0000000000000cc"}
V1_TRANSCRIPTS = ("turn-single", "turn-orchestrator")


@pytest.fixture(scope="session")
def static_dir() -> Path:
    return STATIC


@pytest.fixture(scope="session")
def scripts(static_dir) -> list[Path]:
    """Every script under static/: the list comes from the directory, not from a table."""
    found = sorted(static_dir.rglob("*.js"))
    assert found, "no scripts"
    assert all((static_dir / "js") in p.parents for p in found), "a script outside static/js"
    return found


@pytest.fixture(scope="session")
def sheets(static_dir) -> list[Path]:
    """Every style sheet under static/, app.css first: what the page links, in the order it links them."""
    found = sorted(static_dir.rglob("*.css"), key=lambda p: (p.name != "app.css", str(p)))
    assert found and found[0].name == "app.css", "no app.css"
    return found


def _model_labels() -> list[dict]:
    """The labels of the real model index: what the composer's picker has to hold (views.test.mjs)."""
    import tomllib

    models = tomllib.loads((HARNESS / "model-index.toml").read_text(encoding="utf-8"))["models"]
    return [{"label": body.get("label", name), "route": body["route"]} for name, body in models.items()]


@pytest.fixture(scope="session")
def node_env(tmp_path_factory, static_dir) -> dict:
    """What the node tests read: a copy of the scripts (marked as ES modules for every node version, without
    a package.json among the served files) and the golden transcripts in wire form."""
    import web_harness.contracts as contracts

    root = tmp_path_factory.mktemp("static-node")
    shutil.copytree(static_dir / "js", root / "site" / "js")
    (root / "site" / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
    wire = root / "wire"
    wire.mkdir()
    for name, turn_id in TRANSCRIPTS.items():
        lines = (FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in lines]
        on_wire = [contracts.to_wire(e, seq=i + 1, ts=1797976800.0 + i * 0.25, turn_id=turn_id)
                   for i, e in enumerate(events)]
        for e in on_wire:
            contracts.check_event_strict(e)
            assert contracts.PRIVATE_KEY not in e
        if name in V1_TRANSCRIPTS:
            optional = [k for e in events for k in contracts.EVENT_OPTIONAL.get(e["type"], ()) if k in e]
            assert not optional, f"{name} is a version 1 stream: {optional}"
        (wire / f"{name}.json").write_text(json.dumps(on_wire), encoding="utf-8")
    (wire / "contracts.json").write_text(json.dumps({
        "event_types": list(contracts.EVENT_TYPES),
        "usage_keys": list(contracts.USAGE_KEYS),
        "limits": {k: v[0] for k, v in contracts.LIMITS.items()},
        "notice_codes": list(contracts.NOTICE_CODES),
        "withheld_reasons": list(contracts.WITHHELD_REASONS),
        "limit_names": list(contracts.LIMIT_NAMES),
        "server_states": list(contracts.SERVER_STATES),
        "statuses": sorted(set(contracts.TURN_STATUSES) | set(contracts.TOOL_STATUSES)),
        "data_classes": list(contracts.DATA_CLASSES),
        "model_labels": _model_labels(),
        "event_keys": {k: list(v) for k, v in contracts.EVENT_KEYS.items()},
        "event_optional": {k: list(v) for k, v in contracts.EVENT_OPTIONAL.items()},
        "select_reasons": list(contracts.SELECT_REASONS),
        "select_why": list(contracts.SELECT_WHY),
        "select_verdicts": list(contracts.SELECT_VERDICTS),
        "failover_reasons": list(contracts.FAILOVER_REASONS),
        "waiting_for": list(contracts.WAITING_FOR),
        "model_states": list(contracts.MODEL_STATES),
        "hold_kinds": list(contracts.HOLD_KINDS),
        "swarm_patterns": list(contracts.SWARM_PATTERNS),
        "swarm_phases": list(contracts.SWARM_PHASES),
        "swarm_statuses": list(contracts.SWARM_STATUSES),
        "swarm_stop_reasons": list(contracts.SWARM_STOP_REASONS),
        "swarm_quorums": list(contracts.SWARM_QUORUMS),
        "verdicts": list(contracts.VERDICTS),
        "rules": list(contracts.RULES),
        "inline_modes": list(contracts.INLINE_MODES),
        "file_origins": list(contracts.FILE_ORIGINS),
        "file_id_re": contracts.FILE_ID_RE.pattern,
        "map_nodes_max": int(contracts.limit("MAP_NODES_MAX")),
    }), encoding="utf-8")
    return {
        "HARNESS_JS": str(root / "site" / "js"),
        "HARNESS_WIRE": str(wire),
        "HARNESS_INDEX": str(static_dir / "index.html"),
        "HARNESS_NODE_TESTS": str(NODE_TESTS),
    }
