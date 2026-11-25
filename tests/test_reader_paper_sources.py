"""Native paper writing receives complete, pinned evidence rather than the first rows."""

import pytest
from test_reader_cited_sources import paper_card

from sage_vllm_daily.daily_report.reader import (
    PAPER_READER_SOURCE_CHARACTERS,
    reader_sources,
)


def unwritten_paper(texts):
    first_id, first_text = next(iter(texts.items()))
    card = paper_card(texts, [(first_id, first_text[:20])])
    return card.model_copy(update={"report_content": None})


def test_native_paper_writer_receives_late_results_with_their_original_locator():
    texts = {f"section-{index}": f"Earlier method section {index}." for index in range(9)}
    texts["results"] = (
        "Under the 8-prefill/8-decoding setup, the strategies rejected 4183, 3771 and 3589 requests."
    )
    card = unwritten_paper(texts)
    sources = reader_sources(card, {"unrelated-pr": "A different PR's experiment."})

    assert len(sources) == 10
    assert list(sources.values()) == list(texts.values())
    result_key = next(key for key in sources if key.startswith("results | "))
    assert result_key.endswith("https://arxiv.org/html/2407.00079v5#results")
    assert sources[result_key] == texts["results"]
    assert "unrelated-pr" not in sources


def test_native_paper_writer_keeps_a_long_section_and_its_late_scope_note():
    text = "Original experimental explanation. " * 300 + "Only dummy model weights were used."
    sources = reader_sources(unwritten_paper({"experiment": text}), {})
    assert len(text) > 8000
    assert list(sources.values()) == [text]


def test_native_paper_sources_deduplicate_identical_material_without_rewriting_it():
    card = unwritten_paper({"section": "The experiment used a replayed workload."})
    original = card.evidence_items[0]
    card.evidence_items.append(original.model_copy(update={"item_id": "duplicate-capture"}))
    assert len(reader_sources(card, {})) == 1


@pytest.mark.parametrize(
    "locator",
    [
        "https://arxiv.org/html/2407.00079v4#results",
        "https://arxiv.org/html/2401.09670v5#results",
        "https://arxiv.org/html/2407.00079#results",
        "https://arxiv.org.evil.example/html/2407.00079v5#results",
    ],
)
def test_native_paper_sources_reject_other_papers_versions_and_unpinned_material(locator):
    card = unwritten_paper({"section": "The experiment reported higher throughput."})
    card.evidence_items[0] = card.evidence_items[0].model_copy(update={"locator": locator})
    with pytest.raises(ValueError, match="reader_paper_source_version_mismatch"):
        reader_sources(card, {})


def test_native_paper_sources_fail_explicitly_instead_of_truncating_a_large_table():
    card = unwritten_paper({"table": "x" * PAPER_READER_SOURCE_CHARACTERS})
    with pytest.raises(ValueError, match="reader_source_evidence_budget_exceeded"):
        reader_sources(card, {})


def test_native_paper_sources_skip_unavailable_tool_status_without_treating_it_as_evidence():
    card = unwritten_paper({"section": "The experiment reported higher throughput."})
    unavailable = card.evidence_items[0].model_copy(
        update={
            "item_id": "arxiv_unavailable:missing-table",
            "text": "[arxiv_unavailable:table_not_found] Table 9 not found in this version.",
        }
    )
    card.evidence_items.insert(0, unavailable)
    assert list(reader_sources(card, {}).values()) == ["The experiment reported higher throughput."]
    card.evidence_items = [unavailable]
    with pytest.raises(ValueError, match="reader_source_evidence_unavailable"):
        reader_sources(card, {})


def test_native_paper_sources_do_not_silently_accept_non_paper_evidence():
    card = unwritten_paper({"section": "The experiment reported higher throughput."})
    card.evidence_items[0] = card.evidence_items[0].model_copy(update={"source_type": "diff"})
    with pytest.raises(ValueError, match="reader_paper_source_type_invalid"):
        reader_sources(card, {})


def test_native_paper_sources_require_a_fixed_event_version():
    card = unwritten_paper({"section": "The experiment reported higher throughput."})
    event = card.event.activity_events[0].model_copy(update={"version": None})
    card = card.model_copy(update={"event": event})
    with pytest.raises(ValueError, match="reader_paper_version_required"):
        reader_sources(card, {})
