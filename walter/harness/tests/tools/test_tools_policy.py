import pytest

from web_harness import contracts
from web_harness.tools import builtin, policy

DEFAULT = {"private_tools": "admins", "private_to_frontier": False, "hostile_to_frontier": False}
KNOWN = "https://known.example.com/page"
LONG = "https://new.example.com/?q=" + "d" * 201


def spec(name="t", kind="builtin", cls="internal", policy_="auto", open_world=None):
    return {"name": name, "description": "", "parameters": {"type": "object", "properties": {}},
            "server": None if kind == "harness" else "srv", "kind": kind, "data_class": cls,
            "open_world": builtin.open_world(kind) if open_world is None else open_world, "policy": policy_}


INTERNAL = spec()
PRIVATE = spec(cls="private")
HOSTILE = spec(kind="external", cls="hostile")
ONBOARDED = spec(kind="onboarded", cls="external", policy_="ask")
ONBOARDED_AUTO = spec(kind="onboarded", cls="external", policy_="auto")
SEARCH = builtin.web_search_spec()
FETCH = builtin.web_fetch_spec()


def ctx(**over):
    base = {"user_id": "alice", "is_admin": False, "interactive": True, "frontier_bound": False, "taint": [],
            "known_urls": [KNOWN], "role": "root", "selectors": None, "options": {"web": True, "servers": []}}
    base.update(over)
    return base


# (case, ctx overrides, spec, arguments, privacy overrides) -> (action, reason, rule)
TABLE = [
    # rule 1: offered
    ("1 not in the list", {}, None, {}, {}, ("deny", "not_offered", "not_offered")),
    ("1 before everything else", {"is_admin": False, "frontier_bound": True, "interactive": False,
                                  "taint": ["private"]}, None, {}, {}, ("deny", "not_offered", "not_offered")),
    # rule 2: admins only
    ("2 private, not an admin", {}, PRIVATE, {}, {}, ("deny", "admin_only", "admin_only")),
    ("2 private, an admin", {"is_admin": True}, PRIVATE, {}, {}, ("run", "", "none")),
    ("2 private_tools = everyone", {}, PRIVATE, {}, {"private_tools": "everyone"}, ("run", "", "none")),
    ("2 an unknown setting value fails closed", {}, PRIVATE, {}, {"private_tools": None},
     ("deny", "admin_only", "admin_only")),
    ("2 before 3", {"frontier_bound": True}, PRIVATE, {}, {}, ("deny", "admin_only", "admin_only")),
    ("2 internal is for everyone", {}, INTERNAL, {}, {}, ("run", "", "none")),
    # rule 2b: a model that follows planted instructions reads nothing from outside
    ("2b external", {"trusted_input_only": True}, SEARCH, {"query": "x"}, {}, ("deny", "trusted_input_only", "trusted_input")),
    ("2b hostile, no setting opens it", {"trusted_input_only": True}, HOSTILE, {}, {"hostile_to_frontier": True},
     ("deny", "trusted_input_only", "trusted_input")),
    ("2b private, an admin", {"trusted_input_only": True, "is_admin": True}, PRIVATE, {}, {},
     ("deny", "trusted_input_only", "trusted_input")),
    ("2b internal", {"trusted_input_only": True}, INTERNAL, {}, {}, ("run", "", "none")),
    ("2b after 2", {"trusted_input_only": True}, PRIVATE, {}, {}, ("deny", "admin_only", "admin_only")),
    # rule 3: frontier guard
    ("3 private to a frontier run", {"is_admin": True, "frontier_bound": True}, PRIVATE, {}, {},
     ("deny", "frontier_private", "frontier")),
    ("3 private_to_frontier", {"is_admin": True, "frontier_bound": True}, PRIVATE, {},
     {"private_to_frontier": True}, ("run", "", "none")),
    ("3 hostile to a frontier run", {"frontier_bound": True}, HOSTILE, {}, {},
     ("deny", "frontier_hostile", "frontier")),
    ("3 hostile_to_frontier", {"frontier_bound": True}, HOSTILE, {}, {"hostile_to_frontier": True},
     ("run", "", "none")),
    ("3 the wrong switch does not open it", {"frontier_bound": True}, HOSTILE, {}, {"private_to_frontier": True},
     ("deny", "frontier_hostile", "frontier")),
    ("3 hostile on a local run", {}, HOSTILE, {}, {}, ("run", "", "none")),
    ("3 internal and external go to a frontier run", {"frontier_bound": True}, SEARCH, {"query": "x"}, {},
     ("run", "", "none")),
    # rule 4: onboarded isolation
    ("4 onboarded after private", {"taint": ["private"]}, ONBOARDED, {}, {}, ("deny", "tainted", "tainted")),
    ("4 onboarded after hostile", {"taint": ["external", "hostile"]}, ONBOARDED_AUTO, {}, {},
     ("deny", "tainted", "tainted")),
    ("4 before 5 and 7", {"taint": ["hostile"], "interactive": False}, ONBOARDED, {}, {},
     ("deny", "tainted", "tainted")),
    ("4 onboarded after external only", {"taint": ["external", "internal"]}, ONBOARDED_AUTO, {}, {},
     ("run", "", "none")),
    # rule 5: exfiltration guard
    ("5 search after private", {"taint": ["private"], "is_admin": True}, SEARCH, {"query": "x"}, {},
     ("ask", policy.ASK_EXFILTRATION, "exfiltration")),
    ("5 fetch of a known URL after hostile", {"taint": ["hostile"]}, FETCH, {"url": KNOWN}, {},
     ("ask", policy.ASK_EXFILTRATION, "exfiltration")),
    ("5 before 6: an over-long query is asked about, not denied", {"taint": ["private"]}, FETCH, {"url": LONG}, {},
     ("ask", policy.ASK_EXFILTRATION, "exfiltration")),
    ("5 a tool that is not open-world", {"taint": ["private", "hostile"]}, INTERNAL, {}, {}, ("run", "", "none")),
    ("5 then 9", {"taint": ["private"], "interactive": False}, SEARCH, {"query": "x"}, {},
     ("deny", "needs_approval", "needs_approval")),
    # rule 6: egress check
    ("6 a known URL", {"taint": ["external"]}, FETCH, {"url": KNOWN}, {}, ("run", "", "none")),
    ("6 known by normal form", {"taint": ["external"]}, FETCH, {"url": "HTTPS://Known.Example.com/page#top"}, {},
     ("run", "", "none")),
    ("6 an unknown URL, clean run", {}, FETCH, {"url": "https://new.example.com/a?b=c"}, {}, ("run", "", "none")),
    ("6 an unknown URL after third-party content", {"taint": ["external"]}, FETCH,
     {"url": "https://new.example.com/a"}, {}, ("ask", policy.ASK_EGRESS, "egress")),
    ("6 another path of a known host is unknown", {"taint": ["external"]}, FETCH,
     {"url": "https://known.example.com/other"}, {}, ("ask", policy.ASK_EGRESS, "egress")),
    ("6 an over-long query on an unknown URL", {}, FETCH, {"url": LONG}, {},
     ("deny", "url_query_too_long", "egress")),
    ("6 the query limit comes before the question", {"taint": ["external"]}, FETCH, {"url": LONG}, {},
     ("deny", "url_query_too_long", "egress")),
    ("6 exactly 200 characters", {}, FETCH, {"url": "https://new.example.com/?" + "d" * 200}, {},
     ("run", "", "none")),
    ("6 a long query on a known URL", {"known_urls": [LONG], "taint": ["external"]}, FETCH, {"url": LONG}, {},
     ("run", "", "none")),
    ("6 no url at all", {"taint": ["external"]}, FETCH, {}, {}, ("ask", policy.ASK_EGRESS, "egress")),
    ("6 then 9", {"taint": ["external"], "interactive": False}, FETCH, {"url": "https://new.example.com/"}, {},
     ("deny", "needs_approval", "needs_approval")),
    ("6 is about web_fetch only", {"taint": ["external"]}, SEARCH, {"query": "https://new.example.com/"}, {},
     ("run", "", "none")),
    ("6 not a server's tool of the same name", {"taint": ["external"]}, spec(name="web_fetch"),
     {"url": LONG}, {}, ("run", "", "none")),
    # rule 7: approval policy
    ("7 policy ask", {}, ONBOARDED, {}, {}, ("ask", policy.ASK_POLICY, "policy")),
    ("7 then 9", {"interactive": False}, ONBOARDED, {}, {}, ("deny", "needs_approval", "needs_approval")),
    # rule 8
    ("8 policy auto", {}, ONBOARDED_AUTO, {}, {}, ("run", "", "none")),
    ("8 a worker runs what needs no question", {"interactive": False, "role": "worker"}, INTERNAL, {}, {},
     ("run", "", "none")),
]


@pytest.mark.parametrize("case", TABLE, ids=[row[0] for row in TABLE])
def test_decide(case):
    _, over, tool, arguments, privacy, expected = case
    result = policy.decide(ctx(**over), tool, arguments, {**DEFAULT, **privacy})
    assert (result["action"], result["reason"], result["rule"]) == expected
    assert set(result) == {"action", "reason", "rule"}
    assert result["action"] in contracts.DECISIONS and result["rule"] in policy.RULES


def test_the_rule_names_are_those_of_the_interface():
    assert set(policy.RULES) == {"not_offered", "admin_only", "frontier", "tainted", "exfiltration", "egress",
                                 "policy", "needs_approval", "none", "trusted_input"}
    assert {row[5][2] for row in TABLE} == set(policy.RULES)  # the table reaches every rule


def test_decide_does_not_change_its_inputs():
    c = ctx(taint=["external"])
    before = repr(c)
    policy.decide(c, FETCH, {"url": "https://new.example.com/"}, DEFAULT)
    assert repr(c) == before


WITHHOLD = [
    ({}, PRIVATE, {}, "admin_only"),
    ({"is_admin": True}, PRIVATE, {}, None),
    ({"is_admin": True, "frontier_bound": True}, PRIVATE, {}, "frontier_private"),
    ({"frontier_bound": True}, HOSTILE, {}, "frontier_hostile"),
    ({"taint": ["private"]}, ONBOARDED, {}, "tainted"),
    ({"taint": ["hostile"], "interactive": False}, ONBOARDED, {}, "tainted"),
    # an interactive run keeps what it can be asked about
    ({}, ONBOARDED, {}, None),
    ({"taint": ["private"], "is_admin": True}, SEARCH, {}, None),
    ({"taint": ["external"]}, FETCH, {}, None),
    # a run with nobody to ask loses what rules 5 and 7 would ask about
    ({"interactive": False}, ONBOARDED, {}, "needs_approval"),
    ({"interactive": False}, ONBOARDED_AUTO, {}, None),
    ({"interactive": False, "taint": ["private"]}, SEARCH, {}, "needs_approval"),
    ({"interactive": False, "taint": ["hostile"]}, FETCH, {}, "needs_approval"),
    ({"interactive": False, "taint": ["external"]}, FETCH, {}, None),  # rule 6 depends on the arguments
    ({"interactive": False, "taint": ["private"]}, INTERNAL, {}, None),
    ({}, PRIVATE, {"private_tools": "everyone"}, None),
]


@pytest.mark.parametrize("over,tool,privacy,expected", WITHHOLD)
def test_withhold_reason(over, tool, privacy, expected):
    reason = policy.withhold_reason(ctx(**over), tool, {**DEFAULT, **privacy})
    assert reason == expected
    assert reason is None or reason in contracts.WITHHELD_REASONS


@pytest.mark.parametrize("taint,privacy,expected", [
    ([], {}, None),
    (["internal", "external"], {}, None),
    (["private"], {}, "private"),
    (["hostile"], {}, "hostile"),
    (["hostile", "private", "external"], {}, "private"),
    (["hostile", "private"], {"private_to_frontier": True}, "hostile"),
    (["private"], {"private_to_frontier": True}, None),
    (["hostile"], {"hostile_to_frontier": True}, None),
    (["hostile", "private"], {"hostile_to_frontier": True}, "private"),
    (["hostile", "private"], {"hostile_to_frontier": True, "private_to_frontier": True}, None),
])
def test_frontier_block(taint, privacy, expected):
    assert policy.frontier_block(taint, {**DEFAULT, **privacy}) == expected


def test_the_class_table_of_the_built_in_servers():
    assert builtin.data_class("builtin", "telemetry", "metrics_query") == "internal"
    assert builtin.data_class("builtin", "traces", "traces_search_meta") == "internal"
    for tool in ("traces_search", "traces_sessions", "traces_session", "traces_get_document"):
        assert builtin.data_class("builtin", "traces", tool) == "private"
    assert builtin.data_class("builtin", "traces", "a_new_tool") == "private"  # unknown: private
    assert builtin.data_class("builtin", "telemetry", "a_new_tool") == "private"
    assert builtin.data_class("external", "ext-sectel", "search") == "hostile"
    assert builtin.data_class("onboarded", "docs", "search") == "external"
    assert [builtin.open_world(k) for k in ("harness", "onboarded", "builtin", "external")] == [True, True, False, False]
    assert SEARCH["data_class"] == FETCH["data_class"] == "external" and SEARCH["open_world"] and FETCH["open_world"]
