"""The private entry protects HTTP independently of either feature router."""

import asyncio
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from sage_vllm_daily.workbench.config import WorkbenchConfig
from sage_vllm_daily.workbench.security import RequestBoundary


def test_configuration_fails_closed(tmp_path):
    for origin in (
        "",
        "https://example.org/path",
        "https://*.example.org",
        "https://x.trycloudflare.com",
        "http://example.org",
        "https://user:secret@example.org",
        "https://example.org?secret=x",
    ):
        with pytest.raises(ValueError):
            WorkbenchConfig(origin, tmp_path)
    with pytest.raises(ValueError):
        WorkbenchConfig("https://example.org", Path("relative"))
    with pytest.raises(ValueError):
        WorkbenchConfig(
            "https://example.org", tmp_path / "public/data", web_dir=tmp_path / "public"
        )
    assert (
        WorkbenchConfig("http://127.0.0.1:18080", tmp_path, allow_loopback_http=True).host
        == "127.0.0.1:18080"
    )
    with pytest.raises(ValueError):
        WorkbenchConfig.from_env(
            {
                "WORKBENCH_ORIGIN": "https://example.org",
                "WORKBENCH_DATA_DIR": str(tmp_path),
                "WORKBENCH_MAINTENANCE": "yes",
            }
        )


def test_request_boundary_blocks_old_paths_body_bypasses_and_leaking_errors(tmp_path, caplog):
    async def endpoint(request: Request):
        if request.url.path == "/explode":
            raise RuntimeError("PRIVATE_QUERY_COOKIE_ACCESS_TOKEN")
        if request.method == "POST":
            return JSONResponse({"size": len(await request.body())})
        response = JSONResponse({"ok": True})
        response.set_cookie("first", "a")
        response.set_cookie("second", "b")
        return response

    inner = Starlette(
        routes=[Route("/{path:path}", endpoint, methods=["GET", "POST", "HEAD", "DELETE"])]
    )
    app = RequestBoundary(inner, config=WorkbenchConfig("https://workbench.example", tmp_path))

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.example"
        ) as client:
            for path in (
                "/api/research/jobs",
                "/api/research/jobs/fake",
                "/api/research/jobs/fake/report.html?download=1",
                "/api/research/jobs/fake/report.pdf",
                "/api/research/jobs/fake/report.json",
                "/docs",
                "/openapi.json",
            ):
                result = await client.get(path)
                assert result.status_code == 404
                assert result.headers["cache-control"] == "no-store"
            assert (await client.get("/", headers={"Host": "attacker.example"})).status_code == 400
            assert (await client.post("/api/research/studies", json={})).status_code == 403
            assert (
                await client.post("/", json={}, headers={"Origin": "https://evil.example"})
            ).status_code == 403
            assert (
                await client.post(
                    "/", content=b"x" * 17000, headers={"Origin": "https://workbench.example"}
                )
            ).status_code == 413

            async def chunks():
                yield b"x" * 9000
                yield b"x" * 9000

            assert (
                await client.post(
                    "/", content=chunks(), headers={"Origin": "https://workbench.example"}
                )
            ).status_code == 413
            assert (
                await client.post(
                    "/", content=b"ok", headers={"Origin": "https://workbench.example"}
                )
            ).json() == {"size": 2}
            response = await client.get("/")
            assert len(response.headers.get_list("set-cookie")) == 2
            assert "frame-ancestors 'self'" in response.headers["content-security-policy"]
            failure = await client.get("/explode?code=SECRET_AUTH_CODE")
            assert failure.status_code == 500
            assert "PRIVATE_QUERY_COOKIE_ACCESS_TOKEN" not in failure.text
            assert failure.headers["cache-control"] == "no-store"

    asyncio.run(exercise())
    assert "PRIVATE_QUERY_COOKIE_ACCESS_TOKEN" not in caplog.text
    assert "SECRET_AUTH_CODE" not in caplog.text
