"""The pure modules and the views, run under node (section 17, tests/static).

Each file in node/ is a node:test suite. They read the scripts from a copy of static/js and the golden
transcripts in wire form (conftest.py); nothing here starts a server or opens a socket.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE_DIR = Path(__file__).resolve().parent / "node"
SUITES = sorted(p.name for p in NODE_DIR.glob("*.test.mjs"))


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def test_static_node_suites_are_all_listed():
    assert {"reduce.test.mjs", "md.test.mjs", "sse.test.mjs", "boot.test.mjs"} <= set(SUITES)


def test_static_node_suites_hold_the_tests_the_plan_names():
    """Section 17 names some tests by what they show; each is a test of one of these suites."""
    named = {
        "reduce.test.mjs": ("a version 1 stream yields null for every new field",
                            "every prefix of the three transcripts is a well-formed Turn",
                            "the event names are the contract's",
                            "state: the hash query of a conversation route, and its round trip"),
        "md.test.mjs": ("image syntax stays text",),
        "boot.test.mjs": ("the header pill names a model that is off",
                          "svg: anything that is not on the two lists throws",
                          "dom.download refuses any other id"),
    }
    for suite, names in named.items():
        text = (NODE_DIR / suite).read_text(encoding="utf-8")
        for name in names:
            assert f'test("{name}"' in text, f"{suite}: {name}"


@pytest.mark.parametrize("suite", SUITES)
def test_static_node_suite(suite, node_env):
    node = _node()
    env = {**os.environ, **node_env, "NODE_OPTIONS": "", "NO_COLOR": "1"}
    done = subprocess.run([node, "--test", "--test-reporter=tap", str(NODE_DIR / suite)], env=env, capture_output=True, text=True,
                          timeout=120, check=False)
    assert done.returncode == 0, f"{suite} failed\n{done.stdout[-12000:]}\n{done.stderr[-4000:]}"
    passed = re.search(r"^# pass (\d+)$", done.stdout, re.M)
    assert passed and int(passed.group(1)) > 0, f"{suite} ran no test\n{done.stdout[-2000:]}"
    assert re.search(r"^# fail 0$", done.stdout, re.M), done.stdout[-2000:]
    assert re.search(r"^# skipped 0$", done.stdout, re.M), done.stdout[-2000:]


def test_static_node_every_script_parses(scripts, node_env):
    node = _node()
    site = Path(node_env["HARNESS_JS"])
    for script in scripts:
        copy = site / script.relative_to(_js_root(script))
        done = subprocess.run([node, "--check", str(copy)], capture_output=True, text=True, timeout=60, check=False)
        assert done.returncode == 0, f"{script.name}: {done.stderr[-2000:]}"


def _js_root(script: Path) -> Path:
    for parent in script.parents:
        if parent.name == "js" and parent.parent.name == "static":
            return parent
    raise AssertionError(f"{script} is not under static/js")
