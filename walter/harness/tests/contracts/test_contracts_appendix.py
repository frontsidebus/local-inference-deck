"""The committed files are the text of ARCHITECTURE.md: appendix A, appendix B and section 16.2."""

import re
import textwrap
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2]
SPEC = (HARNESS / "ARCHITECTURE.md").read_text(encoding="utf-8")


def _blocks(start: str, end: str | None, indent: str = "") -> list[str]:
    part = SPEC[SPEC.index(start) : SPEC.index(end) if end else len(SPEC)]
    found = re.findall(rf"^{indent}```\w+\n(.*?)^{indent}```$", part, re.S | re.M)
    return [textwrap.dedent(block) for block in found]


def _file(relative: str) -> str:
    return (HARNESS / relative).read_text(encoding="utf-8")


def test_contracts_py_is_appendix_a():
    (block,) = _blocks("## Appendix A", "## Appendix B")
    assert _file("web/app/contracts.py") == block


def test_fixtures_are_appendix_b():
    single, orchestrator = _blocks("## Appendix B", None)
    assert _file("web/app/fixtures/turn-single.jsonl") == single
    assert _file("web/app/fixtures/turn-orchestrator.jsonl") == orchestrator


def test_test_support_files_are_section_16_2():
    ini, loader = _blocks("### 16.2", "### 16.3", indent="  ")
    assert _file("tests/pytest.ini") == ini
    assert _file("tests/conftest.py") == loader


def test_package_init_files():
    assert _file("web/app/__init__.py").strip() == "from .contracts import VERSION as __version__"
    assert _file("mcp/spark_mcp/__init__.py").strip() == '__version__ = "0.1.0"'
