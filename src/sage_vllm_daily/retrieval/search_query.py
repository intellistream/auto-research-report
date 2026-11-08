"""The GitHub search query grammar, shared by the collector and by replay.

One module owns the mapping from a trace interval to a query string and back, so a
split tree and its replay cannot disagree about the protocol.

GitHub Search semantics, verified against the live API on 2026-11-06:

* ``merged:A..B`` includes **both** endpoints. ``merged:X..X`` returns the pull request
  merged at exactly ``X``; ``merged:X..X`` one second later returns nothing. A range is
  therefore inclusive on both ends.
* Two ``merged:`` qualifiers in one query do **not** intersect. GitHub discards the date
  constraint instead of narrowing it: for the 2026-11-03 Asia/Shanghai window,
  ``merged:>=S merged:<E`` returned 24,729 vLLM pull requests — effectively the whole
  merged history — while the single range returned 117. A range must be one qualifier.
* ``merged:<B`` (24,415) and ``merged:>=A`` (314) do work when used alone, but they
  cannot be combined either, for the same reason.

Consequence: the half-open business window ``[start, end)`` is expressed as the single
inclusive range ``start..(end - 1s)``. The window is second-granular, so subtracting one
second turns inclusive endpoints into exactly the half-open interval: a merge at
``end - 1s`` is admitted, a merge at ``end`` is not, and no second between the two is
lost. The collector and replay both derive the query end through :func:`search_end`,
which is what keeps the archived URL and the rebuilt trace identical by construction.

The search remains *discovery*: the pull request detail's ``merged_at`` is the admission
authority, because search indexing lags and because the search qualifier is applied to
the index snapshot rather than to the object being fetched.
"""

from datetime import datetime, timedelta, timezone

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(STAMP)


def search_end(end: datetime, *, exclusive: bool) -> datetime:
    """Translate a business interval end into the inclusive end GitHub needs."""
    return end - timedelta(seconds=1) if exclusive else end


def interval_end(end_exclusive: datetime, *, exclusive: bool) -> datetime:
    """The whole-second interval end both the collector and replay must agree on.

    Under the merged scope a sub-second end is rounded **up**, because search may then
    see a candidate merged inside the rounded second and the detail timestamp rejects it.
    Rounding down would lose that second of search coverage instead. The activity sweep
    keeps its historical truncation so existing archives still match.
    """
    end = end_exclusive.astimezone(timezone.utc)
    if exclusive and end.microsecond:
        return end.replace(microsecond=0) + timedelta(seconds=1)
    return end.replace(microsecond=0)


def build_query(repository, qualifier, start, end, *, exclusive) -> str:
    """Render the one query form this project emits.

    ``exclusive`` selects the half-open reading of ``end``; it never adds a second
    ``merged:`` qualifier, because a second one silently cancels the first.
    """
    upper = search_end(end, exclusive=exclusive)
    return f"repo:{repository} is:pr {qualifier}:{stamp(start)}..{stamp(upper)}"


def parse_query(url) -> tuple[str, str, datetime, datetime] | None:
    """Recover ``(repository, qualifier, start, inclusive_end)`` from an archived URL.

    Returns ``None`` for anything that is not a search request this project can have
    emitted. The inclusive end is returned as written in the URL; the caller compares it
    against the trace, which knows whether the endpoint is half-open.
    """
    import httpx

    parsed = httpx.URL(str(url))
    if parsed.path != "/search/issues":
        return None
    query = parsed.params.get("q", "")
    head = query.split(" is:pr ", 1)
    if len(head) != 2 or not head[0].startswith("repo:"):
        return None
    repository = head[0][len("repo:") :]
    for qualifier in ("created", "merged", "closed", "updated"):
        prefix = qualifier + ":"
        if not head[1].startswith(prefix):
            continue
        try:
            start, end = head[1][len(prefix) :].split("..", 1)
            return (
                repository,
                qualifier,
                datetime.strptime(start, STAMP).replace(tzinfo=timezone.utc),
                datetime.strptime(end, STAMP).replace(tzinfo=timezone.utc),
            )
        except ValueError:
            return None
    return None
