"""The two Dockerfiles and the two requirements files (ARCHITECTURE.md sections 4, 6.1 and 15.1)."""
import re

import pytest

BASE = re.compile(r"^ARG BASE=python:3\.13-alpine@sha256:[0-9a-f]{64}$", re.M)
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9.]*) \\$")
HASH = re.compile(r"^    --hash=sha256:[0-9a-f]{64}( \\)?$")

IMAGES = {
    "web": {"uid": "10004", "copy": "COPY app/ /srv/web_harness/", "cmd": 'CMD ["python", "-m", "web_harness.main"]'},
    "mcp": {"uid": "10005", "copy": "COPY spark_mcp/ /srv/spark_mcp/",
            "cmd": 'CMD ["python", "-m", "spark_mcp.telemetry"]'},
}


def _dockerfile(harness_dir, image: str) -> str:
    return (harness_dir / image / "Dockerfile").read_text(encoding="utf-8")


def _instructions(text: str) -> list[str]:
    """Logical lines: comments dropped, continuation lines joined."""
    joined = re.sub(r"\\\n", " ", "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")))
    return [re.sub(r"\s+", " ", line).strip() for line in joined.splitlines() if line.strip()]


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_packaging_dockerfile_pins_the_base_by_digest_in_both_stages(harness_dir, repo_dir, image):
    text = _dockerfile(harness_dir, image)
    assert len(BASE.findall(text)) == 1
    froms = [i for i in _instructions(text) if i.startswith("FROM ")]
    assert froms == ["FROM ${BASE} AS build", "FROM ${BASE}"]
    # the same base as the traces console: one digest to update for the family
    console = (repo_dir / "walter" / "traces" / "console" / "Dockerfile").read_text(encoding="utf-8")
    assert BASE.search(text).group(0) == BASE.search(console).group(0)


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_packaging_dockerfile_installs_hash_pinned_wheels_only(harness_dir, image):
    instructions = _instructions(_dockerfile(harness_dir, image))
    installs = [i for i in instructions if "pip install" in i]
    assert len(installs) == 1
    install = installs[0]
    assert "--require-hashes" in install and "--only-binary=:all:" in install
    assert "-r /tmp/requirements.txt" in install
    assert "COPY requirements.txt /tmp/requirements.txt" in instructions
    # nothing else brings software into the image
    for instruction in instructions:
        assert not instruction.startswith("ADD "), instruction
        for tool in ("apk add", "curl ", "wget ", "git clone", "pip download"):
            assert tool not in instruction, instruction
    assert sum("pip install" in i for i in instructions) == 1


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_packaging_dockerfile_runs_the_package_as_its_own_user(harness_dir, image):
    want = IMAGES[image]
    instructions = _instructions(_dockerfile(harness_dir, image))
    users = [i for i in instructions if i.startswith("USER ")]
    assert users == [f"USER {want['uid']}:{want['uid']}"]
    assert instructions.index(users[0]) > max(n for n, i in enumerate(instructions) if i.startswith("RUN "))
    assert want["copy"] in instructions
    assert instructions[-1] == want["cmd"]
    env = next(i for i in instructions if i.startswith("ENV "))
    assert "PYTHONPATH=/srv" in env and "PATH=/venv/bin:$PATH" in env
    assert "COPY --from=build /venv /venv" in instructions
    run = next(i for i in instructions if i.startswith("RUN addgroup"))
    assert f"-g {want['uid']}" in run and f"-u {want['uid']}" in run
    # no secret and no state is baked in
    copies = [i for i in instructions if i.startswith("COPY ")]
    assert len(copies) == 3
    assert not any(i.startswith(("VOLUME ", "ARG ")) and "BASE" not in i for i in instructions)


def test_packaging_web_image_creates_the_secrets_directory_for_the_named_volume(harness_dir):
    run = next(i for i in _instructions(_dockerfile(harness_dir, "web")) if i.startswith("RUN addgroup"))
    steps = [s.strip() for s in run.removeprefix("RUN ").split("&&")]
    mkdir = next(s for s in steps if s.startswith("mkdir "))
    assert "/secrets" in mkdir.split()
    chown = next(s for s in steps if s.startswith("chown "))
    assert chown.split()[1] == "10004:10004" and "/secrets" in chown.split()
    assert "chmod 0700 /secrets" in steps
    assert steps.index(mkdir) < steps.index(chown) < steps.index("chmod 0700 /secrets")


def test_packaging_mcp_image_has_no_writable_directory_of_its_own(harness_dir):
    text = _dockerfile(harness_dir, "mcp")
    assert "/secrets" not in text and "/state" not in text and "mkdir" not in text


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_packaging_requirements_equal_the_traces_consoles(harness_dir, repo_dir, image):
    console = (repo_dir / "walter" / "traces" / "console" / "requirements.txt").read_bytes()
    assert (harness_dir / image / "requirements.txt").read_bytes() == console


def test_packaging_requirements_pin_every_package_with_a_hash(harness_dir):
    lines = [l for l in (harness_dir / "web" / "requirements.txt").read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.startswith("#")]
    names, i = [], 0
    while i < len(lines):
        pin = PIN.match(lines[i])
        assert pin, f"not a pinned requirement: {lines[i]!r}"
        names.append(pin.group(1))
        i += 1
        hashes = 0
        while i < len(lines) and HASH.match(lines[i]):
            hashes += 1
            i += 1
        assert hashes >= 1, f"{pin.group(1)} has no hash"
    assert names[:3] == ["starlette", "uvicorn", "httpx"]
    assert len(names) == len(set(names))
