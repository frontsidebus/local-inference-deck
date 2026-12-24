"""Section 5: the edge secret, the identity headers, the admin role, development mode."""

import pytest


def test_healthz_needs_nothing(h):
    r = h.client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_every_route_but_healthz_needs_the_edge_secret(h, routes):
    for method, path in routes + [("GET", "/no/such/route"), ("GET", "/dev/login")]:
        for secret in (None, "wrong-" + "x" * 40, ""):
            r = h.request(method, path, secret=secret)
            assert r.status_code == 401, (method, path, secret)
            assert r.json() == {"error": {"code": "no_edge_auth", "message": "not authorised"}}


def test_the_secret_is_compared_whole(h, edge_secret):
    assert h.get("/api/v1/me", secret=edge_secret[:-1]).status_code == 401
    assert h.get("/api/v1/me", secret=edge_secret + "x").status_code == 401
    assert h.get("/api/v1/me", secret=edge_secret.upper()).status_code == 401
    assert h.get("/api/v1/me", secret=("é" * 40).encode("utf-8")).status_code == 401
    assert h.get("/api/v1/me").status_code == 200


def test_the_secret_as_a_cookie_or_query_is_not_accepted_in_production(h, edge_secret):
    r = h.client.get("/api/v1/me", headers={"X-Forwarded-User": "alice", "Cookie": f"harness_dev={edge_secret}"})
    assert r.status_code == 401
    r = h.client.get(f"/api/v1/me?token={edge_secret}", headers={"X-Forwarded-User": "alice"})
    assert r.status_code == 401
    assert h.get(f"/dev/login?token={edge_secret}").status_code == 404  # the route exists only in development mode


def test_api_needs_a_user(h, routes):
    for method, path in routes:
        r = h.request(method, path, user=None)
        if path.startswith("/api/"):
            assert r.status_code == 401 and r.json()["error"]["code"] == "no_identity", (method, path)
        else:
            assert r.status_code != 401, (method, path)


@pytest.mark.parametrize("name", ["al ice", "alice;drop", "a" * 97, "al/ice", "alice\u00e9", "<alice>", "alice,bob", "a:b"])
def test_a_user_header_outside_the_pattern_is_refused_never_cleaned(h, name):
    r = h.client.get("/api/v1/me", headers=h.headers(user=None) | {"X-Forwarded-User": name.encode("utf-8")})
    assert r.status_code == 401 and r.json()["error"]["code"] == "bad_identity"
    assert h.core.store.get_user("alice") is None and h.core.store.get_user("alicebob") is None


def test_an_empty_or_repeated_user_header_is_refused(h, edge_secret):
    assert h.get("/api/v1/me", user="").status_code == 401
    r = h.client.get("/api/v1/me", headers=[("X-Harness-Edge-Auth", edge_secret), ("X-Forwarded-User", "alice"),
                                             ("X-Forwarded-User", "bob")])  # fmt: skip
    assert r.status_code == 401 and r.json()["error"]["code"] == "bad_identity"
    r = h.client.get("/", headers=h.headers(user="al ice"))
    assert r.status_code == 401  # also outside /api/


def test_valid_user_ids_pass_as_they_are(h):
    for name in ("alice", "Alice.Smith+x@example.com", "a" * 96, "u-1_2"):
        r = h.get("/api/v1/me", user=name)
        assert r.status_code == 200 and r.json()["user"]["id"] == name


def test_me_shows_the_identity_and_the_email_only_for_display(h):
    body = h.get("/api/v1/me", email="alice.smith@example.com").json()
    assert body == {"user": {"id": "alice", "display": "Alice.smith", "email": "alice.smith@example.com", "is_admin": False},
                    "version": "0.1.0", "dev": False}  # fmt: skip
    stored = h.core.store.get_user("alice")
    assert stored["email"] == "alice.smith@example.com" and stored["display"] == "Alice.smith"


def test_admin_by_group_exact_element(h):
    def is_admin(**identity) -> bool:
        return h.get("/api/v1/me", **identity).json()["user"]["is_admin"]

    assert is_admin(groups="harness-admins")
    assert is_admin(groups="users, harness-admins,ops")
    assert not is_admin(groups="harness-admins-not")
    assert not is_admin(groups="not-harness-admins")
    assert not is_admin(groups="harness")
    assert not is_admin(groups="HARNESS-ADMINS")
    assert not is_admin(groups="")
    assert not is_admin()


def test_admin_by_user_id(h):
    assert h.get("/api/v1/me", user="root-admin").json()["user"]["is_admin"]
    assert not h.get("/api/v1/me", user="root-admin2").json()["user"]["is_admin"]


def test_a_matching_email_or_other_headers_never_make_an_admin(h):
    for extra in (
        {"email": "root-admin"},
        {"email": "root-admin@example.com"},
        {"email": "harness-admins"},
        {"X-Auth-Request-Groups": "harness-admins"},
        {"X-Auth-Request-User": "root-admin"},
        {"X-Forwarded-Preferred-Username": "root-admin"},
        {"Cookie": "groups=harness-admins; user=root-admin"},
    ):
        r = h.get("/api/v1/me?user=root-admin&groups=harness-admins", **extra)
        assert r.json()["user"] == {"id": "alice", "display": r.json()["user"]["display"], "email": extra.get("email"),
                                    "is_admin": False}  # fmt: skip
    assert h.get("/api/v1/admin/settings", email="root-admin@example.com").status_code == 403


def test_an_empty_admin_group_matches_nobody(harness):
    h = harness(env={"ADMIN_GROUP": "", "ADMIN_USERS": ""})
    assert not h.get("/api/v1/me", groups="").json()["user"]["is_admin"]
    assert not h.get("/api/v1/me", groups=",").json()["user"]["is_admin"]


def test_admin_routes_are_403_without_the_role(h, routes):
    for method, path in routes:
        if "/admin/" not in path:
            continue
        r = h.request(method, path, user="alice")
        assert r.status_code == 403 and r.json()["error"]["code"] == "not_admin", (method, path)
        assert h.request(method, path, user="alice", groups="harness-admins").status_code != 403, (method, path)
    assert h.toolbox.calls and all(call[-1] == "alice" for call in h.toolbox.calls if call[0] != "test_search")


# --- development mode --------------------------------------------------------------------------------
def test_dev_login_sets_the_cookie_and_the_cookie_signs_in(harness, edge_secret):
    h = harness(env={"DEV_IDENTITY": "demo:admin"})
    assert h.client.get("/api/v1/me").status_code == 401  # a loopback port is still closed without the secret
    r = h.client.get(f"/dev/login?token={edge_secret}")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert r.headers["set-cookie"] == f"harness_dev={edge_secret}; HttpOnly; SameSite=Strict; Path=/"
    me = h.client.get("/api/v1/me", headers={"Cookie": f"harness_dev={edge_secret}"})
    assert me.status_code == 200
    assert me.json() == {"user": {"id": "demo", "display": "Demo", "email": None, "is_admin": True},
                         "version": "0.1.0", "dev": True}  # fmt: skip


def test_dev_login_refuses_a_wrong_token(harness, edge_secret):
    h = harness(env={"DEV_IDENTITY": "demo"})
    for url in ("/dev/login", "/dev/login?token=", "/dev/login?token=wrong", f"/dev/login?token={edge_secret}x"):
        r = h.client.get(url)
        assert r.status_code == 401 and "set-cookie" not in r.headers, url
    assert h.client.get("/api/v1/me", headers={"Cookie": "harness_dev=wrong"}).status_code == 401
    assert h.client.get("/api/v1/me", headers={"Cookie": f"other={edge_secret}"}).status_code == 401


def test_dev_mode_without_admin_flag_and_with_the_header_secret(harness):
    h = harness(env={"DEV_IDENTITY": "demo"})
    me = h.get("/api/v1/me", user=None).json()
    assert me["user"]["id"] == "demo" and me["user"]["is_admin"] is False and me["dev"] is True


def test_dev_mode_still_honours_forwarded_headers(harness):
    h = harness(env={"DEV_IDENTITY": "demo:admin"})
    bob = h.get("/api/v1/me", user="bob").json()["user"]
    assert bob["id"] == "bob" and bob["is_admin"] is False  # exactly as in production: no admin from the dev flag
    assert h.get("/api/v1/me", user="bob", groups="harness-admins").json()["user"]["is_admin"] is True
    assert h.get("/api/v1/me", user="b ob").status_code == 401
    cid = h.conversation(user="bob")
    assert h.get(f"/api/v1/conversations/{cid}", user=None).status_code == 404  # demo is not bob


def test_the_access_log_never_records_a_query_string(harness, edge_secret, caplog):
    import logging

    h = harness(env={"DEV_IDENTITY": "demo:admin"})
    with caplog.at_level(logging.INFO, logger="web_harness"):
        h.client.get(f"/dev/login?token={edge_secret}")
        h.get("/api/v1/conversations?limit=5&before=12345")
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "/dev/login" in text and "/api/v1/conversations" in text
    assert edge_secret not in text and "token=" not in text and "limit=5" not in text
