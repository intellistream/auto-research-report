"""A public or tampered build must not become the private workbench."""

import asyncio
import hashlib
import json
import os

import httpx
import pytest

from sage_vllm_daily.workbench.web import WorkbenchStaticFiles


def receipt(root):
    (root / "index.html").write_text("<html>controlled workbench build</html>")
    (root / "workbench-release.json").write_text(
        json.dumps(
            {
                "format": "research-workbench-web-v1",
                "api": "same-origin",
                "base": "/",
                "mode": "workbench",
                "sourceCommit": "a" * 40,
                "files": {
                    "index.html": hashlib.sha256((root / "index.html").read_bytes()).hexdigest()
                },
            }
        )
    )


def test_static_files_require_receipt_and_do_not_serve_unlisted_files(tmp_path):
    with pytest.raises(FileNotFoundError):
        WorkbenchStaticFiles(tmp_path)
    receipt(tmp_path)
    (tmp_path / "secret.sqlite3").write_text("PRIVATE")
    app = WorkbenchStaticFiles(tmp_path)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://workbench.example"
        ) as client:
            assert (await client.get("/")).status_code == 200
            for path in (
                "/secret.sqlite3",
                "/workbench-release.json",
                "/api/research/jobs",
                "/.env",
            ):
                # Mounting under FastAPI converts the explicit StaticFiles 404 to an HTTP response.
                from starlette.exceptions import HTTPException

                with pytest.raises(HTTPException) as caught:
                    await client.get(path)
                assert caught.value.status_code == 404

    asyncio.run(check())
    (tmp_path / "index.html").write_text("<html>tampered</html>")
    with pytest.raises(ValueError):
        WorkbenchStaticFiles(tmp_path)


@pytest.mark.skipif(
    os.name != "posix", reason="POSIX symlink fixture; private deployment runs in Linux/WSL"
)
def test_static_files_reject_symlinks_and_public_modes(tmp_path):
    receipt(tmp_path)
    path = tmp_path / "workbench-release.json"
    data = json.loads(path.read_text())
    data["mode"] = "public"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        WorkbenchStaticFiles(tmp_path)
    data["mode"] = "workbench"
    (tmp_path / "copy.html").symlink_to(tmp_path / "index.html")
    data["files"]["copy.html"] = data["files"]["index.html"]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        WorkbenchStaticFiles(tmp_path)
