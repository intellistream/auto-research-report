"""Offline Audit6 regressions for nominal heads and symmetric POS ambiguity."""

from copy import deepcopy

import pytest
import test_topic_engine_p28_fix6 as fix6

from sage_vllm_daily.topics import research_synthesis as synthesis

PREVIOUS = fix6.PREVIOUS
NOTICE = fix6.NOTICE
NOMINAL_HEADS = [
    ("distribution", "distributions"),
    ("transmission", "transmissions"),
    ("improvement", "improvements"),
    ("correctness", "correctnesses"),
    ("complexity", "complexities"),
    ("allowance", "allowances"),
    ("interference", "interferences"),
    ("occupancy", "occupancies"),
    ("energy", "energies"),
    ("memory", "memories"),
    ("ownership", "ownerships"),
    ("neighborhood", "neighborhoods"),
    ("parallelism", "parallelisms"),
    ("architecture", "architectures"),
    ("technology", "technologies"),
    ("topography", "topographies"),
    ("geometry", "geometries"),
    ("software", "software"),
    ("profile", "profiles"),
    ("footprint", "footprints"),
    ("histogram", "histograms"),
    ("overhead", "overheads"),
    ("duration", "durations"),
    ("policy", "policies"),
    ("metric", "metrics"),
    ("parameter", "parameters"),
    ("pattern", "patterns"),
    ("statistic", "statistics"),
    ("result", "results"),
    ("setting", "settings"),
    ("config", "configs"),
    ("layout", "layouts"),
    ("schedule", "schedules"),
    ("budget", "budgets"),
    ("pipeline", "pipelines"),
    ("strategy", "strategies"),
    ("structure", "structures"),
    ("behavior", "behaviors"),
    ("ratio", "ratios"),
    ("factor", "factors"),
    ("margin", "margins"),
    ("ceiling", "ceilings"),
    ("window", "windows"),
    ("vector", "vectors"),
    ("matrix", "matrices"),
    ("table", "tables"),
    ("graph", "graphs"),
    ("index", "indices"),
    ("index", "indexes"),
]
NOMINAL_CASES = [
    "Under mixed loads, the scheduling policies.",
    "During warmup, these memory footprints.",
    "Under load, the latency metrics.",
    "For long prompts, the cache configurations.",
    "After tuning, these batch configurations.",
    "Under load, those scheduling policies.",
    "During decoding, the attention matrices.",
    "For long prompts, the cache indices.",
    "Under contention, their memory budgets.",
    "After profiling, our latency histograms.",
    "Under load, these cache blocks.",
    "During execution, those transfer traces.",
    "Under load, these network paths.",
    "During warmup, those queue slots.",
]
COMPLETE = list(
    dict.fromkeys(
        [
            *fix6.COMPLETE,
            "Under contention, these workers synchronize.",
            "During execution, those kernels overlap.",
            "With uneven arrivals, their queues oscillate.",
            "Under mixed loads, our batches converge.",
        ]
    )
)
AMBIGUOUS = [
    "With several workers, their cache blocks.",
    "During inference, the cache locks.",
    "Under contention, our scheduler checks.",
    "Under load, its service controls.",
    "Under contention, this cache hits.",
    "During execution, the runtime calls.",
    "For heavy traffic, their request limits.",
]


def assert_routing(text, state, *, path="abstract"):
    assert synthesis._clause_state(text, previous=PREVIOUS) == state
    assert synthesis._orphaned_sentence(text, previous=PREVIOUS) is (state == "fragment")
    body = fix6.retained(text, path)
    assert synthesis._get_text(body, path) == (
        PREVIOUS + ("" if state == "fragment" else text) + (NOTICE if path == "abstract" else "")
    )
    receipts = fix6.receipts(body, text)
    if state == "complete":
        assert receipts == []
    else:
        assert len(receipts) == 1
        assert receipts[0]["path"] == receipts[0]["field"] == path
        assert receipts[0]["sourceIds"] == ["p"]
        assert receipts[0]["reasonCode"] == "semantic_fragment_unverified"
        assert receipts[0]["claim"] == text
        assert receipts[0]["diagnosticCode"] == (
            "dangling_clause_isolated" if state == "fragment" else "ambiguous_clause_needs_review"
        )
    return body


@pytest.mark.parametrize("text", NOMINAL_CASES)
@pytest.mark.parametrize("path", ["abstract", "sections.0.paragraphs.0"])
def test_plural_noun_phrases_are_isolated_with_the_exact_original_receipt(text, path):
    assert_routing(text, "fragment", path=path)


@pytest.mark.parametrize(
    "head,determiner",
    list(
        dict.fromkeys(
            (head, determiner)
            for singular, plural in NOMINAL_HEADS
            for head, determiners in (
                (singular, ["the", "its"]),
                (plural, ["the", "these", "those", "their"]),
            )
            for determiner in determiners
        )
    ),
)
def test_nominal_suffixes_cover_singular_plural_and_irregular_inflections(head, determiner):
    text = f"Under load, {determiner} measured scheduling {head}."
    assert_routing(text, "fragment")


@pytest.mark.parametrize("text", COMPLETE)
def test_all_historical_complete_clauses_keep_their_prose_without_syntax_warnings(text):
    assert_routing(text, "complete")


@pytest.mark.parametrize("text", fix6.AMBIGUOUS)
def test_all_chinese_boundaries_keep_the_non_destructive_fix6_contract(text):
    assert_routing(text, "ambiguous")


@pytest.mark.parametrize("text", fix6.FRAGMENTS)
def test_all_definite_historical_fragments_are_still_removed_and_recorded(text):
    assert_routing(text, "fragment")


@pytest.mark.parametrize("text", AMBIGUOUS)
@pytest.mark.parametrize("path", ["abstract", "sections.0.paragraphs.0"])
def test_unknown_determiner_led_s_words_need_review_without_deleting_possible_conclusions(
    text, path
):
    assert_routing(text, "ambiguous", path=path)


@pytest.mark.parametrize(
    "verb",
    (
        "drops drains warms grows rises falls scales rebounds overlaps stabilizes converges "
        "diverges fluctuates oscillates accumulates remains improves reduces increases decreases "
        "shrinks expands persists degrades saturates plateaus recovers declines spikes dips "
        "clamps stalls halts"
    ).split(),
)
def test_clear_singular_predicates_never_degrade_to_unknown_s_ambiguity(verb):
    assert_routing(f"Under load, the system {verb}.", "complete")


@pytest.mark.parametrize(
    "tail",
    [
        "the system materializes",
        "the service prioritises",
        "the scheduler reallocates",
        "the planner simplifies",
        "the worker paused",
        "the queue is empty",
        "the workers are waiting",
        "the scheduler can adapt",
        "the requests may accumulate",
        "the cache blocks these requests",
        "the cache blocks at the barrier",
        "the throughput increases by 20%",
        "the scheduling policies improve throughput",
        "these memory footprints shrink",
        "those batch configurations are fixed",
        "the latency metrics stabilize",
        "their cache blocks shrink",
        "the deployment reconfigures itself",
    ],
)
def test_explicit_verb_morphology_auxiliaries_and_complements_identify_a_real_predicate(tail):
    assert_routing(f"Under load, {tail}.", "complete")


@pytest.mark.parametrize("text", AMBIGUOUS)
def test_english_pos_ambiguity_receipts_remain_open_after_a_paraphrase(text):
    body = assert_routing(text, "ambiguous")
    revised = deepcopy(body)
    revised.pop("needsReview")
    revised["abstract"] = "The meaning still needs independent review."
    revised = synthesis._retain_unresolved_semantic_warnings(revised, body)
    receipts = fix6.receipts(revised, text)
    assert len(receipts) == 1 and receipts[0]["relocationStatus"] == "matched"
    assert text in synthesis._get_text(revised, receipts[0]["path"])
    assert receipts[0]["diagnosticCode"] == "ambiguous_clause_needs_review"


def test_english_pos_ambiguity_never_justifies_a_following_dependent_conclusion():
    text = AMBIGUOUS[0]
    body = fix6.retained(text + "并降低开销。")
    assert body["abstract"] == PREVIOUS + text + NOTICE
    assert fix6.receipts(body, text)[0]["diagnosticCode"] == "ambiguous_clause_needs_review"
    assert fix6.receipts(body, "并降低开销。")[0]["diagnosticCode"] == "dangling_clause_isolated"


def test_english_ambiguity_does_not_resurrect_a_rejected_numeric_complement():
    text = "Under load, their cache blocks, throughput increases 999%."
    warning = {
        "path": "abstract",
        "claim": "throughput increases 999%",
        "context": text,
        "sourceIds": ["p"],
        "reasonCode": "numeric_binding_unverified",
    }
    body = synthesis._retain_draft({"abstract": PREVIOUS + text}, [warning])
    assert "999" not in body["abstract"]
    assert "their cache blocks" in body["abstract"]
    assert fix6.receipts(body, text)[0]["diagnosticCode"] == "ambiguous_clause_needs_review"
