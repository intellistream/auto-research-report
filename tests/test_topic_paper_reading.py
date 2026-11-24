"""Paper reading preserves every character and binds claims to actual source spans."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from sage_vllm_daily.topics.paper_reading import (
    CARD_PROMPT,
    CHUNK_PROMPT,
    PAPER_REVIEW_PROMPT,
    PAPER_REVISION_PROMPT,
    ChunkNotes,
    PaperCard,
    PaperCardReview,
    PaperEvidenceError,
    make_reading_chunks,
    reading_evidence,
    validate_card,
    validate_notes,
)

QUOTES = {
    "problem": "Repeated requests need a reusable cache without stale entries.",
    "method": "We record explicit offsets before replaying the captured graph.",
    "conditions": "All experiments use one device and a fixed request distribution.",
    "limitations": "No multi-device experiment has been performed in this study.",
    "result": "The measured latency is 12 ms for the reference and 10 ms for our method.",
}


def fulltext():
    return {
        "status": "available",
        "blocks": [
            {"id": field, "page": index, "section": field, "text": quote}
            for index, (field, quote) in enumerate(QUOTES.items(), 1)
        ],
    }


def card():
    return {
        "problem": "复用缓存时必须避免陈旧条目。",
        "method": "重放前记录显式偏移。",
        "conditions": "单设备、固定请求分布。",
        "limitations": "作者未做多设备实验。",
        "transfer": "建议另做多设备验证，不代表作者已经验证。",
        "readingGuide": "建议先读方法，再核查评估条件。",
        "findings": [
            {
                "claim": "作者报告参考臂12ms、方法臂10ms。",
                "blockId": "result",
                "quote": QUOTES["result"],
            }
        ],
        "support": [
            {"field": field, "blockId": field, "quote": QUOTES[field]}
            for field in ("problem", "method", "conditions", "limitations")
        ],
    }


def test_long_blocks_are_losslessly_partitioned_with_parent_ranges_and_locations():
    source = fulltext()
    source["blocks"][1]["text"] = ("long paragraph\n包含中文与空白  " * 1800) + "END"
    original = deepcopy(source)
    chunks = make_reading_chunks(source, max_chars=12000)
    assert source == original
    assert len(chunks) > 3
    assert [chunk["index"] for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk["characters"] <= 12000 for chunk in chunks)
    assert sum(chunk["characters"] for chunk in chunks) == sum(
        len(block["text"]) for block in source["blocks"]
    )
    pieces = [block for chunk in chunks for block in chunk["blocks"]]
    method_pieces = [block for block in pieces if block.get("parentBlockId") == "method"]
    assert "".join(block["text"] for block in method_pieces) == source["blocks"][1]["text"]
    previous_end = 0
    for block in method_pieces:
        assert block["start"] == previous_end
        assert block["end"] - block["start"] == len(block["text"])
        assert block["page"] == 2 and block["section"] == "method"
        assert block["id"] == f"method:chars-{block['start']}-{block['end']}"
        previous_end = block["end"]
    assert previous_end == len(source["blocks"][1]["text"])
    assert [block.get("parentBlockId", block["id"]) for block in pieces] == (
        ["problem"] + ["method"] * len(method_pieces) + ["conditions", "limitations", "result"]
    )


def test_chunks_have_stable_content_and_location_receipts_and_do_not_drop_empty_blocks():
    source = fulltext()
    source["blocks"].append({"id": "empty", "page": 6, "section": "appendix", "text": ""})
    chunks = make_reading_chunks(source, max_chars=120)
    assert chunks == make_reading_chunks(source, max_chars=120)
    assert all(len(chunk["sha256"]) == 64 for chunk in chunks)
    assert chunks[-1]["blocks"][-1]["id"] == "empty"
    source["blocks"][0]["page"] = 99
    assert chunks[0]["sha256"] != make_reading_chunks(source, max_chars=120)[0]["sha256"]
    assert make_reading_chunks({"blocks": []}) == []


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_invalid_chunk_limit_is_rejected(limit):
    with pytest.raises(ValueError, match="positive integer"):
        make_reading_chunks(fulltext(), max_chars=limit)


def test_duplicate_source_ids_and_generated_slice_aliases_are_rejected():
    source = fulltext()
    source["blocks"].append(deepcopy(source["blocks"][0]))
    with pytest.raises(PaperEvidenceError, match="unique"):
        make_reading_chunks(source)
    with pytest.raises(PaperEvidenceError, match="unique"):
        make_reading_chunks(
            {"blocks": [{"id": "x", "text": "long text"}, {"id": "x:chars-0-4", "text": "a"}]},
            max_chars=4,
        )


def notes_for(chunk):
    return {
        "coveredBlockIds": [block["id"] for block in chunk["blocks"]],
        "findings": [],
        "caveats": ["图表没有视觉核对。"],
    }


def test_notes_require_exact_coverage_and_original_quotes_and_accept_schema_objects():
    chunk = make_reading_chunks(fulltext())[0]
    notes = notes_for(chunk)
    notes["findings"] = card()["findings"]
    assert validate_notes(ChunkNotes.model_validate(notes), chunk) == notes
    notes["findings"][0]["quote"] = "An invented sentence not present in the paper."
    with pytest.raises(PaperEvidenceError, match="literal"):
        validate_notes(notes, chunk)


@pytest.mark.parametrize("change", ["omit", "extra", "duplicate"])
def test_notes_cannot_omit_invent_or_double_count_covered_blocks(change):
    chunk = make_reading_chunks(fulltext())[0]
    notes = notes_for(chunk)
    if change == "omit":
        notes["coveredBlockIds"].pop()
    elif change == "extra":
        notes["coveredBlockIds"].append("unread-block")
    else:
        notes["coveredBlockIds"].append(notes["coveredBlockIds"][0])
    with pytest.raises(PaperEvidenceError, match="exactly"):
        validate_notes(notes, chunk)


def test_notes_from_one_chunk_cannot_cite_a_different_read_chunk():
    chunks = make_reading_chunks(fulltext(), max_chars=90)
    notes = notes_for(chunks[0])
    notes["findings"] = card()["findings"]
    with pytest.raises(PaperEvidenceError, match="Unknown or unread"):
        validate_notes(notes, chunks[0])


def test_card_binds_four_factual_fields_and_at_least_one_result():
    chunks = make_reading_chunks(fulltext())
    assert validate_card(PaperCard.model_validate(card()), chunks) == card()
    value = card()
    value["support"][3] = deepcopy(value["support"][0])
    with pytest.raises(PaperEvidenceError, match="Every factual"):
        validate_card(value, chunks)
    value = card()
    value["findings"] = []
    with pytest.raises(ValidationError):
        validate_card(value, chunks)


@pytest.mark.parametrize("field", ["findings", "support"])
def test_card_rejects_unread_block_or_rewritten_quote(field):
    chunks = make_reading_chunks(fulltext())
    value = card()
    value[field][0]["blockId"] = "never-read"
    with pytest.raises(PaperEvidenceError, match="Unknown or unread"):
        validate_card(value, chunks)
    value = card()
    value[field][0]["quote"] = "The claimed memory result comes from another source."
    with pytest.raises(PaperEvidenceError, match="literal"):
        validate_card(value, chunks)


@pytest.mark.parametrize("quote", ["too short", "x" * 501])
def test_quote_length_bounds_are_checked_even_if_source_contains_it(quote):
    source = fulltext()
    source["blocks"][-1]["text"] = quote
    value = card()
    value["findings"][0]["quote"] = quote
    with pytest.raises(ValidationError):
        validate_card(value, make_reading_chunks(source))


def test_schema_rejects_coerced_ids_and_blank_factual_prose():
    value = card()
    value["method"] = "   "
    with pytest.raises(ValidationError):
        validate_card(value, make_reading_chunks(fulltext()))
    value = notes_for(make_reading_chunks(fulltext())[0])
    value["coveredBlockIds"][0] = 1
    with pytest.raises(ValidationError):
        ChunkNotes.model_validate(value)


def test_quotes_cannot_stitch_discontinuous_text_or_cross_source_block_boundaries():
    source = fulltext()
    source["blocks"][-1]["text"] = "First original clause. OMITTED MIDDLE. Second original clause."
    value = card()
    value["findings"][0]["quote"] = "First original clause. Second original clause."
    with pytest.raises(PaperEvidenceError, match="literal"):
        validate_card(value, make_reading_chunks(source))
    value["findings"][0]["quote"] = QUOTES["method"] + QUOTES["conditions"]
    with pytest.raises(PaperEvidenceError, match="literal"):
        validate_card(value, make_reading_chunks(source))


def test_subblock_notes_cover_every_range_and_quotes_bind_to_actual_child_ids():
    chunks = make_reading_chunks({"blocks": [{"id": "long", "page": 3, "text": "abcdef" * 20}]}, 40)
    all_ids = []
    for chunk in chunks:
        notes = notes_for(chunk)
        block = chunk["blocks"][0]
        notes["findings"] = [
            {"claim": "source text", "blockId": block["id"], "quote": block["text"]}
        ]
        validate_notes(notes, chunk)
        all_ids.extend(notes["coveredBlockIds"])
    assert len(all_ids) == 3 and len(set(all_ids)) == 3


def test_reading_evidence_contains_only_separate_original_quotes_with_locations():
    chunks = make_reading_chunks(fulltext())
    value = card()
    evidence = reading_evidence("paper-one", value, chunks)
    segments = evidence["evidenceSegments"]
    assert len(segments) == 5
    assert evidence["evidenceText"] == "\n\n".join(segment["text"] for segment in segments)
    assert [segment["id"] for segment in segments] == [
        f"paper-one:reading-{i}" for i in range(1, 6)
    ]
    source = {block["id"]: block for block in fulltext()["blocks"]}
    for segment in segments:
        block = source[segment["blockId"]]
        assert segment["text"] == block["text"]
        assert segment["page"] == block["page"] and segment["section"] == block["section"]
    for field in ("problem", "method", "transfer", "readingGuide"):
        assert value[field] not in evidence["evidenceText"]
    value["support"].append(deepcopy(value["support"][0]))
    assert reading_evidence("paper-one", value, chunks) == evidence


def test_review_schema_and_prompts_keep_author_reports_and_suggestions_distinct():
    review = PaperCardReview(
        approved=True,
        evidenceSupported=True,
        mechanismExplained=True,
        conditionsPreserved=True,
        limitationsPreserved=True,
        issues=[],
    )
    assert review.model_dump()["approved"] is True
    assert "coveredBlockIds" in CHUNK_PROMPT
    assert "transfer" in CARD_PROMPT and "建议" in CARD_PROMPT
    assert "独立硬件复现" in PAPER_REVIEW_PROMPT
    assert "未读材料" in PAPER_REVISION_PROMPT


def span_source(tail="tail text has enough characters"):
    return {
        "blocks": [
            {"id": "body", "page": 4, "section": "Methods", "text": "A" * 400 + "B" * 400 + tail}
        ]
    }


def span_notes(chunk, span=2, quote=None):
    notes = notes_for(chunk)
    notes["findings"] = [
        {
            "claim": "作者在该原文片段中描述方法。",
            "blockId": chunk["blocks"][0]["id"],
            "span": span,
            "quote": quote,
        }
    ]
    return notes


def test_chunk_span_catalog_is_only_an_index_and_preserves_every_source_character():
    source = span_source()
    source["blocks"][0]["text"] += "\n包含中文与空白  "
    source["blocks"].append({"id": "short", "text": "short"})
    chunk = make_reading_chunks(source)[0]
    block = chunk["blocks"][0]
    assert block["text"] == source["blocks"][0]["text"]
    assert block["evidenceSpans"] == [
        {"index": 1, "startsWith": "A" * 80},
        {"index": 2, "startsWith": "B" * 80},
        {"index": 3, "startsWith": source["blocks"][0]["text"][800:880]},
    ]
    assert chunk["blocks"][1]["text"] == "short"
    assert chunk["blocks"][1]["evidenceSpans"] == []
    assert chunk["characters"] == sum(len(block["text"]) for block in source["blocks"])


def test_numbered_notes_resolve_the_original_400_character_passage_without_mutating_input():
    chunk = make_reading_chunks(span_source())[0]
    notes = span_notes(chunk)
    original = deepcopy(notes)
    result = validate_notes(ChunkNotes.model_validate(notes), chunk)
    assert notes == original
    assert result["findings"][0]["span"] == 2
    assert result["findings"][0]["quote"] == "B" * 400
    assert result["coveredBlockIds"] == notes["coveredBlockIds"]
    assert validate_notes(result, chunk) == result


@pytest.mark.parametrize("span", [0, -1, True, "1"])
def test_span_indices_require_a_positive_strict_integer(span):
    chunk = make_reading_chunks(span_source())[0]
    with pytest.raises(ValidationError):
        validate_notes(span_notes(chunk, span=span), chunk)


@pytest.mark.parametrize("span", [3, 4, 900])
def test_span_cannot_select_out_of_range_or_a_tail_shorter_than_16(span):
    chunk = make_reading_chunks(span_source(tail="x" * 15))[0]
    assert len(chunk["blocks"][0]["evidenceSpans"]) == 2
    with pytest.raises(PaperEvidenceError, match="out of range or too short"):
        validate_notes(span_notes(chunk, span=span), chunk)


def test_exactly_16_character_tail_span_is_valid():
    chunk = make_reading_chunks(span_source(tail="中" * 16))[0]
    notes = validate_notes(span_notes(chunk, span=3), chunk)
    assert notes["findings"][0]["quote"] == "中" * 16


def test_explicit_quote_plus_span_must_equal_the_selected_span_not_merely_occur_in_block():
    chunk = make_reading_chunks(span_source())[0]
    assert (
        validate_notes(span_notes(chunk, quote="B" * 400), chunk)["findings"][0]["quote"]
        == "B" * 400
    )
    for bad_quote in ["A" * 400, "B" * 399, "B" * 400 + "tail"]:
        with pytest.raises(PaperEvidenceError, match="selected numbered span"):
            validate_notes(span_notes(chunk, quote=bad_quote), chunk)


def test_anchor_requires_either_quote_or_span_and_span_never_bypasses_coverage():
    chunk = make_reading_chunks(span_source())[0]
    notes = span_notes(chunk, span=None)
    with pytest.raises(ValidationError, match="quote or numbered span"):
        validate_notes(notes, chunk)
    notes = span_notes(chunk)
    notes["coveredBlockIds"].append("unread")
    with pytest.raises(PaperEvidenceError, match="exactly"):
        validate_notes(notes, chunk)
    notes = span_notes(chunk)
    notes["findings"][0]["blockId"] = "unread"
    with pytest.raises(PaperEvidenceError, match="Unknown or unread"):
        validate_notes(notes, chunk)


def test_numbered_card_resolves_every_factual_anchor_and_preserves_legacy_quote_cards():
    chunks = make_reading_chunks(fulltext())
    value = card()
    for anchor in [*value["findings"], *value["support"]]:
        anchor.update(span=1, quote=None)
    resolved = validate_card(value, chunks)
    assert all(
        anchor["quote"] == QUOTES[anchor["blockId"]]
        for anchor in [*resolved["findings"], *resolved["support"]]
    )
    assert validate_card(resolved, chunks) == resolved
    assert validate_card(card(), chunks) == card()
    assert "span" not in validate_card(card(), chunks)["findings"][0]
    assert all(
        segment["text"] in QUOTES.values()
        for segment in reading_evidence("paper", resolved, chunks)["evidenceSegments"]
    )
    value["support"][0]["quote"] = "The wrong passage is not allowed even with a numbered span."
    with pytest.raises(PaperEvidenceError, match="selected numbered span"):
        validate_card(value, chunks)


def test_numbered_evidence_preserves_parent_absolute_ranges_and_never_joins_spans():
    source = {
        "blocks": [
            {
                "id": "parent",
                "page": 7,
                "section": "Evaluation",
                "text": "a" * 12000 + "b" * 12000 + "c" * 500,
            }
        ]
    }
    chunks = make_reading_chunks(source)
    child = chunks[1]["blocks"][0]
    value = card()
    for anchor in [*value["findings"], *value["support"]]:
        anchor.update(blockId=child["id"], span=2, quote=None)
    value["findings"].append(
        {"claim": "Another source location.", "blockId": child["id"], "span": 3, "quote": None}
    )
    evidence = reading_evidence("paper", value, chunks)
    # Identical text at different numbered locations retains separate provenance.
    assert len(evidence["evidenceSegments"]) == 2
    for segment, start in zip(evidence["evidenceSegments"], [12400, 12800], strict=True):
        assert segment["blockId"] == child["id"] and segment["parentBlockId"] == "parent"
        assert segment["start"] == start and segment["end"] == start + 400
        assert segment["text"] == source["blocks"][0]["text"][start : start + 400]
        assert segment["page"] == 7 and segment["section"] == "Evaluation"
    assert evidence["evidenceText"] == "b" * 400 + "\n\n" + "b" * 400


def test_prompts_prefer_program_resolved_spans_without_claiming_visual_reading():
    for prompt in [CHUNK_PROMPT, CARD_PROMPT, PAPER_REVISION_PROMPT]:
        assert "quote:null" in prompt and "span" in prompt
    assert "text 仍完整" in CHUNK_PROMPT
    assert "视觉核对" in CARD_PROMPT
