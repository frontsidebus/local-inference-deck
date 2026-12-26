"""The committed files are the text of ARCHITECTURE.md: appendix A, appendix B and section 16.2."""

import hashlib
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
    single, orchestrator, swarm = _blocks("## Appendix B", None)
    assert _file("web/app/fixtures/turn-single.jsonl") == single
    assert _file("web/app/fixtures/turn-orchestrator.jsonl") == orchestrator
    assert _file("web/app/fixtures/turn-swarm.jsonl") == swarm


# The two version 1 transcripts "stay byte for byte as they are" (section 8.2). The test above only says
# that file and appendix agree; these digests were taken from the files version 1 was released with.
V1_DIGESTS = {
    "turn-single.jsonl": "51016c98c1f387ba47ec701ff67cf0a310525561335dee9cd877aed8e0756725",
    "turn-orchestrator.jsonl": "3ed5f7da6a5ad69d610a71c7750d230033957687d4a5bf807e255793fcf64181",
}


def test_v1_transcripts_are_unchanged():
    for name, digest in V1_DIGESTS.items():
        data = (HARNESS / "web/app/fixtures" / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest, name


def _statements(sql: str) -> list[str]:
    """The statements of a script without comments, each with its white space collapsed."""
    text = re.sub(r"--[^\n]*", "", sql)
    return [" ".join(part.split()) for part in text.split(";") if part.strip()]


def test_schema_files_are_section_6_2():
    v1, v2 = _blocks("### 6.2", "### 6.3")
    assert _statements(_file("web/app/migrations/001_v1.sql")) == _statements(v1)
    # 001 is version 1's schema.sql, moved: everything after its three-line header is the block of 6.2
    assert _file("web/app/migrations/001_v1.sql").split("\n", 3)[3] == v1

    new_tables = _statements(v2)  # the comment block of added columns is no statement
    assert [s.split()[2] for s in new_tables if s.startswith("CREATE TABLE")] == [
        "swarms", "files", "file_versions", "turn_files", "teams", "turn_events",
    ]  # fmt: skip
    migration = _statements(_file("web/app/migrations/002_v2.sql"))
    alters = [s for s in migration if s.startswith("ALTER TABLE")]
    assert migration == alters + new_tables
    assert _statements(_file("web/app/schema.sql"))[-len(new_tables) :] == new_tables

    # every column the comment block of 6.2 names is added, to its table, with its type
    added = {(m[1], m[2], m[3]) for m in (re.fullmatch(r"ALTER TABLE (\w+) ADD COLUMN (\w+) (\w+)", s) for s in alters)}
    assert len(added) == len(alters)
    listed, table = set(), None
    for line in v2[: v2.index("CREATE TABLE")].splitlines()[1:]:
        table = line[5:16].strip() or table  # the table's name is given once, in the first column
        if line[16:17].strip():  # a line that starts in the second column defines columns; the others go on
            listed |= {(table, name, kind) for name, kind in re.findall(r"(\w+)\s+(TEXT|INTEGER)\b", line[16:])}
    assert len(listed) == 16
    assert listed == added


def test_test_support_files_are_section_16_2():
    ini, loader = _blocks("### 16.2", "### 16.3", indent="  ")
    assert _file("tests/pytest.ini") == ini
    assert _file("tests/conftest.py") == loader


def test_package_init_files():
    assert _file("web/app/__init__.py").strip() == "from .contracts import VERSION as __version__"
    assert _file("mcp/spark_mcp/__init__.py").strip() == '__version__ = "0.1.0"'
