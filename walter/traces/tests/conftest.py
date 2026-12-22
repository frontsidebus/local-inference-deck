"""Shared pytest setup for the traces console tests: offline, no Quickwit, no gateway, no network.

The app package (walter/traces/console/app) is loaded under the name it has in the image,
`traces_console`, so it cannot collide with another component's `app` or `main` when the whole
repository's tests run in one process. The fixtures are only built by the `test_console_*` files.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

TESTS = Path(__file__).resolve().parent
APP_DIR = TESTS.parent / "console" / "app"
NOW = 1_797_976_800.0  # 2026-12-22T22:00:00Z
LLM, AGENT = "spark-llm-calls", "spark-agent-events"

if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


def console():
    """The app package, imported once. Skips the test when the runtime dependencies are not installed."""
    for dep in ("starlette", "httpx", "uvicorn", "yaml"):
        pytest.importorskip(dep)
    if "traces_console" not in sys.modules:
        spec = importlib.util.spec_from_file_location("traces_console", APP_DIR / "__init__.py", submodule_search_locations=[str(APP_DIR)])
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["traces_console"] = mod
        spec.loader.exec_module(mod)
    import traces_console.main  # noqa: F401  (pulls in every module)

    return sys.modules["traces_console"]


class FakeModel:
    """Stands in for the gateway's /chat/completions. `replies` are returned in order (the last one repeats):
    a dict is sent as the assistant's JSON content, a str as raw content, an int as that HTTP status, an
    Exception is raised. Every request body is kept in `requests`."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.finish = "stop"

    def transport(self):
        import httpx

        def handle(request: "httpx.Request") -> "httpx.Response":
            self.requests.append(json.loads(request.content))
            self.headers.append(dict(request.headers))
            assert request.url.path == "/v1/chat/completions"
            r = self.replies[min(len(self.requests), len(self.replies)) - 1]
            if isinstance(r, Exception):
                raise r
            if isinstance(r, int):
                return httpx.Response(r, json={"error": {"message": "the upstream said SECRET-UPSTREAM-TEXT"}})
            content = json.dumps(r) if isinstance(r, dict) else r
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": self.finish}]})

        return httpx.MockTransport(handle)


def answer(**over: Any) -> dict[str, Any]:
    """A well-formed model reply."""
    base = {"index": LLM, "query": "status:failure", "period": "last", "last_amount": 1, "last_unit": "hours",
            "sort": "newest", "explanation": "Failed calls of the last hour."}  # fmt: skip
    return {**base, **over}


@pytest.fixture
def now() -> float:
    return NOW


@pytest.fixture
def fake():
    console()
    from console_fake_quickwit import FakeQuickwit

    return FakeQuickwit()


@pytest.fixture
def make_client(fake) -> Callable[..., Any]:
    """client(model=FakeModel|None, **settings): a TestClient on the app with the fake Quickwit behind it."""
    pkg = console()
    from starlette.testclient import TestClient

    opened = []

    def make(model: FakeModel | None = None, **over: Any):
        kw: dict[str, Any] = {"quickwit_url": "http://quickwit.test:7280"}
        if model is not None:
            kw.update(ask_url="http://gateway.test:4000/v1", ask_model="coder-fast", ask_key="dummy-test-key")
        kw.update(over)
        app = pkg.main.create_app(pkg.config.Settings(**kw), transport=fake.transport(), clock=lambda: NOW,
                                  model_transport=model.transport() if model is not None else None)  # fmt: skip
        c = TestClient(app)
        c.__enter__()
        opened.append(c)
        return c

    yield make
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()
