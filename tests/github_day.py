"""A frozen day of GitHub search results, served the way the real API serves it.

The fixtures under `tests/fixtures/github/` hold what four date-qualified searches
returned for one day, deduplicated by pull request, plus the number list of each
qualifier. This module turns that into an `httpx.MockTransport` handler so the real
collector can be driven offline.

Two things it deliberately reproduces, because the cost numbers depend on them:

* **each qualifier returns only its own candidates.** A request for `created:` must not
  see the `updated:` sweep's results; sharing one list across all four inflates every
  count and hides the fact that the `updated` sweep dominates.
* **paging is by `Link` header** (`per_page` items per response), which is how the
  collector advances. Serving everything in one response would skip the pagination
  path entirely.

Everything here is a *simulation over archived bytes*. No request leaves the machine.
"""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import parse_qs, urlparse

import httpx

_QUALIFIER = re.compile(r"\bis:pr\s+(?:is:merged\s+)?(created|merged|closed|updated):")


def _qualifier(query: str) -> str | None:
    match = _QUALIFIER.search(query or "")
    return match.group(1) if match else None


def pr_payload(row: dict, repository: str = "vllm-project/vllm") -> dict:
    """The `/repos/{r}/pulls/{n}` shape for one search item.

    `html_url` has to agree with `repository`: the normalizer rejects a record whose URL
    names a different repository than its metadata.
    """
    return {
        "number": row["number"],
        "node_id": f"PR_{row['number']}",
        "title": row.get("title") or "",
        "body": row.get("body") or "",
        "html_url": row.get("html_url") or f"https://github.com/{repository}/pull/{row['number']}",
        "user": {"login": "dev"},
        "draft": bool(row.get("draft")),
        "state": row.get("state") or "closed",
        # Synthetic rows carry no timestamps; the window is 2026-11-03, so defaulting
        # into it keeps them usable without pretending they came from the API.
        "merged_at": row.get("merged_at", "2026-11-03T08:00:00Z"),
        "closed_at": row.get("closed_at", "2026-11-03T08:00:00Z"),
        "created_at": row.get("created_at", "2026-11-03T01:00:00Z"),
        "updated_at": row.get("updated_at", "2026-11-03T09:00:00Z"),
        # Real API shape on purpose: the gate has to read objects, not strings.
        "labels": [{"name": name} for name in row.get("labels") or []],
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }


class FrozenDay:
    """Serve one archived day: search pages, pull details, and empty list endpoints."""

    def __init__(self, payload: dict, *, per_page: int = 100, fail_numbers=()):
        self.per_page = per_page
        self.fail_numbers = set(fail_numbers)
        self.items = {int(row["number"]): row for row in payload["items"]}
        self.queries = {
            qualifier: [int(number) for number in numbers]
            for qualifier, numbers in payload.get("queries", {}).items()
        }
        self.calls = Counter()
        self.search_pages = Counter()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        params = {key: value[0] for key, value in parse_qs(url.query).items()}
        if url.path == "/search/issues":
            return self._search(params)
        if url.path.startswith("/repos/") and "/pulls/" in url.path:
            return self._pull(url.path)
        self.calls["list"] += 1
        return httpx.Response(200, json=[])

    def _search(self, params: dict) -> httpx.Response:
        qualifier = _qualifier(params.get("q", ""))
        numbers = list(self.queries.get(qualifier, [])) if qualifier else []
        page = int(params.get("page", 1))
        self.calls["search"] += 1
        self.search_pages[qualifier] += 1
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
                f"<https://api.github.com/search/issues?q={params.get('q', '')}"
                f'&per_page={self.per_page}&page={page + 1}>; rel="next"'
            )
        return httpx.Response(200, json=body, headers=headers)

    def _pull(self, path: str) -> httpx.Response:
        repository = path.split("/repos/", 1)[-1].rsplit("/pulls/", 1)[0]
        tail = path.rsplit("/", 1)[-1]
        if not tail.isdigit():
            # timeline, comments, reviews, review comments, commits, files
            self.calls["list"] += 1
            return httpx.Response(200, json=[])
        number = int(tail)
        self.calls["pull"] += 1
        row = self.items.get(number)
        if row is None or number in self.fail_numbers:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=pr_payload(row, repository))
