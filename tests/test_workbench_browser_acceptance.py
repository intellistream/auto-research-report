"""Real session isolation between concurrent controlled loopback preview ports."""

import pytest

pytest.importorskip("sage_vllm_daily.workbench.auth.service", reason="Requires T01 PR #84")
pytest.importorskip("sage_vllm_daily.workbench.research.storage", reason="Requires T02 PR #85")

from fastapi.testclient import TestClient
from serve_workbench_acceptance import BrowserAuthConfig
from workbench_acceptance_support import (
    ControlledGeneration,
    ControlledGitHub,
    controlled_pdf,
    login,
)

from sage_vllm_daily.workbench.app import create_app
from sage_vllm_daily.workbench.config import WorkbenchConfig


def test_two_preview_ports_keep_independent_real_sessions(tmp_path):
    def preview(port):
        origin = f"http://127.0.0.1:{port}"
        provider = ControlledGitHub()
        app = create_app(
            config=WorkbenchConfig(
                origin,
                tmp_path / f"preview-{port}",
                allow_loopback_http=True,
                minimum_free_bytes=0,
            ),
            auth_config=BrowserAuthConfig(
                origin,
                "controlled-client",
                "controlled-secret",
                bootstrap_github_id=1101,
                development_http=True,
            ),
            github=provider,
            query=ControlledGeneration(),
            pdf_renderer=controlled_pdf,
        )
        return app, provider, origin

    app_a, github_a, origin_a = preview(18770)
    app_b, github_b, origin_b = preview(18771)
    with (
        TestClient(app_a, base_url=origin_a, follow_redirects=False) as first,
        TestClient(app_b, base_url=origin_b, follow_redirects=False) as second,
    ):
        first_session = login(first, github_a, "admin").json()
        second.cookies.update(first.cookies)
        assert second.get("/api/session").status_code == 401
        second_session = login(second, github_b, "admin").json()

        # Share one host cookie jar, as a browser does for different TCP ports.
        first.cookies.update(second.cookies)
        assert first.get("/api/session").json()["member"] == first_session["member"]
        assert second.get("/api/session").json()["member"] == second_session["member"]
        assert first_session["member"]["user_id"] != second_session["member"]["user_id"]

        assert (
            first.post(
                "/api/session/logout",
                headers={"Origin": origin_a, "X-CSRF-Token": first_session["csrf_token"]},
            ).status_code
            == 204
        )
        assert first.get("/api/session").status_code == 401
        second.cookies.update(first.cookies)
        assert second.get("/api/session").json()["member"] == second_session["member"]
        assert (
            second.post(
                "/api/session/logout",
                headers={"Origin": origin_b, "X-CSRF-Token": second_session["csrf_token"]},
            ).status_code
            == 204
        )
