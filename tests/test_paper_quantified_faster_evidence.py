"""Synthetic paper quotes distinguish observed speed comparisons from objectives."""

import pytest
from test_arxiv_analysis_chain import ANNOTATION, DAY, paper_bundle

from sage_vllm_daily.operators.search.events import SearchEvents
from sage_vllm_daily.schemas import Analysis, EvidenceCard


def paper_card(tmp_path, source, *, quote=None, summary="相同负载下解码比对照快19%。"):
    batch = SearchEvents(paper_bundle(tmp_path), DAY, max_events=5).execute()
    analysis = Analysis.model_validate(
        {
            **ANNOTATION,
            "performance_summary": summary,
            "evidence_quotes": [source if quote is None else quote],
        }
    )
    return EvidenceCard(
        event=batch["subjects"][0],
        analysis=analysis,
        analysis_source="fixture",
        evidence_items=[batch["evidence"][0].item.model_copy(update={"text": source})],
    )


@pytest.mark.parametrize(
    "source",
    [
        "On long documents, the method decodes 19% faster than Base and 7% faster than Alt.",
        "At the same load, the kernel ran 1.4× faster than Base.",
        "With the same batch, the decoder was 1.25x faster than Base.",
        "Our goal is shorter latency. The method decodes 19% faster than Base.",
    ],
)
def test_observed_quantified_faster_comparison_is_a_result_cue(tmp_path, source):
    assert paper_card(tmp_path, source).analysis.performance_summary is not None


@pytest.mark.parametrize(
    "source",
    [
        "Faster decoding is important for long documents.",
        "We introduce a faster decoder for long documents.",
        "The method runs faster than Base.",
        "The decoder is 19% faster.",  # No source comparison target.
        "Our goal is 19% faster than Base.",
        "The method aims to run 19% faster than Base.",
        "The method may decode 19% faster than Base.",
        "The method could run 19% faster than Base.",
        "The decoder is expected to run 19% faster than Base.",
        "The decoder is designed to run 19% faster than Base.",
        "We hypothesize the method decodes 19% faster than Base.",
        "The method potentially runs 19% faster than Base.",
        "The method will run 19% faster than Base.",
    ],
)
def test_objectives_or_unmeasured_faster_language_cannot_supply_results(tmp_path, source):
    with pytest.raises(ValueError, match="experimental or result evidence"):
        paper_card(tmp_path, source)


def test_a_fabricated_quantified_quote_still_fails_verbatim_validation(tmp_path):
    with pytest.raises(ValueError, match="verbatim"):
        paper_card(
            tmp_path,
            "The decoder is designed for long documents.",
            quote="The method decodes 19% faster than Base.",
        )


def test_without_an_effect_statement_a_design_quote_remains_valid(tmp_path):
    assert (
        paper_card(
            tmp_path, "The decoder is designed for long documents.", summary=None
        ).analysis.performance_summary
        is None
    )


def test_quantified_effect_cannot_omit_its_source_quote():
    with pytest.raises(ValueError, match="at least one source quote"):
        Analysis.model_validate({**ANNOTATION, "evidence_quotes": []})
