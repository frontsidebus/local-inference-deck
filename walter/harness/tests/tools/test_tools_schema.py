import hashlib
import re

from web_harness.tools import schema


def test_exposed_name_is_slug_tool_reduced_to_the_allowed_characters():
    assert schema.exposed_name("docs", "search") == "docs__search"
    assert schema.exposed_name("docs", "repo.search/v2 beta") == "docs__repo_search_v2_beta"
    assert schema.exposed_name("docs", "s\u00f6k") == "docs__s_k"


def test_a_long_name_is_cut_and_ends_with_six_hex_of_its_hash():
    tool = "t" * 100
    name = schema.exposed_name("docs", tool)
    digest = hashlib.sha256(f"docs__{tool}".encode()).hexdigest()[:6]
    assert len(name) == 64 and name == "docs__" + "t" * 51 + "_" + digest
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert schema.exposed_name("docs", "t" * 101) != name  # the hash is of the full name


def test_colliding_names_stay_unique_and_the_first_keeps_the_plain_name():
    names = schema.exposed_names("docs", ["a.b", "a_b", "a b", "other"])
    assert names["a.b"] == "docs__a_b" and names["other"] == "docs__other"
    assert len(set(names.values())) == 4
    for tool in ("a_b", "a b"):
        digest = hashlib.sha256(f"docs__{tool}".encode()).hexdigest()[:6]
        assert names[tool] == f"docs__a_b_{digest}"
    long_a, long_b = "x" * 70 + "a", "x" * 70 + "b"
    names = schema.exposed_names("docs", [long_a, long_b])
    assert names[long_a] != names[long_b] and all(len(n) == 64 for n in names.values())


def test_reserved_names_cannot_be_produced_by_a_server():
    for tool in schema.RESERVED_TOOL_NAMES:
        assert schema.exposed_name("x", tool) != tool


def test_clean_text_cuts_and_removes_control_and_bidi_characters():
    # v2: the filter is contracts.strip_invisible, which removes such a character instead of writing a space
    assert schema.clean_text("a\x00b\x1b[31mc\u202ed\ne\tf", 100) == "ab[31mcd\ne\tf"
    assert schema.clean_text("x" * 2000, 1024) == "x" * 1024
    assert schema.clean_text(None, 10) == "" and schema.clean_text({"a": 1}, 10) == ""


def test_definition_hash_is_over_canonical_json():
    a = schema.definition_hash("t", "d", {"type": "object", "properties": {"a": {}, "b": {}}})
    b = schema.definition_hash("t", "d", {"properties": {"b": {}, "a": {}}, "type": "object"})
    assert a == b and re.fullmatch(r"[0-9a-f]{64}", a)
    assert schema.definition_hash("t", "d2", {"type": "object"}) != schema.definition_hash("t", "d", {"type": "object"})
    assert schema.definition_hash("t", "d", {"type": "object", "x": 1}) != schema.definition_hash("t", "d", {"type": "object"})


def test_only_the_portable_keywords_survive():
    reduced = schema.reduce_schema({
        "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "title": "T",
        "additionalProperties": False, "required": ["q", "ghost"],
        "properties": {
            "q": {"type": "string", "minLength": 1, "maxLength": 9, "pattern": "^a", "format": "uri", "default": "a",
                  "description": "the query"},
            "n": {"type": "integer", "minimum": 1, "maximum": 5, "exclusiveMinimum": 0, "multipleOf": 2},
            "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 1, "maxItems": 3,
                     "uniqueItems": True},
            "flag": {"type": ["null", "boolean"]},
            "nothing": {"type": ["null"]},
            "tuple": {"type": "array", "items": [{"type": "integer"}, {"type": "string"}]},
        }})
    assert reduced == {
        "type": "object", "required": ["q"],
        "properties": {
            "q": {"type": "string", "minLength": 1, "maxLength": 9, "description": "the query"},
            "n": {"type": "integer", "minimum": 1, "maximum": 5},
            "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}, "minItems": 1, "maxItems": 3},
            "flag": {"type": "boolean"},
            "nothing": {},
            "tuple": {"type": "array", "items": {"type": "integer"}},
        }}


def test_the_root_is_always_an_object():
    empty = {"type": "object", "properties": {}}
    assert schema.reduce_schema(None) == empty
    assert schema.reduce_schema("x") == empty
    assert schema.reduce_schema({"type": "string"}) == empty
    assert schema.reduce_schema({"type": "object"}) == empty
    assert schema.reduce_schema({"properties": {"a": {"type": "string"}}}) == empty


def test_refs_are_inlined():
    reduced = schema.reduce_schema({
        "type": "object",
        "properties": {"when": {"$ref": "#/$defs/range", "description": "the period"},
                       "old": {"$ref": "#/definitions/n"}, "far": {"$ref": "https://example.com/schema.json"},
                       "lost": {"$ref": "#/$defs/none"}},
        "$defs": {"range": {"type": "object", "properties": {"from": {"$ref": "#/$defs/ts"}}, "required": ["from"]},
                  "ts": {"type": "integer", "minimum": 0}},
        "definitions": {"n": {"type": "number"}}})
    assert reduced["properties"] == {
        "when": {"type": "object", "properties": {"from": {"type": "integer", "minimum": 0}}, "required": ["from"],
                 "description": "the period"},
        "old": {"type": "number"}, "far": {}, "lost": {}}


def test_a_recursive_ref_ends_as_an_empty_schema_at_depth_eight():
    reduced = schema.reduce_schema({
        "type": "object", "properties": {"tree": {"$ref": "#/$defs/node"}, "loop": {"$ref": "#/$defs/a"}},
        "$defs": {"node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/node"}}},
                  "a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}}})
    assert reduced["properties"]["loop"] == {}
    node, depth = reduced["properties"]["tree"], 0
    while node:
        assert node["type"] == "object"
        node, depth = node["properties"]["child"], depth + 1
    assert depth == schema.REF_DEPTH_MAX


def test_combiners_become_their_first_branch_with_a_note():
    reduced = schema.reduce_schema({
        "type": "object",
        "properties": {
            "id": {"description": "An id.", "oneOf": [{"type": "string", "maxLength": 8}, {"type": "integer"}]},
            "v": {"anyOf": [{"$ref": "#/$defs/s"}, {"type": "null"}]},
            "all": {"allOf": [{"type": "object", "properties": {"a": {"type": "string"}}}]},
        },
        "$defs": {"s": {"type": "string"}}})
    props = reduced["properties"]
    assert props["id"]["type"] == "string" and props["id"]["maxLength"] == 8
    assert props["id"]["description"].startswith("An id. (schema simplified: the first of 2 oneOf")
    assert props["v"]["type"] == "string" and "anyOf" in props["v"]["description"]
    assert props["all"] == {"type": "object", "properties": {"a": {"type": "string"}}}
    assert not any(k in str(reduced) for k in ("'oneOf'", "'anyOf'", "'allOf'", "$ref", "$defs"))


def test_hostile_shapes_do_not_break_the_reduction():
    deep = {"type": "object", "properties": {}}
    node = deep
    for _ in range(200):
        node["properties"]["x"] = {"type": "object", "properties": {}}
        node = node["properties"]["x"]
    assert schema.reduce_schema(deep)["type"] == "object"
    odd = schema.reduce_schema({"type": "object", "required": "q", "enum": [], "minimum": "1", "maxLength": -1,
                                "properties": {"a": 5, "b": [1], "c": {"type": 7, "items": "x", "enum": [{"o": 1}, "k"]},
                                               "d": {"description": "x" * 5000 + "\x00"}}})
    assert odd == {"type": "object", "properties": {"a": {}, "b": {}, "c": {"enum": ["k"]},
                                                    "d": {"description": "x" * 1024}}}
