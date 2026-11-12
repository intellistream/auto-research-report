"""S1: deterministic screen-input preparation.

The fixtures under ``tests/fixtures/screen_input`` are the real 2026-11-03 capture for two
repositories plus hand-written hard cases. Everything asserted here is measured on those
bytes; nothing in this file claims a relevance improvement, because the real bodies are
capped at 1200 characters at capture time and cannot show what a 1800-character cut loses.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sage_vllm_daily.operators.search.screen_input import (
    RULE_VERSION,
    CitationFailure,
    ResolvedCitation,
    partition_ok,
    prepare,
    resolve_citation,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "screen_input"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
REAL = [(row["file"], row["repository"]) for row in MANIFEST]
MANUAL = sorted(path.name for path in (FIXTURES / "manual").glob("*.txt"))


def body_of(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def manual(name: str) -> str:
    return (FIXTURES / "manual" / f"{name}.txt").read_text(encoding="utf-8")


def selected_text(screen) -> str:
    return "".join(segment.text for segment in screen.segments)


# --- invariants over every fixture -------------------------------------------


@pytest.mark.parametrize("name,repository", REAL)
def test_real_fixture_partition_is_exact(name, repository):
    body = body_of(name)
    screen = prepare(body, repository)
    assert partition_ok(body, screen)
    for segment in screen.segments:
        assert segment.text == body[segment.start : segment.end]
        assert segment.sha256 == hashlib.sha256(segment.text.encode("utf-8")).hexdigest()
    assert screen.body_sha256 == hashlib.sha256(body.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    "name",
    [
        "long_prose",
        "mechanism_in_tail",
        "negation_and_rollback",
        "substantive_in_details",
        "unicode_emoji",
        "unstructured_only",
    ],
)
@pytest.mark.parametrize("budget", [1, 40, 400, 3000])
def test_manual_fixture_partition_is_exact_at_every_budget(name, budget):
    body = manual(name)
    screen = prepare(body, "vllm-project/vllm", budget=budget)
    assert partition_ok(body, screen)
    assert all(segment.text == body[segment.start : segment.end] for segment in screen.segments)
    assert screen.selected_chars <= budget


def test_prepare_is_deterministic():
    body = body_of("ascend/20714.txt")
    first = prepare(body, "vllm-project/vllm-ascend")
    second = prepare(body, "vllm-project/vllm-ascend")
    assert first == second
    assert first.rule_version == RULE_VERSION


def test_segment_ids_are_sequential_and_unique():
    screen = prepare(manual("mechanism_in_tail"), "vllm-project/vllm", budget=400)
    assert [segment.segment_id for segment in screen.segments] == [
        f"s{index:02d}" for index in range(1, len(screen.segments) + 1)
    ]


# --- real repository templates ------------------------------------------------


def test_vllm_checklist_never_reaches_the_model():
    """8424's body is 1200 chars and 1008 of them are the contributor checklist."""
    body = body_of("vllm/8424.txt")
    screen = prepare(body, "vllm-project/vllm")
    text = selected_text(screen)
    for boilerplate in (
        "Thank you for your contribution",
        "PR Title and Classification",
        "Only specific types of PRs",
    ):
        assert boilerplate not in text
        assert boilerplate in body
    assert {segment.kind for segment in screen.segments} == {"change"}
    assert screen.selected_chars < 200
    assert screen.material_state == "complete"


def test_vllm_second_checklist_variant_is_recognised():
    """63419 uses `<summary> Pull Request Checklist </summary>` with ticked boxes."""
    body = body_of("vllm/63419.txt")
    screen = prepare(body, "vllm-project/vllm")
    text = selected_text(screen)
    assert "Design Fit" not in text and "AI assistance was used" not in text
    kinds = {segment.kind for segment in screen.segments}
    assert {"change", "mechanism", "verification"} <= kinds
    assert "## Details" in text
    assert "## Validation" in text


def test_ascend_template_and_base_commit_footer_are_dropped():
    body = body_of("ascend/20714.txt")
    screen = prepare(body, "vllm-project/vllm-ascend")
    text = selected_text(screen)
    for boilerplate in (
        "Boundary / edge-case coverage",
        "vLLM main: https://github.com",
        "### Checklist",
    ):
        assert boilerplate not in text
        assert boilerplate in body
    assert "Removed note regarding" in text


def test_thin_body_is_kept_as_a_signal_not_blanked():
    """20789's body says only TBD and `by ci`; that is evidence, so it must survive."""
    screen = prepare(body_of("ascend/20789.txt"), "vllm-project/vllm-ascend")
    text = selected_text(screen)
    assert "TBD." in text
    assert "by ci" in text
    assert screen.material_state == "complete"


# --- unknown content must survive ---------------------------------------------


def test_unknown_details_block_is_kept_with_its_own_kind():
    body = manual("substantive_in_details")
    screen = prepare(body, "vllm-project/vllm")
    text = selected_text(screen)
    assert "H800, Qwen3-32B, 32K context" in text
    assert "| metric | before | after |" in text
    assert "The index rebuild was introduced in #41207" in text
    verification = [segment for segment in screen.segments if segment.kind == "verification"]
    assert any("Benchmark results" in segment.text for segment in verification)


# --- budget behaviour ----------------------------------------------------------


def test_mechanism_in_the_tail_survives_a_tight_budget():
    body = manual("mechanism_in_tail")
    assert "selector now computes the capability table" in body[1200:]
    screen = prepare(body, "vllm-project/vllm", budget=1050)
    text = selected_text(screen)
    assert "mechanism" in {segment.kind for segment in screen.segments}
    assert "capability table" in text
    assert "capability table" not in body[:400]
    assert {"change", "limitation"} <= {segment.kind for segment in screen.segments}


def test_a_limitation_section_survives_a_tight_budget():
    """A caveat that has its own section gets its own share, so it is not squeezed out."""
    body = manual("negation_and_rollback")
    screen = prepare(body, "vllm-project/vllm", budget=590)
    text = selected_text(screen)
    assert "falls back to the original two-pass loop" in text
    assert "limitation" in {segment.kind for segment in screen.segments}
    assert "mechanism" in {segment.kind for segment in screen.segments}
    assert screen.material_state == "budget_truncated"


def test_a_dropped_caveat_is_recorded_not_silently_lost():
    """An in-paragraph negation loses to the opening statement — but never silently."""
    body = manual("negation_and_rollback")
    screen = prepare(body, "vllm-project/vllm", budget=250)
    assert "The fused path is not used for padded batches" not in selected_text(screen)
    start = body.index("The fused path is not used")
    covered = [item for item in screen.omitted if item.start <= start < item.end]
    assert covered, "a dropped caveat must leave its range in omitted"
    assert covered[0].reason == "over_budget"
    assert screen.truncated is True


def test_tiny_budget_records_an_omission_instead_of_clipping_a_sentence():
    body = manual("long_prose")
    screen = prepare(body, "vllm-project/vllm", budget=120)
    assert screen.selected_chars == 0
    assert partition_ok(body, screen)
    assert screen.material_state == "budget_truncated"


def test_keeps_version_and_decimal_inside_comparison_sentence():
    from sage_vllm_daily.operators.search.screen_input import _sentences, measurement_comparisons

    sentence = (
        "A single uncapped burst of 4096 loads takes 8.05 s on main, "
        "77 ms with #64379 and 63 ms with this PR."
    )
    body = f"Measured on v0.32.1.\r\n{sentence} Follow-up is pending."
    assert [body[a:b].strip() for a, b in _sentences(body)] == [
        "Measured on v0.32.1.",
        sentence,
        "Follow-up is pending.",
    ]
    (comparison,) = measurement_comparisons(body, 10)
    assert comparison["text"].strip() == sentence
    assert [v["number"] for v in comparison["values"]] == ["8.05", "77", "63"]
    assert [body[v["start"] - 10 : v["end"] - 10] for v in comparison["values"]] == [
        "8.05 s",
        "77 ms",
        "63 ms",
    ]


def test_archive_recheck_can_bind_a_measured_delta_against_an_explicit_baseline():
    from sage_vllm_daily.operators.search.screen_input import measurement_comparisons

    body = (
        "The response started 9–14 ms faster than the separate parser. "
        "We expect the batch step to be 3 ms shorter than the main branch. "
        "The trigger threshold was lower than 2 ms."
    )
    assert not measurement_comparisons(body, 4)
    (found,) = measurement_comparisons(body, 4, include_relative=True)
    assert found["kind"] == "relative_delta"
    assert found["text"] == body[: body.index(" We expect")]
    assert body[found["start"] - 4 : found["end"] - 4] == found["text"]


def test_keeps_crlf_list_and_table_units_with_source_coordinates():
    body = (
        "## Validation\r\n\r\n"
        "| Metric | Main | PR |\r\n| --- | --- | --- |\r\n"
        "| Hit rate | 0.0% | 97.7% |\r\n"
        "| Extra | " + "x" * 90 + " | 0 |\r\n\r\n"
        "- This cannot fit. " + "More. " * 80
    )
    screen = prepare(body, "vllm-project/vllm", budget=100)
    selected = selected_text(screen)
    assert "| Metric | Main | PR |" in selected
    assert "| Hit rate | 0.0% | 97.7% |" in selected
    assert "| Extra" not in selected
    assert "This cannot fit." not in selected
    assert partition_ok(body, screen)


# --- material completeness -----------------------------------------------------


@pytest.mark.parametrize("name", ["empty", "whitespace_only"])
def test_absent_body_is_reported_as_absent(name):
    body = manual(name)
    screen = prepare(body, "vllm-project/vllm")
    assert screen.material_state == "absent"
    assert screen.segments == ()
    assert partition_ok(body, screen)


def test_source_completeness_is_carried_not_inferred():
    body = body_of("vllm/8424.txt")
    complete = prepare(body, "vllm-project/vllm", source_complete=True)
    capped = prepare(body, "vllm-project/vllm", source_complete=False)
    assert complete.source_complete is True and capped.source_complete is False
    # The stage only reports what it trimmed; it never claims the source was cut.
    assert complete.truncated is False and capped.truncated is False
    # But a body the caller declared incomplete is never reported as complete.
    assert complete.material_state == "complete"
    assert capped.material_state == "source_truncated"


def test_a_capped_archive_is_never_reported_as_complete():
    """Every real fixture came from a capture that stopped at 1200 characters."""
    capped = [row["file"] for row in MANIFEST if not row["source_complete"]]
    assert capped, "the manifest must say these bodies were capped"
    for row in MANIFEST:
        screen = prepare(body_of(row["file"]), row["repository"], source_complete=False)
        assert screen.material_state != "complete", row["file"]


def test_prose_without_a_recognised_heading_is_unstructured_not_template():
    """A body whose sections are all unknown still says something; it is not a template."""
    body = manual("unstructured_only")
    screen = prepare(body, "vllm-project/vllm")
    assert {segment.kind for segment in screen.segments} == {"other"}
    assert screen.material_state == "unstructured"
    assert "queue walk is gone" in selected_text(screen)


def test_unicode_offsets_are_code_points():
    body = manual("unicode_emoji")
    screen = prepare(body, "vllm-project/vllm")
    assert "🚀" in selected_text(screen)
    for segment in screen.segments:
        assert segment.text == body[segment.start : segment.end]
    assert screen.body_chars == len(body)
    assert screen.body_sha256 == hashlib.sha256(body.encode("utf-8")).hexdigest()


# --- citation protocol ---------------------------------------------------------


def test_citation_is_located_by_code_not_by_the_model():
    body = manual("mechanism_in_tail")
    screen = prepare(body, "vllm-project/vllm", budget=1050)
    target = next(segment for segment in screen.segments if "capability table" in segment.text)
    quote = "capability table"
    resolved = resolve_citation(screen, target.segment_id, quote)
    assert isinstance(resolved, ResolvedCitation)
    # The phrase also appears earlier in the body; the citation must land in the segment the
    # model named, not at the first occurrence in the whole text.
    assert target.start <= resolved.start < target.end
    assert resolved.start == body.index(quote, target.start)
    assert body[resolved.start : resolved.end] == quote
    assert resolved.sha256 == hashlib.sha256(quote.encode("utf-8")).hexdigest()
    assert resolved.occurrences >= 1


def test_citation_failures_are_typed():
    screen = prepare(manual("mechanism_in_tail"), "vllm-project/vllm", budget=400)
    first = screen.segments[0]
    assert resolve_citation(screen, "s99", "anything") == CitationFailure(
        "s99", "segment_not_found"
    )
    assert resolve_citation(screen, first.segment_id, "not present here") == CitationFailure(
        first.segment_id, "quote_not_found"
    )
    assert resolve_citation(screen, first.segment_id, "") == CitationFailure(
        first.segment_id, "empty_quote"
    )


# --- comparison with the current body[:1800] ----------------------------------

TEMPLATE_REASONS = frozenset({"template_prompt", "template_wrapper", "html_comment"})


def test_selection_removes_template_that_the_prefix_keeps():
    """Measured, not estimated: template characters inside [0, 1800) per fixture."""
    measured = {}
    for row in MANIFEST:
        body = body_of(row["file"])
        full = prepare(body, row["repository"], budget=10**6)
        cut = min(1800, len(body))
        measured[row["file"]] = sum(
            max(0, min(item.end, cut) - item.start)
            for item in full.omitted
            if item.reason in TEMPLATE_REASONS
        )
    assert measured["vllm/8424.txt"] == 1008
    assert measured["ascend/20714.txt"] == 955
    assert measured["vllm/9886.txt"] == 0  # no checklist at all, nothing to remove
    assert sum(measured.values()) == 3243


def test_prefix_keeps_the_template_that_selection_drops():
    body = body_of("ascend/20714.txt")
    screen = prepare(body, "vllm-project/vllm-ascend")
    assert "Boundary / edge-case coverage" in body[:1800]
    assert "Boundary / edge-case coverage" not in selected_text(screen)
    assert screen.selected_chars < len(body[:1800])
