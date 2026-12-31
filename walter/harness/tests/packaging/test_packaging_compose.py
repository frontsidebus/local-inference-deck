"""staging/compose.staging.yaml and staging/env.example (ARCHITECTURE.md sections 4, 15.2 and 15.4)."""
import ipaddress
import re

import pytest

SERVICES = ("app", "mcp-traces", "mcp-telemetry")   # the component's own images
SEARXNG = "searxng"                                  # a third-party image, behind the profile "search"
ALL = SERVICES + (SEARXNG,)
SEARXNG_PORT = 3520

HARDENING = {
    "restart": "unless-stopped",
    "network_mode": "host",
    "read_only": True,
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "logging": {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}},
}

# service -> (uid, loopback port, image, module, mem_limit, cpus, pids_limit)
EXPECTED = {
    "app": ("10004", 3500, "walter-harness:local", "web_harness.main", "512m", 2, 128),
    "mcp-traces": ("10005", 3510, "walter-harness-mcp:local", "spark_mcp.traces", "256m", 1, 64),
    "mcp-telemetry": ("10005", 3511, "walter-harness-mcp:local", "spark_mcp.telemetry", "256m", 1, 64),
}

APP_ENV = {
    "BIND", "DEV_IDENTITY", "STATE_DIR", "SECRETS_DIR", "LITELLM_URL", "LITELLM_KEY_FILE", "FALLBACK_MODEL",
    "EDGE_AUTH_FILE", "MODEL_INDEX_FILE", "ADMIN_GROUP", "ADMIN_USERS", "MCP_TRACES_URL",
    "MCP_TRACES_TOKEN_FILE", "MCP_TELEMETRY_URL", "MCP_TELEMETRY_TOKEN_FILE", "EXTERNAL_MCP",
    "EGRESS_PRIVATE_ALLOW", "SEARXNG_URL", "METRICS_TOKEN_FILE", "LOG_SOURCE_DIR",
}
MCP_ENV = {
    "mcp-traces": {"BIND", "CONSOLE_URL", "HARNESS_KEY_ALIAS", "TOKEN_FILE"},
    "mcp-telemetry": {"BIND", "TELEMETRY_URL", "PROM_URL", "TOKEN_FILE"},
}

INTERPOLATION = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")
# shapes a pasted credential would have
SECRET_SHAPES = [
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),                       # openssl rand -hex
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),                     # gateway and provider keys
    re.compile(r"\b[A-Za-z0-9+/_-]{40,}={0,2}(?![A-Za-z0-9])"),  # long base64 runs
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{8,}"),
]
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|AUTH|CREDENTIAL")


def _mounts(service: dict) -> list[tuple[str, str, str]]:
    out = []
    for item in service.get("volumes", []):
        parts = item.split(":")
        assert len(parts) in (2, 3), item
        out.append((parts[0], parts[1], parts[2] if len(parts) == 3 else "rw"))
    return out


def test_packaging_compose_is_the_staging_project_with_exactly_its_services(compose):
    assert compose["name"] == "harness-staging"
    assert set(compose["services"]) == set(ALL)
    assert set(compose) == {"name", "x-hardening", "services", "volumes"}


def test_packaging_compose_hardening_anchor_has_every_property(compose):
    assert compose["x-hardening"] == HARDENING


def test_packaging_compose_every_service_merges_the_anchor_and_overrides_none_of_it(compose, compose_text):
    assert compose_text.count("x-hardening: &hardening") == 1
    assert compose_text.count("<<: *hardening") == len(ALL)
    for name in ALL:
        block = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\n)+)", compose_text, re.M).group(1)
        assert "    <<: *hardening\n" in block, name
        for key in HARDENING:
            assert not re.search(rf"^    {key}:", block, re.M), f"{name} overrides {key}"
            assert compose["services"][name][key] == HARDENING[key], (name, key)


@pytest.mark.parametrize("name", SERVICES)
def test_packaging_compose_service_identity_limits_and_entry_point(compose, name):
    uid, port, image, module, mem, cpus, pids = EXPECTED[name]
    service = compose["services"][name]
    assert service["user"] == f"{uid}:{uid}"
    assert service["image"] == image
    assert service["command"] == ["python", "-m", module]
    assert service["mem_limit"] == mem and service["cpus"] == cpus and service["pids_limit"] == pids
    assert service["tmpfs"] == ["/tmp:size=16m,mode=1777"]
    assert service["environment"]["BIND"] == f"127.0.0.1:{port}"
    health = service["healthcheck"]
    assert health["test"][:3] == ["CMD", "python", "-c"]
    assert f"http://127.0.0.1:{port}/healthz" in health["test"][3]
    assert {"interval", "timeout", "retries", "start_period"} <= set(health)


def test_packaging_compose_builds_from_the_two_contexts_of_the_component(compose, harness_dir):
    # one build per image tag: mcp-traces shares mcp-telemetry's image, and two parallel builds of one tag fail
    contexts = {name: compose["services"][name]["build"]["context"] for name in SERVICES if "build" in compose["services"][name]}
    assert contexts == {"app": "../web", "mcp-telemetry": "../mcp"}
    assert compose["services"]["mcp-traces"]["image"] == compose["services"]["mcp-telemetry"]["image"]
    for context in set(contexts.values()):
        directory = (harness_dir / "staging" / context).resolve()
        assert (directory / "Dockerfile").is_file() and (directory / "requirements.txt").is_file()


def test_packaging_compose_binds_loopback_only_and_publishes_nothing(compose, compose_text):
    for name in SERVICES:
        service = compose["services"][name]
        host, _, port = service["environment"]["BIND"].rpartition(":")
        assert ipaddress.ip_address(host).is_loopback and port.isdigit(), name
        assert "ports" not in service and "expose" not in service, name
        assert "networks" not in service, name
    assert not {"ports", "expose", "networks"} & set(compose["services"][SEARXNG])
    assert "0.0.0.0" not in compose_text
    assert not re.search(r"^\s*ports:", compose_text, re.M)
    # the only addresses written into the file are loopback; the backend address comes from .env
    for address in re.findall(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b", compose_text):
        assert ipaddress.ip_address(address).is_loopback, address


def test_packaging_compose_no_root_no_privilege_nothing_of_dockers(compose, compose_text):
    forbidden = {"privileged", "cap_add", "pid", "ipc", "userns_mode", "devices", "volumes_from", "group_add",
                 "sysctls", "extra_hosts"}
    for name in ALL:
        service = compose["services"][name]
        uid, gid = service["user"].split(":")
        if name == SEARXNG:     # the image's own unprivileged user
            assert (uid, gid) == ("977", "977")
        else:
            assert int(uid) >= 10000 and int(gid) >= 10000, name
        assert not forbidden & set(service), name
        for source, target, _mode in _mounts(service):
            assert "docker" not in source and "docker" not in target, (name, source)
            assert not source.startswith("/"), f"{name}: staging mounts nothing by absolute path ({source})"
    assert "docker.sock" not in compose_text and "/var/lib/docker" not in compose_text
    assert {compose["services"][n]["user"] for n in SERVICES} == {"10004:10004", "10005:10005"}


def test_packaging_compose_app_mounts(compose, harness_dir):
    mounts = {target: (source, mode) for source, target, mode in _mounts(compose["services"]["app"])}
    assert mounts == {
        "/state": ("./state", "rw"),
        "/secrets": ("harness-secrets", "rw"),                    # the named volume, outside the backups
        "/config/model-index.toml": ("../model-index.toml", "ro"),
        "/config/log-source": ("./log-source", "ro"),
        "/run/secrets": ("./secrets/app", "ro"),                  # the directory, not a file
    }
    assert compose["volumes"] == {"harness-secrets": {}}
    assert (harness_dir / "staging" / "../model-index.toml").resolve() == harness_dir / "model-index.toml"


@pytest.mark.parametrize("name", ["mcp-traces", "mcp-telemetry"])
def test_packaging_compose_mcp_servers_mount_only_their_secrets_read_only(compose, name):
    assert _mounts(compose["services"][name]) == [("./secrets/mcp", "/run/secrets", "ro")]


def test_packaging_compose_app_environment_is_the_set_of_15_2_in_development_mode(compose):
    env = compose["services"]["app"]["environment"]
    assert set(env) == APP_ENV
    assert env["DEV_IDENTITY"] == "staging:admin"
    assert env["STATE_DIR"] == "/state" and env["SECRETS_DIR"] == "/secrets"
    assert env["LITELLM_URL"].startswith("http://${BACKEND_WG_IP") and env["LITELLM_URL"].endswith(":4000/v1")
    assert env["LITELLM_KEY_FILE"] == "/run/secrets/litellm-key"
    assert env["EDGE_AUTH_FILE"] == "/run/secrets/edge-auth"
    assert env["MODEL_INDEX_FILE"] == "/config/model-index.toml"
    assert env["MCP_TRACES_TOKEN_FILE"] == "/run/secrets/mcp-traces.token"
    assert env["MCP_TELEMETRY_URL"] == "http://127.0.0.1:3511/mcp"
    assert env["MCP_TELEMETRY_TOKEN_FILE"] == "/run/secrets/mcp-telemetry.token"
    assert env["EXTERNAL_MCP"] == "${HARNESS_EXTERNAL_MCP:-}"
    # the engine is the real one: the replay engine is for tests and UI work
    assert "HARNESS_ENGINE" not in env and "DEV_DELAY_S" not in env


def test_packaging_compose_mcp_environment(compose):
    for name, names in MCP_ENV.items():
        assert set(compose["services"][name]["environment"]) == names, name
    traces = compose["services"]["mcp-traces"]["environment"]
    assert traces["CONSOLE_URL"].startswith("http://${BACKEND_WG_IP") and traces["CONSOLE_URL"].endswith(":3400")
    assert traces["TOKEN_FILE"] == "/run/secrets/mcp-traces.token"
    # required, with no default: with a lent key the production alias would exclude nothing (15.4)
    assert traces["HARNESS_KEY_ALIAS"].startswith("${HARNESS_KEY_ALIAS:?")
    assert "web-harness" not in traces["HARNESS_KEY_ALIAS"]
    telemetry = compose["services"]["mcp-telemetry"]["environment"]
    assert telemetry["TELEMETRY_URL"].startswith("http://${BACKEND_WG_IP")
    assert telemetry["TELEMETRY_URL"].endswith(":3200")
    assert telemetry["PROM_URL"] == "http://127.0.0.1:9090"
    assert telemetry["TOKEN_FILE"] == "/run/secrets/mcp-telemetry.token"


def test_packaging_compose_traces_server_is_optional_and_the_app_learns_of_it_from_env(compose, env_example):
    assert compose["services"]["mcp-traces"]["profiles"] == ["traces"]
    assert "profiles" not in compose["services"]["app"]
    assert "profiles" not in compose["services"]["mcp-telemetry"]
    assert compose["services"]["app"]["environment"]["MCP_TRACES_URL"] == "${MCP_TRACES_URL:-}"
    assert env_example["COMPOSE_PROFILES"] == "" and env_example["MCP_TRACES_URL"] == ""


# ---- the SearXNG instance (ARCHITECTURE.md 11.5, 15.2) -------------------------------------------------
def test_packaging_compose_searxng_is_optional_and_the_app_learns_of_it_from_env(compose, env_example, env_example_text):
    assert compose["services"][SEARXNG]["profiles"] == ["search"]
    assert compose["services"]["app"]["environment"]["SEARXNG_URL"] == "${SEARXNG_URL:-}"
    # off unless .env says otherwise; the comment names the address the service listens on
    assert env_example["SEARXNG_URL"] == "" and env_example["SEARXNG_IMAGE"] == ""
    assert f"#   SEARXNG_URL=http://127.0.0.1:{SEARXNG_PORT}\n" in env_example_text
    assert "traces,search" in env_example_text
    # nothing puts the instance on the allow-list of user-supplied URLs
    assert compose["services"]["app"]["environment"]["EGRESS_PRIVATE_ALLOW"] == "${EGRESS_PRIVATE_ALLOW:-}"
    assert env_example["EGRESS_PRIVATE_ALLOW"] == ""


def test_packaging_compose_searxng_image_is_a_dated_tag_that_env_can_replace_and_is_marked_unverified(compose, compose_text):
    image = compose["services"][SEARXNG]["image"]
    m = re.fullmatch(r"\$\{SEARXNG_IMAGE:-(searxng/searxng:([0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}-[0-9a-f]{7,12}))\}", image)
    assert m, image
    assert "latest" not in image and "build" not in compose["services"][SEARXNG]
    block = compose_text.split("  searxng:\n", 1)[0].rsplit("\n\n", 1)[1]
    assert "not pinned by digest" in block and "SEARXNG_IMAGE" in block


def test_packaging_compose_searxng_listens_on_loopback_and_is_limited(compose):
    service = compose["services"][SEARXNG]
    env = service["environment"]
    assert set(env) == {"GRANIAN_HOST", "GRANIAN_PORT", "BIND_ADDRESS", "FORCE_OWNERSHIP"}
    assert env["GRANIAN_HOST"] == "127.0.0.1" and env["GRANIAN_PORT"] == str(SEARXNG_PORT)
    assert env["BIND_ADDRESS"] == f"127.0.0.1:{SEARXNG_PORT}" and env["FORCE_OWNERSHIP"] == "false"
    ports = {int(s["environment"]["BIND"].rpartition(":")[2]) for n, s in compose["services"].items() if n != SEARXNG}
    assert SEARXNG_PORT not in ports
    assert service["mem_limit"] == "512m" and service["cpus"] == 1 and service["pids_limit"] == 128
    assert service["tmpfs"] == ["/tmp:size=32m,mode=1777", "/var/cache/searxng:size=32m,uid=977,gid=977,mode=0700"]
    health = service["healthcheck"]
    assert health["test"][0] == "CMD" and health["test"][-1] == f"http://127.0.0.1:{SEARXNG_PORT}/healthz"
    assert {"interval", "timeout", "retries", "start_period"} <= set(health)
    assert "command" not in service and "entrypoint" not in service


def test_packaging_compose_searxng_mounts_its_settings_read_only_and_takes_its_key_from_an_uncommitted_file(
        compose, harness_dir):
    service = compose["services"][SEARXNG]
    assert _mounts(service) == [("./searxng/settings.yml", "/etc/searxng/settings.yml", "ro")]
    assert (harness_dir / "staging" / "searxng" / "settings.yml").is_file()
    # the key: an env file below secrets/, which git ignores; optional, so the other services start without it
    assert service["env_file"] == [{"path": "./secrets/searxng/env", "required": False}]
    assert "secrets/" in (harness_dir / "staging" / ".gitignore").read_text(encoding="utf-8").split()
    assert [p.name for p in (harness_dir / "staging" / "searxng").iterdir()] == ["settings.yml"]
    assert "SEARXNG_SECRET" not in service["environment"]


def test_packaging_searxng_settings(harness_dir, yaml_subset):
    text = (harness_dir / "staging" / "searxng" / "settings.yml").read_text(encoding="utf-8")
    settings = yaml_subset(text)
    assert set(settings) == {"use_default_settings", "general", "search", "server", "outgoing", "engines"}
    # the JSON API the provider calls: without "json" here the instance answers format=json with 403
    assert "json" in settings["search"]["formats"]
    assert settings["search"]["safe_search"] == 1 and settings["search"]["autocomplete"] == ""
    server = settings["server"]
    assert server["bind_address"] == "127.0.0.1" and server["port"] == SEARXNG_PORT
    assert server["limiter"] is False and server["public_instance"] is False and server["image_proxy"] is False
    assert settings["general"]["enable_metrics"] is False and settings["general"]["debug"] is False
    # a bounded engine set, wide enough to survive engines that refuse a server address
    kept = settings["use_default_settings"]["engines"]["keep_only"]
    assert 6 <= len(kept) <= 10 and len(set(kept)) == len(kept)
    assert settings["engines"] == [{"name": name, "disabled": False} for name in kept]
    assert 0 < settings["outgoing"]["request_timeout"] <= settings["outgoing"]["max_request_timeout"] < 15


def test_packaging_searxng_settings_hold_no_key_and_nothing_shaped_like_a_secret(harness_dir, yaml_subset):
    text = (harness_dir / "staging" / "searxng" / "settings.yml").read_text(encoding="utf-8")
    settings = yaml_subset(text)
    assert "secret_key" not in settings["server"]
    assert not re.search(r"^\s*secret_key\s*:", text, re.M) and "ultrasecretkey" not in text
    for shape in SECRET_SHAPES:
        assert not shape.search(text)
    for address in re.findall(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b", text):
        assert ipaddress.ip_address(address).is_loopback, address


def test_packaging_compose_secrets_are_files_never_values(compose):
    for name in ALL:
        for key, value in compose["services"][name]["environment"].items():
            if key == "HARNESS_KEY_ALIAS":          # a key's name, not a key
                continue
            if key == "SECRETS_DIR":                # the mount point of the named volume
                assert value == "/secrets"
                continue
            if SECRET_NAME.search(key):
                assert key.endswith("_FILE"), f"{name}: {key} must name a file"
                assert value.startswith("/run/secrets/") and "$" not in value, (name, key)


def test_packaging_compose_and_env_example_hold_nothing_shaped_like_a_secret(compose_text, env_example_text):
    for label, text in (("compose.staging.yaml", compose_text), ("env.example", env_example_text)):
        for shape in SECRET_SHAPES:
            found = shape.search(text)
            assert not found, f"{label}: {found.group(0)[:12]}... looks like a secret"


def test_packaging_env_example_names_exactly_what_the_compose_file_reads(compose_text, env_example):
    read = set(INTERPOLATION.findall(compose_text))
    assert read, "the compose file is expected to interpolate from .env"
    assert set(env_example) == read | {"COMPOSE_PROFILES"}


def test_packaging_env_example_values_are_placeholders(env_example, repo_dir):
    for name, value in env_example.items():
        if SECRET_NAME.search(name):
            assert value == "", f"{name} must be empty in env.example"
    assert env_example["HARNESS_KEY_ALIAS"] == ""
    # the address is the documentation value of site.env.example, not a real one
    site = (repo_dir / "site.env.example").read_text(encoding="utf-8")
    documented = re.search(r"^BACKEND_WG_IP=(\S+)", site, re.M).group(1)
    assert env_example["BACKEND_WG_IP"] == documented
    for value in env_example.values():
        assert "://" not in value, "no URL is preset in env.example"


def test_packaging_staging_run_files_are_ignored_by_git(harness_dir):
    ignored = (harness_dir / "staging" / ".gitignore").read_text(encoding="utf-8").split()
    assert {".env", "state/", "secrets/"} <= set(ignored)
