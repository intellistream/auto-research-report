"""Pure arXiv query planning: no HTTP, no model calls."""

import hashlib
import re
from dataclasses import dataclass
from datetime import date, timedelta, timezone

from sage_vllm_daily.collectors.snapshot import daily_window


@dataclass(frozen=True)
class ArxivQuery:
    query_id: str
    keyword: str
    expression: str
    page_size: int

    def params(self, start: int = 0) -> dict:
        if start < 0:
            raise ValueError("start must be non-negative")
        return {
            "search_query": self.expression,
            "start": start,
            "max_results": self.page_size,
            "sortBy": "submittedDate",
            "sortOrder": "ascending",
        }


def build_query_plan(
    day: date,
    keywords: tuple[str, ...],
    categories: tuple[str, ...] = (),
    page_size: int = 100,
) -> list[ArxivQuery]:
    if not keywords:
        raise ValueError("At least one keyword is required")
    if type(page_size) is not int or not 1 <= page_size <= 2000:
        raise ValueError("page_size must be between 1 and 2000")

    start, end = daily_window(day)
    start_utc = start.astimezone(timezone.utc)
    last_minute = end.astimezone(timezone.utc) - timedelta(minutes=1)

    date_clause = f"submittedDate:[{start_utc:%Y%m%d%H%M} TO {last_minute:%Y%m%d%H%M}]"

    clean_categories = []
    for category in categories:
        if not re.fullmatch(r"[A-Za-z0-9.-]+", category):
            raise ValueError(f"Invalid category: {category!r}")
        if category in clean_categories:
            raise ValueError("Duplicate category")
        clean_categories.append(category)

    category_clause = ""
    if clean_categories:
        alternatives = " OR ".join(f"cat:{c}" for c in clean_categories)
        category_clause = f" AND ({alternatives})"

    queries = []
    seen = set()

    for keyword in keywords:
        term = keyword.strip()
        if not term or any(c in term for c in '"\r\n'):
            raise ValueError(f"Invalid keyword: {keyword!r}")

        identity = term.casefold()
        if identity in seen:
            raise ValueError("Duplicate keyword")
        seen.add(identity)

        expression = f'(all:"{term}"){category_clause} AND {date_clause}'
        digest = hashlib.sha256(expression.encode("utf-8")).hexdigest()[:16]

        queries.append(
            ArxivQuery(
                query_id=f"arxiv-query:{digest}",
                keyword=term,
                expression=expression,
                page_size=page_size,
            )
        )

    return queries
