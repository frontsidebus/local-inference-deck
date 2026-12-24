"""Fixtures for the packaging tests.

The harness tests may import the standard library, starlette, uvicorn and httpx only (ARCHITECTURE.md 16.2),
so there is no YAML library here. `load_yaml_subset` reads the subset of YAML that
`staging/compose.staging.yaml` is written in, and fails loudly on anything else:

- block mappings and block sequences, indented with spaces;
- one-line flow sequences `[a, "b"]` and flow mappings `{ k: v }`;
- plain, single-quoted and double-quoted scalars; `true` / `false`, integers and floats;
- comments on their own line, or after a value when preceded by a space;
- one anchor on a mapping (`key: &name`) and the merge key `<<: *name`.
"""
import re
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[2]
REPO = HARNESS.parents[1]


class YamlSubsetError(ValueError):
    pass


_KEY = re.compile(r"^([A-Za-z0-9_.<-]+):(?:\s+(.*))?$")
_INT = re.compile(r"^-?[0-9]+$")
_FLOAT = re.compile(r"^-?[0-9]+\.[0-9]+$")


def _strip_comment(text: str) -> str:
    """Cut a trailing comment (a `#` at the start or after a space) that is outside quotes."""
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
        i += 1
    if quote:
        raise YamlSubsetError(f"unclosed quote: {text!r}")
    return text.rstrip()


def _split_flow(text: str) -> list[str]:
    """Split the inside of a one-line flow collection on commas that are outside quotes."""
    parts, quote, depth, start = [], None, 0, 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    last = text[start:].strip()
    if last:
        parts.append(last)
    return parts


def _scalar(text: str):
    text = text.strip()
    if text.startswith('"'):
        if len(text) < 2 or not text.endswith('"'):
            raise YamlSubsetError(f"bad double-quoted scalar: {text!r}")
        body, out, i = text[1:-1], [], 0
        while i < len(body):
            if body[i] == "\\":
                if i + 1 >= len(body) or body[i + 1] not in '\\"':
                    raise YamlSubsetError(f"unsupported escape in {text!r}")
                out.append(body[i + 1])
                i += 2
            elif body[i] == '"':
                raise YamlSubsetError(f"stray quote in {text!r}")
            else:
                out.append(body[i])
                i += 1
        return "".join(out)
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'") or "'" in text[1:-1]:
            raise YamlSubsetError(f"bad single-quoted scalar: {text!r}")
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(p) for p in _split_flow(text[1:-1])]
    if text.startswith("{") and text.endswith("}"):
        out = {}
        for part in _split_flow(text[1:-1]):
            m = _KEY.match(part)
            if not m or m.group(2) is None:
                raise YamlSubsetError(f"bad flow mapping entry: {part!r}")
            out[m.group(1)] = _scalar(m.group(2))
        return out
    if text[:1] in "&*!|>%@`[{":
        raise YamlSubsetError(f"unsupported scalar: {text!r}")
    if text == "true":
        return True
    if text == "false":
        return False
    if text in ("null", "~", ""):
        return None
    if _INT.match(text):
        return int(text)
    if _FLOAT.match(text):
        return float(text)
    return text


def load_yaml_subset(text: str):
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise YamlSubsetError(f"line {number}: tab in indentation")
        content = _strip_comment(raw.strip())
        if content:
            lines.append((len(raw) - len(raw.lstrip(" ")), content, number))
    anchors: dict[str, object] = {}

    def block(i: int, indent: int):
        if lines[i][1].startswith("- ") or lines[i][1] == "-":
            return sequence(i, indent)
        return mapping(i, indent)

    def sequence(i: int, indent: int):
        out = []
        while i < len(lines) and lines[i][0] == indent:
            content, number = lines[i][1], lines[i][2]
            if not content.startswith("- "):
                raise YamlSubsetError(f"line {number}: expected a sequence item")
            out.append(_scalar(content[2:]))
            i += 1
        if i < len(lines) and lines[i][0] > indent:
            raise YamlSubsetError(f"line {lines[i][2]}: nested blocks inside a sequence are not supported")
        return out, i

    def mapping(i: int, indent: int):
        out: dict = {}
        merged: dict = {}
        while i < len(lines) and lines[i][0] == indent:
            content, number = lines[i][1], lines[i][2]
            m = _KEY.match(content)
            if not m:
                raise YamlSubsetError(f"line {number}: expected `key: value`, got {content!r}")
            key, rest = m.group(1), (m.group(2) or "").strip()
            i += 1
            anchor = None
            if rest.startswith("&"):
                anchor, _, rest = rest[1:].partition(" ")
                rest = rest.strip()
            if rest.startswith("*"):
                if rest[1:] not in anchors:
                    raise YamlSubsetError(f"line {number}: unknown alias {rest!r}")
                value = anchors[rest[1:]]
            elif rest:
                value = _scalar(rest)
            elif i < len(lines) and lines[i][0] > indent:
                value, i = block(i, lines[i][0])
            else:
                value = None
            if anchor:
                anchors[anchor] = value
            if key == "<<":
                if not isinstance(value, dict):
                    raise YamlSubsetError(f"line {number}: `<<` needs a mapping")
                merged.update(value)
            elif key in out:
                raise YamlSubsetError(f"line {number}: duplicate key {key!r}")
            else:
                out[key] = value
        if i < len(lines) and lines[i][0] > indent:
            raise YamlSubsetError(f"line {lines[i][2]}: unexpected indentation")
        return {**merged, **out}, i

    if not lines:
        return None
    value, end = block(0, lines[0][0])
    if end != len(lines):
        raise YamlSubsetError(f"line {lines[end][2]}: unexpected dedent")
    return value


def parse_env_file(text: str) -> dict[str, str]:
    """NAME=value lines of a compose .env file; comments and blank lines dropped."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        assert sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", name), f"not a NAME=value line: {raw!r}"
        assert name not in out, f"{name} is set twice"
        out[name] = value.strip()
    return out


@pytest.fixture(scope="session")
def harness_dir() -> Path:
    return HARNESS


@pytest.fixture(scope="session")
def repo_dir() -> Path:
    return REPO


@pytest.fixture(scope="session")
def yaml_subset():
    return load_yaml_subset


@pytest.fixture(scope="session")
def yaml_subset_error():
    return YamlSubsetError


@pytest.fixture(scope="session")
def compose_text() -> str:
    return (HARNESS / "staging" / "compose.staging.yaml").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def compose(compose_text) -> dict:
    return load_yaml_subset(compose_text)


@pytest.fixture(scope="session")
def env_example_text() -> str:
    return (HARNESS / "staging" / "env.example").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def env_example(env_example_text) -> dict[str, str]:
    return parse_env_file(env_example_text)


@pytest.fixture(scope="session")
def architecture() -> str:
    return (HARNESS / "ARCHITECTURE.md").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def section(architecture):
    """section("15.2") -> the text of that numbered section of ARCHITECTURE.md, up to the next heading."""
    def _section(number: str) -> str:
        m = re.search(rf"^#{{2,3}} {re.escape(number)}\.? .*?$", architecture, re.M)
        assert m, f"ARCHITECTURE.md has no section {number}"
        # a numbered heading or an appendix: a `# comment` line inside a code block is not a heading
        nxt = re.search(r"^#{2,3} (?:[0-9]|Appendix)", architecture[m.end():], re.M)
        return architecture[m.end(): m.end() + nxt.start()] if nxt else architecture[m.end():]
    return _section
