import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "web" / "app" / "fixtures"
V1_TRANSCRIPTS = ("turn-single.jsonl", "turn-orchestrator.jsonl")
TRANSCRIPTS = (*V1_TRANSCRIPTS, "turn-swarm.jsonl")


def _read(name: str) -> list[dict]:
    lines = (FIXTURES / name).read_text(encoding="utf-8").splitlines()
    assert all(line.strip() for line in lines), f"{name}: blank line"
    return [json.loads(line) for line in lines]


@pytest.fixture(scope="session")
def contracts():
    import web_harness.contracts as module

    return module


@pytest.fixture(scope="session")
def single() -> list[dict]:
    return _read("turn-single.jsonl")


@pytest.fixture(scope="session")
def orchestrator() -> list[dict]:
    return _read("turn-orchestrator.jsonl")


@pytest.fixture(scope="session")
def swarm() -> list[dict]:
    return _read("turn-swarm.jsonl")


@pytest.fixture(scope="session", params=TRANSCRIPTS)
def transcript(request) -> list[dict]:
    return _read(request.param)


@pytest.fixture(scope="session", params=V1_TRANSCRIPTS)
def v1_transcript(request) -> list[dict]:
    return _read(request.param)
