"""config.load: the environment of section 15.2, and the reasons the app refuses to start."""

import pytest

from web_harness import config as config_module
from web_harness.main import builtin_servers


def env(tmp_path, **extra) -> dict:
    edge = tmp_path / "edge-auth"
    if not edge.exists():
        edge.write_text("e" * 32 + "\n", encoding="utf-8")
    base = {"BIND": "127.0.0.1:3500", "STATE_DIR": str(tmp_path / "state"), "EDGE_AUTH_FILE": str(edge),
            "HARNESS_ENGINE": "dev"}  # fmt: skip
    base.update(extra)
    return base


def test_load_reads_every_variable(tmp_path):
    cfg = config_module.load(env(
        tmp_path, HARNESS_ENGINE="native", LITELLM_URL="http://gateway.example.com:4000/v1/",
        LITELLM_KEY_FILE=str(tmp_path / "key"), FALLBACK_MODEL="coder", SECRETS_DIR=str(tmp_path / "secrets"),
        MODEL_INDEX_FILE=str(tmp_path / "index.toml"), ADMIN_GROUP="harness-admins", ADMIN_USERS="alice, bob",
        MCP_TRACES_URL="http://127.0.0.1:3510/mcp", MCP_TRACES_TOKEN_FILE=str(tmp_path / "t.token"),
        MCP_TELEMETRY_URL="http://127.0.0.1:3511/mcp", MCP_TELEMETRY_TOKEN_FILE=str(tmp_path / "m.token"),
        EXTERNAL_MCP="notes=https://notes.example.com/mcp wiki=https://wiki.example.com/mcp",
        EXTERNAL_TOKEN_DIR=str(tmp_path), EGRESS_PRIVATE_ALLOW="127.0.0.1:47401 127.0.0.1:47402",
    ))  # fmt: skip
    assert cfg.bind == "127.0.0.1:3500" and cfg.engine == "native"
    assert cfg.litellm_url == "http://gateway.example.com:4000/v1"
    assert cfg.admin_group == "harness-admins" and cfg.admin_users == frozenset({"alice", "bob"})
    assert cfg.external_mcp == {"notes": "https://notes.example.com/mcp", "wiki": "https://wiki.example.com/mcp"}
    assert cfg.egress_private_allow == frozenset({"127.0.0.1:47401", "127.0.0.1:47402"})
    assert cfg.dev_identity is None and cfg.dev_delay_s == 0.05
    assert cfg.mcp_traces_token_file == tmp_path / "t.token"


def test_defaults_are_the_production_paths(tmp_path):
    cfg = config_module.load(env(tmp_path))
    assert str(cfg.secrets_dir) == "/secrets" and str(cfg.external_token_dir) == "/run/secrets"
    assert str(cfg.model_index_file) == "/config/model-index.toml" and cfg.fallback_model == "coder"
    assert cfg.mcp_traces_url is None and cfg.external_mcp == {} and cfg.admin_users == frozenset()


def test_refuses_without_the_edge_secret_file(tmp_path):
    with pytest.raises(SystemExit) as exc:
        config_module.load(env(tmp_path, EDGE_AUTH_FILE=str(tmp_path / "missing")))
    assert "EDGE_AUTH_FILE" in str(exc.value)


def test_refuses_a_short_edge_secret_and_does_not_print_it(tmp_path):
    short = tmp_path / "short"
    short.write_text("s3cr3t-value-too-short\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        config_module.load(env(tmp_path, EDGE_AUTH_FILE=str(short)))
    assert "EDGE_AUTH_FILE" in str(exc.value) and "s3cr3t" not in str(exc.value)


def test_refuses_an_edge_secret_that_cannot_be_a_cookie(tmp_path):
    odd = tmp_path / "odd"
    odd.write_text("a" * 20 + "; " + "b" * 20, encoding="utf-8")
    with pytest.raises(SystemExit):
        config_module.load(env(tmp_path, EDGE_AUTH_FILE=str(odd)))


@pytest.mark.parametrize("bind", ["0.0.0.0:3500", "192.0.2.10:3500", "harness.example.com:3500", "[::]:3500"])
def test_dev_identity_refuses_a_bind_that_is_not_loopback(tmp_path, bind):
    with pytest.raises(SystemExit) as exc:
        config_module.load(env(tmp_path, BIND=bind, DEV_IDENTITY="demo:admin"))
    assert "DEV_IDENTITY" in str(exc.value)


@pytest.mark.parametrize("bind", ["127.0.0.1:3500", "127.0.0.9:47500", "[::1]:3500", "localhost:3500"])
def test_dev_identity_accepts_loopback(tmp_path, bind):
    cfg = config_module.load(env(tmp_path, BIND=bind, DEV_IDENTITY="demo:admin"))
    assert config_module.dev_identity(cfg) == ("demo", True)
    assert config_module.dev_identity(config_module.load(env(tmp_path, DEV_IDENTITY="demo"))) == ("demo", False)


@pytest.mark.parametrize("extra, names", [
    ({"DEV_IDENTITY": "not a name"}, "DEV_IDENTITY"),
    ({"DEV_IDENTITY": "demo:root"}, "DEV_IDENTITY"),
    ({"HARNESS_ENGINE": "hermes"}, "HARNESS_ENGINE"),
    ({"HARNESS_ENGINE": "native"}, "LITELLM_URL"),
    ({"BIND": "3500"}, "BIND"),
    ({"DEV_DELAY_S": "soon"}, "DEV_DELAY_S"),
    ({"EXTERNAL_MCP": "https://notes.example.com/mcp"}, "EXTERNAL_MCP"),
    ({"EXTERNAL_MCP": "Bad_Slug=https://notes.example.com/mcp"}, "EXTERNAL_MCP"),
    ({"ADMIN_USERS": "alice b/ob"}, "ADMIN_USERS"),
])  # fmt: skip
def test_load_names_the_variable_that_is_wrong(tmp_path, extra, names):
    with pytest.raises(SystemExit) as exc:
        config_module.load(env(tmp_path, **extra))
    assert names in str(exc.value)


def test_create_app_checks_a_config_built_by_hand(tmp_path, harness):
    import dataclasses

    from web_harness.main import create_app

    cfg = config_module.load(env(tmp_path))
    with pytest.raises(SystemExit):
        create_app(dataclasses.replace(cfg, bind="0.0.0.0:3500", dev_identity="demo:admin"))
    with pytest.raises(SystemExit):
        create_app(dataclasses.replace(cfg, edge_auth_file=tmp_path / "gone"))


def test_builtin_servers_follow_the_config(tmp_path):
    (tmp_path / "m.token").write_text("telemetry-token\n", encoding="utf-8")
    (tmp_path / "mcp-ext-notes.token").write_text("", encoding="utf-8")
    cfg = config_module.load(env(
        tmp_path, MCP_TELEMETRY_URL="http://127.0.0.1:3511/mcp", MCP_TELEMETRY_TOKEN_FILE=str(tmp_path / "m.token"),
        EXTERNAL_MCP="notes=https://notes.example.com/mcp", EXTERNAL_TOKEN_DIR=str(tmp_path),
    ))  # fmt: skip
    servers = builtin_servers(cfg)
    assert [s["slug"] for s in servers] == ["telemetry", "ext-notes"]  # no traces URL: not listed
    assert servers[0] == {"slug": "telemetry", "name": "Telemetry", "url": "http://127.0.0.1:3511/mcp",
                          "token": "telemetry-token", "kind": "builtin"}  # fmt: skip
    assert servers[1]["kind"] == "external" and servers[1]["token"] == ""  # empty token file: unconfigured


def test_searxng_url_names_the_deployments_own_instance(tmp_path):
    assert config_module.load(env(tmp_path)).searxng_url is None
    assert config_module.load(env(tmp_path, SEARXNG_URL="")).searxng_url is None
    assert config_module.load(env(tmp_path, SEARXNG_URL=" http://127.0.0.1:3520/ ")).searxng_url == "http://127.0.0.1:3520"
    assert config_module.searxng_hostport("http://127.0.0.1:3520") == "127.0.0.1:3520"
    assert config_module.searxng_hostport("https://search.example.com") == "search.example.com:443"


@pytest.mark.parametrize("url", [
    "127.0.0.1:3520", "ftp://127.0.0.1:3520", "http://", "http://user:pw@127.0.0.1:3520", "http://[::1]:3520",
    "http://127.0.0.1:3520/search?format=json", "http://127.0.0.1:3520/#x", "http://127.0.0.1:port",
    "http://127.0.0.1:0", "http://127.0.0.1:3520/a b",
])
def test_refuses_a_searxng_url_that_is_not_a_plain_base_url(tmp_path, url):
    with pytest.raises(SystemExit) as exc:
        config_module.load(env(tmp_path, SEARXNG_URL=url))
    assert "SEARXNG_URL" in str(exc.value) and "pw" not in str(exc.value)
