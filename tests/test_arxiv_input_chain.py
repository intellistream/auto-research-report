"""Stage 2: papers enter the analysis chain from a verified collection.

Every archive here is built by the real arXiv adapter over `httpx.MockTransport` and
then replayed through `save_collection` / `replay_collection`, so the events under test
come from archived Atom bytes rather than hand-written `PaperEvent` objects.
"""

from datetime import date, datetime, timezone

import httpx
import pytest

from sage_vllm_daily.collectors.snapshot import select_events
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
from sage_vllm_daily.schemas import PaperEvent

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
