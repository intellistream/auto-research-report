"""Stage 2: papers enter the analysis chain from a verified collection.

Every archive here is built by the real arXiv adapter over `httpx.MockTransport` and
then replayed through `save_collection` / `replay_collection`, so the events under test
come from archived Atom bytes rather than hand-written `PaperEvent` objects.
"""

import json
from datetime import date, datetime, timezone

import httpx
import pytest

from sage_vllm_daily.collectors.snapshot import select_events
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.analysis.analyze import AnalyzeEvents, InitialAnalysisFailed
from sage_vllm_daily.retrieval.arxiv import make_arxiv_adapter
from sage_vllm_daily.retrieval.contracts import (
    ArxivSource,
    Budget,
    GitHubSource,
    RetrievalRequest,
    Window,
)
from sage_vllm_daily.retrieval.dispatch import collect_sources
from sage_vllm_daily.retrieval.github import make_github_adapter
from sage_vllm_daily.retrieval.projection import project_events
from sage_vllm_daily.retrieval.storage import replay_collection, save_collection
from sage_vllm_daily.schemas import (
    Analysis,
    EvidenceCard,
    EvidenceItem,
    LoopGuardConfig,
    PaperEvent,
    PaperSubject,
    PullRequestSubject,
)

DAY = date(2026, 10, 21)
WINDOW = Window.for_day(DAY)
NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)
REPO = "vllm-project/vllm"


def entry(arxiv_id="2610.00001v1", title="KV cache study", summary="Abstract text", **times):
    published = times.pop("published", "2026-10-21T02:00:00Z")
    updated = times.pop("updated", published)
    return (
        "<entry>"
        f"<id>https://arxiv.org/abs/{arxiv_id}</id>"
        f"<title>{title}</title><summary>{summary}</summary>"
        "<author><name>A. Author</name></author>"
        '<category term="cs.DC"/>'
        f"<published>{published}</published>"
        f"<updated>{updated}</updated>"
        "</entry>"
    )


def feed(entries, total, start, size=1):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
        f"<os:totalResults>{total}</os:totalResults>"
        f"<os:startIndex>{start}</os:startIndex>"
        f"<os:itemsPerPage>{size}</os:itemsPerPage>"
        f"{entries}</feed>"
    ).encode()


def paged(pages, calls=None):
    def handler(request):
        offset = int(request.url.params["start"])
        if calls is not None:
            calls.append(request.url.params["search_query"])
        return httpx.Response(200, content=pages[offset])

    return handler


def pr_payload(number=1):
    return dict(
        number=number,
        node_id=f"PR_{number}",
        title="Kernel improvement",
        body="Fused the attention kernel.",
        html_url=f"https://github.com/{REPO}/pull/{number}",
        user={"login": "dev"},
        draft=False,
        state="closed",
        merged_at="2026-10-21T08:00:00Z",
        closed_at="2026-10-21T08:00:00Z",
        created_at="2026-10-21T01:00:00Z",
        updated_at="2026-10-21T09:00:00Z",
        labels=[],
        head={"sha": "a" * 40},
        base={"sha": "b" * 40},
    )


def github_handler(request):
    payload = pr_payload()
    if request.url.path == "/search/issues":
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [payload]}
        )
    tail = request.url.path.rsplit("/", 1)[1]
    if "/pulls/" in request.url.path and tail.isdigit():
        return httpx.Response(200, json=payload)
    return httpx.Response(200, json=[])


def collect(root, *, arxiv_pages=None, github=False, queries=('all:"KV cache"',)):
    sources = []
    adapters = {}
    if github:
        sources.append(GitHubSource(repositories=[REPO]))
        adapters["github"] = make_github_adapter(
            client=httpx.Client(transport=httpx.MockTransport(github_handler)),
            now=lambda: NOW,
            sleep=lambda _: None,
        )
    if arxiv_pages is not None:
        sources.append(ArxivSource(queries=list(queries)))
        adapters["arxiv"] = make_arxiv_adapter(
            client=httpx.Client(transport=httpx.MockTransport(paged(arxiv_pages))),
            now=lambda: NOW,
            sleep=lambda _: None,
            page_size=1,
        )
    request = RetrievalRequest(window=WINDOW, sources=sources, budget=Budget())
    return collect_sources(request, root, adapters=adapters, now=lambda: NOW)


def archived(bundle, staging, destination):
    """Save and replay, so every assertion runs on bytes that came back from disk."""
    return replay_collection(save_collection(bundle, staging, destination))


def test_one_paper_becomes_exactly_one_typed_event(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)})
    assert bundle.status == "complete"

    snapshot = project_events(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    papers = [event for event in snapshot.events if isinstance(event, PaperEvent)]
    assert len(papers) == 1
    paper = papers[0]
    source = bundle.events[0]
    assert paper.event_id == source.event_id
    assert paper.arxiv_id == "2610.00001"
    assert paper.version == "v1"
    assert paper.title == "KV cache study"
    assert str(paper.url) == "https://arxiv.org/abs/2610.00001v1"
    assert paper.abstract == "Abstract text"
    assert (
        paper.occurred_at == source.occurred_at == datetime(2026, 10, 21, 2, 0, tzinfo=timezone.utc)
    )
    assert paper.observed_at == bundle.records[0].observed_at
    assert paper.event_type == "first_submission"
    assert [event.event_id for event in select_events(snapshot.events, DAY)] == [paper.event_id]


def test_an_unpinned_version_is_not_dressed_up(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry("2610.00002"), 1, 0)})

    snapshot = project_events(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    paper = snapshot.events[0]
    assert paper.version is None
    assert str(paper.url) == "https://arxiv.org/abs/2610.00002"


def test_an_unpinned_paper_is_rejected_before_analysis(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry("2610.00002"), 1, 0)})
    replayed = archived(bundle, tmp_path / "collection", tmp_path / "archive")

    with pytest.raises(ValueError, match="requires an archived version"):
        search(replayed)


def test_observing_v2_does_not_invent_a_version_update(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry("2610.00003v2"), 1, 0)})

    snapshot = project_events(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert [event.event_type for event in snapshot.events] == ["first_submission"]
    assert snapshot.events[0].version == "v2"


def test_repeated_query_hits_stay_one_event(tmp_path):
    bundle = collect(
        tmp_path / "raw",
        arxiv_pages={0: feed(entry(), 1, 0)},
        queries=('all:"KV cache"', 'all:"vLLM"'),
    )
    snapshot = project_events(bundle)

    assert len(snapshot.events) == 1
    assert len(bundle.discoveries[0].query_ids) == 2


def test_a_mixed_collection_keeps_both_sources(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)}, github=True)
    assert bundle.status == "complete"

    snapshot = project_events(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert {event.source_type for event in snapshot.events} == {"github", "arxiv"}
    selected = select_events(snapshot.events, DAY)
    assert {event.source_type for event in selected} == {"github", "arxiv"}


def test_a_github_only_collection_projects_no_papers(tmp_path):
    bundle = collect(tmp_path / "collection", github=True)

    snapshot = project_events(bundle)

    assert {event.source_type for event in snapshot.events} == {"github"}


def test_a_paper_without_archived_text_fails_loudly(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)})
    record = bundle.records[0].model_copy(update={"content": "   "})
    damaged = bundle.model_copy(update={"records": [record]})

    with pytest.raises(ValueError, match="2610.00001"):
        project_events(damaged)


# --- first-round evidence --------------------------------------------------


def guard():
    return LoopGuardConfig(
        max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
    )


def at(hour):
    return datetime(2026, 10, 21, hour, tzinfo=timezone.utc)


def paper_event(event_id, when):
    return PaperEvent(
        event_id=event_id,
        arxiv_id="2610.00001",
        version="v1",
        title="KV cache study",
        url="https://arxiv.org/abs/2610.00001v1",
        event_type="first_submission",
        occurred_at=when,
        observed_at=when,
        abstract="Abstract text",
        provenance="arxiv",
    )


def analysis(quote):
    return Analysis(
        relevant=True,
        relevance_reason="研究 KV cache 的组织方式。",
        category="kv_cache",
        problem="摘要提出的分页缓存问题。",
        mechanism="摘要描述的机制。",
        evidence_level="proposal",
        performance_summary=None,
        limitations=["摘要未给出实验条件"],
        evidence_quotes=[quote],
    )


def search(bundle, **options):
    from sage_vllm_daily.operators.search.events import SearchEvents

    return SearchEvents(bundle, DAY, **options).execute()


def test_a_paper_abstract_arrives_as_arxiv_abstract_evidence(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)})
    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    (attachment,) = batch["evidence"]
    item = attachment.item
    material = next(m for m in bundle.materials if m.material_id == item.item_id)
    assert item.source_type == "arxiv_abstract"
    assert item.locator == str(material.url)
    assert item.text == "Abstract text"
    assert item.retrieved_at == material.captured_at
    assert item.retrieved_round == 0
    assert attachment.response_id == material.response_id
    assert attachment.sha256 == material.sha256
    assert not attachment.truncated
    assert batch["evidence_gaps"] == []


def test_a_paper_updated_after_the_cutoff_is_a_gap_not_a_disappearance(tmp_path):
    """The archived abstract describes a later version, so it cannot be quoted for this day."""
    bundle = collect(
        tmp_path / "collection",
        arxiv_pages={0: feed(entry(updated="2026-10-25T00:00:00Z"), 1, 0)},
    )
    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert batch["events"], "the paper must still be selected"
    (gap,) = batch["evidence_gaps"]
    assert gap.reason == "material_excluded"
    assert [entry.material_id for entry in gap.excluded] == [bundle.materials[0].material_id]
    assert gap.excluded[0].cause == "Material cannot be attributed to the cutoff"
    assert batch["evidence"] == []


def test_a_long_abstract_is_kept_as_a_flagged_prefix(tmp_path):
    long_summary = "x" * 600
    bundle = collect(
        tmp_path / "collection", arxiv_pages={0: feed(entry(summary=long_summary), 1, 0)}
    )
    batch = search(
        archived(bundle, tmp_path / "collection", tmp_path / "archive"),
        max_chars_per_event=250,
    )

    (attachment,) = batch["evidence"]
    assert attachment.truncated is True
    assert len(attachment.item.text) == 250
    assert attachment.item.text == long_summary[:250]
    assert batch["omitted"] == []


def test_a_paper_that_cannot_fit_the_budget_is_an_explicit_gap(tmp_path):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(summary="y" * 400), 1, 0)})
    batch = search(
        archived(bundle, tmp_path / "collection", tmp_path / "archive"),
        max_chars_per_event=100,
    )

    (gap,) = batch["evidence_gaps"]
    assert gap.reason == "char_budget"
    assert batch["evidence"] == []


# --- model analysis --------------------------------------------------------


def analyzing_agent(answer, seen):
    """A real ResearchAgent behind an offline transport; returns its factory.

    `answer` is called with the parsed payload, so a mixed batch can be answered by
    subject rather than by call order.
    """
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.config import ModelConfig

    config = ModelConfig(base_url="https://model.example.invalid/v1", model="test-model")

    def handle(request):
        body = json.loads(request.content)
        payload = payload_of(body)
        seen.append(body)
        if "source_kind" in payload:
            # The editorial placement pass shares this transport; answer it with a
            # valid, evidence-backed proposal so the real path runs.
            span = payload["source_spans"][0]["span_id"]
            output = {
                "primary_change": payload["title"],
                "primary_span_id": span,
                "context_only": "仅提供背景",
                "reason": "按来源主题归入论文栏",
                "evidence_span_ids": [span],
                "section_id": "papers" if payload["source_kind"] == "paper" else None,
            }
            if output["section_id"] is None:
                output["primary_span_id"] = None
        else:
            output = answer(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": output if isinstance(output, str) else json.dumps(output)
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    def factory(_config, **kwargs):
        return ResearchAgent(
            config,
            transport=httpx.MockTransport(handle),
            api_key="offline-placeholder",
            max_retries=0,
            **kwargs,
        )

    return factory


def payload_of(request_body):
    """The structured payload the harness wrapped in <untrusted_source id="...">."""
    content = request_body["messages"][1]["content"]
    start = content.index(">", content.index("<untrusted_source")) + 1
    return json.loads(content[start : content.rindex("</untrusted_source>")].strip())


def analysis_payload(quote="Abstract text", **changes):
    payload = {
        "relevant": True,
        "relevance_reason": "研究 KV cache 的组织方式。",
        "category": "kv_cache",
        "problem": "摘要提出的分页缓存问题。",
        "mechanism": "摘要描述的机制。",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": ["摘要未给出实验条件"],
        "evidence_quotes": [quote],
    }
    payload.update(changes)
    return payload


def analyze(batch, agent_factory, tmp_path=None):
    from sage_vllm_daily.schemas import LoopGuardConfig

    node = AnalyzeEvents(
        None,
        ModelConfig(base_url="https://model.example.invalid/v1", model="test-model"),
        LoopGuardConfig(
            max_tokens_per_card=16384, max_tool_calls_per_card=16, max_seconds_per_card=120
        ),
        checkpoint_path=tmp_path,
        agent_factory=agent_factory,
    )
    try:
        return node.execute(batch)
    except InitialAnalysisFailed as failed:
        return failed


def paper_batch(tmp_path, *, github=False):
    bundle = collect(tmp_path / "collection", arxiv_pages={0: feed(entry(), 1, 0)}, github=github)
    return search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))


def test_a_paper_subject_is_analysed_with_the_paper_prompt(tmp_path):
    batch = paper_batch(tmp_path)
    seen = []

    result = analyze(
        batch,
        analyzing_agent(
            lambda _payload: analysis_payload(evidence_quotes=[], evidence_span_ids=["s1"]),
            seen,
        ),
    )

    analyses = [item for item in seen if "paper" in payload_of(item)]
    assert len(analyses) == 1, "one analysis call for the one paper subject"
    payload = payload_of(analyses[0])
    assert payload["paper"]["arxiv_id"] == "2610.00001"
    assert "abstract" not in payload["paper"], "the abstract is evidence, not body metadata"
    assert payload["evidence"][0]["source_type"] == "arxiv_abstract"
    assert "论文" in analyses[0]["messages"][0]["content"]
    card = result["cards"][0]
    assert card.analysis_source == "llm"
    assert isinstance(card.event, PaperSubject)
    assert card.event.version == "v1"
    assert card.card_id == card.event.subject_id
    assert [item.source_type for item in card.evidence_items] == ["arxiv_abstract"]


def test_a_mixed_batch_analyses_both_subjects(tmp_path):
    batch = paper_batch(tmp_path, github=True)
    assert {type(subject) for subject in batch["subjects"]} == {
        PullRequestSubject,
        PaperSubject,
    }
    seen = []

    def answer(payload):
        return (
            analysis_payload()
            if "paper" in payload
            else analysis_payload("Fused the attention kernel.")
        )

    result = analyze(batch, analyzing_agent(answer, seen))

    kinds = [payload_of(item).keys() for item in seen if "source_kind" not in payload_of(item)]
    assert len(kinds) == len(batch["subjects"]) == 2, "one analysis call per subject"
    assert any("event" in keys for keys in kinds)
    assert any("paper" in keys for keys in kinds)
    assert {type(card.event) for card in result["cards"]} == {
        PullRequestSubject,
        PaperSubject,
    }
    assert {card.analysis_source for card in result["cards"]} == {"llm"}


def test_a_number_the_abstract_does_not_contain_fails_the_unit(tmp_path):
    batch = paper_batch(tmp_path)

    def answer(_payload):
        return analysis_payload(
            performance_summary="吞吐提升 42 tokens/s", evidence_level="microbenchmark"
        )

    failed = analyze(batch, analyzing_agent(answer, []), tmp_path / "failed" / "analysis.json")

    (failure,) = failed.checkpoint.failures
    assert failure.event_id == batch["subjects"][0].subject_id
    assert failure.error_type == "ValueError"


@pytest.mark.parametrize("metadata_number", ["2610.00001", "1", "2026", "10", "21"])
def test_arxiv_identity_version_and_timestamps_are_not_performance_evidence(
    tmp_path, metadata_number
):
    batch = paper_batch(tmp_path)

    def answer(_payload):
        return analysis_payload(
            performance_summary=f"吞吐提升 {metadata_number} tokens/s",
            evidence_level="microbenchmark",
        )

    failed = analyze(batch, analyzing_agent(answer, []))

    assert isinstance(failed, InitialAnalysisFailed)
    assert failed.checkpoint.failures[0].error_type == "ValueError"


def test_an_invalid_paper_analysis_is_a_failure_not_an_empty_card(tmp_path):
    batch = paper_batch(tmp_path)
    failed = analyze(
        batch,
        analyzing_agent(lambda _payload: {"relevant": "maybe"}, []),
        tmp_path / "f" / "a.json",
    )

    assert failed.checkpoint.cards == []
    (failure,) = failed.checkpoint.failures
    assert failure.error_type in {"HarnessError", "ValidationError"}


# --- review and report on real paper cards ---------------------------------


def paper_cards(tmp_path, *, passed=False):
    """The archived chain up to fixture-analysed cards.

    `passed=True` records the review outcome a passing review would leave, so the
    report-body path can be checked without a model.
    """
    batch = paper_batch(tmp_path)
    (subject,) = batch["subjects"]
    result = AnalyzeEvents({subject.subject_id: analysis_payload()}, None, guard()).execute(batch)
    if passed:
        card = result["cards"][0]
        result["cards"] = [
            card.model_copy(update={"review_status": "auto_passed", "final_status": "passed"})
        ]
    return result, subject


def inert_analysis():
    """A card with no quotes, for structural tests that are not about evidence."""
    return Analysis(
        relevant=False,
        relevance_reason="结构测试",
        category="other",
        problem="",
        mechanism="",
        evidence_level="none",
        performance_summary=None,
        limitations=[],
        evidence_quotes=[],
    )


def test_the_reviewer_reads_the_subject_instead_of_a_missing_event(tmp_path):
    from sage_vllm_daily.review.llm_reviewer import _input

    result, _subject = paper_cards(tmp_path)
    card = result["cards"][0]

    _payload, _fields, limitations = _input(card)

    assert _payload["card"]["title"] == "KV cache study"
    assert _payload["card"]["origin"] == "https://arxiv.org/abs/2610.00001v1"
    assert limitations == {"摘要未给出实验条件"}


def test_a_gap_for_a_multi_event_subject_is_not_missed_by_review():
    """One subject-level gap covers all activities and is cleared only once."""
    from sage_vllm_daily.contracts.stages import EvidenceGap
    from sage_vllm_daily.review.evidence_completeness import completeness

    activities = [paper_event("paper-a", at(1)), paper_event("paper-b", at(2))]
    subject = PaperSubject(
        subject_id="arxiv:2610.00001@v1",
        arxiv_id="2610.00001",
        version="v1",
        title="KV cache study",
        url="https://arxiv.org/abs/2610.00001v1",
        observed_at=at(2),
        provenance="arxiv",
        activity_events=activities,
    )
    card = EvidenceCard(
        event=subject,
        analysis=inert_analysis(),
        analysis_source="fixture",
    )
    batch = {
        "evidence_gaps": [
            EvidenceGap(event_id=subject.subject_id, reason="no_materials", cause="No material")
        ]
    }

    blocking, note = completeness(batch, card)

    assert blocking == "evidence:no_materials"
    assert note["gap"] == "no_materials"

    card.evidence_items = [
        EvidenceItem(
            item_id="paper-backfill",
            source_type="arxiv_abstract",
            locator="https://arxiv.org/abs/2610.00001v1",
            text="Recovered abstract text.",
            retrieved_at=at(3),
            retrieved_round=1,
        )
    ]
    blocking, note = completeness(batch, card)
    assert blocking is None
    assert note["backfilled"] == 1


def test_the_report_renders_a_paper_from_the_archived_chain(tmp_path):
    from sage_vllm_daily.operators.analysis.explode import ExplodeCards
    from sage_vllm_daily.operators.report.render import RenderDraft

    result, _subject = paper_cards(tmp_path, passed=True)

    ExplodeCards("paper-run", guard(), no_review=True).execute(result)
    rendered = RenderDraft(DAY, synthetic=False).execute(result)

    sections = {section.key: section for section in rendered["report_structured"].sections}
    assert "publications" in sections
    published = json.dumps(sections["publications"].model_dump(mode="json"), ensure_ascii=False)
    assert "KV cache study" in published
    assert "first_submission" in published
    assert "GitHub PR" not in published
    assert "KV cache study" in rendered["report"]


# --- boundaries ------------------------------------------------------------


def test_two_papers_stay_two_subjects(tmp_path):
    bundle = collect(
        tmp_path / "collection",
        arxiv_pages={
            0: feed(entry("2610.00001v1"), 2, 0),
            1: feed(entry("2610.00002v1", title="Another study"), 2, 1),
        },
    )
    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert len(batch["events"]) == 2
    assert [subject.arxiv_id for subject in batch["subjects"]] == [
        "2610.00001",
        "2610.00002",
    ]
    assert {subject.subject_id for subject in batch["subjects"]} == {
        "arxiv:2610.00001@v1",
        "arxiv:2610.00002@v1",
    }


def test_a_paper_outside_the_window_is_not_selected(tmp_path):
    bundle = collect(
        tmp_path / "collection",
        arxiv_pages={0: feed(entry(published="2026-10-22T02:00:00Z"), 1, 0)},
    )
    assert bundle.status == "complete"
    assert bundle.queries[0].outside_window == 1

    snapshot = project_events(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert snapshot.events == []


def test_a_github_only_collection_uses_one_pr_subject(tmp_path):
    bundle = collect(tmp_path / "collection", github=True)
    batch = search(archived(bundle, tmp_path / "collection", tmp_path / "archive"))

    assert batch["events"], "the PR contributes events"
    assert len(batch["subjects"]) == 1
    assert isinstance(batch["subjects"][0], PullRequestSubject)
    assert {event.source_type for event in batch["events"]} == {"github"}
