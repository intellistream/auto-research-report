"""Controlled identity and generation for T04; never imported by production."""

import secrets
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient

from sage_vllm_daily.workbench.app import create_app
from sage_vllm_daily.workbench.auth import AuthConfig, GitHubIdentity, GitHubUnavailable
from sage_vllm_daily.workbench.config import WorkbenchConfig

ORIGIN = "https://workbench.example.test"
STUDIES = "/api/research/studies"


class ControlledGitHub:
    def __init__(self):
        self.accounts = {
            "admin": GitHubIdentity(1101, "acceptance-admin"),
            "alice": GitHubIdentity(1201, "acceptance-alice"),
            "bob": GitHubIdentity(1301, "acceptance-bob"),
            "outsider": GitHubIdentity(1401, "acceptance-outsider"),
        }
        self.codes = {}

    def authorization_url(self, state, challenge):
        return "https://github.com/login/oauth/authorize?" + urlencode(
            {"state": state, "code_challenge": challenge}
        )

    async def identity_from_code(self, code, verifier):
        try:
            return self.codes.pop(code)
        except KeyError:
            raise GitHubUnavailable() from None

    async def resolve_identity(self, login):
        for account, identity in self.accounts.items():
            if login in {account, identity.github_login}:
                return identity
        raise GitHubUnavailable()


def controlled_report(query, version):
    return {
        "query": query,
        "title": query,
        "abstract": "受控验收生成内容",
        "asOf": "2026-11-28",
        "version": str(version),
        "revision": 1,
        "publication": {"notice": "受控验收资料，不是实际研究结论"},
        "methodology": {
            "type": "受控",
            "searchDate": "2026-11-28",
            "scope": "test",
            "searchStrategy": "controlled",
            "synthesis": "controlled",
            "inclusionCriteria": [],
            "exclusionCriteria": [],
        },
        "coverage": {
            "startDate": "2026-10-29",
            "endDate": "2026-11-28",
            "searchTerms": [],
            "sources": [],
        },
        "synthesisStatus": "insufficient_evidence",
        "review": {"status": "needs_revision"},
        "papers": [],
        "pullRequests": [],
        "references": [],
        "sections": [],
        "researchQuestions": [],
        "taxonomy": [],
        "gaps": [],
        "limitations": [],
    }


class ControlledGeneration:
    def __init__(self):
        self.calls = Counter()
        self.started = Event()
        self.release = Event()
        self.release.set()

    def __call__(self, query, *, days, progress):
        self.calls[query] += 1
        self.started.set()
        if query.startswith("HOLD"):
            if not self.release.wait(timeout=10):
                raise RuntimeError("controlled gate timed out")
        progress("analyzing")
        if query.startswith("FAIL_ONCE") and self.calls[query] == 1:
            raise RuntimeError("PRIVATE_EXCEPTION_MUST_NOT_APPEAR")
        return controlled_report(query, sum(self.calls.values()))


def controlled_pdf(report, output):
    # The actual renderer is used when the WSL host has the Windows CJK font.
    font = Path("/mnt/c/Windows/Fonts/simhei.ttf")
    if font.is_file():
        from sage_vllm_daily.topics.pdf import render_pdf

        render_pdf(report, output, font_path=font)
    else:
        output.write_bytes(b"%PDF-1.4\ncontrolled acceptance format\n%%EOF")


def login(client, provider, account):
    response = client.get("/auth/github/login", params={"return_to": "/#/research"})
    assert response.status_code == 302, response.text
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    code = secrets.token_urlsafe(24)
    provider.codes[code] = provider.accounts[account]
    response = client.get("/auth/github/callback", params={"state": state, "code": code})
    assert response.status_code == 303, response.text
    assert "code=" not in response.headers["location"]
    return client.get("/api/session")


def headers(client, key=None):
    response = client.get("/api/session")
    assert response.status_code == 200, response.text
    result = {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


def admit(admin, account):
    resolved = admin.post(
        "/api/admin/members/resolve", json={"github_login": account}, headers=headers(admin)
    )
    assert resolved.status_code == 200, resolved.text
    result = admin.post(
        "/api/admin/members",
        json={"confirmation_token": resolved.json()["confirmation_token"]},
        headers=headers(admin),
    )
    assert result.status_code == 200, result.text
    return result.json()["member"]


def study(client, name="PRIVATE_STUDY_NAME_T04", key=None):
    response = client.post(
        STUDIES, json={"name": name}, headers=headers(client, key or secrets.token_hex(16))
    )
    assert response.status_code in {200, 201}, response.text
    return response.json()


def job(client, study_id, query="PRIVATE_QUERY_BODY_T04", key=None):
    response = client.post(
        f"{STUDIES}/{study_id}/jobs",
        json={"query": query, "days": 30},
        headers=headers(client, key or secrets.token_hex(16)),
    )
    assert response.status_code == 202, response.text
    return response.json()


def wait_job(client, study_id, job_id, status="complete"):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        response = client.get(f"{STUDIES}/{study_id}/jobs/{job_id}")
        assert response.status_code == 200, response.text
        value = response.json()
        if value["status"] == status:
            return value
        if value["status"] == "failed" and status != "failed":
            raise AssertionError(value)
        time.sleep(0.025)
    raise AssertionError("controlled worker did not reach expected state")


@dataclass
class Acceptance:
    app: object
    config: object
    auth_config: object
    provider: object
    generation: object
    clock: list
    admin: object
    alice: object
    bob: object
    alice_member: dict
    bob_member: dict

    def client(self):
        return TestClient(self.app, base_url=ORIGIN, follow_redirects=False)

    def policy(self, member, **values):
        response = self.admin.patch(
            f"/api/admin/members/{member['user_id']}", json=values, headers=headers(self.admin)
        )
        assert response.status_code == 200, response.text
        return response.json()["member"]


@contextmanager
def acceptance(directory, **options):
    clock = [1795838400.0]
    config = WorkbenchConfig(
        ORIGIN,
        directory / "data",
        minimum_free_bytes=options.pop("minimum_free_bytes", 0),
        **options,
    )
    auth_config = AuthConfig(
        ORIGIN,
        "controlled-client",
        "controlled-secret",
        bootstrap_github_id=1101,
        default_daily_generation_limit=100,
        default_active_job_limit=5,
    )
    provider = ControlledGitHub()
    generation = ControlledGeneration()
    app = create_app(
        config=config,
        auth_config=auth_config,
        github=provider,
        query=generation,
        pdf_renderer=controlled_pdf,
        clock=lambda: clock[0],
    )
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as admin:
        assert login(admin, provider, "admin").status_code == 200
        a, b = admit(admin, "alice"), admit(admin, "bob")
        alice = TestClient(app, base_url=ORIGIN, follow_redirects=False)
        bob = TestClient(app, base_url=ORIGIN, follow_redirects=False)
        assert login(alice, provider, "alice").status_code == 200
        assert login(bob, provider, "bob").status_code == 200
        try:
            yield Acceptance(
                app, config, auth_config, provider, generation, clock, admin, alice, bob, a, b
            )
        finally:
            generation.release.set()
            alice.close()
            bob.close()
