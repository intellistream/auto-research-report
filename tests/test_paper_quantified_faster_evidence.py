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


@pytest.mark.parametrize(
    "source",
    [
        "On production hybrid models from two architecture families, StateTier preserves fp32 accuracy and delivers up to 2.2x the serving throughput of the best exact configuration of SGLang, with no calibration data and no memory split to tune.",
        "StateTier delivers 2.2x the throughput of SGLang.",
        "The engine sustained 125% of the inference throughput of Base.",
        "Our goal is higher throughput. StateTier delivers 2.2x the serving throughput of SGLang.",
        "We expect higher throughput.\nStateTier delivers 2.2x the serving throughput of SGLang.",
        "If throughput doubles, deployment is viable. StateTier delivers 2.2x the throughput of SGLang.",
    ],
)
def test_reported_quantified_performance_with_comparison_is_evidence(tmp_path, source):
    assert paper_card(tmp_path, source).analysis.performance_summary is not None


@pytest.mark.parametrize(
    "source",
    [
        "StateTier delivers serving throughput.",
        "StateTier preserves fp32 accuracy at batch size 32.",
        "StateTier delivers 2.2x throughput.",
        "The serving throughput of SGLang is the goal at batch size 32.",
        *[
            f"StateTier {mode} deliver up to 2.2x the serving throughput of SGLang."
            for mode in (
                "aims to",
                "plans to",
                "could",
                "will",
                "would",
                "expects to",
                "proposes to",
            )
        ],
        "We plan to improve throughput by 25% over SGLang.",
        "We propose a method that delivers 2.2x the serving throughput of SGLang.",
        "We expect that:\nStateTier delivers 2.2x the serving throughput of SGLang.",
        "We plan the following:\nStateTier delivers 2.2x the serving throughput of SGLang.",
        "If StateTier delivers 2.2x the serving throughput of SGLang, deployment is viable.",
        "Unless StateTier delivers 2.2x the serving throughput of SGLang, we will not ship.",
        "Unless StateTier delivers 2.2x the serving throughput of SGLang, deployment is not viable.",
        "Assuming StateTier delivers 2.2x the serving throughput of SGLang, deployment is viable.",
        "Suppose StateTier delivers 2.2x the serving throughput of SGLang, deployment is viable.",
        "StateTier delivers 2.2x the serving throughput of SGLang if the hypothesis holds.",
        "StateTier does not deliver 2.2x the serving throughput of SGLang.",
        "StateTier fails to deliver 2.2x the serving throughput of SGLang.",
        "StateTier cannot deliver 2.2x the serving throughput of SGLang.",
    ],
)
def test_reported_performance_rule_keeps_plans_and_nonresults_rejected(tmp_path, source):
    with pytest.raises(ValueError, match="experimental or result evidence"):
        paper_card(tmp_path, source)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "We implement DepthPivot on vLLM and evaluate it on production-derived and synthetic traces across two 4-GPU testbeds and models ranging from 4B to 24B; across 19 settings, it improves global Service-Level-Objective (SLO) attainment over the strongest baseline by a median of 23 and up to 44 percentage points.",
            id="depthpivot-actual-result",
        ),
        pytest.param(
            "DepthPivot improves service level objectives attainment by 18%.",
            id="space-separated-plural-metric",
        ),
    ],
)
def test_service_level_objective_metric_preserves_observed_results(tmp_path, source):
    card = paper_card(tmp_path, source, summary="DepthPivot 提高了 SLO 达标率。")
    assert card.analysis.performance_summary is not None
    assert card.analysis.evidence_quotes == [source]
    assert card.evidence_items[0].text == source


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "Our objective is to improve Service-Level-Objective (SLO) attainment by 23 percentage points.",
            id="independent-objective",
        ),
        pytest.param(
            "We will improve Service-Level-Objective (SLO) attainment by 23 percentage points.",
            id="future-will",
        ),
        pytest.param(
            "If DepthPivot improves Service-Level-Objective (SLO) attainment by 23 percentage points, it is viable.",
            id="conditional-if",
        ),
        pytest.param(
            "DepthPivot does not improve Service-Level-Objective (SLO) attainment by 23 percentage points.",
            id="negated-improvement",
        ),
    ],
)
def test_service_level_objective_metric_keeps_nonresults_rejected(tmp_path, source):
    with pytest.raises(ValueError, match="experimental or result evidence"):
        paper_card(tmp_path, source, summary="DepthPivot 提高了 SLO 达标率。")


def test_analysis_policy_is_byte_compatible_with_2dd35902(monkeypatch):
    from sage_vllm_daily.config import ModelConfig
    from sage_vllm_daily.contracts.paper_screening import POLICY_SHA256
    from sage_vllm_daily.operators.analysis.analyze import analysis_policy_fingerprint
    from sage_vllm_daily.schemas import LoopGuardConfig

    monkeypatch.delenv("SAGE_DAILY_MODEL_PROXY", raising=False)
    guard = LoopGuardConfig(
        max_rounds=2, max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
    )
    assert analysis_policy_fingerprint(
        None, ModelConfig.for_report("opencode-go"), guard, None
    ) == ("f60728716fb65f17f03c8997f07e97cd727894f75fe51b68ea94a61f6c5f82ff")
    assert POLICY_SHA256 == "0de7542741888d956a5f508b47fabf0cb2c8295718f33faa1b5040bb317227b6"


def test_statetier_v1_actual_archived_abstract_and_literal_result(tmp_path):
    import hashlib

    # Public arxiv:2612.07603v1 abstract, retained in the incident's frozen INITIAL.
    abstract = (
        "Hybrid language models replace most attention layers with linear-attention or state-space layers that carry a fixed-size recurrent state. "
        "In serving, this state is the scarce resource: prefix caching needs copies of it, and engines either reserve several full-precision state slots per request, which caps concurrency while memory sits idle, or compress the running state, which costs up to 11 points of reasoning accuracy. "
        "We show that this dilemma comes from giving one precision to two different uses of the state. "
        "A running state is rewritten at every token, so its rounding errors accumulate in proportion to a head's memory length; a resting state, held as a snapshot or a cached prefix, is rounded once, and we prove that the recurrence contracts this error and bounds it per output channel when the state is quantized along its value axis. "
        "StateTier therefore runs exact and rests compressed: each request owns a single fp32 running state, every resting copy is an int8 checkpoint allocated on demand, and one elastic memory pool is shared by running states, checkpoints and the KV cache. "
        "On production hybrid models from two architecture families, StateTier preserves fp32 accuracy and delivers up to 2.2x the serving throughput of the best exact configuration of SGLang, with no calibration data and no memory split to tune."
    )
    assert (
        hashlib.sha256(abstract.encode()).hexdigest()
        == "ef2be1631dd152432bd9ddd580900b503a5b512664650c15d33ea26788a0e6af"
    )
    quote = abstract[abstract.index("On production hybrid models") :]
    card = paper_card(tmp_path, abstract, quote=quote)
    card = EvidenceCard.model_validate_json(
        card.model_dump_json().replace("2610.00001", "2612.07603")
    )
    assert card.card_id == "arxiv:2612.07603@v1"
    assert card.analysis.evidence_quotes == [quote]
    with pytest.raises(ValueError, match="verbatim"):
        paper_card(tmp_path / "fabricated", abstract, quote=quote.replace("2.2x", "3.2x"))
