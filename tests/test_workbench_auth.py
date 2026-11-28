"""Real cookies, routes and SQLite with an explicitly controlled GitHub provider."""

import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
from dataclasses import replace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

pytest.importorskip("fastapi")
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from sage_vllm_daily.workbench.auth import (
    AuthConfig,
    AuthError,
    AuthSecurityMiddleware,
    AuthService,
    AuthStore,
    CurrentMember,
    GitHubClient,
    GitHubIdentity,
    GitHubUnavailable,
    require_member,
)
from sage_vllm_daily.workbench.auth.models import safe_return_to

ORIGIN = "https://workbench.example.test"


class ControlledGitHub:
    def __init__(self):
        self.accounts = {
            "admin": GitHubIdentity(101, "admin"),
            "alice": GitHubIdentity(201, "alice"),
            "bob": GitHubIdentity(301, "bob"),
            "outsider": GitHubIdentity(401, "outsider"),
        }
        self.codes = {}
        self.exchanges = []

    def authorization_url(self, state, challenge):
        return "https://github.com/login/oauth/authorize?" + urlencode(
            {"state": state, "code_challenge": challenge}
        )

    async def identity_from_code(self, code, verifier):
        self.exchanges.append((code, verifier))
        if code not in self.codes:
            raise GitHubUnavailable()
        return self.codes.pop(code)

    async def resolve_identity(self, login):
        if login not in self.accounts:
            raise GitHubUnavailable()
        return self.accounts[login]


@pytest.fixture
def setup(tmp_path):
    clock = [1800000000.0]
    config = AuthConfig(
        ORIGIN, "controlled-client-id", "controlled-client-secret", bootstrap_github_id=101
    )
    store = AuthStore(tmp_path / "workbench.sqlite3", clock=lambda: clock[0])
    github = ControlledGitHub()
    service = AuthService(config, store, github)
    app = FastAPI()
    service.install(app)
    # Representative protected content checks ownership; admin is not an override.
    owners = {}

    @app.get("/api/private/{content_id}")
    def private(content_id: str, member: CurrentMember = Depends(require_member)):
        if owners.get(content_id) != member.user_id:
            raise HTTPException(404, "not found")
        return {"body": "controlled private report"}

    @app.post("/api/protected-write")
    def write(member: CurrentMember = Depends(require_member)):
        return {"owner_user_id": member.user_id}

    def client():
        return TestClient(app, base_url=ORIGIN, follow_redirects=False)

    return service, github, store, clock, client, owners


def start(client, return_to="/research"):
    response = client.get("/auth/github/login", params={"return_to": return_to})
    assert response.status_code == 302
    return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


def finish(client, github, state, account, *, code=None):
    code = code or "controlled-code-" + secrets.token_hex(8)
    github.codes[code] = github.accounts[account]
    return client.get("/auth/github/callback", params={"state": state, "code": code})


def login(client, github, account, return_to="/research"):
    state = start(client, return_to)
    response = finish(client, github, state, account)
    assert response.status_code == 303
    assert response.headers["location"] == return_to
    return client.get("/api/session")


def csrf(client):
    response = client.get("/api/session")
    assert response.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}


def admit(client, login_name):
    headers = csrf(client)
    response = client.post(
        "/api/admin/members/resolve", json={"github_login": login_name}, headers=headers
    )
    assert response.status_code == 200
    resolved = response.json()
    response = client.post(
        "/api/admin/members",
        json={"confirmation_token": resolved["confirmation_token"]},
        headers=headers,
    )
    assert response.status_code == 200
    return response.json()["member"]


def members(setup):
    _, github, _, _, client, _ = setup
    admin, alice, bob = client(), client(), client()
    assert login(admin, github, "admin").status_code == 200
    alice_member, bob_member = admit(admin, "alice"), admit(admin, "bob")
    assert login(alice, github, "alice").status_code == 200
    assert login(bob, github, "bob").status_code == 200
    return admin, alice, bob, alice_member, bob_member


def test_normal_login_actual_identity_no_anonymous_or_admin_read_bypass(setup):
    _, github, _, _, client, owners = setup
    admin, alice, bob, a, _ = members(setup)
    owners["alice-report"] = a["user_id"]
    assert alice.get("/api/private/alice-report").status_code == 200
    for other in (admin, bob, client()):
        response = other.get("/api/private/alice-report")
        assert response.status_code in {401, 404}
        assert "controlled private report" not in response.text
    anonymous = client()
    response = anonymous.get(
        "/api/session", headers={"X-User-ID": a["user_id"], "X-GitHub-Login": "alice"}
    )
    assert response.status_code == 401
    response = alice.post(
        "/api/protected-write", headers=csrf(alice), json={"owner_user_id": "forged"}
    )
    assert response.json()["owner_user_id"] == a["user_id"]
    # Exchange selects the actual returned identity, never a client login hint.
    state = start(alice)
    finish(alice, github, state, "bob")
    assert alice.get("/api/session").json()["member"]["github_id"] == 301


def test_cookie_security_and_hashed_server_storage(setup):
    service, github, store, _, client, _ = setup
    user = client()
    state = start(user)
    response = finish(user, github, state, "admin")
    headers = response.headers.get_list("set-cookie")
    session_cookie = next(h for h in headers if h.startswith("__Host-workbench_session="))
    assert "Secure" in session_cookie and "HttpOnly" in session_cookie
    assert "SameSite=lax" in session_cookie and "Path=/" in session_cookie
    assert "Domain=" not in session_cookie
    value = user.cookies.get(service._name("session"))
    with store.connection() as connection:
        row = connection.execute("SELECT token_hash FROM wb_auth_sessions").fetchone()
        assert row == (hashlib.sha256(value.encode()).hexdigest(),)
        assert value not in "\n".join(connection.iterdump())
        assert state not in "\n".join(connection.iterdump())
    session = user.get("/api/session")
    assert session.headers["cache-control"] == "no-store"
    assert session.headers["referrer-policy"] == "no-referrer"
    assert session.json()["csrf_token"] != value


def test_unadmitted_login_shows_verified_name_and_clears_prior_account(setup):
    service, github, store, _, client, _ = setup
    user = client()
    assert login(user, github, "admin").status_code == 200
    old_token = user.cookies.get(service._name("session"))
    state = start(user)
    finish(user, github, state, "outsider")
    response = user.get("/api/session")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "member_not_allowed"
    assert response.json()["detail"]["github_login"] == "outsider"
    assert user.get("/api/session").status_code == 401
    with pytest.raises(AuthError):
        store.authenticate(old_token, service.config.session_idle_seconds)
    with store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM wb_auth_members").fetchone()[0] == 1


def test_stable_identity_survives_rename_old_login_cannot_claim_history(setup):
    _, github, _, _, client, _ = setup
    admin, alice, _, a, _ = members(setup)
    github.accounts["alice"] = GitHubIdentity(201, "renamed-alice")
    response = login(alice, github, "alice")
    assert response.json()["member"]["user_id"] == a["user_id"]
    assert response.json()["member"]["github_login"] == "renamed-alice"
    github.accounts["old-name-owner"] = GitHubIdentity(501, "alice")
    newcomer = client()
    assert login(newcomer, github, "old-name-owner").status_code == 403
    listed = admin.get("/api/admin/members").json()["members"]
    assert next(m for m in listed if m["github_id"] == 201)["github_login"] == "renamed-alice"


@pytest.mark.parametrize(
    "failure",
    [
        "wrong-state",
        "wrong-browser",
        "expired",
        "cancelled",
        "duplicate-state",
        "duplicate-code",
        "missing-code",
        "provider-error",
    ],
)
def test_oauth_forgery_errors_and_expiry_fail_closed(setup, failure):
    service, github, _, clock, client, _ = setup
    user = client()
    state = start(user)
    if failure == "wrong-state":
        state = secrets.token_urlsafe(32)
    elif failure == "wrong-browser":
        user = client()
    elif failure == "expired":
        clock[0] += service.config.oauth_seconds + 1
    params = [("state", state), ("code", "invalid-secret-code")]
    if failure == "cancelled":
        params.append(("error", "access_denied"))
    elif failure == "duplicate-state":
        params.append(("state", state))
    elif failure == "duplicate-code":
        params.append(("code", "second-secret-code"))
    elif failure == "missing-code":
        params.pop()
    response = user.get("/auth/github/callback", params=params)
    assert response.status_code == 303
    assert "code=" not in response.headers["location"]
    assert user.get("/api/session").status_code in {401, 503}
    if failure != "provider-error":
        assert not github.exchanges


def test_oauth_state_is_bound_and_single_use_even_after_provider_failure(setup):
    service, github, store, _, client, _ = setup
    user = client()
    state = start(user)
    binding = user.cookies.get(service._name("oauth"))
    assert finish(user, github, state, "admin").status_code == 303
    user.cookies.set(service._name("oauth"), binding, domain="workbench.example.test", path="/")
    finish(user, github, state, "admin")
    assert user.get("/api/session").status_code == 401
    assert len(github.exchanges) == 1
    with store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM wb_auth_sessions").fetchone()[0] == 1


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.test/",
        "//evil.test/",
        "/%2Fevil.test/",
        "/%255cevil.test/",
        "/\\evil.test/",
        "/\n//evil.test/",
    ],
)
def test_open_redirects_are_rejected(setup, target):
    _, github, _, _, client, _ = setup
    user = client()
    state = start(user, target)
    assert finish(user, github, state, "admin").headers["location"] == "/research"
    assert safe_return_to(target) == "/research"


def test_safe_deep_link_survives_login_without_credentials_in_url(setup):
    _, github, _, _, client, _ = setup
    user = client()
    target = "/research#/studies/opaque-study/jobs/opaque-job"
    state = start(user, target)
    response = finish(user, github, state, "admin")
    assert response.headers["location"] == target


def test_logout_current_and_all_devices_revoke_server_sessions(setup):
    service, github, store, _, client, _ = setup
    first, second = client(), client()
    login(first, github, "admin")
    login(second, github, "admin")
    old = first.cookies.get(service._name("session"))
    assert first.post("/api/session/logout", headers=csrf(first)).status_code == 204
    assert first.get("/api/session").status_code == 401
    assert second.get("/api/session").status_code == 200
    with pytest.raises(AuthError):
        store.authenticate(old, service.config.session_idle_seconds)
    login(first, github, "admin")
    assert second.post("/api/session/logout-all", headers=csrf(second)).status_code == 204
    assert first.get("/api/session").status_code == 401
    assert second.get("/api/session").status_code == 401


def test_idle_and_absolute_expiry_with_real_routes(setup):
    service, github, _, clock, client, _ = setup
    user = client()
    login(user, github, "admin")
    clock[0] += service.config.session_idle_seconds
    assert user.get("/api/session").json()["detail"]["code"] == "session_expired"
    login(user, github, "admin")
    started = clock[0]
    while (
        clock[0]
        < started
        + service.config.session_absolute_seconds
        - service.config.session_idle_seconds / 2
    ):
        clock[0] += service.config.session_idle_seconds / 2
        assert user.get("/api/session").status_code == 200
    clock[0] = started + service.config.session_absolute_seconds
    assert user.get("/api/session").status_code == 401


def test_disable_immediately_blocks_two_devices_reenable_requires_new_login(setup):
    service, github, _, _, client, _ = setup
    admin, alice, _, a, _ = members(setup)
    device = client()
    login(device, github, "alice")
    old_tokens = [c.cookies.get(service._name("session")) for c in (alice, device)]
    response = admin.patch(
        "/api/admin/members/" + a["user_id"], json={"status": "disabled"}, headers=csrf(admin)
    )
    assert response.status_code == 200
    for c in (alice, device):
        assert c.get("/api/session").json()["detail"]["code"] == "member_disabled"
        assert c.get("/api/private/anything").status_code == 403
    assert login(client(), github, "alice").status_code == 403
    admin.patch(
        "/api/admin/members/" + a["user_id"], json={"status": "active"}, headers=csrf(admin)
    )
    for token in old_tokens:
        with pytest.raises(AuthError):
            service.store.authenticate(token, service.config.session_idle_seconds)
    response = login(alice, github, "alice")
    assert response.status_code == 200
    assert response.json()["member"]["user_id"] == a["user_id"]


def test_quota_zero_is_not_disable_and_policy_can_be_read_in_research_transaction(setup):
    service, _, store, _, _, _ = setup
    admin, alice, _, a, _ = members(setup)
    response = admin.patch(
        "/api/admin/members/" + a["user_id"],
        json={"daily_generation_limit": 0, "active_job_limit": 3},
        headers=csrf(admin),
    )
    assert response.status_code == 200
    assert alice.get("/api/session").status_code == 200
    with store.transaction() as connection:
        member = store.require_active_member(a["user_id"], connection=connection)
        assert member.daily_generation_limit == 0
        assert member.active_job_limit == 3
        assert member.status == "active"
    service.initialize()  # Does not reset quota or recreate sessions/members.
    assert alice.get("/api/session").json()["member"]["daily_generation_limit"] == 0


@pytest.mark.parametrize(
    "headers", [{}, {"Origin": "https://evil.test"}, {"Origin": "null"}, {"X-CSRF-Token": "bad"}]
)
def test_mutations_require_origin_and_session_bound_csrf(setup, headers):
    _, github, _, _, client, _ = setup
    user = client()
    login(user, github, "admin")
    response = user.post("/api/session/logout", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "csrf_failed"
    assert user.get("/api/session").status_code == 200


def test_csrf_cross_session_duplicates_and_foreign_host_rejected(setup):
    _, github, _, _, client, _ = setup
    user, other = client(), client()
    login(user, github, "admin")
    login(other, github, "admin")
    assert user.post("/api/session/logout", headers=csrf(other)).status_code == 403
    headers = csrf(user)
    assert (
        user.post(
            "/api/session/logout", headers={**headers, "Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    duplicate = list(headers.items()) + [("Origin", "https://evil.test")]
    assert user.post("/api/session/logout", headers=duplicate).status_code == 403
    assert user.get("/api/session", headers={"Host": "evil.test"}).status_code == 400


def test_member_management_is_admin_only_two_step_and_token_single_use(setup):
    _, github, _, clock, client, _ = setup
    admin, alice, _, a, _ = members(setup)
    assert alice.get("/api/admin/members").status_code == 403
    assert (
        alice.post(
            "/api/admin/members/resolve", json={"github_login": "outsider"}, headers=csrf(alice)
        ).status_code
        == 403
    )
    assert (
        alice.patch(
            "/api/admin/members/" + a["user_id"], json={"status": "active"}, headers=csrf(alice)
        ).status_code
        == 403
    )
    headers = csrf(admin)
    resolved = admin.post(
        "/api/admin/members/resolve",
        json={"github_login": "https://github.com/outsider"},
        headers=headers,
    ).json()
    assert resolved["identity"] == {"github_id": 401, "github_login": "outsider"}
    assert login(client(), github, "outsider").status_code == 403
    payload = {"confirmation_token": resolved["confirmation_token"]}
    assert admin.post("/api/admin/members", json=payload, headers=headers).status_code == 200
    assert admin.post("/api/admin/members", json=payload, headers=headers).status_code == 409
    assert admit(admin, "outsider")["github_id"] == 401
    resolved = admin.post(
        "/api/admin/members/resolve", json={"github_login": "bob"}, headers=headers
    ).json()
    clock[0] += resolved["expires_in"]
    assert (
        admin.post(
            "/api/admin/members",
            json={"confirmation_token": resolved["confirmation_token"]},
            headers=headers,
        ).status_code
        == 409
    )
    assert (
        admin.post(
            "/api/admin/members/resolve", json={"github_login": "unknown-user"}, headers=headers
        ).status_code
        == 503
    )


def test_duplicate_admission_does_not_reenable_disabled_member(setup):
    _, _, _, _, _, _ = setup
    admin, _, _, a, _ = members(setup)
    admin.patch(
        "/api/admin/members/" + a["user_id"], json={"status": "disabled"}, headers=csrf(admin)
    )
    duplicate = admit(admin, "alice")
    assert duplicate["user_id"] == a["user_id"]
    assert duplicate["status"] == "disabled"


@pytest.mark.parametrize(
    "payload",
    [
        {"is_admin": True},
        {"status": None},
        {"active_job_limit": 0},
        {"daily_generation_limit": -1},
        {"daily_generation_limit": True},
        {},
    ],
)
def test_unsafe_admin_payloads_rejected_without_echoing_input(setup, payload):
    _, github, _, _, client, _ = setup
    admin = client()
    admin_member = login(admin, github, "admin").json()["member"]
    response = admin.patch(
        "/api/admin/members/" + admin_member["user_id"],
        json={**payload, "private_injected": "DO-NOT-ECHO-SECRET"},
        headers=csrf(admin),
    )
    assert response.status_code == 422
    assert "DO-NOT-ECHO-SECRET" not in response.text


def test_last_admin_cannot_be_disabled_and_no_role_promotion_api(setup):
    _, github, _, _, client, _ = setup
    admin = client()
    member = login(admin, github, "admin").json()["member"]
    assert (
        admin.patch(
            "/api/admin/members/" + member["user_id"],
            json={"status": "disabled"},
            headers=csrf(admin),
        ).status_code
        == 409
    )
    assert (
        admin.patch(
            "/api/admin/members/" + member["user_id"], json={"is_admin": True}, headers=csrf(admin)
        ).status_code
        == 422
    )


def test_admin_payload_and_audit_have_no_private_content_or_authentication_secrets(setup, caplog):
    service, github, store, _, client, owners = setup
    caplog.set_level(logging.DEBUG, logger="sage_vllm_daily.workbench.auth")
    admin, alice, _, a, _ = members(setup)
    owners["secret-report"] = a["user_id"]
    alice.get("/api/private/secret-report")
    with store.transaction() as connection:
        connection.execute(
            "CREATE TABLE unrelated_private_studies(title TEXT,query TEXT,body TEXT)"
        )
        connection.execute(
            "INSERT INTO unrelated_private_studies VALUES (?,?,?)",
            ("UNIQUE-PRIVATE-TITLE", "UNIQUE-PRIVATE-QUERY", "UNIQUE-PRIVATE-BODY"),
        )
    response = admin.get("/api/admin/members")
    assert response.status_code == 200
    with store.connection() as connection:
        audit = json.dumps(connection.execute("SELECT * FROM wb_auth_audit").fetchall())
    for value in (
        "UNIQUE-PRIVATE-TITLE",
        "UNIQUE-PRIVATE-QUERY",
        "UNIQUE-PRIVATE-BODY",
        service.config.github_client_secret,
        alice.cookies.get(service._name("session")),
        *github.exchanges[-1],
    ):
        assert value not in response.text
        assert value not in audit
        assert value not in caplog.text


def test_missing_configuration_and_missing_dependency_never_create_admin_or_anonymous_identity(
    tmp_path,
):
    configs = [
        AuthConfig(ORIGIN),
        AuthConfig(ORIGIN, "client", "secret"),
        AuthConfig(ORIGIN, "client", bootstrap_github_id=101),
    ]
    for i, config in enumerate(configs):
        store = AuthStore(tmp_path / str(i) / "workbench.sqlite3")
        service = AuthService(config, store, ControlledGitHub())
        app = FastAPI()
        service.install(app)
        user = TestClient(app, base_url=ORIGIN)
        assert user.get("/auth/github/login").status_code == 503
        assert user.get("/api/session").status_code == 503
        with store.connection() as connection:
            assert connection.execute("SELECT count(*) FROM wb_auth_members").fetchone()[0] == 0
    app = FastAPI()

    @app.get("/protected")
    def protected(member: CurrentMember = Depends(require_member)):
        return member.public()

    assert TestClient(app).get("/protected").status_code == 503


def test_module_initialization_preserves_old_database_version_and_content(tmp_path):
    path = tmp_path / "shared.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=42")
        connection.execute("CREATE TABLE jobs(id TEXT,query TEXT)")
        connection.execute("INSERT INTO jobs VALUES ('legacy-anonymous','private-old-content')")
    store = AuthStore(path)
    store.initialize()
    store.initialize()
    with store.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (42,)
        assert connection.execute("SELECT * FROM jobs").fetchall() == [
            ("legacy-anonymous", "private-old-content")
        ]
        assert connection.execute("SELECT count(*) FROM wb_auth_members").fetchone() == (0,)


@pytest.mark.parametrize(
    "origin,dev",
    [
        ("http://public.test", False),
        ("http://public.test", True),
        ("https://a.test/path", False),
        ("https://user:pass@a.test", False),
        ("https://a.test/", False),
    ],
)
def test_fixed_origin_validation(origin, dev):
    with pytest.raises(ValueError):
        AuthConfig(origin, development_http=dev)


def test_explicit_loopback_http_mode_uses_different_cookie_name_and_config_hides_secret():
    config = AuthConfig(
        "http://localhost:8123",
        "client",
        "never-show-this",
        bootstrap_github_id=101,
        development_http=True,
    )
    assert config.cookie_prefix == "workbench_"
    assert "never-show-this" not in repr(config)


def test_auth_middleware_scrubs_outer_scope_but_callback_reads_private_query(setup):
    service, _, _, _, _, _ = setup
    outer = {
        "type": "http",
        "path": "/auth/github/callback",
        "query_string": b"code=SECRET-CODE&state=SECRET-STATE",
        "headers": [(b"host", b"workbench.example.test")],
    }
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["query_string"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        pass

    asyncio.run(AuthSecurityMiddleware(inner, service.config)(outer, receive, send))
    assert outer["query_string"] == b""
    assert seen == [b"code=SECRET-CODE&state=SECRET-STATE"]


def test_real_github_provider_requests_minimal_scope_pkce_and_rechecks_user(setup):
    service = setup[0]
    calls = []

    def transport(request):
        calls.append(request)
        if request.url.path == "/login/oauth/access_token":
            assert "client_secret=" not in str(request.url)
            body = parse_qs(request.content.decode())
            assert body["code_verifier"] == ["controlled-verifier"]
            assert body["redirect_uri"] == [service.config.callback_url]
            return httpx.Response(
                200, json={"access_token": "controlled-access-token", "token_type": "bearer"}
            )
        if request.url.path == "/user":
            assert request.headers["Authorization"] == "Bearer controlled-access-token"
            return httpx.Response(200, json={"id": 201, "login": "actual-login", "type": "User"})
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"id": 301, "login": "bob", "type": "User"})

    provider = GitHubClient(service.config, transport=httpx.MockTransport(transport))
    authorization = parse_qs(
        urlsplit(provider.authorization_url("state", "challenge")).query, keep_blank_values=True
    )
    assert authorization["scope"] == [""]
    assert authorization["code_challenge_method"] == ["S256"]
    actual = asyncio.run(provider.identity_from_code("controlled-code", "controlled-verifier"))
    assert actual == GitHubIdentity(201, "actual-login")
    assert asyncio.run(provider.resolve_identity("bob")) == GitHubIdentity(301, "bob")
    assert len(calls) == 3


@pytest.mark.parametrize(
    "payload",
    [
        {"error": "SECRET-REMOTE-ERROR"},
        {"access_token": "bad\r\ntoken"},
        [],
        {"access_token": None},
    ],
)
def test_provider_errors_are_sanitized(setup, payload):
    service = setup[0]
    provider = GitHubClient(
        service.config,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
    )
    with pytest.raises(GitHubUnavailable) as error:
        asyncio.run(provider.identity_from_code("SECRET-CODE", "SECRET-VERIFIER"))
    assert "SECRET" not in str(error.value)


def test_bootstrap_change_does_not_promote_someone_else_or_overwrite_member(setup):
    service, _, store, _, _, _ = setup
    with pytest.raises(ValueError):
        store.bootstrap_admin(replace(service.config, bootstrap_github_id=999))
    with store.connection() as connection:
        assert connection.execute(
            "SELECT github_id FROM wb_auth_members WHERE is_admin=1"
        ).fetchall() == [(101,)]


@pytest.mark.parametrize("target", ["//[broken", "//[::1", "https://[broken", "/%2f[broken"])
def test_malformed_redirect_authority_returns_safe_default(setup, target):
    _, github, _, _, client, _ = setup
    user = client()
    state = start(user, target)
    assert finish(user, github, state, "admin").headers["location"] == "/research"


@pytest.mark.parametrize(
    "payload",
    [
        {"status": None},
        {"active_job_limit": 0},
        {"daily_generation_limit": -1},
        {"daily_generation_limit": True},
        {"active_job_limit": 1.5},
        {},
    ],
)
def test_real_invalid_policy_values_rejected_without_other_invalid_fields(setup, payload):
    _, github, _, _, client, _ = setup
    admin = client()
    member = login(admin, github, "admin").json()["member"]
    response = admin.patch(
        "/api/admin/members/" + member["user_id"], json=payload, headers=csrf(admin)
    )
    assert response.status_code == 422
    assert admin.get("/api/session").json()["member"]["daily_generation_limit"] == 5


def test_invitation_confirmation_is_bound_to_resolving_admin(setup):
    service, github, store, _, client, _ = setup
    admin = client()
    login(admin, github, "admin")
    a = admit(admin, "alice")
    # Controlled operator setup only; production API has no role promotion operation.
    with store.transaction() as connection:
        connection.execute("UPDATE wb_auth_members SET is_admin=1 WHERE user_id=?", (a["user_id"],))
    second_admin = client()
    login(second_admin, github, "alice")
    confirmation = admin.post(
        "/api/admin/members/resolve", json={"github_login": "bob"}, headers=csrf(admin)
    ).json()["confirmation_token"]
    response = second_admin.post(
        "/api/admin/members", json={"confirmation_token": confirmation}, headers=csrf(second_admin)
    )
    assert response.status_code == 409
    assert (
        admin.post(
            "/api/admin/members", json={"confirmation_token": confirmation}, headers=csrf(admin)
        ).status_code
        == 200
    )


def test_future_auth_schema_is_rejected_before_any_database_changes(tmp_path):
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE wb_auth_schema(version INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO wb_auth_schema VALUES (2)")
    store = AuthStore(path)
    with pytest.raises(ValueError):
        store.initialize()
    with store.connection() as connection:
        assert connection.execute("SELECT version FROM wb_auth_schema").fetchall() == [(2,)]
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("wb_auth_schema",)]


def test_duplicate_session_cookies_do_not_select_a_convenient_identity(setup):
    service, github, _, _, client, _ = setup
    user = client()
    login(user, github, "admin")
    token = user.cookies.get(service._name("session"))
    response = user.get(
        "/api/session",
        headers={
            "Cookie": f"{service._name('session')}={token}; {service._name('session')}=invalid"
        },
    )
    assert response.status_code == 401


def test_mutating_request_input_limits_and_content_type(setup):
    _, github, _, _, client, _ = setup
    admin = client()
    login(admin, github, "admin")
    headers = csrf(admin)
    assert (
        admin.post("/api/admin/members/resolve", content="not-json", headers=headers).status_code
        == 415
    )
    response = admin.post(
        "/api/admin/members/resolve",
        content='{"github_login":"' + "x" * 5000 + '"}',
        headers={**headers, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    response = admin.post(
        "/api/admin/members/resolve",
        content='{"github_login":',
        headers={**headers, "Content-Type": "application/json"},
    )
    assert response.status_code == 422


def test_member_list_pagination_has_no_private_columns(setup):
    admin, _, _, _, _ = members(setup)
    first = admin.get("/api/admin/members?limit=1").json()
    assert len(first["members"]) == 1
    assert first["next_offset"] == 1
    second = admin.get("/api/admin/members?limit=1&offset=1").json()
    assert first["members"][0]["user_id"] != second["members"][0]["user_id"]
    allowed = {
        "user_id",
        "github_id",
        "github_login",
        "is_admin",
        "status",
        "daily_generation_limit",
        "active_job_limit",
        "created_at",
        "last_login_at",
    }
    assert set(first["members"][0]) == allowed
