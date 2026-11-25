"""The reader must receive the evidence actually used by the written card."""

from datetime import datetime, timezone

import pytest

from sage_vllm_daily.daily_report.reader import reader_sources
from sage_vllm_daily.editorial.card_output import assemble_report_card
from sage_vllm_daily.editorial.protected_results import UnitPacket
from sage_vllm_daily.schemas import Analysis, EvidenceCard, EvidenceItem, PaperEvent, PaperSubject

# Verbatim from https://arxiv.org/html/2407.00079v5#S8.SS2, also retained in
# the real-paper trial's archived section 8.2. Surrounding filler is synthetic.
OVERLOAD_QUOTE = (
    "This demonstrates that by rejecting requests early, Mooncake can avoid unnecessary "
    "prefill computations, thereby improving the effective utilization of system resources."
)


def paper_card(texts, cited):
    observed = datetime(2024, 7, 1, tzinfo=timezone.utc)
    event = PaperEvent(
        event_id="arxiv:2407.00079@v5:event",
        arxiv_id="2407.00079",
        version="v5",
        title="Mooncake: A KVCache-centric Disaggregated Architecture for LLM Serving",
        url="https://arxiv.org/abs/2407.00079v5",
        event_type="version_update",
        occurred_at=observed,
        observed_at=observed,
        abstract="Mooncake disaggregates prefill and decoding.",
        provenance="synthetic",
    )
    subject = PaperSubject(
        subject_id="arxiv:2407.00079@v5",
        arxiv_id=event.arxiv_id,
        version=event.version,
        title=event.title,
        url=event.url,
        observed_at=observed,
        provenance="synthetic",
        activity_events=[event],
    )
    card = EvidenceCard(
        event=subject,
        analysis=Analysis(
            relevant=True,
            category="scheduling",
            problem="分离式推理在过载时会浪费预填充计算。",
            mechanism="Key idea：提前预测解码负载。\nDesign：\n1. 预测请求能否被解码节点接收。",
            evidence_level="proposal",
            performance_summary=None,
            limitations=[],
            evidence_quotes=[next(iter(texts.values()))],
        ),
        analysis_source="fixture",
        evidence_items=[
            EvidenceItem(
                item_id=source_id,
                source_type="arxiv_section",
                locator=f"https://arxiv.org/html/2407.00079v5#{source_id}",
                text=text,
                retrieved_at=observed,
                retrieved_round=0,
            )
            for source_id, text in texts.items()
        ],
    )
    packet = UnitPacket.model_validate(
        {
            "sources": texts,
            "contexts": [{"context_id": "paper"}],
            "units": [
                {
                    "kind": "statement",
                    "unit_id": f"claim-{index}",
                    "context_id": "paper",
                    "subject": "Mooncake",
                    "metric": "过载调度",
                    "predicate": "提前拒绝无法完成解码的请求。",
                    "source_refs": [{"source_id": source_id, "quote": quote}],
                }
                for index, (source_id, quote) in enumerate(cited)
            ],
        }
    )
    return assemble_report_card(card, intro="按论文原文核对。", packet=packet)


def test_late_paper_section_used_by_written_card_reaches_the_reader():
    texts = {f"section-{index}": f"Earlier paper section {index}." for index in range(9)}
    quote = OVERLOAD_QUOTE
    texts["section-8.2"] = "8.2 Overload Handling\n" + quote
    sources = reader_sources(paper_card(texts, [("section-8.2", quote)]), {})

    assert len(sources) == 8
    assert sources["section-8.2"] == texts["section-8.2"]
    assert list(sources)[0] == "section-8.2"


def test_late_quote_within_one_paper_section_uses_a_bounded_original_excerpt():
    quote = OVERLOAD_QUOTE
    text = "Introduction. " * 800 + quote + " Next paragraph."
    sources = reader_sources(paper_card({"section-8.2": text}, [("section-8.2", quote)]), {})

    assert quote in sources["section-8.2"]
    assert len(sources["section-8.2"]) <= 8000
    assert sources["section-8.2"] in text


def test_too_many_cited_paper_sections_report_insufficient_evidence_budget():
    texts = {f"section-{index}": f"Exact evidence {index}." for index in range(9)}
    with pytest.raises(ValueError, match="reader_source_evidence_budget_exceeded"):
        reader_sources(paper_card(texts, list(texts.items())), {})


def test_citations_too_far_apart_report_insufficient_evidence_budget():
    first, last = "First exact evidence.", "Last exact evidence."
    text = first + "Unrelated section. " * 600 + last
    with pytest.raises(ValueError, match="reader_source_evidence_budget_exceeded"):
        reader_sources(paper_card({"section": text}, [("section", first), ("section", last)]), {})
