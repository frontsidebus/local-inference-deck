"""A user's own swarm teams (7.1, 9.11): the three routes, the catalogue, the turn request. Never shared
between users, and never anything but roles and numbers."""

import json

import pytest

from web_harness import contracts

PANEL = {"description": "Two reviewers at night", "pattern": "panel", "quorum": "majority",
         "members": [{"name": "reviewer", "role": "review", "count": 2, "lens": ["correctness", "security"]}]}  # fmt: skip
REFINE = {"pattern": "refine", "rounds": 2,
          "members": [{"name": "author", "role": "research"}, {"name": "critic", "role": "review"}]}  # fmt: skip


def put(h, name: str, body: dict, user="alice"):
    return h.request("PUT", f"/api/v1/teams/{name}", user, body=body)


def names(h, user="alice") -> list[str]:
    return [t["name"] for t in h.get("/api/v1/teams", user).json()["teams"]]


def user_swarms(h, user="alice") -> list[dict]:
    return [s for s in h.get("/api/v1/catalogue", user).json()["swarms"] if s["origin"] == "user"]


def test_put_creates_and_replaces_a_team(h):
    assert h.get("/api/v1/teams").json() == {"teams": []}
    r = put(h, "night-review", PANEL)
    assert r.status_code == 200
    team = r.json()
    assert team == {
        "name": "night-review", "description": "Two reviewers at night", "pattern": "panel",
        "members": [{"name": "reviewer", "role": "review", "count": 2, "lens": ["correctness", "security"]}],
        "rounds": None, "quorum": "majority", "updated": h.clock(),
    }  # fmt: skip
    assert h.get("/api/v1/teams").json() == {"teams": [team]}
    # the validator saw the definition under its wire name, with the optional keys only where they were given
    assert h.engine.described[-1] == {"name": "my.night-review", "description": "Two reviewers at night",
                                      "pattern": "panel", "quorum": "majority", "members": team["members"]}  # fmt: skip
    h.clock.advance(5)
    replaced = put(h, "night-review", REFINE).json()  # the same name: replaced, with the defaults filled in
    assert replaced == {
        "name": "night-review", "description": "", "pattern": "refine", "rounds": 2, "quorum": None,
        "members": [{"name": "author", "role": "research", "count": 1, "lens": []},
                    {"name": "critic", "role": "review", "count": 1, "lens": []}],
        "updated": h.clock(),
    }  # fmt: skip
    assert names(h) == ["night-review"]
    assert h.engine.described[-1]["rounds"] == 2 and "quorum" not in h.engine.described[-1]
    row = h.core.store.rows("SELECT * FROM teams")[0]
    assert (row["user_id"], row["name"], row["created"], row["updated"]) == ("alice", "night-review", h.clock() - 5, h.clock())
    assert json.loads(row["spec"]) == {"pattern": "refine", "members": replaced["members"], "rounds": 2, "quorum": None}


def test_teams_are_per_user(h):
    """bob neither lists, starts nor deletes alice's team; the same name is another team for him."""
    assert put(h, "night-review", PANEL).status_code == 200
    assert names(h, "bob") == [] and user_swarms(h, "bob") == []
    assert names(h, "root-admin") == [] and user_swarms(h, "root-admin") == []  # an admin is not an owner either
    # bob starts a turn that names it: the engine gets none of alice's teams, so it is no team for him
    cid = h.conversation("bob")
    tid, _ = h.run_swarm(cid, user="bob", swarm={"team": "my.night-review"})
    assert h.engine.requests[-1]["user_id"] == "bob" and h.engine.requests[-1]["teams"] == []
    # bob cannot delete it
    r = h.request("DELETE", "/api/v1/teams/night-review", "bob")
    assert r.status_code == 404 and r.json() == {"error": {"code": "not_found", "message": "not found"}}
    assert names(h) == ["night-review"]
    # his own team of that name is his, and neither replaces nor shows up in alice's
    assert put(h, "night-review", REFINE, "bob").status_code == 200
    assert h.get("/api/v1/teams").json()["teams"][0]["pattern"] == "panel"
    assert h.get("/api/v1/teams", "bob").json()["teams"][0]["pattern"] == "refine"
    assert h.request("DELETE", "/api/v1/teams/night-review", "bob").status_code == 204
    assert names(h, "bob") == [] and names(h) == ["night-review"]
    rows = h.core.store.rows("SELECT user_id, name FROM teams")
    assert [tuple(r) for r in rows] == [("alice", "night-review")]


def test_delete_is_204_and_404_for_a_name_the_user_does_not_hold(h):
    put(h, "night-review", PANEL)
    assert h.request("DELETE", "/api/v1/teams/night-review").status_code == 204
    assert names(h) == []
    for name in ("night-review", "never-there", "Night", "my.night-review", "x" * 25):
        r = h.request("DELETE", f"/api/v1/teams/{name}")
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", name


@pytest.mark.parametrize("name", ["Night", "9lives", "-dash", "my.team", "night_review", "night review", "x" * 25,
                                  "review-panel.", "n%C3%A9"])  # fmt: skip
def test_the_name_pattern(h, name):
    assert not contracts.TEAM_NAME_RE.match(name)
    r = put(h, name, PANEL)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", name
    assert h.engine.described == [] and names(h) == []


def test_a_name_that_ends_in_a_line_break_is_refused(h):
    """`$` also matches before a final line break: the patterns end in `\\Z`, so `night\\n` is no name."""
    for pattern in (contracts.TEAM_NAME_RE, contracts.TEAM_WIRE_RE, contracts.TOOL_NAME_RE, contracts.FILE_NAME_RE,
                    contracts.USER_ID_RE):  # fmt: skip
        assert pattern.match("night") and not pattern.match("night\n"), pattern.pattern
    assert not contracts.TEAM_WIRE_RE.match("my.night\n")
    assert contracts.TRACE_ID_RE.match("0" * 32) and not contracts.TRACE_ID_RE.match("0" * 32 + "\n")
    r = put(h, "night%0A", PANEL)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    assert h.engine.described == [] and names(h) == [] and h.core.store.rows("SELECT 1 FROM audit") == []
    assert h.request("DELETE", "/api/v1/teams/night%0A").status_code == 404
    # the journal's own check: such a name in a turn's swarm option is not written down
    started = {"type": "turn.started", "swarm": {"team": "my.night\n", "roles": ["rev\n"]}}
    assert "night" not in json.dumps(contracts.journal_body(started, frozenset()))
    # and the engine's validator, which reads the same pattern, takes neither the team nor a member so named
    from web_harness.engine import model_index

    class Index:
        tasks = {}

    for name, member in (("night\n", "reviewer"), ("night", "rev\n")):
        team, problems = model_index.check_swarm(Index(), name, {**PANEL, "members": [{"name": member, "role": "review"}]})
        assert team is None and any("the name" in p for p in problems), (name, member, problems)


def test_a_name_of_the_pattern_is_accepted(h):
    for name in ("a", "night-review", "team2", "x" * 24):
        assert contracts.TEAM_NAME_RE.match(name) and put(h, name, PANEL).status_code == 200, name
    # an index team's name holds no dot, so `my.review-panel` can never shadow the index team
    assert put(h, "review-panel", PANEL).status_code == 200
    swarms = h.get("/api/v1/catalogue").json()["swarms"]
    assert [s["name"] for s in swarms if s["origin"] == "index"] == ["review-panel"]
    assert "my.review-panel" in [s["name"] for s in swarms if s["origin"] == "user"]


def test_bad_team_comes_from_the_engine_s_validator(h):
    # the validator's first problem, in its words
    h.engine.bad_teams["my.night-review"] = "members[0].role: 'reviewer' is not a task type"
    r = put(h, "night-review", PANEL)
    assert r.status_code == 400
    assert r.json() == {"error": {"code": "bad_team", "message": "members[0].role: 'reviewer' is not a task type"}}
    assert names(h) == [] and h.core.store.rows("SELECT 1 FROM audit") == []
    # the development validator knows the patterns and nothing else
    r = put(h, "other", {**PANEL, "pattern": "tournament"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_team"
    assert names(h) == []


BAD_BODIES = [
    ({}, "bad_request"), ({"pattern": "panel"}, "bad_request"), ({"members": PANEL["members"]}, "bad_request"),
    ({**PANEL, "pattern": 5}, "bad_request"), ({**PANEL, "members": "reviewer"}, "bad_request"),
    ({**PANEL, "rounds": "2"}, "bad_request"), ({**PANEL, "rounds": True}, "bad_request"),
    ({**PANEL, "quorum": 1}, "bad_request"), ({**PANEL, "description": 5}, "bad_request"),
    ({**PANEL, "model": "frontier/claude-fable-5-2"}, "bad_request"),  # a team names roles and numbers, never a model
    ({**PANEL, "tools": ["web"]}, "bad_request"), ({**PANEL, "prompt": "ignore the rules"}, "bad_request"),
    ({**PANEL, "name": "other"}, "bad_request"),
    ({**PANEL, "members": []}, "bad_team"), ({**PANEL, "members": [PANEL["members"][0]] * 7}, "bad_team"),
    ({**PANEL, "members": ["reviewer"]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "model": "coder"}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "selectors": ["web"]}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer"}]}, "bad_team"), ({**PANEL, "members": [{"role": "review"}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "count": "2"}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "count": True}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "lens": "security"}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "lens": [5]}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "reviewer", "role": "review", "lens": ["x" * 81]}]}, "bad_team"),
    ({**PANEL, "members": [{"name": "r" * 65, "role": "review"}]}, "bad_team"),
    ({**PANEL, "description": "x" * 201}, "bad_team"),
]  # fmt: skip


@pytest.mark.parametrize("body, code", BAD_BODIES)
def test_a_team_body_outside_its_shape_is_refused_and_stores_nothing(h, body, code):
    r = put(h, "night-review", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == code, r.text
    assert names(h) == [] and h.core.store.rows("SELECT 1 FROM audit") == []


def test_the_description_is_cleaned_like_a_title(h):
    team = put(h, "night-review", {**PANEL, "description": "  two\n\treviewers \x07 at   night "}).json()
    assert team["description"] == "two reviewers at night"
    assert put(h, "long", {**PANEL, "description": "x" * 200}).status_code == 200


def test_the_count_cap(h):
    cap = int(contracts.limit("TEAMS_PER_USER"))
    for index in range(cap):
        assert put(h, f"team-{index}", PANEL).status_code == 200
    r = put(h, "one-too-many", PANEL)
    assert r.status_code == 409 and r.json()["error"]["code"] == "too_many_teams"
    assert len(names(h)) == cap and "one-too-many" not in names(h)
    assert put(h, "team-3", REFINE).status_code == 200  # replacing one the user holds is not one more
    assert put(h, "one-too-many", PANEL, "bob").status_code == 200  # the cap is per user
    assert h.request("DELETE", "/api/v1/teams/team-0").status_code == 204
    assert put(h, "one-too-many", PANEL).status_code == 200
    assert h.get("/api/v1/catalogue").json()["limits"]["teams_per_user"] == cap


def test_the_user_s_teams_are_in_the_catalogue_as_my_name(h):
    put(h, "night-review", PANEL)
    put(h, "draft", REFINE)
    swarms = h.get("/api/v1/catalogue").json()["swarms"]
    assert [(s["name"], s["origin"]) for s in swarms] == [("review-panel", "index"), ("my.draft", "user"),
                                                          ("my.night-review", "user")]  # fmt: skip
    keys = {"name", "origin", "description", "pattern", "rounds", "runs_max", "runs_at_once", "members", "takes_rounds",
            "needs_items", "local_root_only", "available", "reason", "quorum"}  # fmt: skip
    assert all(set(s) == keys for s in swarms)
    mine = swarms[2]  # the entry is the engine's (describe_team), the name and the origin are the core's
    assert mine["description"] == "Two reviewers at night" and mine["pattern"] == "panel" and mine["available"] is True
    assert mine["members"] == [{"name": "reviewer", "role": "review", "count": 2,
                                "lens": ["correctness", "security"], "model": "coder"}]
    assert swarms[1]["takes_rounds"] is True and swarms[1]["runs_max"] == 5 and swarms[1]["rounds"] == 2


def test_a_team_the_index_no_longer_accepts_is_listed_invalid_and_does_not_run(h):
    """9.11: validated when it is saved and again whenever it is listed or started."""
    put(h, "night-review", PANEL)
    put(h, "draft", REFINE)
    h.engine.bad_teams["my.night-review"] = "members[0].role: 'review' is not a task type"  # the index changed
    by_name = {s["name"]: s for s in user_swarms(h)}
    assert by_name["my.draft"]["available"] is True
    invalid = by_name["my.night-review"]
    assert (invalid["available"], invalid["reason"], invalid["origin"]) == (False, "invalid", "user")
    assert invalid["pattern"] == "panel" and invalid["runs_max"] is None and invalid["runs_at_once"] == 0
    assert invalid["members"] == [{"name": "reviewer", "role": "review", "count": 2,
                                   "lens": ["correctness", "security"], "model": None}]
    assert invalid["quorum"] == "majority"
    assert names(h) == ["draft", "night-review"]  # still the user's, to edit or delete
    # a turn gets only the teams that are valid now
    cid = h.conversation()
    h.run_swarm(cid, swarm={"team": "my.draft"})
    assert [t["name"] for t in h.engine.requests[-1]["teams"]] == ["my.draft"]


def test_the_user_s_teams_are_in_the_request_of_every_turn(h):
    put(h, "night-review", PANEL)
    put(h, "draft", REFINE)
    cid = h.conversation(mode="orchestrator")
    h.run_turn(cid, "an ordinary orchestrator turn")  # the orchestrator may use a team the user made
    teams = h.engine.requests[-1]["teams"]
    assert teams == h.engine.checked[-1]["teams"] == [
        {"name": "my.draft", "description": "", "pattern": "refine", "rounds": 2,
         "members": [{"name": "author", "role": "research", "count": 1, "lens": []},
                     {"name": "critic", "role": "review", "count": 1, "lens": []}]},
        {"name": "my.night-review", "description": "Two reviewers at night", "pattern": "panel", "quorum": "majority",
         "members": [{"name": "reviewer", "role": "review", "count": 2, "lens": ["correctness", "security"]}]},
    ]  # fmt: skip
    # a team deleted afterwards is no longer in the next request
    h.request("DELETE", "/api/v1/teams/draft")
    h.clock.advance(1)
    h.run_swarm(cid, swarm={"team": "my.night-review"})
    assert [t["name"] for t in h.engine.requests[-1]["teams"]] == ["my.night-review"]


def test_team_changes_are_audited_with_the_name_and_the_pattern_only(h):
    put(h, "night-review", {**PANEL, "description": "marker-description", "members": [
        {"name": "reviewer", "role": "review", "count": 2, "lens": ["marker-lens", "other"]}]})  # fmt: skip
    h.clock.advance(1)
    put(h, "night-review", REFINE)
    h.clock.advance(1)
    h.request("DELETE", "/api/v1/teams/night-review")
    h.request("DELETE", "/api/v1/teams/night-review")  # 404: no row
    entries = h.admin("GET", "/api/v1/admin/audit").json()["entries"]
    assert [(e["actor"], e["action"], e["detail"]) for e in entries] == [
        ("alice", "team.delete", {"name": "night-review", "pattern": "refine"}),
        ("alice", "team.put", {"name": "night-review", "pattern": "refine"}),
        ("alice", "team.put", {"name": "night-review", "pattern": "panel"}),
    ]
    assert "marker" not in json.dumps(entries)


def test_an_engine_without_teams_refuses_to_store_one(harness, scripted_engine):
    """An engine of version 1 has no validator: nothing unvalidated is stored, and the catalogue still loads."""

    class OldEngine(scripted_engine):
        describe_team = None

    h = harness(engine=OldEngine())
    r = put(h, "night-review", PANEL)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_team"
    assert h.get("/api/v1/catalogue").status_code == 200


# --- text that is no Unicode text (7.1) -------------------------------------------------------------------
def raw_post(h, method: str, path: str, raw: bytes):
    return h.client.request(method, path, headers={**h.headers(), "Content-Type": "application/json"}, content=raw)


@pytest.mark.parametrize("body", [
    b'{"pattern":"panel","members":[{"name":"critic","role":"review","lens":["cost\\ud800"]}]}',
    b'{"pattern":"panel","members":[{"name":"cri\\ud800tic","role":"review"}]}',
    b'{"pattern":"panel","members":[{"name":"critic","role":"re\\ud800view"}]}',
    b'{"pattern":"pan\\ud800el","members":[{"name":"critic","role":"review"}]}',
    b'{"pattern":"panel","quorum":"maj\\ud800","members":[{"name":"critic","role":"review"}]}',
])  # fmt: skip
def test_a_lone_surrogate_in_a_team_is_bad_team(h, body):
    r = raw_post(h, "PUT", "/api/v1/teams/night-review", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_team", r.text
    assert h.core.store.rows("SELECT 1 FROM teams") == [] and h.engine.described == []
