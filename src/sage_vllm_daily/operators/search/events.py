"""SearchEvents: turn a verified collection into prepared initial-analysis input.

prepare_collection plans daily scope and relevance before missing-detail fetch.
The batch source then selects the day's verified PR and paper events, preserves
their native identities, and attaches only materials that pass the shared
eligibility predicate.
"""

import json
from datetime import date, datetime
from pathlib import Path

from sage.foundation import BatchFunction
from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import daily_window, select_events
from sage_vllm_daily.contracts.stages import PreparedInput
from sage_vllm_daily.operators.search._initial_evidence import (
    diff_payload,
    latest_admissible_diff,
    plan_subject_evidence,
    subject_evidence_attachments,
)
from sage_vllm_daily.operators.search.input import collapse_work_events
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.schemas import (
    PaperEvent,
    PaperSubject,
    PatchCoverage,
    PullRequestActivity,
    PullRequestSubject,
    PullRequestVersion,
    RawEvent,
)


def _activity(event, material_by_id, selected_head):
    version_sha = None
    if event.event_type == "code_revision":
        commits = [
            material_by_id.get(material_id)
            for material_id in event.material_ids
            if material_by_id.get(material_id) is not None
            and material_by_id[material_id].kind == "commit"
        ]
        if commits:
            version_sha = commits[0].object_id.removeprefix("commit:")
    material = next((material_by_id.get(material_id) for material_id in event.material_ids), None)
    locator = str(material.url) if material is not None else event.locator
    relation = "pr_activity"
    if version_sha is not None:
        relation = "selected_head" if version_sha == selected_head else "other_revision"
    return PullRequestActivity(
        event_id=event.event_id,
        event_type=event.event_type,
        occurred_at=event.occurred_at,
        response_id=event.response_id,
        locator=locator,
        time_basis=event.time_basis,
        version_sha=version_sha,
        version_relation=relation,
    )


def _version(bundle, record, cutoff):
    diff = latest_admissible_diff(bundle, record, cutoff)
    if diff is None:
        return PullRequestVersion(
            base_sha=record.metadata.base_sha,
            head_sha=record.metadata.head_sha,
            selection="observed_record_without_patch",
        )
    payload = diff_payload(diff)
    unavailable = {}
    with_patch = 0
    for file in payload["files"]:
        name = file.get("filename")
        if not isinstance(name, str) or not name:
            raise ValueError("Archived diff contains a file without a path")
        status = file.get("patch_status")
        if status == "available_fragment" and isinstance(file.get("patch"), str):
            with_patch += 1
        elif status == "empty_patch":
            unavailable[name] = "empty_patch"
        else:
            unavailable[name] = "binary_or_unavailable"
    return PullRequestVersion(
        base_sha=payload["base_sha"],
        head_sha=payload["head_sha"],
        selection="latest_admissible_archived_diff",
        patch=PatchCoverage(
            material_id=diff.material_id,
            total_files=len(payload["files"]),
            files_with_patch=with_patch,
            unavailable=unavailable,
        ),
    )


def _subjects(collection, events, cutoff):
    records = {record.record_id: record for record in collection.records}
    source_events = {event.event_id: event for event in collection.events}
    material_by_id = {material.material_id: material for material in collection.materials}
    github_groups, paper_groups = {}, {}
    for event in events:
        source = source_events.get(event.event_id)
        if source is None:
            raise ValueError("Selected snapshot event is missing from the collection")
        if isinstance(event, PaperEvent):
            paper_groups.setdefault((event.arxiv_id, event.version), []).append(event)
        else:
            github_groups.setdefault(source.record_id, []).append(source)
    subjects = []
    for record_id, activities in github_groups.items():
        record = records.get(record_id)
        if record is None or record.source_type != "github":
            raise ValueError("Selected GitHub event has no GitHub record")
        version = _version(collection, record, cutoff)
        observed_at = max(
            [
                record.observed_at,
                *(
                    material_by_id[material_id].captured_at
                    for material_id in record.material_ids
                    if material_id in material_by_id
                ),
            ]
        )
        subjects.append(
            PullRequestSubject(
                subject_id=record.record_id,
                repository=record.metadata.repository,
                pr_number=record.metadata.pr_number,
                title=record.title,
                url=record.canonical_url,
                status=record.metadata.status_observed,
                observed_at=observed_at,
                body=record.content,
                provenance="github",
                version=version,
                activity_events=[
                    _activity(event, material_by_id, version.head_sha)
                    for event in sorted(
                        activities, key=lambda item: (item.occurred_at, item.event_id)
                    )
                ],
            )
        )
    for (arxiv_id, version), activities in paper_groups.items():
        if version is None:
            raise ValueError("arXiv initial analysis requires an archived version")
        record = records.get(f"arxiv:{arxiv_id}")
        if record is None or record.source_type != "arxiv":
            raise ValueError("Selected paper event has no arXiv record")
        observed_at = max(
            [
                record.observed_at,
                *(
                    material_by_id[material_id].captured_at
                    for material_id in record.material_ids
                    if material_id in material_by_id
                ),
            ]
        )
        ordered = sorted(activities, key=lambda item: (item.occurred_at, item.event_id))
        first = ordered[0]
        subjects.append(
            PaperSubject(
                subject_id=f"arxiv:{arxiv_id}@{version}",
                arxiv_id=arxiv_id,
                version=version,
                title=first.title,
                url=first.url,
                observed_at=observed_at,
                provenance=first.provenance,
                activity_events=ordered,
            )
        )
    return sorted(subjects, key=lambda subject: (subject.occurred_at, subject.subject_id))


class CandidateLimitExceeded(ValueError):
    def __init__(self, candidates, count, limit):
        self.candidates = candidates
        self.count, self.limit = count, limit
        super().__init__(
            f"找到 {count} 个分析对象，当前分析上限是 {limit}；全部候选已保留。Analysis-unit budget exceeded; narrow the window or raise --max-events"
        )


class SearchEvents(BatchFunction):
    """Emit one `PreparedInput` batch; the collection must already be verified."""

    @staticmethod
    def prepare_collection(request, directory, **dependencies):
        """Plan date membership and relevance before filling missing PR evidence."""
        from sage_vllm_daily.operators.search.planning import prepare_daily_collection

        return prepare_daily_collection(request, directory, **dependencies)

    def __init__(
        self,
        collection,
        day: date,
        max_events: int = 20,
        *,
        max_chars_per_event: int = 8000,
        max_total_chars: int = 60000,
        as_of: datetime | None = None,
        one_event_per_work: bool = False,
        overflow_path: Path | None = None,
    ):
        super().__init__()
        if max_events < 1:
            raise ValueError("max_events must be positive")
        if max_chars_per_event < 1 or max_total_chars < 1:
            raise ValueError("Evidence character budgets must be positive")
        self.one_event_per_work = one_event_per_work
        self.overflow_path = overflow_path
        self.overflow_candidates = []
        self.collection = collection
        self.day = day
        self.max_events = max_events
        self.max_chars_per_event = max_chars_per_event
        self.max_total_chars = max_total_chars
        start, end = daily_window(day)
        if as_of is not None and (as_of.tzinfo is None or not start <= as_of < end):
            raise ValueError("Intraday cutoff must be timezone-aware and inside the report day")
        self.as_of = as_of
        self.done = False

    def execute(self):
        if self.done:
            return StopSignal("search-events-complete")
        self.done = True
        if self.collection.status != "complete" and not self.collection.complete_merge_discovery:
            raise ValueError("Collection is incomplete; initial analysis is blocked")
        merged_scope = any(
            source.source_type == "github" and source.discovery_scope == "merged"
            for source in self.collection.request.sources
        )
        # The persisted v1 inventory is GitHub-only. The typed projection retains
        # versioned papers while preserving every dated activity of admitted PRs.
        snapshot = project_events(self.collection, include_merged_activity=merged_scope)
        if not snapshot.collection_complete:
            raise ValueError("Snapshot export is incomplete; initial analysis is blocked")
        events = select_events(snapshot.events, self.day)
        if self.as_of is not None:
            events = [event for event in events if event.occurred_at <= self.as_of]
        merged_prs = set()
        if merged_scope:
            # A comment before an intraday cutoff cannot admit a PR whose merge
            # happens after that cutoff. Select the PR by its merge, then retain
            # its complete eligible activity sequence for the selected window.
            merged_prs = {
                (event.repository, event.pr_number)
                for event in events
                if isinstance(event, RawEvent) and event.event_type == "merged"
            }
            events = [
                event
                for event in events
                if isinstance(event, PaperEvent)
                or (event.repository, event.pr_number) in merged_prs
            ]
        raw_count = len(events)
        chains = {}
        if self.one_event_per_work:
            pr_events = [event for event in events if isinstance(event, RawEvent)]
            papers = [event for event in events if isinstance(event, PaperEvent)]
            if merged_scope:
                # PRs are already the analysis units. Never collapse their activity
                # list: PreparedInput requires the subjects and events to match.
                _, chains = collapse_work_events(pr_events)
            else:
                pr_events, chains = collapse_work_events(pr_events)
                events = sorted(
                    [*pr_events, *papers], key=lambda item: (item.occurred_at, item.event_id)
                )
        # The cutoff is the end of the report window: a material captured later is a
        # fresh observation, and one last edited later cannot be attributed to the day.
        _, cutoff = daily_window(self.day)
        cutoff = self.as_of or cutoff
        subjects = _subjects(self.collection, events, cutoff)
        paper_count = sum(isinstance(subject, PaperSubject) for subject in subjects)
        analysis_units = (
            len(merged_prs) + paper_count
            if merged_scope
            else len(subjects)
            if self.one_event_per_work
            else len(events)
        )
        total_chars = (
            max(self.max_total_chars, self.max_chars_per_event * analysis_units)
            if self.one_event_per_work
            else self.max_total_chars
        )
        if analysis_units > self.max_events:
            if paper_count:
                self.overflow_candidates = [
                    {"subject_id": s.subject_id, "title": s.title, "url": str(s.url)}
                    for s in subjects
                ]
                if self.overflow_path is not None:
                    path = Path(self.overflow_path)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(path.suffix + ".pending")
                    temporary.write_text(
                        json.dumps(
                            {
                                "status": "analysis_limit_exceeded",
                                "count": analysis_units,
                                "limit": self.max_events,
                                "candidates": self.overflow_candidates,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    temporary.replace(path)
                raise CandidateLimitExceeded(
                    self.overflow_candidates, analysis_units, self.max_events
                )
            if merged_scope:
                raise ValueError("PR budget exceeded; narrow the window or raise --max-events")
            raise ValueError("Event budget exceeded; narrow the window or raise --max-events")
        plan = plan_subject_evidence(
            self.collection,
            subjects,
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=total_chars,
        )
        attachments = subject_evidence_attachments(
            self.collection,
            subjects,
            plan.selections,
            as_of=cutoff,
            max_chars=self.max_chars_per_event,
            max_total_chars=total_chars,
            limits=plan.limits,
            excerpts=plan.excerpts,
        )
        github_source = next(
            (
                source
                for source in self.collection.request.sources
                if source.source_type == "github"
            ),
            None,
        )
        receipt_by_id = {
            receipt.record_id: receipt
            for receipt in getattr(github_source, "screening_receipts", ())
        }
        subject_ids = {
            subject.subject_id for subject in subjects if isinstance(subject, PullRequestSubject)
        }
        screening = [
            receipt_by_id[subject.subject_id]
            for subject in subjects
            if subject.subject_id in receipt_by_id
        ]
        if receipt_by_id and {receipt.record_id for receipt in screening} != subject_ids:
            raise ValueError("Selected PR is missing its screening receipt")
        batch = PreparedInput(
            snapshot=snapshot,
            events=events,
            subjects=subjects,
            evidence=attachments,
            evidence_gaps=plan.gaps,
            omitted=plan.omitted,
            screening=screening,
            evidence_as_of=cutoff,
            # snapshot_v1 joins several materials into one body string; the agent
            # must not re-label that digest as the original PR body.
            body_semantics="flattened_summary",
        ).apply_to({})
        # Runtime note for operators/logs; not part of the versioned handoff.
        batch["search"] = {
            "events": len(events),
            "pull_requests": sum(isinstance(subject, PullRequestSubject) for subject in subjects),
            "evidence": len(attachments),
            "events_without_evidence": sorted(gap.event_id for gap in plan.gaps),
            "gap_reasons": {gap.event_id: gap.reason for gap in plan.gaps},
            "truncated_materials": sum(1 for attachment in attachments if attachment.truncated),
            "omitted_materials": len(plan.omitted),
        }
        if paper_count:
            batch["search"]["papers"] = paper_count
        if self.one_event_per_work:
            batch["search"].update(
                raw_events=raw_count,
                one_event_per_work=True,
                event_chains=chains,
                max_total_chars=total_chars,
            )
        return batch
