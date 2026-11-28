"""Local-only browser acceptance harness; NOT a production entry or login mode."""

import argparse
import html
import secrets
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from workbench_acceptance_support import ControlledGitHub, controlled_pdf, controlled_report

from sage_vllm_daily.workbench.app import create_app
from sage_vllm_daily.workbench.auth import AuthConfig
from sage_vllm_daily.workbench.config import WorkbenchConfig
from sage_vllm_daily.workbench.logging import log_configuration


class BrowserAuthConfig(AuthConfig):
    """Keep concurrent local preview ports from replacing each other's cookies."""

    @property
    def cookie_prefix(self):
        port = urlsplit(self.workbench_origin).port
        if not self.development_http or port is None:
            raise ValueError("browser acceptance cookies require an explicit loopback HTTP port")
        return f"workbench_acceptance_{port}_"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18767)
    args = parser.parse_args()
    if (
        not args.state_dir.is_absolute()
        or args.state_dir.exists()
        or not 1024 <= args.port <= 65535
    ):
        parser.error("use a new explicit isolated state directory and a valid loopback port")
    origin = f"http://127.0.0.1:{args.port}"

    class BrowserGitHub(ControlledGitHub):
        def authorization_url(self, state, challenge):
            return origin + "/controlled/authorize?" + urlencode({"state": state})

    provider = BrowserGitHub()
    config = WorkbenchConfig(
        origin, args.state_dir, web_dir=args.web_dir, allow_loopback_http=True, minimum_free_bytes=0
    )
    auth = BrowserAuthConfig(
        origin,
        "controlled-browser-client",
        "controlled-browser-secret",
        bootstrap_github_id=1101,
        development_http=True,
        default_daily_generation_limit=50,
        default_active_job_limit=3,
    )
    sequence = [0]

    def query(text, *, days, progress):
        progress("synthesizing")
        time.sleep(1.2)
        sequence[0] += 1
        if text.startswith("FAIL"):
            raise RuntimeError("controlled generation failure")
        return controlled_report(text, sequence[0])

    workbench = create_app(
        config=config, auth_config=auth, github=provider, query=query, pdf_renderer=controlled_pdf
    )

    @asynccontextmanager
    async def lifespan(parent):
        async with workbench.router.lifespan_context(workbench):
            store = workbench.state.workbench_auth.store
            with store.connection() as connection:
                admin_id = connection.execute(
                    "SELECT user_id FROM wb_auth_members WHERE is_admin=1"
                ).fetchone()[0]
            for account in ("alice", "bob"):
                token = store.invitation(admin_id, provider.accounts[account], 300)
                store.admit(admin_id, token, auth)
            yield

    parent = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @parent.get("/controlled/authorize")
    def authorize(state: str):
        links = []
        for account in ("alice", "bob", "admin", "outsider"):
            destination = "/controlled/complete?" + urlencode({"state": state, "account": account})
            links.append(
                f'<p><a href="{html.escape(destination, quote=True)}">受控账号 {account}</a></p>'
            )
        return HTMLResponse(
            '<!doctype html><meta charset="utf-8"><h1>受控验收提供者</h1>'
            "<p>仅本机测试。此步骤不是真实 GitHub OAuth，不连接生产数据。</p>" + "".join(links),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @parent.get("/controlled/complete")
    def complete(state: str, account: str):
        if account not in provider.accounts:
            return HTMLResponse("Unknown controlled identity", status_code=400)
        code = secrets.token_urlsafe(24)
        provider.codes[code] = provider.accounts[account]
        return RedirectResponse(
            "/auth/github/callback?" + urlencode({"state": state, "code": code}), status_code=303
        )

    parent.mount("/", workbench)
    import uvicorn

    uvicorn.run(
        parent,
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
        log_config=log_configuration(),
    )


if __name__ == "__main__":
    main()
