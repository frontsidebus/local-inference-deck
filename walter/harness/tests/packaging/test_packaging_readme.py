"""README.md of the component and of staging/, and the rule that the prototype ships no template."""
import os
import re
import subprocess

import pytest

ENV_NAME = re.compile(r"(?<![A-Za-z0-9_{])([A-Z][A-Z0-9_]{2,})=")
LINK = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")


def _slug(heading: str) -> str:
    text = re.sub(r"[^a-z0-9 -]", "", heading.strip().lower())
    return text.replace(" ", "-")


def _readme(harness_dir) -> str:
    return (harness_dir / "README.md").read_text(encoding="utf-8")


def test_packaging_readme_names_every_environment_variable_of_15_2(harness_dir, section):
    names = set(ENV_NAME.findall(section("15.2")))
    # the section must still be the one this test was written against
    assert {"BIND", "STATE_DIR", "SECRETS_DIR", "LITELLM_URL", "LITELLM_KEY_FILE", "FALLBACK_MODEL",
            "EDGE_AUTH_FILE", "MODEL_INDEX_FILE", "ADMIN_GROUP", "ADMIN_USERS", "MCP_TRACES_URL",
            "MCP_TRACES_TOKEN_FILE", "MCP_TELEMETRY_URL", "MCP_TELEMETRY_TOKEN_FILE", "EXTERNAL_MCP",
            "EGRESS_PRIVATE_ALLOW", "DEV_IDENTITY", "HARNESS_ENGINE", "DEV_DELAY_S", "CONSOLE_URL",
            "HARNESS_KEY_ALIAS", "TOKEN_FILE", "TELEMETRY_URL", "PROM_URL", "SEARXNG_URL", "GRANIAN_HOST",
            "GRANIAN_PORT", "BIND_ADDRESS", "FORCE_OWNERSHIP", "SEARXNG_SECRET", "METRICS_TOKEN_FILE",
            "LOG_SOURCE_DIR"} == names
    readme = _readme(harness_dir)
    documented = set(re.findall(r"`([A-Z][A-Z0-9_]{2,})`", readme))
    assert names <= documented, f"README.md does not name: {sorted(names - documented)}"


def test_packaging_readme_documents_every_variable_the_staging_compose_sets(harness_dir, compose):
    documented = set(re.findall(r"`([A-Z][A-Z0-9_]{2,})`", _readme(harness_dir)))
    for name, service in compose["services"].items():
        missing = set(service["environment"]) - documented
        assert not missing, f"{name}: README.md does not name {sorted(missing)}"


@pytest.mark.parametrize("heading", [
    "What it is", "Modes", "Tools and the safety model", "Run the tests and the local demo", "Environment",
    "Staging on the backend", "Production deployment", "What is missing compared with Open WebUI",
    "Blocked on the owner",
])
def test_packaging_readme_has_the_section(harness_dir, heading):
    assert re.search(rf"^## {re.escape(heading)}$", _readme(harness_dir), re.M)


def test_packaging_readme_says_how_to_run_tests_and_demo_and_what_the_status_is(harness_dir):
    readme = _readme(harness_dir)
    assert "python3 -m pytest walter/harness/tests -q" in readme
    assert "walter/harness/demo/run.sh --check" in readme
    assert "Off by default" in readme and "SPARK_HARNESS_HOST" in readme
    assert "docs/runbooks/harness-deploy.md" in readme
    for word in ("single", "orchestrator", "delegate", "model-index.toml", "X-Harness-Edge-Auth",
                 "harness-staging", "web-harness", "10004", "10005", "3500", "3510", "3511"):
        assert word in readme, word


def test_packaging_readme_tells_a_user_how_to_work_with_teams_files_and_a_held_model(harness_dir):
    def section(heading):
        return _readme(harness_dir).split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]

    for heading, needles in {
        "Working with a team": ("`Custom`", "one message", "Save as team", "`my.<name>`", "`Edit`", "`Delete`", "`Items`",
                                "quorum", "angle", "only in a saved", "fan-out", "one worker per item", "panel",
                                "draft and critique", "pipeline"),
        "Working with files": ("`Attach`", "From this conversation", "an ordinary file", "local models only",
                               "written by an attacker", "`Download`", "`Download raw`", "`Save as file`", "**Files**"),
        "Taking a model away, and bringing it back": ("`fallback`", "review-panel", "choose another model", "five minutes"),
        "Reading what a turn did": ("cyan", "did not", "solid red"),
    }.items():
        block = section(heading)
        for needle in needles:
            assert needle in block, (heading, needle)


def test_packaging_readme_says_which_tasks_have_no_model_but_coder(harness_dir):
    """The README's table of what a hold of `coder` stops is the shipped index's."""
    import tomllib

    tasks = tomllib.loads((harness_dir / "model-index.toml").read_text(encoding="utf-8"))["tasks"]
    row = next(l for l in _readme(harness_dir).splitlines() if l.startswith("| `coder` | the tasks "))
    named = row.split("the tasks ", 1)[1].split(" name no other model", 1)[0]
    assert set(re.findall(r"`([a-z]+)`", named)) == {t for t, spec in tasks.items() if spec["models"] == ["coder"]}


def test_packaging_readme_lists_every_owner_item_of_section_21(harness_dir, section):
    spec_items = re.findall(r"^[0-9]+\. \*\*", section("21"), re.M)
    block = _readme(harness_dir).split("## Blocked on the owner", 1)[1]
    assert len(re.findall(r"^[0-9]+\. \*\*", block, re.M)) == len(spec_items) == 13


def test_packaging_readme_lists_every_gap_of_section_19(harness_dir, section):
    spec_gaps = [l for l in section("19").split("Deliberately missing", 1)[1].splitlines() if l.startswith("- ")]
    block = _readme(harness_dir).split("## What is missing compared with Open WebUI", 1)[1]
    block = block.split("\n## ", 1)[0]
    assert len([l for l in block.splitlines() if l.startswith("- ")]) == len(spec_gaps) == 10


@pytest.mark.parametrize("relative", ["README.md", "staging/README.md"])
def test_packaging_readme_links_resolve(harness_dir, relative):
    path = harness_dir / relative
    text = path.read_text(encoding="utf-8")
    anchors = {_slug(h) for h in re.findall(r"^#{1,6} (.+)$", text, re.M)}
    links = LINK.findall(text)
    for target in links:
        assert not re.match(r"[a-z]+://", target), f"{relative}: external link {target}"
        file_part, _, anchor = target.partition("#")
        if not file_part:
            assert anchor in anchors, f"{relative}: no heading for #{anchor}"
        else:
            assert (path.parent / file_part).exists(), f"{relative}: {file_part} does not exist"
    if relative == "README.md":
        assert "ARCHITECTURE.md" in links and "staging/README.md" in links


def test_packaging_staging_readme_covers_the_run_and_its_removal(harness_dir):
    text = (harness_dir / "staging" / "README.md").read_text(encoding="utf-8")
    for needle in ("docker compose -p harness-staging down -v", "ssh -L 3500:127.0.0.1:3500 <backend>",
                   "/dev/login?token=", "HARNESS_KEY_ALIAS", "secrets/app/litellm-key", "secrets/app/edge-auth",
                   "cp env.example .env", "--base http://127.0.0.1:3500 --live", "COMPOSE_PROFILES=traces",
                   "10004", "10005"):
        assert needle in text, needle
    # every secret file the compose file points the services at is created by the steps or named
    for name in ("litellm-key", "edge-auth", "mcp-telemetry", "mcp-traces"):
        assert name in text


def test_packaging_staging_readme_says_how_to_switch_web_search_on_and_what_is_unverified(harness_dir, compose):
    text = (harness_dir / "staging" / "README.md").read_text(encoding="utf-8")
    block = text.split("\n## Web search\n", 1)[1].split("\n## ", 1)[0]
    for needle in ("secrets/searxng/env", "SEARXNG_SECRET=", "openssl rand -hex 32", "umask 077",
                   "COMPOSE_PROFILES=search", "traces,search", "SEARXNG_URL=http://127.0.0.1:3520",
                   "SEARXNG_IMAGE=searxng/searxng:<tag>@sha256:<digest>", "never been started",
                   "ss -ltn", "format=json", "search.provider", "search.fetch_enabled", "EGRESS_PRIVATE_ALLOW"):
        assert needle in block, needle
    # the steps name the file the compose service reads, and write no key
    assert compose["services"]["searxng"]["env_file"][0]["path"] == "./secrets/searxng/env"
    assert not re.search(r"SEARXNG_SECRET=[0-9a-f]{8,}", text)


def test_packaging_docs_and_packaging_files_carry_no_real_looking_host_or_path(harness_dir):
    files = ["README.md", "staging/README.md", "staging/env.example", "staging/compose.staging.yaml",
             "web/Dockerfile", "mcp/Dockerfile"]
    for relative in files:
        text = (harness_dir / relative).read_text(encoding="utf-8")
        assert not re.search(r"/home/|/Users/", text), relative
        for host in re.findall(r"https?://([A-Za-z0-9.-]+)", text):
            assert host in ("127.0.0.1",) or host.endswith((".example.com", ".example.net")), (relative, host)


def test_packaging_component_ships_one_template(harness_dir, repo_dir):
    """The production compose.yaml.tmpl is the component's only template (15.5): a tracked template may only
    read site keys the registry assigns to its component, and tools/tests/test_site_keys.py scans it."""
    on_disk = []
    for root, dirs, names in os.walk(harness_dir):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules")]
        on_disk += [os.path.relpath(os.path.join(root, n), harness_dir) for n in names if n.endswith(".tmpl")]
    assert on_disk == ["compose.yaml.tmpl"]
