"""Search discovery plus bounded REST evidence retrieval; no relevance filtering."""

import time
from collections import deque
from datetime import timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from sage_vllm_daily.retrieval.contracts import CollectionBundle, Failure, GitHubSource, QueryTrace
from sage_vllm_daily.retrieval.github_normalize import candidate_queries, normalize
from sage_vllm_daily.retrieval.http import ArchivedHTTP, CollectionError, next_link, utcnow

LIMITATIONS = [
    "complete means the declared request plan completed, not exhaustive historical GitHub coverage.",
    "Search indexing delays and mutable paginated data can omit records; deleted objects cannot be recovered.",
    "PR body, comments, labels and status are captured state; historical text is not reconstructed.",
    "Commit dates are not PR push times; force-pushed-away commits may be absent.",
    "Latest updated/closed timestamps do not enumerate all earlier edits or close/reopen transitions.",
]


class GitHubCollector:
    def __init__(self, request, root, http, started):
        self.request, self.root, self.http, self.started = request, root, http, started
        self.queries, self.failures = [], []
        self.pages = self.splits = 0

    def fail(self, scope, exc):
        self.failures.append(
            Failure(
                source_type="github",
                scope=scope,
                code=exc.code,
                message=exc.code.replace("_", " "),
                response_id=exc.response_id,
            )
        )

    def page(self, path, params=None):
        if self.pages >= self.request.budget.max_pages:
            raise CollectionError("page_budget")
        result = self.http.get(path, params)
        self.pages += 1
        return result

    def search(self, repository, qualifier, start, end, parent=None):
        trace = QueryTrace(
            query_id=f"q{len(self.queries) + 1:05d}",
            repository=repository,
            qualifier=qualifier,
            start=start,
            end_inclusive=end,
            parent_id=parent,
        )
        self.queries.append(trace)

        def stamp(value):
            return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        query = f"repo:{repository} is:pr {qualifier}:{stamp(start)}..{stamp(end)}"
        target, params = (
            "/search/issues",
            {"q": query, "per_page": 100, "sort": "created", "order": "asc"},
        )
        seen_links, seen_items = set(), set()
        try:
            while target:
                if target in seen_links:
                    raise CollectionError("pagination_cycle")
                seen_links.add(target)
                payload, raw = self.page(target, params)
                trace.response_ids.append(raw.response_id)
                trace.pages += 1
                if (
                    not isinstance(payload, dict)
                    or not isinstance(payload.get("total_count"), int)
                    or not isinstance(payload.get("incomplete_results"), bool)
                    or not isinstance(payload.get("items"), list)
                ):
                    raise CollectionError("invalid_search_shape", raw.response_id)
                count = payload["total_count"]
                if trace.total_count is not None and trace.total_count != count:
                    raise CollectionError("search_count_changed", raw.response_id)
                trace.total_count = count
                trace.incomplete_results |= payload["incomplete_results"]
                trace.fetched += len(payload["items"])
                for item in payload["items"]:
                    if not isinstance(item, dict) or not isinstance(item.get("number"), int):
                        raise CollectionError("invalid_search_item", raw.response_id)
                    seen_items.add(item["number"])
                if count > 1000 or trace.incomplete_results:
                    seconds = int((end - start).total_seconds())
                    if seconds < 1 or self.splits >= self.request.budget.max_query_splits:
                        raise CollectionError("search_truncated", raw.response_id)
                    self.splits += 1
                    middle = start + timedelta(seconds=seconds // 2)
                    trace.status = "split"
                    self.search(repository, qualifier, start, middle, trace.query_id)
                    self.search(
                        repository, qualifier, middle + timedelta(seconds=1), end, trace.query_id
                    )
                    return
                target, params = next_link(raw, "/search/issues"), None
            if len(seen_items) != trace.total_count:
                raise CollectionError("search_count_mismatch")
            trace.status = "complete"
        except CollectionError as exc:
            trace.status = "partial"
            self.fail(trace.query_id, exc)

    def lists(self, path):
        target, params, seen = path, {"per_page": 100}, set()
        count = 0
        while target:
            if target in seen:
                raise CollectionError("pagination_cycle")
            seen.add(target)
            payload, raw = self.page(target, params)
            if not isinstance(payload, list):
                raise CollectionError("invalid_list_shape", raw.response_id)
            count += len(payload)
            if path.endswith("/commits") and count >= 250:
                raise CollectionError("commit_history_limit", raw.response_id)
            target, params = next_link(raw, path), None

    def bundle(self):
        return CollectionBundle(
            run_id=self.run_id,
            request=self.request,
            started_at=self.started,
            finished_at=self.http.now(),
            queries=self.queries,
            raw_responses=self.http.responses,
            failures=self.failures,
            coverage_limitations=LIMITATIONS,
            authentication_mode="token" if self.http.token else "anonymous",
            statistics={
                "requests": len(self.http.responses),
                "pages": self.pages,
                "raw_bytes": self.http.bytes,
                "query_splits": self.splits,
            },
        )

    def run(self):
        self.run_id = uuid4().hex[:12]
        start = self.request.window.start.astimezone(timezone.utc).replace(microsecond=0)
        end = self.request.window.end_exclusive.astimezone(timezone.utc).replace(microsecond=0)
        for source in self.request.sources:
            if not isinstance(source, GitHubSource):
                self.failures.append(
                    Failure(
                        source_type=source.source_type,
                        scope=source.source_type,
                        code="adapter_not_installed",
                        message="arXiv adapter is delivered by issue #3",
                    )
                )
                continue
            for repository in source.repositories:
                for qualifier in ("created", "merged", "closed", "updated"):
                    upper = self.started.replace(microsecond=0) if qualifier == "updated" else end
                    self.search(repository, qualifier, start, upper)
        provisional = self.bundle()
        candidates = candidate_queries(provisional, self.root)
        lifecycle_queries = {q.query_id for q in self.queries if q.qualifier != "updated"}

        def priority(key):
            return (not bool(candidates[key] & lifecycle_queries), -key[1])

        queues = {
            repo: deque(sorted((key for key in candidates if key[0] == repo), key=priority))
            for repo in sorted({key[0] for key in candidates})
        }
        ordered = []
        while any(queues.values()):
            for queue in queues.values():
                if queue:
                    ordered.append(queue.popleft())
        for index, (repository, number) in enumerate(ordered):
            scope = f"github:pull:{repository}:{number}"
            if index >= self.request.budget.max_records:
                self.fail(scope, CollectionError("record_budget"))
                continue
            path = f"/repos/{repository}/pulls/{number}"
            try:
                payload, raw = self.http.get(path)
                if not isinstance(payload, dict):
                    raise CollectionError("invalid_pr_shape", raw.response_id)
            except CollectionError as exc:
                self.fail(scope, exc)
                continue
            for endpoint in (
                f"/repos/{repository}/issues/{number}/timeline",
                f"/repos/{repository}/issues/{number}/comments",
                path + "/reviews",
                path + "/comments",
                path + "/commits",
            ):
                try:
                    self.lists(endpoint)
                except CollectionError as exc:
                    self.fail(scope + ":" + endpoint.rsplit("/", 1)[-1], exc)
        provisional = self.bundle()
        records, events, materials, discoveries, failures = normalize(provisional, self.root)
        all_failures = [*self.failures, *failures]
        # Any completed scope or useful record makes a failed run partial rather than empty success.
        status = (
            "complete"
            if not all_failures
            else (
                "partial"
                if records or any(q.status == "complete" for q in self.queries)
                else "failed"
            )
        )
        return CollectionBundle.model_validate(
            {
                **provisional.model_dump(),
                "records": records,
                "events": events,
                "materials": materials,
                "discoveries": discoveries,
                "failures": all_failures,
                "status": status,
            }
        )


def collect_github(request, root: Path, *, client=None, now=utcnow, sleep=time.sleep):
    started = now()
    if request.window.end_exclusive > started:
        raise ValueError("Window must end before collection starts")
    own_client = client is None
    client = client or httpx.Client()
    try:
        http = ArchivedHTTP(request, root, client=client, now=now, sleep=sleep)
        return GitHubCollector(request, root, http, started).run()
    finally:
        if own_client:
            client.close()
