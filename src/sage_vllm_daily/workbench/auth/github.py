"""Minimal GitHub web OAuth; tokens are neither persisted nor logged."""

from urllib.parse import urlencode

import httpx

from .models import GitHubIdentity, github_login


class GitHubUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("GitHub identity verification unavailable")


class GitHubClient:
    def __init__(self, config, *, transport=None):
        self.config = config
        self.transport = transport

    def authorization_url(self, state, challenge):
        return "https://github.com/login/oauth/authorize?" + urlencode(
            {
                "client_id": self.config.github_client_id,
                "redirect_uri": self.config.callback_url,
                "scope": "",  # Public identity only; no repository or email scope.
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )

    def _client(self):
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=15,
            follow_redirects=False,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "research-workbench"},
        )

    @staticmethod
    def _identity(payload):
        if not isinstance(payload, dict) or payload.get("type") != "User":
            raise ValueError("invalid GitHub identity")
        return GitHubIdentity(payload.get("id"), payload.get("login"))

    async def identity_from_code(self, code, verifier):
        try:
            async with self._client() as client:
                result = await client.post(
                    "https://github.com/login/oauth/access_token",
                    headers={"Accept": "application/json"},
                    data={
                        "client_id": self.config.github_client_id,
                        "client_secret": self.config.github_client_secret,
                        "code": code,
                        "redirect_uri": self.config.callback_url,
                        "code_verifier": verifier,
                    },
                )
                result.raise_for_status()
                payload = result.json()
                token = payload.get("access_token") if isinstance(payload, dict) else None
                if (
                    not isinstance(token, str)
                    or not 1 <= len(token) <= 4096
                    or not token.isascii()
                    or any(c.isspace() for c in token)
                ):
                    raise ValueError("invalid token response")
                # Identity is always re-read; neither request hints nor cached login names identify a member.
                result = await client.get(
                    "https://api.github.com/user", headers={"Authorization": "Bearer " + token}
                )
                result.raise_for_status()
                return self._identity(result.json())
        except (httpx.HTTPError, ValueError, TypeError):
            raise GitHubUnavailable() from None

    async def resolve_identity(self, login):
        try:
            login = github_login(login)
            async with self._client() as client:
                result = await client.get("https://api.github.com/users/" + login)
                result.raise_for_status()
                return self._identity(result.json())
        except (httpx.HTTPError, ValueError, TypeError):
            raise GitHubUnavailable() from None
