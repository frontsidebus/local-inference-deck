"""Version 2 of the policy (ARCHITECTURE.md 11.2): the class `confidential`, which no setting opens."""

import asyncio
import itertools

import pytest

from web_harness import contracts
from web_harness.tools import builtin, policy

DEFAULT = {"private_tools": "admins", "private_to_frontier": False, "hostile_to_frontier": False}
# every combination of the three privacy settings, the most permissive one included
EVERY_PRIVACY = [{"private_tools": who, "private_to_frontier": p, "hostile_to_frontier": h}
                 for who, p, h in itertools.product(("admins", "everyone"), (False, True), (False, True))]
KNOWN = "https://known.example.com/page"


def spec(name="t", kind="builtin", cls="internal", policy_="auto"):
    return {"name": name, "description": "", "parameters": {"type": "object", "properties": {}},
            "server": None if kind == "harness" else "srv", "kind": kind, "data_class": cls,
            "open_world": builtin.open_world(kind), "policy": policy_}


CONFIDENTIAL = spec(cls="confidential")
ONBOARDED = spec(kind="onboarded", cls="external", policy_="ask")
ONBOARDED_AUTO = spec(kind="onboarded", cls="external", policy_="auto")
SEARCH = builtin.web_search_spec()
FETCH = builtin.web_fetch_spec()


def ctx(**over):
    base = {"user_id": "alice", "is_admin": False, "interactive": True, "frontier_bound": False, "taint": [],
            "known_urls": [KNOWN], "role": "root", "selectors": None, "options": {"web": True, "servers": []}}
    base.update(over)
    return base


def verdict(over, tool, arguments=None, privacy=None):
    result = policy.decide(ctx(**over), tool, arguments or {}, {**DEFAULT, **(privacy or {})})
    assert result["rule"] in policy.RULES and result["rule"] in contracts.RULES
    return result["action"], result["reason"], result["rule"]


def test_the_class_is_the_contract_s_and_is_sensitive():
    assert contracts.CONFIDENTIAL == "confidential" and contracts.DATA_CLASSES[0] == "confidential"
    assert tuple(policy.SENSITIVE) == tuple(contracts.SENSITIVE_CLASSES)
    assert set(policy.SENSITIVE) == {"confidential", "private", "hostile"}
    assert "frontier_confidential" in contracts.WITHHELD_REASONS


@pytest.mark.parametrize("privacy", EVERY_PRIVACY, ids=lambda p: "-".join(str(v) for v in p.values()))
def test_confidential_never_goes_to_frontier_whatever_the_privacy_settings(privacy):
    # rule 3, for an admin and for a user, interactive or not
    for over in ({}, {"is_admin": True}, {"interactive": False}, {"role": "worker", "interactive": False}):
        bound = dict(over, frontier_bound=True)
        assert verdict(bound, CONFIDENTIAL, privacy=privacy) == ("deny", "frontier_confidential", "frontier")
        assert policy.withhold_reason(ctx(**bound), CONFIDENTIAL, privacy) == "frontier_confidential"
    # frontier_block: first, and for any settings
    assert policy.frontier_block(["confidential"], privacy) == "confidential"
    assert policy.frontier_block(["external", "confidential", "internal"], privacy) == "confidential"
    assert policy.frontier_block(["hostile", "private", "confidential"], privacy) == "confidential"
    assert policy.frontier_block({"private", "confidential"}, privacy) == "confidential"
    # the settings still do what they did for the old classes
    assert policy.frontier_block(["private"], privacy) == (None if privacy["private_to_frontier"] else "private")
    assert policy.frontier_block(["hostile"], privacy) == (None if privacy["hostile_to_frontier"] else "hostile")


def test_frontier_block_reads_no_setting_for_confidential():
    class Unreadable(dict):
        def get(self, key, default=None):
            raise AssertionError(f"read {key}")

    assert policy.frontier_block(["confidential", "private"], Unreadable()) == "confidential"
    # settings that are missing or not booleans do not open it either
    for privacy in ({}, {"confidential_to_frontier": True}, {"private_to_frontier": "yes", "hostile_to_frontier": 1}):
        assert policy.frontier_block(["confidential"], privacy) == "confidential"
    assert policy.frontier_block([], {}) is None and policy.frontier_block(None, {}) is None


def test_confidential_on_a_local_run_is_not_denied_by_rule_3():
    assert verdict({}, CONFIDENTIAL) == ("run", "", "none")
    assert policy.withhold_reason(ctx(), CONFIDENTIAL, DEFAULT) is None


def test_rule_2_does_not_apply_to_confidential():
    # the user's own material: not an admin, `private_tools` at its default, and still not `admin_only`
    for who in ("admins", "everyone", None):
        assert verdict({"is_admin": False}, CONFIDENTIAL, privacy={"private_tools": who}) == ("run", "", "none")
        assert policy.withhold_reason(ctx(is_admin=False), CONFIDENTIAL, {**DEFAULT, "private_tools": who}) is None
    # and a confidential taint does not make a private tool admin-only for an admin, or open it to a user
    assert verdict({"is_admin": True, "taint": ["confidential"]}, spec(cls="private")) == ("run", "", "none")
    assert verdict({"taint": ["confidential"]}, spec(cls="private")) == ("deny", "admin_only", "admin_only")


def test_confidential_in_rule_4_onboarded_isolation():
    tainted = {"taint": ["confidential"]}
    assert verdict(tainted, ONBOARDED) == ("deny", "tainted", "tainted")
    assert verdict(tainted, ONBOARDED_AUTO) == ("deny", "tainted", "tainted")
    assert verdict({"taint": ["external", "confidential"], "interactive": False}, ONBOARDED) == (
        "deny", "tainted", "tainted")  # 4 before 5, 7 and 9
    assert policy.withhold_reason(ctx(**tainted), ONBOARDED, DEFAULT) == "tainted"
    for privacy in EVERY_PRIVACY:
        assert verdict(tainted, ONBOARDED_AUTO, privacy=privacy) == ("deny", "tainted", "tainted")


def test_confidential_in_rule_5_exfiltration_guard():
    tainted = {"taint": ["confidential"]}
    ask = ("ask", policy.ASK_EXFILTRATION, "exfiltration")
    assert verdict(tainted, SEARCH, {"query": "x"}) == ask
    assert verdict(tainted, FETCH, {"url": KNOWN}) == ask  # a known URL is asked about as well
    assert verdict(tainted, FETCH, {"url": "https://new.example.com/?q=" + "d" * 201}) == ask  # 5 before 6
    for privacy in EVERY_PRIVACY:
        assert verdict(tainted, SEARCH, {"query": "x"}, privacy) == ask
    # a tool whose arguments stay inside is not asked about
    assert verdict(tainted, spec()) == ("run", "", "none")
    # nobody to ask: rule 9, and the list withholds it from the start
    worker = {"taint": ["confidential"], "interactive": False, "role": "worker"}
    assert verdict(worker, SEARCH, {"query": "x"}) == ("deny", "needs_approval", "needs_approval")
    assert policy.withhold_reason(ctx(**worker), FETCH, DEFAULT) == "needs_approval"
    assert policy.withhold_reason(ctx(**tainted), SEARCH, DEFAULT) is None  # an interactive run keeps it


def test_a_confidential_taint_alone_does_not_trigger_rule_6():
    # rule 6 asks after `external`; with `confidential` rule 5 has already asked, with its own words
    assert verdict({"taint": ["confidential"]}, FETCH, {"url": "https://new.example.com/a"})[2] == "exfiltration"


def test_no_tool_of_a_server_has_the_class_confidential():
    kinds = [("builtin", "traces"), ("builtin", "telemetry"), ("external", "ext-sectel"), ("onboarded", "docs"),
             ("harness", None)]
    names = ["a_new_tool", "confidential", ""] + [t for table in builtin.BUILTIN_CLASSES.values() for t in table]
    for (kind, slug), name in itertools.product(kinds, names):
        assert builtin.data_class(kind, slug, name) != "confidential"
    assert "confidential" not in (SEARCH["data_class"], FETCH["data_class"])


class _Settings:
    def __init__(self):
        self.values = {"privacy.private_tools": "everyone", "privacy.private_to_frontier": True,
                       "privacy.hostile_to_frontier": True, "search.provider": "searxng", "search.searxng_url": "",
                       "search.max_results": 5, "search.daily_calls": 200, "search.fetch_enabled": True,
                       "search.fetch_max_chars": 20000, "search.blocked_domains": []}

    def get(self, key):
        return self.values[key]


def test_toolbox_frontier_block_and_decide_with_a_confidential_taint(kit):
    kit.settings = _Settings()  # every privacy switch open
    kit.searxng_url = "https://search.example.com"
    toolbox = kit.build()
    assert toolbox.frontier_block(["confidential"]) == "confidential"
    assert toolbox.frontier_block(["private", "hostile", "confidential", "external"]) == "confidential"
    assert toolbox.frontier_block(["private", "hostile", "external"]) is None  # the old classes follow the settings

    root = kit.ctx(taint=["confidential"])
    worker = kit.ctx(taint=["confidential"], run_id="r_0000000000000002", role="worker", interactive=False)

    async def lists():
        return await toolbox.list_tools(root), await toolbox.list_tools(worker)

    (offered, withheld), (worker_offered, worker_withheld) = asyncio.run(lists())
    assert [t["name"] for t in offered] == ["web_search", "web_fetch"] and withheld == []
    for name, arguments in (("web_search", {"query": "x"}), ("web_fetch", {"url": "https://a.example.com/"})):
        assert toolbox.decide(root, name, arguments) == {
            "action": "ask", "reason": policy.ASK_EXFILTRATION, "rule": "exfiltration"}
    # a worker has nobody to ask: both tools are withheld from its list and denied if it calls them anyway
    assert worker_offered == []
    assert worker_withheld == [{"name": "web_search", "reason": "needs_approval"},
                               {"name": "web_fetch", "reason": "needs_approval"}]
    assert toolbox.decide(worker, "web_search", {"query": "x"})["action"] == "deny"
    asyncio.run(toolbox.aclose())
