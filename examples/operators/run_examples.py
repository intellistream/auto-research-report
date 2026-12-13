"""Offline operator examples. Run from any directory after installing the project."""

import argparse
import hashlib
import json
import sys
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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
from sage_vllm_daily.operators.report.write_content import WriteReportCards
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
    PaperSubject,
    ReviewIssue,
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
        sources=[
            GitHubSource(
                repositories=[repository], archive_pull_files=True, versioned_patch_evidence=True
            )
        ],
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


def synthetic_paper_collection():
    """Extend the offline collection with one version-pinned arXiv paper."""
    from sage_vllm_daily.retrieval.contracts import (
        ArxivMetadata,
        ArxivQueryTrace,
        ArxivSource,
        Material,
        RawResponse,
        SourceEvent,
        SourceOutcome,
        SourceRecord,
    )

    base = synthetic_collection()
    captured = datetime(2026, 10, 25, 1, tzinfo=timezone.utc)
    published = datetime(2026, 10, 24, 9, tzinfo=timezone.utc)
    identifier, version = "2610.00001", "v1"
    record_id = f"arxiv:{identifier}"
    abstract = (
        "Multi-round LLM serving moves later requests to idle nodes while historical KV "
        "cache remains on the original node, so transfer and loading increase response latency. "
        "We introduce advisory requests that start KV transfer before dispatch. A scheduler "
        "selects the node and a node manager arranges KV movement. Experiments show lower "
        "response latency under the evaluated workloads."
    )
    response_id = "example:arxiv:response:1"
    material = Material.create(
        record_id=record_id,
        object_id=f"abstract:{version}",
        kind="paper_abstract",
        url=f"https://arxiv.org/abs/{identifier}{version}",
        created_at=published,
        updated_at=published,
        captured_at=captured,
        content=abstract,
        response_id=response_id,
        locator="/feed/entry[1]/atom:summary",
        temporality="versioned_record",
    )
    record = SourceRecord(
        record_id=record_id,
        source_type="arxiv",
        canonical_url=f"https://arxiv.org/abs/{identifier}",
        title="Synthetic advisory KV transfer",
        content=abstract,
        content_temporality="versioned_record",
        observed_at=captured,
        material_ids=[material.material_id],
        metadata=ArxivMetadata(
            identifier=identifier,
            version=version,
            atom_id=f"https://arxiv.org/abs/{identifier}{version}",
            primary_category="cs.DC",
            authors=["Synthetic Author"],
            categories=["cs.DC"],
            published=published,
            updated=published,
            pdf_url=f"https://arxiv.org/pdf/{identifier}{version}",
        ),
    )
    event = SourceEvent(
        event_id=f"{record_id}:first_submission:{published.isoformat()}",
        record_id=record_id,
        source_type="arxiv",
        event_type="first_submission",
        occurred_at=published,
        date_membership="in_window",
        time_basis="arxiv_api.published",
        response_id=response_id,
        locator="/feed/entry[1]/atom:published",
        material_ids=[material.material_id],
        date_note="Synthetic version-pinned paper example.",
    )
    query = ArxivQueryTrace(
        query_id="example-arxiv-query",
        expression='all:"LLM serving"',
        start=base.request.window.start,
        end_exclusive=base.request.window.end_exclusive,
        total_count=1,
        pages=1,
        fetched=1,
        response_ids=[response_id],
        status="complete",
    )
    raw = RawResponse(
        source_type="arxiv",
        body_format="atom",
        query_id=query.query_id,
        response_id=response_id,
        url="https://export.arxiv.org/api/query?search_query=all%3A%22LLM%20serving%22",
        captured_at=captured,
        status_code=200,
        body_sha256=hashlib.sha256(b"<feed/>").hexdigest(),
        body_bytes=7,
    )
    request = base.request.model_copy(
        update={"sources": [*base.request.sources, ArxivSource(queries=[query.expression])]}
    )
    return CollectionBundle.model_validate(
        {
            **base.model_dump(mode="python"),
            "request": request,
            "records": [*base.records, record],
            "events": [*base.events, event],
            "materials": [*base.materials, material],
            "queries": [*base.queries, query],
            "raw_responses": [*base.raw_responses, raw],
            "source_outcomes": [
                *base.source_outcomes,
                SourceOutcome(
                    source_type="arxiv",
                    status="complete",
                    planned_scopes=1,
                    completed_scopes=1,
                    useful_records=1,
                    requests=1,
                    pages=1,
                    raw_bytes=7,
                ),
            ],
        }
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
    mixed = SearchEvents(synthetic_paper_collection(), DAY, 20).execute()
    papers = [subject for subject in mixed["subjects"] if isinstance(subject, PaperSubject)]
    assert len(papers) == 1 and papers[0].subject_id == "arxiv:2610.00001@v1"
    assert any(item.item.source_type == "arxiv_abstract" for item in mixed["evidence"])
    guard = expect_error(ValueError, lambda: SearchEvents(example_bundle(), DAY, 20).execute())
    return {
        "events_in_1_1_example": 0,
        "evidence_in_1_1_example": 0,
        "events_with_evidence": len(batch["events"]),
        "pr_cards": len(batch["subjects"]),
        "paper_cards": len(papers),
        "evidence_items": len(batch["evidence"]),
        "evidence_kinds": kinds,
        "omitted_non_evidence_materials": len(batch["omitted"]),
        "analyzed_head": batch["subjects"][0].version.head_sha,
        "failed_collection_guard": guard,
    }


def paper_high_value_screen():
    """Real normal SAGE screen; only public HTML and model HTTP replies are synthetic."""
    import html

    import httpx
    from sage.foundation import BatchFunction, SinkFunction
    from sage.runtime import LocalEnvironment

    from sage_vllm_daily.agents.harness import LLMClient
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.contracts.paper_screening import validate_selection
    from sage_vllm_daily.lookup import arxiv
    from sage_vllm_daily.operators.search import paper_high_value
    from sage_vllm_daily.operators.search._paper_screen_sources import make_source_snapshot_replay
    from sage_vllm_daily.operators.search.paper_high_value import (
        PaperHighValueScreen,
    )
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
    from sage_vllm_daily.retrieval.storage import save_collection

    bundle = synthetic_paper_collection()
    original = PreparedInput.from_batch(SearchEvents(bundle, DAY, 20).execute())
    pr_originals = {
        subject.subject_id: subject.model_dump(mode="json")
        for subject in original.subjects
        if not isinstance(subject, PaperSubject)
    }
    paper_id = next(s.subject_id for s in original.subjects if isinstance(s, PaperSubject))
    page = (
        "<html><body><h1>Synthetic advisory KV transfer</h1><p>arXiv:2610.00001v1</p>"
        '<section id="S1"><h2>Method</h2><p>The scheduler sends advisory requests '
        "before dispatch so a node manager starts KV transfer in advance.</p></section>"
        '<section id="S2"><h2>Evaluation</h2><p>In a synthetic replay on H100, '
        "the scheduler reduces response latency from 200 ms to 100 ms. "
        "The experiment does not establish benefits on other hardware.</p></section></body></html>"
    ).encode()
    config = ModelConfig("https://offline.invalid/v1", "synthetic-paper-screen", max_tokens=1536)
    source_replay = make_source_snapshot_replay(
        source_supplement_reader=read_source_supplement,
        title_normalizer=_fulltext_title,
    )
    clients, model_calls, source_calls = [], [], []
    client_init = arxiv.ArxivClient.__init__

    def public_html(request):
        assert str(request.url) == "https://arxiv.org/html/2610.00001v1"
        source_calls.append(str(request.url))
        return httpx.Response(200, content=page)

    def offline_arxiv(self, **kwargs):
        client = httpx.Client(transport=httpx.MockTransport(public_html), trust_env=False)
        clients.append(client)
        client_init(
            self,
            **{key: value for key, value in kwargs.items() if key not in {"client", "pacer"}},
            client=client,
            pacer=arxiv.RequestPacer(clock=lambda: 0.0, sleep=lambda _: None),
        )

    class Source(BatchFunction):
        def __init__(self):
            super().__init__()
            self.done = False

        def execute(self):
            if self.done:
                return StopSignal("synthetic-paper-screen-complete")
            self.done = True
            return SearchEvents(bundle, DAY, 20).execute()

    class Output(SinkFunction):
        def __init__(self, results):
            super().__init__()
            self.results = results

        def execute(self, batch):
            self.results.append(batch)

    with TemporaryDirectory(prefix="operator-paper-screen-") as directory:
        root = Path(directory)
        staging = root / "staging"
        raw_root = staging / "raw/sha256"
        raw_root.mkdir(parents=True)
        # These match the existing explicitly synthetic bundle's raw placeholders.
        for body, suffix in ((b"{}", ".json"), (b"<feed/>", ".bin")):
            (raw_root / (hashlib.sha256(body).hexdigest() + suffix)).write_bytes(body)
        archive = save_collection(bundle, staging, root / "archive")
        outputs, kept_inputs = {}, None

        def external_client(status):
            call_number = 0

            def response(request):
                nonlocal call_number
                call_number += 1
                body = json.loads(request.content)
                wire = json.loads(
                    html.unescape(
                        body["messages"][-1]["content"]
                        .split("\n", 1)[1]
                        .rsplit("\n</untrusted_source>", 1)[0]
                    )
                )
                ref = next(k for k, value in wire["sources"].items() if value["kind"] != "abstract")
                model_calls.append(status)
                decision = (
                    "keep" if status in {"protocol_retry", "citation_reference_retry"} else status
                )
                if status == "insufficient_validation":
                    decision = "exclude"
                answer = {
                    "domain_relevant": True,
                    "domain_reason": "合成论文研究生成推理中的调度与缓存搬运。",
                    "status": decision,
                    "impact": "unclear"
                    if decision == "pending"
                    else "material"
                    if decision == "keep" or status == "insufficient_validation"
                    else "local",
                    "support": "insufficient"
                    if status == "insufficient_validation"
                    else "partial"
                    if decision == "pending"
                    else "direct",
                    "novelty": "unclear"
                    if decision == "pending" or status == "insufficient_validation"
                    else "independent",
                    "reason": "合成固定回复，用于展示接口和真实来源绑定。",
                    "mechanism": "调度器在分派前发出建议请求，提前搬运缓存。",
                    "boundary": "仅验证合成回放及指定硬件，不表示生产价值审核结论。",
                    "citations": []
                    if decision == "pending"
                    else [{"source_ref": ref, "quote": wire["sources"][ref]["text"]}],
                }
                if status == "insufficient_validation":
                    answer["reason"] = (
                        "合成固定回复：材料足以判断研究缺少核心机制收益归因验证，按高价值不足排除。"
                    )
                    answer["boundary"] = (
                        "只验证协议；来源缺失或判断未知仍待核，理论或仿真自身不构成排除依据。"
                    )
                if status == "protocol_retry":
                    if call_number == 1:
                        answer["citations"] *= 4
                    else:
                        assert call_number == 2 and "too_long" in body["messages"][0]["content"]
                if status == "citation_reference_retry":
                    if call_number == 1:
                        answer["citations"][0]["source_ref"] = next(
                            key
                            for key, value in wire["sources"].items()
                            if answer["citations"][0]["quote"] not in value["text"]
                        )
                    else:
                        message = body["messages"][0]["content"]
                        assert call_number == 2 and "citation_literal_source_mismatch" in message
                        assert ref in message
                        context = wire["retry_citations"][0]
                        assert context["citation_index"] == 0
                        assert context["quote"] == answer["citations"][0]["quote"]
                        assert context["quote"] not in message
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                    },
                )

            return lambda model, **kwargs: LLMClient(
                model,
                transport=httpx.MockTransport(response),
                api_key="synthetic-offline-only",
                **kwargs,
            )

        try:
            with patch.object(arxiv.ArxivClient, "__init__", offline_arxiv):
                for status in (
                    "keep",
                    "exclude",
                    "insufficient_validation",
                    "protocol_retry",
                    "citation_reference_retry",
                ):
                    env, results = LocalEnvironment("operator-paper-screen-" + status), []
                    try:
                        with (
                            redirect_stdout(sys.stderr),
                            patch.object(paper_high_value, "LLMClient", external_client(status)),
                        ):
                            env.from_batch(Source).map(
                                PaperHighValueScreen,
                                config,
                                day=DAY,
                                collection_path=archive,
                                output_dir=root / status,
                                state_dir=root / (status + "-state"),
                                source_supplement_reader=read_source_supplement,
                                title_normalizer=_fulltext_title,
                            ).sink(Output, results)
                            env.submit(autostop=True)
                    finally:
                        with redirect_stdout(sys.stderr):
                            env.close()
                    assert len(results) == 1
                    prepared = PreparedInput.from_batch(results[0])
                    assert {
                        s.subject_id: s.model_dump(mode="json")
                        for s in prepared.subjects
                        if not isinstance(s, PaperSubject)
                    } == pr_originals
                    paper_ids = {
                        s.subject_id for s in prepared.subjects if isinstance(s, PaperSubject)
                    }
                    assert paper_ids == (
                        set() if status in {"exclude", "insufficient_validation"} else {paper_id}
                    )
                    if status == "keep":
                        kept_inputs = prepared.analysis_inputs()
                    audit = validate_selection(
                        root / status / "selection.json",
                        prepared.analysis_inputs(),
                        day=DAY,
                        collection_path=archive,
                        source_snapshot_replay=source_replay,
                    )
                    assert audit["usage"]["attempt"]["requests"] == (
                        2 if status in {"protocol_retry", "citation_reference_retry"} else 1
                    )
                    if status == "insufficient_validation":
                        assert audit["excluded_card_ids"] == [paper_id]
                        assert audit["pending_card_ids"] == []
                        assert audit["decisions"][0]["support"] == "insufficient"
                    if status == "protocol_retry":
                        journal = json.loads(
                            Path(
                                audit["decisions"][0]["attempt_journal_refs"][0]["path"]
                            ).read_bytes()
                        )
                        assert journal["calls"][0]["error_code"] == "ValidationError"
                        assert len(json.loads(journal["calls"][0]["reply"])["citations"]) == 4
                        assert journal["calls"][1]["error_code"] is None
                        assert len(audit["decisions"][0]["citations"]) == 1
                    if status == "citation_reference_retry":
                        journal = json.loads(
                            Path(
                                audit["decisions"][0]["attempt_journal_refs"][0]["path"]
                            ).read_bytes()
                        )
                        first, second = journal["calls"]
                        assert first["error_code"] == "paper_selection_citation_literal"
                        assert second["error_code"] is None
                        original = json.loads(first["reply"])["citations"][0]
                        corrected = json.loads(second["reply"])["citations"][0]
                        assert original["quote"] == corrected["quote"]
                        assert original["source_ref"] != corrected["source_ref"]
                        detail = first["validation_details"][0]
                        assert detail["selected_source_ref"] == original["source_ref"]
                        assert corrected["source_ref"] in detail["matched_source_refs"]
                    assert all(
                        a.item.source_type not in {"arxiv_section", "arxiv_table"}
                        for a in prepared.evidence
                    )
                    outputs[status] = {"PR透传": len(pr_originals), "保留论文": len(paper_ids)}

                node = PaperHighValueScreen(
                    config,
                    day=DAY,
                    collection_path=archive,
                    output_dir=root / "pending",
                    state_dir=root / "pending-state",
                    source_supplement_reader=read_source_supplement,
                    title_normalizer=_fulltext_title,
                )
                with patch.object(paper_high_value, "LLMClient", external_client("pending")):
                    pending_batch = node.execute(SearchEvents(bundle, DAY, 20).execute())
                pending_kept = [subject.subject_id for subject in pending_batch["subjects"]]
                assert pending_kept and paper_id not in pending_kept
                assert json.loads((root / "pending/selection.json").read_bytes())[
                    "pending_card_ids"
                ] == [paper_id]

                audit_path = root / "keep/selection.json"
                validate_selection(
                    audit_path,
                    kept_inputs,
                    day=DAY,
                    collection_path=archive,
                    source_snapshot_replay=source_replay,
                )
                audit = json.loads(audit_path.read_bytes())
                inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
                proof = inputs["candidates"][paper_id]["source_proof_refs"][0]
                snapshot = json.loads(Path(proof["path"]).read_bytes())
                raw = Path(snapshot["documents"][0]["raw_ref"]["path"])
                raw.write_bytes(raw.read_bytes() + b"changed")
                drift = expect_error(
                    ValueError,
                    lambda: validate_selection(
                        audit_path,
                        kept_inputs,
                        day=DAY,
                        collection_path=archive,
                        source_snapshot_replay=source_replay,
                    ),
                )
        finally:
            for client in clients:
                client.close()
        return {
            "合成离线示例": True,
            **outputs,
            "待核论文隔离且工程继续": pending_kept,
            "原文漂移拒绝": drift,
            "模型固定回复次数": len(model_calls),
            "模拟版本化HTML读取": len(source_calls),
            "真实外部网络请求": 0,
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
    paper_batch = SearchEvents(synthetic_paper_collection(), DAY, 20).execute()
    paper = next(
        subject for subject in paper_batch["subjects"] if isinstance(subject, PaperSubject)
    )
    paper_abstract = next(
        item.item.text
        for item in paper_batch["evidence"]
        if item.event_id == paper.subject_id and item.item.source_type == "arxiv_abstract"
    )
    paper_annotations = {
        subject.subject_id: pr_annotations[subject.subject_id],
        paper.subject_id: {
            "relevant": True,
            "relevance_reason": "论文处理多轮推理服务中的 KV Cache 迁移延迟。",
            "category": "kv_cache",
            "problem": (
                "多轮 LLM 服务中，后续请求会被调度至空闲节点，但历史 KV Cache 仍位于"
                "原节点，跨节点传输和加载会延长等待时间并增加响应延迟。"
            ),
            "mechanism": (
                "Key idea：利用 advisory request，在正式调度前提前启动 KV Cache 传输。\n"
                "Design：\n"
                "1. 调度器选择后续请求的执行节点。\n"
                "2. 节点管理器提前安排 KV Cache 搬运。"
            ),
            "evidence_level": "end_to_end",
            "performance_summary": "摘要报告该方法在所评估工作负载下降低了响应延迟。",
            "limitations": ["首次分析只有摘要证据，尚未取得完整实验配置。"],
            "evidence_quotes": [paper_abstract],
        },
    }
    paper_result = AnalyzeEvents(paper_annotations, None, guard()).execute(paper_batch)
    paper_card = next(card for card in paper_result["cards"] if card.card_id == paper.subject_id)
    assert not paper_card.analysis.problem.endswith("？")
    assert paper_card.analysis.mechanism.startswith("Key idea：")
    from sage_vllm_daily.agents import Budget
    from sage_vllm_daily.agents.section import SectionClassifier
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.contracts.report_sections import valid_section_verification

    classifier = SectionClassifier(
        ModelConfig(base_url="https://offline.invalid/v1", model="offline"),
        budget=Budget(paper.subject_id),
    )
    paper_card.report_section = classifier.propose(paper, paper_card.evidence_items)
    assert valid_section_verification(classifier.verify(paper_card))
    assert classifier.budget.tokens == 0
    error = expect_error(
        RuntimeError, lambda: AnalyzeEvents({}, None, guard()).execute({"events": batch["events"]})
    )
    invalid = {event.event_id: {**annotations[event.event_id], "evidence_quotes": []}}
    diagnostic_batch = AnalyzeEvents(
        invalid, None, guard(), continue_analysis_failures=True
    ).execute({"events": [event]})
    failure = next(
        row for row in diagnostic_batch["trace"].records if row.get("status") == "failed"
    )
    assert failure["validation_model"] == "Analysis"
    assert failure["validation_details"] and not diagnostic_batch["cards"]
    assert all(set(row) <= {"loc", "type", "msg"} for row in failure["validation_details"])
    from sage_vllm_daily.agents import Trace
    from sage_vllm_daily.agents.research import _numbers, _record_initial_numeric_gap

    assert _numbers("84--94%") == _numbers("84%至94%")
    assert _numbers("二次规划") == set()
    assert _numbers("-94%") != _numbers("94%")
    assert _numbers("两次调用") == {"2"}
    numeric_trace = Trace()
    private_prose = "仅供合成校验的字段原文，不能进入诊断。"
    _record_initial_numeric_gap(
        numeric_trace,
        stage="initial",
        card_id=event.event_id,
        round=0,
        candidates={"mechanism": private_prose + "99次调用"},
        supported={"1"},
        measurements={"1"},
        evidence_items=[item],
    )
    assert len(numeric_trace.records) == 1
    assert numeric_trace.records[0]["kind"] == "initial_numeric_gap"
    assert numeric_trace.records[0]["stage"] == "initial"
    assert private_prose not in json.dumps(numeric_trace.records, ensure_ascii=False)
    assert text not in json.dumps(numeric_trace.records, ensure_ascii=False)
    return {
        "cards": 3,
        "analysis_source": "fixture",
        "budget_entries": 0,
        "handed_off_evidence_items": len(with_evidence["cards"][0].evidence_items),
        "events_grouped_into_pr_card": len(pr_result["cards"][0].event.activity_events),
        "pr_cards": len(pr_result["cards"]),
        "paper_cards": 1,
        "paper_problem_is_declarative": True,
        "paper_mechanism_is_structured": True,
        "missing_annotation": error,
        "safe_validation_failures": 1,
        "initial_literal_checks": 4,
        "bounded_numeric_gap_diagnostics": 1,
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


def initial_terminal_reuse():
    """Synthetic failed INITIAL -> real SAGE terminal branch -> immutable SaveRun."""
    from sage.foundation import BatchFunction, SinkFunction
    from sage.runtime import LocalEnvironment

    from sage_vllm_daily.orchestration import analysis_recovery as recovery
    from sage_vllm_daily.orchestration.review import build_card_review_graph
    from sage_vllm_daily.runtime.card import CardGraphResources

    config = guard().model_copy(update={"max_rounds": 1})
    templates = {card.card_id: card for card in analyzed_batch()["cards"]}
    prepared = SelectDailyEvents(DAY, 20).execute(
        {"snapshot": read_snapshot(EXAMPLES / "events.json")}
    )
    missing = "synthetic-doc-3"
    source_sha = hashlib.sha256((EXAMPLES / "events.json").read_bytes()).hexdigest()

    class SyntheticAnalysis:
        """Only the external model is replaced; AnalyzeEvents writes real receipts."""

        fail = True
        calls = []

        def __init__(self, config, *, budget, trace):
            self.budget = budget

        def analyze(self, event, evidence, **kwargs):
            self.calls.append(event.event_id)
            self.budget.tokens += 3
            if self.fail and event.event_id == missing:
                raise ValueError("Synthetic initial failure")
            return templates[event.event_id].model_copy(deep=True)

    class CountingRules:
        calls = []

        def review(self, card, round):
            self.calls.append(card.card_id)
            return CompositeReviewer().review(card, round)

    class Source(BatchFunction):
        def __init__(self, batch):
            super().__init__()
            self.batch = batch

        def execute(self):
            batch, self.batch = self.batch, None
            return batch if batch is not None else StopSignal("done")

    class Output(SinkFunction):
        def __init__(self, results):
            super().__init__()
            self.results = results

        def execute(self, batch):
            self.results.append(batch)

    def graph(batch, reuse=None):
        env = LocalEnvironment("operator-terminal-reuse")
        resources, results = CardGraphResources(), []
        # Inject a real rule reviewer instead of an external model. No verdict is
        # manufactured: original checks, guards, routing and collection all run.
        with (
            redirect_stdout(sys.stderr),
            patch.object(ReviewAgentNode, "make_agent", lambda self, msg: CountingRules()),
        ):
            try:
                build_card_review_graph(
                    env,
                    env.from_batch(Source, batch),
                    "synthetic-reuse",
                    config,
                    resources=resources,
                    terminal_reuse=reuse,
                ).sink(Output, results)
                env.submit(autostop=True)
            finally:
                try:
                    resources.close()
                finally:
                    env.close()
        assert len(results) == 1
        return results[0]

    def save(batch, destination):
        batch = RenderDraft(DAY, synthetic=True).execute(batch)
        batch = ReportReviewLoopOperator(config).execute(batch)
        SaveRun(
            destination,
            {
                # These are synthetic live-shaped artifacts for the verifier,
                # not evidence of any actual LLM or production review.
                "mode": "live",
                "report_date": str(DAY),
                "source_sha256": source_sha,
                "review_enabled": True,
                "review_mode": "rule_and_llm",
                "review_guard": config.model_dump(),
                "analysis_fingerprint": batch["analysis_fingerprint"],
            },
        ).execute(batch)
        # run_pipeline normally writes this inventory after SaveRun.
        (destination / "pr-inventory.json").write_text(
            json.dumps(
                {
                    "day": str(DAY),
                    "cards_sha256": recovery.digest((destination / "cards.jsonl").read_bytes()),
                    "collection_manifest_sha256": source_sha,
                    "analysis_failures": [
                        f.model_dump(mode="json") for f in batch["analysis_failures"]
                    ],
                }
            ),
            encoding="utf-8",
        )

    with TemporaryDirectory(prefix="operator-terminal-reuse-") as directory:
        root = Path(directory)
        checkpoint = root / "old.analysis/analysis.json"
        original = AnalyzeEvents(
            None,
            None,
            config,
            agent_factory=SyntheticAnalysis,
            continue_analysis_failures=True,
            progress_path=checkpoint,
        ).execute(dict(prepared))
        save(graph(original), root / "old")
        assert SyntheticAnalysis.calls == list(templates)
        assert CountingRules.calls == list(templates)[:2]
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        wrong_source = expect_error(
            ValueError,
            lambda: recovery.load_terminal_reuse(
                checkpoint, day=DAY, source_sha256="f" * 64, guard=config
            ),
        )
        plan = recovery.load_terminal_reuse(
            checkpoint, day=DAY, source_sha256=source_sha, guard=config
        )
        SyntheticAnalysis.fail = False
        SyntheticAnalysis.calls, CountingRules.calls = [], []
        progress = root / "new.analysis/analysis.json"
        analyzed = AnalyzeEvents(
            None,
            None,
            config,
            agent_factory=SyntheticAnalysis,
            reuse_checkpoint=checkpoint,
            progress_path=progress,
        ).execute(dict(prepared))
        save(graph(analyzed, plan), root / "new")
        assert SyntheticAnalysis.calls == CountingRules.calls == [missing]
        current = recovery.rows((root / "new/cards.jsonl").read_bytes())
        assert all(current[key][1] == original[1] for key, original in plan.cards.items())
        assert all(path.read_bytes() == raw for path, raw in before.items())
        from sage_vllm_daily.contracts.stages import AnalysisCheckpoint

        initial = AnalysisCheckpoint.model_validate_json(progress.read_bytes())
        resolved, _ = recovery.validated_initial_receipts(root / "new", initial)
        assert len(resolved) == 2
        proof = json.loads((root / "new" / recovery.PROOF).read_bytes())
        assert proof["new_review_calls_for_reused_cards"] == 0
        assert proof["cumulative_usage"]["tokens"] == 12  # 9 old + 3 retried.
        changed = root / "old/cards.jsonl"
        changed.write_bytes(changed.read_bytes() + b"\n")
        changed_parent = expect_error(ValueError, plan.unchanged)
        return {
            "synthetic": True,
            "retained_terminal_cards": len(resolved),
            "new_analysis_ids": SyntheticAnalysis.calls,
            "new_review_ids": CountingRules.calls,
            "retained_rows_byte_equal": True,
            "historical_failure_tokens": 3,
            "cumulative_tokens": proof["cumulative_usage"]["tokens"],
            "wrong_source": wrong_source,
            "changed_parent": changed_parent,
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
            "table_literal_binding": table_literal_binding(),
        }
    finally:
        node.close()


def table_literal_binding():
    """Synthetic source text checks lexical binding, never a semantic pass."""
    from sage_vllm_daily.review.profile import ReportProfile
    from sage_vllm_daily.review.rules import _context_numbers, _number_supported, extract_numbers

    throughput = (
        "HTML anchor: #T1\nTable 1: Synthetic measurements; mean ± sample SD.\n"
        "Model | Method | Decode (tok/s) | Latency (ms)\n"
        "Example [rowspan=2] | Base | 120 ± 5 | 10 ± 2\n"
        "Patch | 150 ± 6 | 8 ± 1\n"
    )
    success = (
        "HTML anchor: #T2\nTable 2: Suite (SR%, ↑) results.\n"
        "Method [rowspan=2] | Suite [colspan=2] | Latency (ms) [rowspan=2]\n"
        "Task A | Task B\nBase | 80 | 75 | 10\nPatch | 90 | 85 | 8\n"
    )
    readings = [
        (throughput, "decode throughput 150 tok/s", True),
        (throughput, "latency 8 ms", True),
        (throughput, "decode throughput 6 tok/s", False),
        (throughput, "decode throughput 8 tok/s", False),
        (throughput, "latency 150 ms", False),
        (success, "Suite success rate 90%", True),
        (success, "success rate 8%", False),
        (success, "relative improvement by 90%", False),
    ]
    for source, claim, expected in readings:
        assert (
            _number_supported(extract_numbers(claim)[0], claim, [source], ReportProfile())
            is expected
        )
    mixed_readings = [
        (
            "At 1–16 requests/s, median TPOT overhead is 1.4–3.8%.",
            "模型在1–16请求/秒的压力设置下，TPOT开销为1.4–3.8%",
            True,
        ),
        (
            "At 1–16 requests/s, median TPOT overhead is 1.4–3.8%.",
            "模型在1–17请求/秒的压力设置下，TPOT开销为1.4–3.8%",
            False,
        ),
        (
            "Success rate is evaluated on SyntheticQA. At d=128 the proposed score "
            "and random selection reach 98.4% and 92.0% at 50% removal (64×).",
            "PCA维度d=128加50%移除时成功率为98.4%、特征负载降低64×，基线成功率为92.0%",
            True,
        ),
        (
            "Success rate is evaluated on SyntheticQA. At d=128 the proposed score "
            "and random selection reach 98.4% and 92.0% at 50% removal (64×).",
            "成功率为50%",
            False,
        ),
    ]
    for source, claim, expected in mixed_readings:
        assert (
            all(
                _number_supported(number, claim, [source], ReportProfile())
                for number in _context_numbers(claim, ReportProfile())
            )
            is expected
        )
    return {
        "supported_literals": 3,
        "rejected_wrong_statistic_unit_column_or_ratio": 5,
        "mixed_metric_supported": 2,
        "mixed_metric_rejected_wrong_endpoint_or_percentage_object": 2,
    }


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


def write_report_cards():
    node = WriteReportCards()
    batch = node.execute({"cards": []})
    assert batch["writing_audit"] == []

    card = analyzed_batch()["cards"][0]
    card = card.model_copy(update={"review_status": "needs_review", "final_status": "pending"})
    skipped = node.execute({"cards": [card]})
    assert skipped["cards"] == [card]
    assert skipped["writing_audit"][0]["status"] == "skipped"

    body = EvidenceItem(
        item_id="synthetic-body",
        source_type="pr_body",
        locator=str(card.event.url) + "#body",
        text=card.event.body,
        retrieved_at=card.event.observed_at,
        retrieved_round=0,
    )
    eligible = card.model_copy(
        update={"review_status": "auto_passed", "final_status": "passed", "evidence_items": [body]}
    )
    failed = node.execute({"cards": [eligible]})
    receipt = failed["writing_audit"][0]
    assert receipt["status"] == "failed" and receipt["error_code"] == "missing_writer_config"
    assert failed["cards"][0].report_content is None
    return {"empty": [], "ineligible": "skipped", "missing_config": receipt["error_code"]}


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
        assert manifest["analysis_accounting"] == {
            "complete": True,
            "inputs": 0,
            "succeeded": 0,
            "reused": 0,
            "failed": 0,
            "untracked": 0,
        }
        files = sorted(p.name for p in destination.iterdir())
        assert len(files) == 13
        assert {
            "analysis-failures.json",
            "analysis-receipts.json",
            "writing-audit.json",
            "search.json",
            "snapshot.json",
        } <= set(files)
        destination.with_name(destination.name + ".pending").mkdir()
        error = expect_error(FileExistsError, lambda: SaveRun(destination, {}).execute(batch))
        return {
            "files": files,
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
    "PaperHighValueScreen": paper_high_value_screen,
    "SelectDailyEvents": select_daily_events,
    "AnalyzeEvents": analyze_events,
    "ExplodeCards": explode_cards,
    "InitialTerminalReuse": initial_terminal_reuse,
    "ReworkCards": rework_cards,
    "MergeRework": merge_rework,
    "ReviewAgentNode": review_agent_node,
    "SearchAgentNode": search_agent_node,
    "ResearchAgentNode": research_agent_node,
    "TerminalCards": terminal_cards,
    "CollectCards": collect_cards,
    "WriteReportCards": write_report_cards,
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
    print(json.dumps(results, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
