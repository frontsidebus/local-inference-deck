"""The YAML subset reader of conftest.py: the compose tests are only as good as this parser."""
import importlib
import importlib.util

import pytest

SAMPLE = """\
# a comment
name: demo   # trailing comment

x-base: &base
  restart: unless-stopped
  read_only: true
  cap_drop: [ALL]
  security_opt: ["no-new-privileges:true"]
  logging:
    driver: json-file
    options: { max-size: "10m", max-file: "3" }

services:
  one:
    <<: *base
    user: "10004:10004"
    cpus: 2
    ratio: 1.5
    read_only: false
    environment:
      BIND: 127.0.0.1:3500
      URL: "http://${HOST:?set HOST in .env}:4000/v1"
      EMPTY: "${X:-}"
      HASH: "a # b"
    volumes:
      - ./state:/state
      - named:/secrets
    test:
      - CMD
      - -c
      - "import sys; sys.exit(0 if 'a: b' else 1)"
volumes:
  named: {}
"""


def test_packaging_subset_reads_the_constructs_the_compose_file_uses(yaml_subset):
    doc = yaml_subset(SAMPLE)
    assert doc["name"] == "demo"
    one = doc["services"]["one"]
    assert one["restart"] == "unless-stopped"                     # merged from the anchor
    assert one["read_only"] is False                              # an own key wins over the merge
    assert one["cap_drop"] == ["ALL"]
    assert one["security_opt"] == ["no-new-privileges:true"]
    assert one["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
    assert one["user"] == "10004:10004" and one["cpus"] == 2 and one["ratio"] == 1.5
    assert one["environment"] == {
        "BIND": "127.0.0.1:3500", "URL": "http://${HOST:?set HOST in .env}:4000/v1", "EMPTY": "${X:-}",
        "HASH": "a # b"}
    assert one["volumes"] == ["./state:/state", "named:/secrets"]
    assert one["test"] == ["CMD", "-c", "import sys; sys.exit(0 if 'a: b' else 1)"]
    assert doc["volumes"] == {"named": {}}


@pytest.mark.parametrize("text", [
    "a:\n\tb: 1\n",                      # tab indentation
    "a: 1\na: 2\n",                      # duplicate key
    "a: *nowhere\n",                     # unknown alias
    "a: |\n  block\n",                   # block scalar
    'a: "unclosed\n',                    # unclosed quote
    "a:\n  - b\n    - c\n",              # nested block in a sequence
    "a: 1\n   b: 2\n",                   # stray indentation
    "just a line\n",                     # not a mapping entry
])
def test_packaging_subset_refuses_what_it_does_not_understand(yaml_subset, yaml_subset_error, text):
    with pytest.raises(yaml_subset_error):
        yaml_subset(text)


def test_packaging_subset_agrees_with_a_real_yaml_parser_when_one_is_installed(yaml_subset, compose_text):
    """PyYAML is not a dependency. Where it happens to be installed it must read the same document."""
    if importlib.util.find_spec("yaml") is None:
        assert yaml_subset(compose_text)["services"]
        return
    yaml = importlib.import_module("yaml")
    assert yaml_subset(SAMPLE) == yaml.safe_load(SAMPLE)
    assert yaml_subset(compose_text) == yaml.safe_load(compose_text)
