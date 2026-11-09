"""Search discovery plus bounded REST evidence retrieval; no relevance filtering."""

import time
from collections import defaultdict
from datetime import timedelta, timezone
from types import SimpleNamespace

import httpx

from sage_vllm_daily.github_urls import base_repository_id
from sage_vllm_daily.retrieval.candidate_policy import policy_limitations, select_candidates
from sage_vllm_daily.retrieval.contracts import QueryTrace
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github_normalize import (
    merged_in_window,
    normalize,
    scan_candidates,
)
from sage_vllm_daily.retrieval.http import ArchivedHTTP, CollectionError, next_link, utcnow
from sage_vllm_daily.retrieval.search_query import build_query, interval_end

LIMITATIONS = [
    "complete means the declared request plan completed, not exhaustive historical GitHub coverage.",
    "Search indexing delays and mutable paginated data can omit records; deleted objects cannot be recovered.",
    "PR body, comments, labels and status are captured state; historical text is not reconstructed.",
    "Commit dates are not PR push times; force-pushed-away commits may be absent.",
    "Latest updated/closed timestamps do not enumerate all earlier edits or close/reopen transitions.",
    "Patch text is archived only when archive_pull_files is set; GitHub exposes per-file patch fragments that may be truncated, and an absent patch cannot distinguish binary files from size limits.",
]

MERGED_SCOPE_LIMITATION = (
    "Discovery covers pull requests merged inside the reporting window only; same-day "
    "comments, reviews and commits on unmerged or earlier-merged pull requests are out "
    "of scope, so `complete` does not mean the repository was quiet."
)


class GitHubCollector:
    """GitHub adapter bound to one SourceSession; it never owns the run budget."""

    def __init__(
        self, session, *, client: httpx.Client, now=utcnow, sleep=time.sleep, reuse_roots=()
    ):
        self.session = session
        self.request = session.request
        self.root = session.root
        self.ledger = session.ledger
        self.started = session.started_at
        self.queries = session.queries
        self.http = ArchivedHTTP(
            session.request,
            session.root,
            client=client,
            ledger=session.ledger,
            recorder=session.recorder,
            now=now,
            sleep=sleep,
            reuse_roots=reuse_roots,
        )

    @property
    def merged_scope(self):
        return self.session.source.discovery_scope == "merged"

    def view(self):
        """Projection handed to GitHub-only normalization."""
        return SimpleNamespace(
            request=self.request,
            queries=self.queries,
            raw_responses=self.http.responses,
            failures=self.session.failures,
        )

    def page(self, path, params=None, *, query_id=None, offset=None):
        # One reservation per logical page, before the request; retries do not add pages.
        self.ledger.reserve_page()
        return self.http.get(path, params, query_id=query_id, page_offset=offset)

    def search(self, repository, qualifier, start, end, parent=None):
        """One search root or split child.

        ``end`` is the interval's business end: exclusive under the merged scope, which
        matches ``RetrievalRequest.window``, and inclusive for the legacy activity sweep,
        which is what those archives already record.
        """
        exclusive = self.merged_scope
        trace = QueryTrace(
            query_id=self.ledger.next_id("github", "query"),
            repository=repository,
            qualifier=qualifier,
            start=start,
            end_exclusive=end if exclusive else None,
            end_inclusive=None if exclusive else end,
            parent_id=parent,
        )
        self.queries.append(trace)

        query = build_query(repository, qualifier, start, end, exclusive=exclusive)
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
                payload, raw = self.page(
                    target, params, query_id=trace.query_id, offset=trace.pages
                )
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
                if count > self.session.source.split_threshold or trace.incomplete_results:
                    seconds = int((end - start).total_seconds())
                    # A half-open interval needs two whole seconds before both halves
                    # remain non-empty; the inclusive sweep only needs one.
                    if seconds < (2 if exclusive else 1):
                        raise CollectionError("search_truncated", raw.response_id)
                    try:
                        self.ledger.reserve_split()
                    except CollectionError:
                        raise CollectionError("search_truncated", raw.response_id) from None
                    middle = start + timedelta(seconds=seconds // 2)
                    trace.status = "split"
                    self.search(repository, qualifier, start, middle, trace.query_id)
                    self.search(
                        repository,
                        qualifier,
                        middle if exclusive else middle + timedelta(seconds=1),
                        end,
                        trace.query_id,
                    )
                    return
                target, params = next_link(raw, "/search/issues"), None
            if len(seen_items) != trace.total_count:
                raise CollectionError("search_count_mismatch")
            trace.status = "complete"
        except CollectionError as exc:
            trace.status = "partial"
            self.session.fail(trace.query_id, exc)

    def lists(self, path, *, query_id=None, repository_id=None):
        target, params, seen = path, {"per_page": 100}, set()
        count = 0
        index = 0
        while target:
            if target in seen:
                raise CollectionError("pagination_cycle")
            seen.add(target)
            payload, raw = self.page(target, params, query_id=query_id, offset=index)
            if not isinstance(payload, list):
                raise CollectionError("invalid_list_shape", raw.response_id)
            count += len(payload)
            index += 1
            if path.endswith("/commits") and count >= 250:
                raise CollectionError("commit_history_limit", raw.response_id)
            target, params = next_link(raw, path, repository_id=repository_id), None

    def _archive_screening_evidence(self, ordered):
        """Put the material behind every review decision into this archive.

        The screening plan fetches a detail, and a file listing, into its own directory.
        Without this step those bytes never reach the collection archive, so a later reader
        could not check the citation it is asked to trust — the plan directory is temporary
        by design.

        Every reviewed receipt is covered, not only the exclusions. A review that ends
        "relevant" or "still uncertain" carries citations too, and the ledger verifies those
        the same way; archiving only the exclusions made the ledger reject perfectly honest
        receipts for material nobody had copied.

        The fetch is served from the reuse archive in the normal flow, so it costs no
        network; when the evidence is missing anyway, the decision is recorded as a failure
        rather than left unprovable.
        """
        source = self.session.source
        if source.candidate_policy != "selected-v1":
            return
        for receipt in source.screening_receipts:
            if receipt.stage != "bounded_review" or not receipt.citations:
                continue
            repository, _, number = receipt.record_id.removeprefix("github:pull:").rpartition(":")
            if not number.isdigit():
                continue
            path = f"/repos/{repository}/pulls/{number}"
            try:
                self.http.get(path, query_id=None, page_offset=0)
                if (receipt.input_rule_version or "").endswith("+files"):
                    self.lists(path + "/files")
            except CollectionError as exc:
                self.session.fail(receipt.record_id + ":screen_evidence", exc)

    def _completed_roots(self):
        """A search root counts only when its whole split tree completed."""
        by_id = {query.query_id: query for query in self.queries}
        children = defaultdict(list)
        for query in self.queries:
            if query.parent_id is not None:
                children[query.parent_id].append(query.query_id)

        def done(query_id, seen=()):
            if query_id in seen:
                return False
            query = by_id[query_id]
            if query.status == "complete":
                return True
            if query.status != "split":
                return False
            kids = children.get(query_id, ())
            return bool(kids) and all(done(kid, (*seen, query_id)) for kid in kids)

        return sum(1 for query in self.queries if query.parent_id is None and done(query.query_id))

    def run(self):
        window = self.request.window
        source = self.session.source
        start = window.start.astimezone(timezone.utc).replace(microsecond=0)
        end = interval_end(window.end_exclusive, exclusive=self.merged_scope)
        # Qualifier-major order: every repository gets its lifecycle queries before the
        # expensive `updated` sweep, so one busy repository cannot starve the other.
        for qualifier in source.search_qualifiers:
            for repository in source.repositories:
                upper = (
                    (source.discovery_cutoff or self.started).replace(microsecond=0)
                    if qualifier == "updated"
                    else end
                )
                if qualifier == "updated" and not end <= upper <= self.started:
                    raise ValueError(
                        "Discovery cutoff must be between report end and collection start"
                    )
                self.search(repository, qualifier, start, upper)

        if source.candidate_policy == "selected-v1":
            self.http.archive.supplement_discovery(self.http, source)
        scan = scan_candidates(self.view(), self.root)
        ordered, _ = select_candidates(self.view(), self.root, scan.admitted)

        exhausted = False
        # Counters for candidates a search returned but the detail did not admit. The
        # per-candidate verdict is normalize()'s job, because replay must reach it from
        # the same archived bytes; the collector only needs the aggregate for its note.
        out_of_window = 0
        unverified = 0
        for index, (repository, number) in enumerate(ordered):
            scope = f"github:pull:{repository}:{number}"
            if exhausted:
                continue
            path = f"/repos/{repository}/pulls/{number}"
            try:
                payload, raw = self.http.get(path, query_id=None, page_offset=0)
                if not isinstance(payload, dict):
                    raise CollectionError("invalid_pr_shape", raw.response_id)
            except CollectionError as exc:
                self.session.fail(scope, exc)
                continue
            if self.merged_scope:
                # Search is discovery only: the detail's merged_at admits the candidate.
                if payload.get("number") != number:
                    unverified += 1
                    continue  # normalize() records the identity mismatch as a failure
                try:
                    in_window = merged_in_window(payload, window)
                except ValueError:
                    unverified += 1
                    continue  # normalize() records invalid merged_at with its response
                if not in_window:
                    out_of_window += 1
                    continue
            try:
                # Reserved only after the detail admitted it, so a search false positive
                # cannot spend report capacity the other sources need. Replay recomputes
                # the same count from the archived details, in this same order.
                self.ledger.reserve_record(scope)
            except CollectionError as exc:
                # One range failure, not one row per skipped candidate.
                self.session.fail(f"github:pulls:remaining:{len(ordered) - index}", exc)
                exhausted = True
                continue
            endpoints = [
                f"/repos/{repository}/issues/{number}/timeline",
                f"/repos/{repository}/issues/{number}/comments",
                path + "/reviews",
                path + "/comments",
                path + "/commits",
            ]
            if source.archive_pull_files:
                endpoints.append(path + "/files")
            for endpoint in endpoints:
                try:
                    self.lists(endpoint, repository_id=base_repository_id(payload, repository))
                except CollectionError as exc:
                    self.session.fail(scope + ":" + endpoint.rsplit("/", 1)[-1], exc)

        self._archive_screening_evidence(ordered)
        records, events, materials, discoveries, failures = normalize(self.view(), self.root)
        self.session.raw_responses = [
            raw for raw in self.http.responses if raw.source_type == "github"
        ]
        self.session.records = records
        self.session.events = events
        self.session.materials = materials
        self.session.discoveries = discoveries
        self.session.failures.extend(failures)
        self.session.coverage_limitations.extend(LIMITATIONS)
        if self.merged_scope:
            self.session.coverage_limitations.append(MERGED_SCOPE_LIMITATION)
        if scan.excluded or out_of_window:
            self.session.coverage_limitations.append(
                f"{len(scan.excluded)} search candidates carried a merge time outside the "
                f"window and were not fetched; {out_of_window} more were excluded after "
                "their detail disagreed with that reading. The search qualifier is "
                "discovery, the detail timestamp is the authority."
            )
        if unverified:
            self.session.coverage_limitations.append(
                f"{unverified} search candidates were rejected by their own detail — it named "
                "another pull request, or carried an unusable merged_at. Each is a failure in "
                "failures.jsonl and none of them is a record."
            )
        self.session.coverage_limitations.extend(policy_limitations(source, discoveries))
        self.session.authentication_mode = self.http.authentication_mode
        self.session.completed_scopes = self._completed_roots()


def make_github_adapter(*, client=None, now=utcnow, sleep=time.sleep, reuse_roots=()):
    """Bind a GitHub adapter; the caller keeps ownership of an injected client."""

    def run(session):
        own_client = client is None
        http_client = client or httpx.Client()
        try:
            GitHubCollector(
                session, client=http_client, now=now, sleep=sleep, reuse_roots=reuse_roots
            ).run()
        finally:
            if own_client:
                http_client.close()

    return run


def collect_github(request, root, *, client=None, now=utcnow, sleep=time.sleep, reuse_roots=()):
    """Single-source compatibility entry point; it shares one global ledger."""
    started = now()
    if request.window.end_exclusive > started:
        raise ValueError("Window must end before collection starts")
    return collect_sources(
        request,
        root,
        adapters={
            "github": make_github_adapter(
                client=client, now=now, sleep=sleep, reuse_roots=reuse_roots
            )
        },
        now=now,
    )
