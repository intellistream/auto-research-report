"""Serve the archived 2026-11-03 search day, and let everything else go to GitHub.

The screening experiments need a candidate set that does not change between arms. Replaying
the search responses from the capture does that; fetching detail and file listings live is
what gives a verification decision evidence the archive never held.

This module deliberately lives under ``scripts/`` and imports nothing from ``tests/``: an
experiment entry point that depends on the test suite cannot be run where the suite is not
installed, and changes to a fixture driver would silently change a published measurement.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "github"
CASES = {
    "vllm-project/vllm": "candidates-20261103.json",
    "vllm-project/vllm-ascend": "candidates-20261103-ascend.json",
}


def load_payloads():
    return {
        repository: json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        for repository, name in CASES.items()
    }


def github_token():
    """The token to authenticate with, or "" when the run must stay anonymous."""
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        return token
    try:
        return (
            subprocess.run(
                ["gh", "auth", "token"], capture_output=True, timeout=20, check=True
            )
            .stdout.decode("utf-8", "replace")
            .strip()
        )
    except Exception:  # noqa: BLE001 - an unauthenticated run is slow, not wrong
        return ""


class ArchivedSearch(httpx.BaseTransport):
    """Search answers from the archive; everything else from GitHub, unchanged.

    The collector signs its own requests from ``GITHUB_TOKEN``, so this only decides *where*
    a request goes. The repository is matched as a whole ``repo:`` qualifier: a substring test
    found ``vllm-project/vllm`` inside ``repo:vllm-project/vllm-ascend`` and served one
    repository's archive to the other, inventing candidates that do not exist.
    """

    def __init__(self, days, *, live=True):
        self.days = days
        self.live = live
        self._http = httpx.HTTPTransport(retries=1)
        self.routed = Counter()

    def handle_request(self, request):
        if request.url.path == "/search/issues":
            query = request.url.params.get("q", "")
            tokens = {
                token.split(":", 1)[1] for token in query.split() if token.startswith("repo:")
            }
            for repository, day in self.days.items():
                if repository in tokens:
                    self.routed["search"] += 1
                    return day(request)
            return httpx.Response(422, json={"message": "unarchived repository"})
        self.routed["live"] += 1
        if not self.live:
            return httpx.Response(503, json={"message": "network disabled"})
        return self._http.handle_request(request)


_QUALIFIER = re.compile(r"\bis:pr\s+(?:is:merged\s+)?(created|merged|closed|updated):")


class _ArchivedDay:
    """The search pages of one repository, served the way the API serves them.

    Two properties matter for the numbers: each qualifier returns only its own candidates,
    and paging advances by ``Link`` header, because that is how the collector walks.
    """

    def __init__(self, payload, *, per_page=100):
        self.per_page = per_page
        self.items = {int(row["number"]): row for row in payload["items"]}
        self.queries = {
            qualifier: [int(number) for number in numbers]
            for qualifier, numbers in payload.get("queries", {}).items()
        }
        self.calls = Counter()

    def __call__(self, request):
        params = dict(request.url.params)
        query = params.get("q", "")
        match = _QUALIFIER.search(query)
        qualifier = match.group(1) if match else None
        numbers = list(self.queries.get(qualifier, [])) if qualifier else []
        page = int(params.get("page", 1))
        self.calls[qualifier] += 1
        start = (page - 1) * self.per_page
        window = numbers[start : start + self.per_page]
        body = {
            "total_count": len(numbers),
            "incomplete_results": False,
            "items": [self.items[number] for number in window if number in self.items],
        }
        headers = {}
        if numbers and start + self.per_page < len(numbers):
            headers["link"] = (
                f"<https://api.github.com/search/issues?q={query}"
                f'&per_page={self.per_page}&page={page + 1}>; rel="next"'
            )
        return httpx.Response(200, json=body, headers=headers)


def days_from_payloads(payloads):
    return {repository: _ArchivedDay(payload) for repository, payload in payloads.items()}
