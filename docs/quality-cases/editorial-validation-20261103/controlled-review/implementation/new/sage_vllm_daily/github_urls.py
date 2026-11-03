"""Normalize GitHub's numeric repository pagination alias after identity checks."""

import httpx


def pagination_url(target: str, endpoint: str, repository_id: int | None = None) -> str:
    url = httpx.URL(target)
    expected = httpx.URL(
        endpoint if endpoint.startswith("https://") else "https://api.github.com" + endpoint
    )
    if (
        url.scheme != "https"
        or url.host != "api.github.com"
        or url.port not in (None, 443)
        or url.username
        or url.password
        or url.fragment
    ):
        raise ValueError("Invalid pagination origin")
    if url.path == expected.path:
        return str(url)
    parts = expected.path.split("/")
    if (
        len(parts) < 5
        or parts[1] != "repos"
        or type(repository_id) is not int
        or repository_id <= 0
    ):
        raise ValueError("Unverified pagination repository")
    alias = f"/repositories/{repository_id}/" + "/".join(parts[4:])
    if url.path != alias:
        raise ValueError("Pagination changed resource")
    return str(url.copy_with(path=expected.path))


def base_repository_id(pull: dict, repository: str) -> int | None:
    base = (pull.get("base") or {}).get("repo") or {}
    identity = base.get("id")
    return (
        identity
        if base.get("full_name") == repository and type(identity) is int and identity > 0
        else None
    )
