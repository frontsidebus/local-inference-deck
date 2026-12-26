"""Version 2 of the packaging (ARCHITECTURE.md sections 7.8, 15.1, 15.2, 17 and 21): `METRICS_TOKEN_FILE` in
staging and in the README, the image holding `migrations/` and `static/css/`, and the owner's steps."""
import fnmatch
import re

OWNER_HEADING = "## Version 2: the owner's steps at the edge and in Prometheus"
TOKEN_PATH = "/run/secrets/metrics.token"
ROW = re.compile(r"^\|(.+)\|(.+)\|(.*)\|$")


def _readme(harness_dir) -> str:
    return (harness_dir / "README.md").read_text(encoding="utf-8")


def _staging_readme(harness_dir) -> str:
    return (harness_dir / "staging" / "README.md").read_text(encoding="utf-8")


def _owner_block(harness_dir) -> str:
    readme = _readme(harness_dir)
    assert readme.count(OWNER_HEADING + "\n") == 1
    return readme.split(OWNER_HEADING + "\n", 1)[1].split("\n## ", 1)[0]


def _location_rows(text: str) -> list[tuple[tuple[str, ...], tuple[tuple[str, ...], ...], str]]:
    """The rows of the first `| Location | Methods | Notes |` table of a text, as
    (the locations of the row, the methods of each location, the notes)."""
    lines = text.splitlines()
    start = next(n for n, line in enumerate(lines) if line.replace(" ", "") == "|Location|Methods|Notes|")
    assert set(lines[start + 1].replace("|", "").strip()) == {"-"}
    rows = []
    for line in lines[start + 2:]:
        m = ROW.match(line)
        if not m:
            break
        locations = tuple(re.findall(r"`([^`]+)`", m.group(1)))
        methods = tuple(tuple(part.replace(" ", "").split(",")) for part in m.group(2).split(";"))
        assert locations and len(locations) == len(methods), line
        rows.append((locations, methods, m.group(3).strip()))
    return rows


# ---- METRICS_TOKEN_FILE ---------------------------------------------------------------------------------
def test_packaging_v2_spec_names_the_metrics_token_file_this_test_was_written_against(section):
    assert f"METRICS_TOKEN_FILE={TOKEN_PATH}" in section("15.2")
    assert "Without `METRICS_TOKEN_FILE`, or with a file shorter than 32" in section("7.8")


def test_packaging_v2_staging_app_reads_the_metrics_token_from_a_mounted_file(compose, compose_text, env_example):
    app = compose["services"]["app"]
    assert app["environment"]["METRICS_TOKEN_FILE"] == TOKEN_PATH
    # the file lives in the directory that is mounted read-only: no mount of its own, so the app starts
    # before the token exists, and the token is not the edge secret's file
    assert "./secrets/app:/run/secrets:ro" in app["volumes"]
    assert not any("metrics" in volume for volume in app["volumes"])
    assert app["environment"]["EDGE_AUTH_FILE"] != TOKEN_PATH
    # a constant of the compose file: nothing in .env can point it elsewhere or carry a value
    assert not any("METRICS" in name for name in env_example)
    assert "${METRICS" not in compose_text
    # the app only: the MCP servers and SearXNG have no such route
    for name, service in compose["services"].items():
        if name != "app":
            assert "METRICS_TOKEN_FILE" not in service["environment"], name
    assert "metrics.token" in compose_text.split("\nname: harness-staging\n", 1)[0]


def test_packaging_v2_staging_healthcheck_does_not_need_the_token(compose):
    probe = compose["services"]["app"]["healthcheck"]["test"][3]
    assert "/healthz" in probe and "/readyz" not in probe and "/metrics" not in probe and "Bearer" not in probe


def test_packaging_v2_staging_readme_says_how_to_create_and_probe_the_token(harness_dir):
    text = _staging_readme(harness_dir)
    assert "\n## Metrics and readiness\n" in text
    block = text.split("\n## Metrics and readiness\n", 1)[1].split("\n## ", 1)[0]
    for needle in ("METRICS_TOKEN_FILE", TOKEN_PATH, "secrets/app/metrics.token", "openssl rand -hex 32",
                   "chown root:10004 secrets/app/metrics.token", "chmod 0440 secrets/app/metrics.token",
                   "restart app", "404", "401", "32 characters", "never the edge secret",
                   "http://127.0.0.1:3500/metrics", "http://127.0.0.1:3500/readyz", "Authorization: Bearer",
                   "/healthz"):
        assert needle in block, needle
    # the steps write no token, and the layout and the table of needs name the file
    assert not re.search(r"Bearer [0-9A-Za-z]{16,}", text)
    assert text.count("metrics.token") >= 5
    layout = text.split("\n## Layout\n", 1)[1].split("\n## ", 1)[0]
    assert "metrics.token (optional)" in layout
    needs = text.split("\n## What it needs\n", 1)[1].split("\n## ", 1)[0]
    assert "`secrets/app/metrics.token`" in needs


def test_packaging_v2_readme_documents_the_metrics_token_file(harness_dir):
    readme = _readme(harness_dir)
    row = next(line for line in readme.splitlines() if line.startswith("| `METRICS_TOKEN_FILE` |"))
    for needle in ("optional", "`/metrics`", "`/readyz`", f"`{TOKEN_PATH}`", "32 characters",
                   "not the edge secret", "404"):
        assert needle in row, needle
    # in the table of the app's variables, before the development-only ones
    environment = readme.split("\n## Environment\n", 1)[1].split("\n## ", 1)[0]
    assert environment.index(row) < environment.index("Development only, never in a production file")
    assert "staging/README.md#metrics-and-readiness" in readme


# ---- the image ------------------------------------------------------------------------------------------
def _ignored(relative: str, patterns: list[str]) -> bool:
    """Whether a .dockerignore with these patterns would leave `relative` out of the build context."""
    out = False
    parts = relative.split("/")
    for raw in patterns:
        negate = raw.startswith("!")
        pattern = raw.lstrip("!").strip("/")
        prefixes = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
        if any(fnmatch.fnmatchcase(prefix, pattern) or fnmatch.fnmatchcase(prefix, pattern.replace("**/", ""))
               for prefix in prefixes):
            out = not negate
    return out


def test_packaging_v2_dockerignore_reader_knows_a_file_that_is_left_out():
    assert _ignored("app/migrations/002_v2.sql", ["app/migrations"])
    assert _ignored("app/static/css/v2.css", ["**/*.css"])
    assert _ignored("app/static/css/v2.css", ["app/static/c*"])
    assert not _ignored("app/static/css/v2.css", ["*.css", "!app/static/css/*.css"])
    assert not _ignored("app/migrations/002_v2.sql", ["**/__pycache__", "*.md"])


def test_packaging_v2_web_image_copies_the_whole_package(harness_dir):
    text = (harness_dir / "web" / "Dockerfile").read_text(encoding="utf-8")
    copies = [line for line in text.splitlines() if line.startswith("COPY ")]
    # one COPY of the whole directory: a list of files or of sub-directories would have to be kept in step
    # with every module that adds one (migrations/, static/css/, engine/, tools/, fixtures/)
    assert [c for c in copies if "--from" not in c and "requirements.txt" not in c] == ["COPY app/ /srv/web_harness/"]
    # nothing leaves a part of the package out of the build context
    wanted = ["app/schema.sql", "app/migrations/001_v1.sql", "app/migrations/002_v2.sql", "app/static/index.html",
              "app/static/css/inspect.css", "app/static/css/v2.css", "app/static/css/files.css",
              "app/static/js/main.js", "app/fixtures/turn-swarm.jsonl"]
    for directory in (harness_dir / "web", harness_dir, harness_dir.parent, harness_dir.parents[1]):
        ignore = directory / ".dockerignore"
        if not ignore.is_file():
            continue
        patterns = [l.strip() for l in ignore.read_text(encoding="utf-8").splitlines()
                    if l.strip() and not l.startswith("#")]
        prefix = (harness_dir / "web").relative_to(directory).as_posix()
        for relative in wanted:
            path = relative if prefix == "." else f"{prefix}/{relative}"
            assert not _ignored(path, patterns), f"{ignore} leaves out {path}"
    # and nothing removes them again in the image
    assert not re.search(r"rm -rf? [^&\n]*/srv/web_harness", text)


def test_packaging_v2_web_image_build_stops_without_migrations_or_style_sheets(harness_dir):
    text = (harness_dir / "web" / "Dockerfile").read_text(encoding="utf-8")
    joined = re.sub(r"\\\n", " ", "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")))
    run = next(line for line in joined.splitlines() if line.startswith("RUN addgroup"))
    steps = [re.sub(r"\s+", " ", step).strip() for step in run.removeprefix("RUN ").split("&&")]
    for check in ("test -f /srv/web_harness/schema.sql", "test -f /srv/web_harness/migrations/001_v1.sql",
                  "test -f /srv/web_harness/migrations/002_v2.sql", "test -d /srv/web_harness/static/css",
                  "test -d /srv/web_harness/static/js", "test -f /srv/web_harness/static/index.html"):
        assert check in steps, check
    # a failing check fails the build: the steps are joined with && only, and none is made optional
    assert "||" not in run and ";" not in run
    # the COPY comes before the checks
    assert joined.index("COPY app/ /srv/web_harness/") < joined.index(run)


def test_packaging_v2_migration_scripts_the_image_checks_for_are_in_the_build_context(harness_dir):
    migrations = harness_dir / "web" / "app" / "migrations"
    names = sorted(p.name for p in migrations.iterdir() if p.suffix == ".sql")
    assert names[:2] == ["001_v1.sql", "002_v2.sql"]
    text = (harness_dir / "web" / "Dockerfile").read_text(encoding="utf-8")
    # every script of the ladder is checked for, so that a third one is not forgotten here
    for name in names:
        assert f"test -f /srv/web_harness/migrations/{name}" in text, name
    assert (harness_dir / "web" / "app" / "schema.sql").is_file()
    assert (harness_dir / "web" / "app" / "static" / "index.html").is_file()


def test_packaging_v2_mcp_image_is_unchanged_by_version_2(harness_dir):
    text = (harness_dir / "mcp" / "Dockerfile").read_text(encoding="utf-8")
    assert "migrations" not in text and "static" not in text and "METRICS" not in text
    assert [l for l in text.splitlines() if l.startswith("COPY ") and "--from" not in l] == [
        "COPY requirements.txt /tmp/requirements.txt", "COPY spark_mcp/ /srv/spark_mcp/"]


# ---- the owner's steps ----------------------------------------------------------------------------------
def test_packaging_v2_readme_owner_steps_name_every_edge_location_with_its_methods(harness_dir, section):
    spec = _location_rows(section("15.2"))
    # the table of 15.2 this test was written against: six rows, nine locations
    assert len(spec) == 6 and sum(len(locations) for locations, _, _ in spec) == 9
    assert spec[0] == (("~ ^/api/v1/conversations/c_…/files$",), (("GET", "HEAD", "POST"),),
                       "`client_max_body_size 2m` on this location only")
    readme = _location_rows(_owner_block(harness_dir))
    assert [(locations, methods) for locations, methods, _ in readme] == \
           [(locations, methods) for locations, methods, _ in spec]
    for _locations, methods, _notes in readme:
        for group in methods:
            assert set(group) <= {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} and len(set(group)) == len(group)


def test_packaging_v2_readme_owner_steps_give_the_upload_route_its_body_limit_and_no_other(harness_dir):
    rows = _location_rows(_owner_block(harness_dir))
    limited = [locations for locations, _methods, notes in rows if "client_max_body_size" in notes]
    assert limited == [("~ ^/api/v1/conversations/c_…/files$",)]
    notes = next(notes for locations, _methods, notes in rows if locations == limited[0])
    assert "`client_max_body_size 2m` on this location only" in notes
    assert _owner_block(harness_dir).count("client_max_body_size") == 1


def test_packaging_v2_readme_owner_steps_keep_metrics_and_readyz_off_the_edge(harness_dir):
    block = _owner_block(harness_dir)
    assert "no location for `/metrics` and none for `/readyz`" in block
    assert "404" in block
    # neither route is in the table of locations to add
    for locations, _methods, _notes in _location_rows(block):
        for location in locations:
            assert "metrics" not in location and "readyz" not in location and "healthz" not in location


def test_packaging_v2_readme_owner_steps_describe_the_scrape_job_and_its_token(harness_dir):
    block = _owner_block(harness_dir)
    fences = re.findall(r"```yaml\n(.*?)```", block, re.S)
    assert len(fences) == 1
    job = fences[0]
    for needle in ("job_name: harness", "metrics_path: /metrics", "authorization:", "type: Bearer",
                   "credentials_file:", ":3500"):
        assert needle in job, needle
    # the token is a file, never a value in the configuration
    assert "credentials:" not in job and "bearer_token:" not in job and "password" not in job
    for needle in ("`authorization.credentials_file`", "metrics.token", "openssl rand -hex 32",
                   f"`METRICS_TOKEN_FILE={TOKEN_PATH}`", "never the edge secret", "0440", "root:10004",
                   "Without the scrape job"):
        assert needle in block, needle
    assert not re.search(r"\b[0-9a-f]{32,}\b", block)


def test_packaging_v2_readme_owner_steps_say_what_works_without_them(harness_dir):
    block = _owner_block(harness_dir)
    for needle in ("answer the edge's 404", "the live map and timeline", "need no new location",
                   "slot counts", "`uploads.default_class`", "`first_byte_s`",
                   "trace store", "covenant/tests/test_harness_site.py"):
        assert needle in block, needle


def test_packaging_v2_readme_owner_list_points_at_the_steps(harness_dir, section):
    item = re.search(r"^9\. \*\*Version 2 at the edge and in Prometheus\.\*\*", section("21"), re.M)
    assert item, "section 21 item 9 is not the one this test was written against"
    block = _readme(harness_dir).split("## Blocked on the owner", 1)[1]
    nine = block.split("\n9. **", 1)[1].split("\n10. **", 1)[0]
    for needle in ("files", "artifacts", "the trace of a turn", "teams", "admin routing", "2 MiB",
                   "`/metrics`", "`/readyz`", "scrape job", "token file",
                   "#version-2-the-owners-steps-at-the-edge-and-in-prometheus"):
        assert needle in nine, needle
    for number, needle in ((10, "`slots`"), (11, "`uploads.default_class = confidential`"),
                           (12, "`first_byte_s`"), (13, "`confidential`")):
        text = block.split(f"\n{number}. **", 1)[1].split(f"\n{number + 1}. **", 1)[0]
        assert needle in text, (number, needle)


def test_packaging_v2_readme_describes_version_2(harness_dir):
    readme = _readme(harness_dir)
    for needle in ("**Version 2**", "`swarm`", "`fanout`", "`map`", "`panel`", "`refine`", "`pipeline`",
                   "`confidential`", "`web/app/migrations/`", "`web/app/static/css/`", "artifact",
                   "(version 2 has those)"):
        assert needle in readme, needle
    contents = readme.split("\n## What it is\n", 1)[0]
    assert "(#version-2-the-owners-steps-at-the-edge-and-in-prometheus)" in contents


def test_packaging_v2_files_never_name_the_private_project(harness_dir):
    banned = "deck" + "head"
    for relative in ("README.md", "staging/README.md", "staging/env.example", "staging/compose.staging.yaml",
                     "staging/searxng/settings.yml", "web/Dockerfile", "mcp/Dockerfile"):
        assert banned not in (harness_dir / relative).read_text(encoding="utf-8").lower(), relative
    for path in (harness_dir / "tests" / "packaging").glob("*.py"):
        assert banned not in path.read_text(encoding="utf-8").lower(), path.name
