"""Offline operator examples. Run from any directory after installing the project."""

import argparse
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from sage.runtime import StopSignal

from sage_vllm_daily.collectors.snapshot import read_snapshot
from sage_vllm_daily.contracts.stages import (
    EvidenceAttachment,
    EvidenceGap,
    OmittedMaterial,
    PreparedInput,
)
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents
from sage_vllm_daily.operators.analysis.explode import ExplodeCards
from sage_vllm_daily.operators.report.collect import CollectCards
from sage_vllm_daily.operators.report.render import RenderDraft
from sage_vllm_daily.operators.report.review import ReportReviewLoopOperator
from sage_vllm_daily.operators.report.save import SaveRun
from sage_vllm_daily.operators.review.research import ResearchAgentNode
from sage_vllm_daily.operators.review.review import ReviewAgentNode
from sage_vllm_daily.operators.review.routing import MergeRework, ReworkCards, TerminalCards
from sage_vllm_daily.operators.review.search import SearchAgentNode
from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.operators.search.input import SelectDailyEvents, SnapshotSource
from sage_vllm_daily.retrieval.contracts import CollectionBundle
from sage_vllm_daily.retrieval.pipeline import (
    CollectionReceipt,
    PersistCollectionCheckpoint,
    RequireComplete,
    SourceRetrieval,
)
from sage_vllm_daily.review.fakes import FixtureSearcher, ScriptedResearcher
from sage_vllm_daily.review.loop import CompositeReviewer
from sage_vllm_daily.runtime.card import EmptyBatch
from sage_vllm_daily.schemas import (
    EvidenceCardV2,
    EvidenceItem,
    LoopGuardConfig,
    PaperEvent,
    PaperSubject,
    ReviewIssue,
    Snapshot,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
DAY = date(2026, 10, 24)


def guard():
    return LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )


def analyzed_batch():
    snapshot = read_snapshot(EXAMPLES / "events.json")
    annotations = json.loads((EXAMPLES / "annotations.json").read_text(encoding="utf-8"))
    batch = SelectDailyEvents(DAY, 20).execute({"snapshot": snapshot})
    return AnalyzeEvents(annotations, None, guard()).execute(batch)


def fresh_message(*, v2=False):
    if v2:
        card = EvidenceCardV2.model_validate_json(
            (EXAMPLES / "review/correct.json").read_text(encoding="utf-8")
        )
    else:
        card = next(c for c in analyzed_batch()["cards"] if c.card_id == "synthetic-doc-3")
    return ExplodeCards("operator-example", guard()).execute({"cards": [card]})[0]


class RequestRevision:
    """Synthetic review feedback for illustrating search and revision interfaces."""

    def __init__(self, *, search=False):
        self.search = search

    def review(self, card, round):
        verdict = CompositeReviewer().review(card, round)
        issue = ReviewIssue(
            issue_id="example-issue",
            card_id=card.card_id,
            field="limitations",
            claim="Synthetic example: document the remaining limitation",
            issue_type="evidence_gap" if self.search else "unsupported",
            target="search" if self.search else "research",
            search_hint="documentation" if self.search else None,
            severity="major",
            source="llm",
        )
        return verdict.model_copy(update={"decision": "revise", "issues": [issue]})


def rework_message(*, search=False):
    node = ReviewAgentNode(guard(), agent=RequestRevision(search=search))
    try:
        result = node.execute(fresh_message(v2=True))
        assert result.status == "in_loop"
        return result
    finally:
        node.close()


def empty_report_batch():
    snapshot = read_snapshot(EXAMPLES / "events.json").model_copy(
        update={"events": [], "collection_notes": []}, deep=True
    )
    return {"snapshot": snapshot, "events": [], "cards": [], "review_log": []}


def example_bundle():
    return CollectionBundle.model_validate_json(
        (EXAMPLES / "workflow/CollectionBundle.example.json").read_text(encoding="utf-8")
    )


def expect_error(error_type, callback):
    try:
        callback()
    except error_type as error:
        return type(error).__name__
    raise AssertionError(f"Expected {error_type.__name__}")


def snapshot_source():
    snapshot = read_snapshot(EXAMPLES / "events.json")
    source = SnapshotSource(snapshot)
    batch = source.execute()
    assert batch["snapshot"] is snapshot
    assert isinstance(source.execute(), StopSignal)
    return {"events_in_snapshot": len(snapshot.events), "second_call": "StopSignal"}


def synthetic_collection():
    """A complete bundle: two PR events, one card, and a version-bound patch."""
    from sage_vllm_daily.retrieval.contracts import (
        Budget,
        CollectionBundle,
        GitHubMetadata,
        GitHubSource,
        Material,
        QueryTrace,
        RawResponse,
        RetrievalRequest,
        SourceEvent,
        SourceOutcome,
        SourceRecord,
        Window,
    )

    repository, number = "vllm-project/vllm", 1
    record_id = f"github:pull:{repository}:{number}"
    url = f"https://github.com/{repository}/pull/{number}"
    captured = datetime(2026, 10, 25, 1, tzinfo=timezone.utc)
    materials = [
        Material.create(
            record_id=record_id,
            object_id="body",
            kind="pr_body",
            url=url,
            created_at=datetime(2026, 10, 24, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 10, 24, 2, tzinfo=timezone.utc),
            captured_at=captured,
            content="Synthetic kernel improvement body.",
            response_id="example:response:1",
            locator="/body",
            temporality="captured_state_only",
        ),
        Material.create(
            record_id=record_id,
            object_id="issue_comment:8",
            kind="issue_comment",
            url=url + "#issuecomment-8",
            created_at=datetime(2026, 10, 24, 7, tzinfo=timezone.utc),
            updated_at=datetime(2026, 10, 24, 7, 30, tzinfo=timezone.utc),
            captured_at=captured,
            content="Synthetic measured 12.5 tok/s at 32 concurrent requests.",
            response_id="example:response:2",
            locator="/comment/8/body",
            temporality="captured_state_only",
        ),
    ]
    commit = Material.create(
        record_id=record_id,
        object_id=f"commit:{'a' * 40}",
        kind="commit",
        url=f"https://github.com/{repository}/commit/{'a' * 40}",
        created_at=datetime(2026, 10, 24, 6, tzinfo=timezone.utc),
        updated_at=None,
        captured_at=captured,
        content="Fuse the kernel path",
        response_id="example:response:1",
        locator="/commit/message",
        temporality="versioned_record",
    )
    diff = Material.create(
        record_id=record_id,
        object_id=f"files:{'a' * 40}",
        kind="code_diff",
        url=url + "/files",
        created_at=None,
        updated_at=None,
        captured_at=captured,
        content=json.dumps(
            {
                "base_sha": "b" * 40,
                "head_sha": "a" * 40,
                "patch_scope": "github_files_api_fragments_may_be_truncated",
                "files": [
                    {
                        "filename": "csrc/kernel.cu",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 1,
                        "patch_status": "available_fragment",
                        "patch": "@@ -7 +7 @@\n-sync();\n+fused();",
                    }
                ],
            },
            sort_keys=True,
        ),
        response_id="example:response:1",
        locator="/files/0/patch",
        temporality="versioned_record",
    )
    materials.extend([commit, diff])
    record = SourceRecord(
        record_id=record_id,
        source_type="github",
        canonical_url=url,
        title="Synthetic kernel improvement",
        content="Synthetic kernel improvement body.",
        observed_at=captured,
        material_ids=[material.material_id for material in materials],
        metadata=GitHubMetadata(
            repository=repository,
            pr_number=number,
            node_id="PR_example",
            author="example",
            draft=False,
            status_observed="merged",
            head_sha="a" * 40,
            base_sha="b" * 40,
            created_at=datetime(2026, 10, 24, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 10, 24, 8, tzinfo=timezone.utc),
            merged_at=datetime(2026, 10, 24, 8, tzinfo=timezone.utc),
            closed_at=datetime(2026, 10, 24, 8, tzinfo=timezone.utc),
            labels=[],
        ),
    )
    events = [
        SourceEvent(
            event_id=f"{record_id}:code_revision:{'a' * 40}",
            record_id=record_id,
            event_type="code_revision",
            occurred_at=commit.created_at,
            date_membership="in_window",
            time_basis="commit.committer.date",
            response_id="example:response:1",
            locator="/commit/committer/date",
            material_ids=[commit.material_id],
            date_note="Synthetic version-selection event.",
        ),
        SourceEvent(
            event_id=f"{record_id}:merged:2026-10-24T08:00:00+00:00",
            record_id=record_id,
            event_type="merged",
            occurred_at=datetime(2026, 10, 24, 8, tzinfo=timezone.utc),
            date_membership="in_window",
            time_basis="merged_at",
            response_id="example:response:1",
            locator="/merged_at",
            material_ids=[materials[0].material_id],
            date_note="Synthetic example event.",
        ),
    ]
    request = RetrievalRequest(
        window=Window.for_day(DAY),
        sources=[GitHubSource(repositories=[repository])],
        budget=Budget(),
    )
    return CollectionBundle(
        schema_version="1.1",
        run_id="example-collection",
        request=request,
        started_at=captured,
        finished_at=captured,
        status="complete",
        records=[record],
        events=events,
        materials=materials,
        raw_responses=[
            RawResponse(
                response_id="example:response:1",
                url=url,
                captured_at=captured,
                status_code=200,
                body_sha256=hashlib.sha256(b"{}").hexdigest(),
                body_bytes=2,
            ),
            RawResponse(
                response_id="example:response:2",
                url=url + "#issuecomment-8",
                captured_at=captured,
                status_code=200,
                body_sha256=hashlib.sha256(b"{}").hexdigest(),
                body_bytes=2,
            ),
        ],
        queries=[
            QueryTrace(
                query_id="example-query",
                repository=repository,
                qualifier="merged",
                start=request.window.start,
                end_inclusive=request.window.end_exclusive,
                total_count=1,
                pages=1,
                fetched=1,
                response_ids=["example:response:1"],
                status="complete",
            )
        ],
        source_outcomes=[
            SourceOutcome(
                source_type="github",
                status="complete",
                planned_scopes=1,
                completed_scopes=1,
                useful_records=1,
                requests=2,
                pages=1,
                raw_bytes=2,
            )
        ],
    )


def search_events():
    empty = CollectionBundle.model_validate_json(
        (EXAMPLES / "workflow/CollectionBundle.1.1-single.example.json").read_text(encoding="utf-8")
    )
    empty_batch = SearchEvents(empty, DAY, 20).execute()
    assert empty_batch["events"] == [] and empty_batch["evidence"] == []

    batch = SearchEvents(synthetic_collection(), DAY, 20).execute()
    assert batch["evidence_as_of"] is not None
    kinds = sorted(attachment.item.source_type for attachment in batch["evidence"])
    assert len(batch["events"]) == 2 and len(batch["subjects"]) == 1
    assert kinds == ["diff", "issue_comment", "pr_body"]
    assert batch["subjects"][0].version.patch.files_with_patch == 1
    assert batch["evidence_gaps"] == []
    assert len(batch["omitted"]) == 1 and "Unsupported" in batch["omitted"][0].cause
    guard = expect_error(ValueError, lambda: SearchEvents(example_bundle(), DAY, 20).execute())
    return {
        "events_in_1_1_example": 0,
        "evidence_in_1_1_example": 0,
        "events_with_evidence": len(batch["events"]),
        "pr_cards": len(batch["subjects"]),
        "evidence_items": len(batch["evidence"]),
        "evidence_kinds": kinds,
        "omitted_non_evidence_materials": len(batch["omitted"]),
        "analyzed_head": batch["subjects"][0].version.head_sha,
        "failed_collection_guard": guard,
    }


def select_daily_events():
    snapshot = read_snapshot(EXAMPLES / "events.json")
    batch = {"snapshot": snapshot}
    result = SelectDailyEvents(DAY, 20).execute(batch)
    ids = [event.event_id for event in result["events"]]
    assert result is batch and ids == [
        "synthetic-kernel-1",
        "synthetic-ascend-2",
        "synthetic-doc-3",
    ]
    error = expect_error(
        ValueError, lambda: SelectDailyEvents(DAY, 2).execute({"snapshot": snapshot})
    )
    return {"selected_ids": ids, "max_events_2": error}


def analyze_events():
    batch = analyzed_batch()
    assert len(batch["cards"]) == 3 and batch["budgets"] == {}
    assert {card.analysis_source for card in batch["cards"]} == {"fixture"}
    event = batch["events"][0]
    text = "Synthetic verified initial evidence."
    item = EvidenceItem(
        item_id="synthetic-material-1",
        source_type="pr_body",
        locator=str(event.url),
        text=text,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )
    attachment = EvidenceAttachment(
        event_id=event.event_id,
        record_id="synthetic-record-1",
        material_id=item.item_id,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        item=item,
    )
    prepared = PreparedInput(snapshot=batch["snapshot"], events=[event], evidence=[attachment])
    annotations = json.loads((EXAMPLES / "annotations.json").read_text(encoding="utf-8"))
    with_evidence = AnalyzeEvents(annotations, None, guard()).execute(prepared.apply_to())
    assert with_evidence["cards"][0].evidence_items == [item]
    pr_batch = SearchEvents(synthetic_collection(), DAY, 20).execute()
    subject = pr_batch["subjects"][0]
    pr_annotations = {
        subject.subject_id: {
            "relevant": True,
            "relevance_reason": "合成 patch 展示了内核路径变化。",
            "category": "kernel",
            "problem": "同步路径带来额外开销。",
            "mechanism": "将同步调用替换为融合调用。",
            "evidence_level": "proposal",
            "performance_summary": None,
            "limitations": ["patch 不能单独证明性能收益。"],
            "evidence_quotes": ["fused();"],
        }
    }
    pr_result = AnalyzeEvents(pr_annotations, None, guard()).execute(pr_batch)
    assert len(pr_result["cards"]) == 1
    assert pr_result["cards"][0].card_id == subject.subject_id
    assert len(pr_result["cards"][0].event.activity_events) == 2
    error = expect_error(
        RuntimeError, lambda: AnalyzeEvents({}, None, guard()).execute({"events": batch["events"]})
    )
    # A paper version uses the same subject-card contract as the PR above.
    paper = PaperEvent(
        event_id="synthetic-paper-1:first_submission",
        arxiv_id="2407.00001",
        version="v1",
        title="Synthetic paged cache paper",
        url="https://arxiv.org/abs/2407.00001v1",
        event_type="first_submission",
        occurred_at=event.occurred_at,
        observed_at=event.observed_at,
        abstract="Synthetic abstract about paged caches.",
        provenance="synthetic",
    )
    paper_update = paper.model_copy(
        update={"event_id": "synthetic-paper-1:version_update", "event_type": "version_update"}
    )
    paper_material = EvidenceItem(
        item_id="synthetic-paper-material",
        source_type="arxiv_abstract",
        locator=str(paper.url),
        text=paper.abstract,
        retrieved_at=paper.observed_at,
        retrieved_round=0,
    )
    paper_subject = PaperSubject(
        subject_id=f"arxiv:{paper.arxiv_id}@{paper.version}",
        arxiv_id=paper.arxiv_id,
        version=paper.version,
        title=paper.title,
        url=paper.url,
        observed_at=paper.observed_at,
        provenance="synthetic",
        activity_events=[paper, paper_update],
    )
    subject_batch = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[paper, paper_update]),
        events=[paper, paper_update],
        subjects=[paper_subject],
        evidence=[
            EvidenceAttachment(
                event_id=paper_subject.subject_id,
                record_id="synthetic-paper-record",
                material_id=paper_material.item_id,
                sha256=hashlib.sha256(paper.abstract.encode("utf-8")).hexdigest(),
                item=paper_material,
            ),
        ],
    ).apply_to()
    paper_analysis = {
        "relevant": True,
        "relevance_reason": "Synthetic paper about serving.",
        "category": "kv_cache",
        "problem": "Synthetic paper problem.",
        "mechanism": "Synthetic paper mechanism.",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": [],
        "evidence_quotes": [paper.abstract],
    }
    paper_result = AnalyzeEvents(
        {
            paper_subject.subject_id: paper_analysis,
        },
        None,
        guard(),
    ).execute(subject_batch)
    assert len(paper_result["cards"]) == 1
    assert len(paper_result["cards"][0].event.activity_events) == 2
    return {
        "cards": 3,
        "analysis_source": "fixture",
        "budget_entries": 0,
        "handed_off_evidence_items": len(with_evidence["cards"][0].evidence_items),
        "events_grouped_into_pr_card": len(pr_result["cards"][0].event.activity_events),
        "pr_cards": len(pr_result["cards"]),
        "missing_annotation": error,
        "paper_cards": len(paper_result["cards"]),
        "paper_event_counts": [len(card.event.activity_events) for card in paper_result["cards"]],
        "paper_ids": [card.card_id for card in paper_result["cards"]],
    }


def explode_cards():
    messages = ExplodeCards("example", guard()).execute(analyzed_batch())
    assert len(messages) == 3 and all(m.status == "in_loop" for m in messages)
    empty = ExplodeCards("empty", guard()).execute({"cards": []})
    assert len(empty) == 1 and isinstance(empty[0], EmptyBatch)
    card = analyzed_batch()["cards"][0]
    error = expect_error(
        ValueError, lambda: ExplodeCards("duplicate", guard()).execute({"cards": [card, card]})
    )

    # A flattened handoff must not rebuild evidence from the joined body.
    flattened = card.model_copy(update={"evidence_items": []})
    flattened_messages = ExplodeCards("flattened", guard()).execute(
        {"cards": [flattened], "body_semantics": "flattened_summary"}
    )
    legacy_messages = ExplodeCards("legacy", guard()).execute(
        {"cards": [card.model_copy(update={"evidence_items": []})]}
    )

    # Same locator, two observations. Only the version-proved one may complete the
    # prefix: the archived ID names the whole material, the lookup ID names a fetch.
    full = "measured 12.5 tok/s at 32 concurrent requests"
    archived = archived_comment(full, prefix="measured 12.5 ")
    same_version = observed_comment(full)
    merged = ExplodeCards("merge", guard()).execute(
        {"cards": [card.model_copy(update={"evidence_items": [archived, same_version]})]}
    )
    edited = observed_comment(full + " (edited)")
    refused = ExplodeCards("conflict", guard()).execute(
        {"cards": [card.model_copy(update={"evidence_items": [archived, edited]})]}
    )
    return {
        "messages": 3,
        "zero_cards": "EmptyBatch",
        "duplicate_id": error,
        "flattened_evidence": len(flattened_messages[0].card.evidence_items),
        "legacy_body_evidence": len(legacy_messages[0].card.evidence_items),
        "merged_len": len(merged[0].card.evidence_items),
        "merged_text": merged[0].card.evidence_items[0].text,
        "merged_keeps_archive_id": merged[0].card.evidence_items[0].item_id == archived.item_id,
        "conflict_keeps_prefix": refused[0].card.evidence_items[0].truncated,
        "conflict_text": refused[0].card.evidence_items[0].text,
    }


COMMENT_LOCATOR = "https://github.com/vllm-project/vllm/pull/1#issuecomment-8"


def archived_comment(full_text, *, prefix=None):
    """An item as SearchEvents builds it: the ID ends with the whole-material digest."""
    digest = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
    return EvidenceItem(
        item_id=f"github:pull:vllm-project:vllm:1:issue_comment:8:{digest}",
        source_type="issue_comment",
        locator=COMMENT_LOCATOR,
        text=full_text if prefix is None else prefix,
        retrieved_at=datetime(2026, 10, 25, tzinfo=timezone.utc),
        retrieved_round=0,
        truncated=prefix is not None,
    )


def observed_comment(text):
    """An item as lookup.github builds it: the ID names this observation."""
    payload = json.dumps(
        ["issue_comment", COMMENT_LOCATOR, text], ensure_ascii=False, separators=(",", ":")
    )
    return EvidenceItem(
        item_id="github:" + hashlib.sha256(payload.encode()).hexdigest(),
        source_type="issue_comment",
        locator=COMMENT_LOCATOR,
        text=text,
        retrieved_at=datetime(2026, 10, 25, tzinfo=timezone.utc),
        retrieved_round=1,
    )


def rework_cards():
    node = ReworkCards()
    initial = node.execute(fresh_message())
    empty = ExplodeCards("empty", guard()).execute({"cards": []})[0]
    assert initial is True and node.execute(empty) is False
    return {"in_loop_kept": True, "empty_batch_kept": False}


def terminal_cards():
    node = TerminalCards()
    initial = node.execute(fresh_message())
    empty = ExplodeCards("empty", guard()).execute({"cards": []})[0]
    assert initial is False and node.execute(empty) is True
    return {"in_loop_kept": False, "empty_batch_kept": True}


def merge_rework():
    config = guard()
    message = fresh_message()
    assert MergeRework(config).execute(message) is message
    message.round = config.max_rounds + 2
    result = MergeRework(config).execute(message)
    assert result.status == "escalated" and result.review_log[-1]["guard"] == "guard_bug"
    return {"ordinary_message": "same object", "excess_rounds": "escalated", "guard": "guard_bug"}


def review_agent_node():
    node = ReviewAgentNode(guard(), demo=True)
    try:
        message = node.execute(fresh_message())
        assert message.status == "passed" and message.card.review_status == "auto_passed"
        broken = ReviewAgentNode(guard())
        try:
            failed = broken.execute(fresh_message())
            assert failed.status == "escalated"
        finally:
            broken.close()
        gap_message = fresh_message()
        gap_message.context.batch["evidence"] = []
        gap_message.context.batch["evidence_gaps"] = [
            EvidenceGap(
                event_id=gap_message.card.card_id,
                record_id="github:pull:example:1",
                reason="no_materials",
                cause="Record has no archived material",
            )
        ]
        gap_message = node.execute(gap_message)

        truncated_message = fresh_message()
        truncated_item = truncated_message.card.evidence_items[0].model_copy(
            update={"truncated": True}
        )
        truncated_message.context.batch["evidence"] = [
            EvidenceAttachment(
                event_id=truncated_message.card.card_id,
                record_id="github:pull:example:1",
                material_id=truncated_item.item_id,
                sha256=hashlib.sha256(truncated_item.text.encode("utf-8")).hexdigest(),
                item=truncated_item,
                truncated=True,
            )
        ]
        truncated_message.context.batch["evidence_gaps"] = []
        truncated_message = node.execute(truncated_message)

        backfilled_message = fresh_message()
        backfilled_message.context.batch["evidence"] = []
        backfilled_message.context.batch["evidence_gaps"] = [
            EvidenceGap(
                event_id=backfilled_message.card.card_id,
                record_id="github:pull:example:1",
                reason="no_materials",
                cause="Record has no archived material",
            )
        ]
        backfilled_message.card.evidence_items.append(
            truncated_item.model_copy(update={"item_id": "example-backfill", "retrieved_round": 1})
        )
        backfilled_message = node.execute(backfilled_message)

        omitted_message = fresh_message()
        omitted_message.context.batch["evidence"] = []
        omitted_message.context.batch["evidence_gaps"] = []
        omitted_message.context.batch["omitted"] = [
            OmittedMaterial(
                event_id=omitted_message.card.card_id,
                material_id="example-omitted-comment",
                cause="Character budget left less than the minimum prefix",
            )
        ]
        omitted_message = node.execute(omitted_message)

        return {
            "status": message.status,
            "review_status": message.card.review_status,
            "card_round": message.card.round,
            "relevant": message.card.analysis.relevant,
            "missing_live_config": failed.status,
            "gap_blocks_pass": gap_message.status,
            "gap_note": gap_message.review_log[-1]["evidence_completeness"]["gap"],
            "truncated_still_passes": truncated_message.status,
            "truncated_count": truncated_message.review_log[-1]["evidence_completeness"][
                "truncated"
            ],
            "backfilled_passes": backfilled_message.status,
            "backfilled_count": backfilled_message.review_log[-1]["evidence_completeness"][
                "backfilled"
            ],
            "omitted_still_passes": omitted_message.status,
            "omitted_count": omitted_message.review_log[-1]["evidence_completeness"]["omitted"],
        }
    finally:
        node.close()


def search_agent_node():
    message = rework_message(search=True)
    item = EvidenceItem(
        item_id="example-supplement",
        source_type="pr_body",
        locator="fixture://supplement/body",
        text="Synthetic supporting text for this interface example.",
        retrieved_at=datetime(2026, 10, 25, tzinfo=timezone.utc),
        retrieved_round=0,
    )
    searcher = FixtureSearcher({"documentation": [item]})
    node = SearchAgentNode(guard(), agent=searcher)
    try:
        result = node.execute(message)
        assert result.status == "in_loop"
        assert result.card.evidence_items[-1].item_id == item.item_id
        assert result.record["search_outcomes"][0]["new_item_ids"] == [item.item_id]
        no_search = rework_message()
        assert node.execute(no_search) is no_search and searcher.calls == 1
        return {
            "status": result.status,
            "added_ids": [item.item_id],
            "round": result.round,
            "no_search_issue": "pass-through without another search",
        }
    finally:
        node.close()


def research_agent_node():
    class BrokenResearcher:
        def revise(self, *args):
            raise ValueError("Synthetic revision failure")

    message = rework_message()
    revised = message.card.limitations + ["Synthetic example revision"]
    node = ResearchAgentNode(guard(), agent=ScriptedResearcher([{"limitations": revised}]))
    try:
        result = node.execute(message)
        assert result.card.limitations == revised
        assert result.round == 2 and result.card.round == 1 and result.status == "in_loop"
        broken = ResearchAgentNode(guard(), agent=BrokenResearcher())
        try:
            failed = broken.execute(rework_message())
            assert failed.status == "escalated"
        finally:
            broken.close()
        return {
            "next_message_round": result.round,
            "completed_card_round": result.card.round,
            "status": result.status,
            "review_log_entries": len(result.review_log),
            "revision_exception": failed.status,
        }
    finally:
        node.close()


def collect_cards():
    messages = ExplodeCards("collect-example", guard(), no_review=True).execute(analyzed_batch())
    node = CollectCards()
    assert node.execute(messages[0]) is None and node.execute(messages[1]) is None
    batch = node.execute(messages[2])
    assert len(batch["cards"]) == 3
    error = expect_error(ValueError, lambda: node.execute(messages[2]))
    return {"before_complete": None, "cards_after_complete": 3, "duplicate_terminal": error}


def render_draft():
    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    report = batch["report_structured"]
    assert len(report.sections) == 5 and report.total_cards == 0 and report.synthetic is True
    duplicate = empty_report_batch()
    duplicate["cards"] = [analyzed_batch()["cards"][0]] * 2
    error = expect_error(ValueError, lambda: RenderDraft(DAY, True).execute(duplicate))

    pr_batch = SearchEvents(synthetic_collection(), DAY, 20).execute()
    subject = pr_batch["subjects"][0]
    pr_batch = AnalyzeEvents(
        {
            subject.subject_id: {
                "relevant": True,
                "relevance_reason": "合成patch展示内核路径变化。",
                "category": "kernel",
                "problem": "同步路径带来额外开销。",
                "mechanism": "将同步调用替换为融合调用。",
                "evidence_level": "proposal",
                "performance_summary": None,
                "limitations": ["patch不能单独证明性能收益。"],
                "evidence_quotes": ["fused();"],
            }
        },
        None,
        guard(),
    ).execute(pr_batch)
    pr_batch["cards"] = [
        pr_batch["cards"][0].model_copy(
            update={"final_status": "passed", "review_status": "auto_passed"}
        )
    ]
    pr_batch.update(review_log=[], review_disabled=False)
    pr_report = RenderDraft(DAY, synthetic=True).execute(pr_batch)["report_structured"]
    pr_entry = next(entry for section in pr_report.sections for entry in section.entries)
    assert "当日事件" in pr_entry.facts and subject.version.head_sha in pr_entry.facts["分析版本"]
    return {
        "total_cards": report.total_cards,
        "sections": [s.key for s in report.sections],
        "markdown_type": type(batch["report"]).__name__,
        "duplicate_card": error,
        "pr_report_events": len(subject.activity_events),
        "pr_report_version": pr_entry.facts["分析版本"],
    }


def report_review_loop():
    class BrokenReviewer:
        def review(self, *args, **kwargs):
            raise ValueError("Synthetic report review failure")

    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    result = ReportReviewLoopOperator(guard()).execute(batch)
    assert result["report_review"] == "auto_passed" and result["report_review_issues"] == []
    broken_batch = RenderDraft(DAY, True).execute(empty_report_batch())
    failed = ReportReviewLoopOperator(guard(), reviewer=BrokenReviewer()).execute(broken_batch)
    assert failed["report_review"] == "escalated"
    return {
        "report_review": result["report_review"],
        "issues": [],
        "rounds": len(result["report_review_log"]),
        "review_exception": failed["report_review"],
    }


def save_run():
    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    batch = ReportReviewLoopOperator(guard()).execute(batch)
    with TemporaryDirectory(prefix="operator-example-") as directory:
        destination = Path(directory) / "run"
        assert SaveRun(destination, {"run_id": "example"}).execute(batch) is None
        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["review_status"] == "needs_review"
        assert len(list(destination.iterdir())) == 8
        destination.with_name(destination.name + ".pending").mkdir()
        error = expect_error(FileExistsError, lambda: SaveRun(destination, {}).execute(batch))
        return {
            "files": sorted(p.name for p in destination.iterdir()),
            "review_status": manifest["review_status"],
            "existing_staging": error,
        }


def source_retrieval():
    def broken_collector(request, staging):
        raise ValueError("Synthetic collection failure")

    bundle = example_bundle()
    with TemporaryDirectory(prefix="operator-example-") as directory:
        node = SourceRetrieval(
            bundle.request,
            Path(directory),
            collector=lambda request, staging: bundle,
            run_id="example",
        )
        result = node.execute()
        assert result.run_id == "example" and isinstance(node.execute(), StopSignal)
        broken = SourceRetrieval(bundle.request, Path(directory), collector=broken_collector)
        error = expect_error(ValueError, broken.execute)
        assert isinstance(broken.execute(), StopSignal)
        return {
            "run_id": result.run_id,
            "status": result.status,
            "second_call": "StopSignal",
            "collector_exception": error,
            "after_exception": "StopSignal, no source-level retry",
        }


def persist_collection_checkpoint():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        assert (root / "saved/manifest.json").is_file() and len(checkpoint.manifest_sha256) == 64
        assert not (root / "staging").exists()
        error = expect_error(
            FileExistsError,
            lambda: PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
                example_bundle()
            ),
        )
        return {
            "collection_status": checkpoint.collection.status,
            "manifest_exists": True,
            "manifest_hash_length": len(checkpoint.manifest_sha256),
            "staging_exists": False,
            "existing_destination": error,
        }


def collection_receipt():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        node = CollectionReceipt()
        assert node.execute(checkpoint) is None
        with (root / "saved/manifest.json").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        error = expect_error(RuntimeError, lambda: node.execute(checkpoint))
        return {"unchanged_manifest": None, "changed_manifest": error}


def require_complete():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        node = RequireComplete()
        error = expect_error(ValueError, lambda: node.execute(checkpoint))
        complete = checkpoint.model_copy(
            update={"collection": checkpoint.collection.model_copy(update={"status": "complete"})}
        )
        assert node.execute(complete) is complete
        assert (root / "saved/manifest.json").is_file()
        return {
            "failed_bundle": error,
            "synthetic_complete_gate": "same object",
            "saved_manifest_preserved": True,
        }


CASES = {
    "SnapshotSource": snapshot_source,
    "SearchEvents": search_events,
    "SelectDailyEvents": select_daily_events,
    "AnalyzeEvents": analyze_events,
    "ExplodeCards": explode_cards,
    "ReworkCards": rework_cards,
    "MergeRework": merge_rework,
    "ReviewAgentNode": review_agent_node,
    "SearchAgentNode": search_agent_node,
    "ResearchAgentNode": research_agent_node,
    "TerminalCards": terminal_cards,
    "CollectCards": collect_cards,
    "RenderDraft": render_draft,
    "ReportReviewLoopOperator": report_review_loop,
    "SaveRun": save_run,
    "SourceRetrieval": source_retrieval,
    "PersistCollectionCheckpoint": persist_collection_checkpoint,
    "CollectionReceipt": collection_receipt,
    "RequireComplete": require_complete,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--case", choices=CASES)
    args = parser.parse_args()
    selected = CASES if args.all else {args.case: CASES[args.case]}
    results = {name: example() for name, example in selected.items()}
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
