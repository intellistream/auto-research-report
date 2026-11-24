"""Paper reading preserves every character and binds claims to actual source spans."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from sage_vllm_daily.topics.paper_reading import (
    CARD_PROMPT,
    CHUNK_PROMPT,
    FINDING_PROMPT,
    PAPER_REVIEW_PROMPT,
    PAPER_REVISION_PROMPT,
    ChunkNotes,
    FocusedChunkNotes,
    PaperCard,
    PaperCardDraft,
    PaperCardReview,
    PaperEvidenceError,
    PaperFindingText,
    evidence_catalog,
    make_reading_chunks,
    normalize_focused_notes,
    reading_evidence,
    resolve_card_draft,
    validate_card,
    validate_finding_text,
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


FOCUS_FIELDS = ("problem", "method", "result", "conditions", "limitations", "relatedWork")


def focused_notes_for(chunk):
    return {
        "coveredBlockIds": [block["id"] for block in chunk["blocks"]],
        **{field: None for field in FOCUS_FIELDS},
        "caveats": ["Only extracted text was read; figures were not visually checked."],
    }


def test_focused_whole_chunk_notes_resolve_one_representative_per_category_without_data_loss():
    source = fulltext()
    source["blocks"].append(
        {
            "id": "relatedWork",
            "page": 6,
            "section": "Related work",
            "text": "Earlier work reports a different method on a separate experimental setup.",
        }
    )
    chunk = make_reading_chunks(source)[0]
    original_chunk = deepcopy(chunk)
    notes = focused_notes_for(chunk)
    for field in FOCUS_FIELDS:
        notes[field] = {
            "claim": "A single representative observation about " + field,
            "blockId": field,
            "span": 1,
            "quote": None,
        }
    original_notes = deepcopy(notes)
    resolved = normalize_focused_notes(FocusedChunkNotes.model_validate(notes), chunk)
    assert notes == original_notes and chunk == original_chunk
    assert resolved["coveredBlockIds"] == notes["coveredBlockIds"]
    assert resolved["caveats"] == notes["caveats"]
    assert len(resolved["findings"]) == 6
    assert [finding["blockId"] for finding in resolved["findings"]] == list(FOCUS_FIELDS)
    by_id = {block["id"]: block for block in chunk["blocks"]}
    assert all(
        finding["quote"] == by_id[finding["blockId"]]["text"] for finding in resolved["findings"]
    )
    assert validate_notes(resolved, chunk) == resolved


def test_focused_null_categories_do_not_invent_findings_or_skip_other_blocks():
    chunk = make_reading_chunks(fulltext())[0]
    notes = focused_notes_for(chunk)
    notes["method"] = {
        "claim": "The author records layouts before replay.",
        "blockId": "method",
        "span": 1,
        "quote": None,
    }
    result = normalize_focused_notes(notes, chunk)
    assert len(result["findings"]) == 1
    assert result["findings"][0]["quote"] == QUOTES["method"]
    assert result["coveredBlockIds"] == [block["id"] for block in chunk["blocks"]]
    assert normalize_focused_notes(focused_notes_for(chunk), chunk)["findings"] == []


@pytest.mark.parametrize("field", FOCUS_FIELDS)
def test_each_focused_category_is_one_object_or_null_never_an_array(field):
    chunk = make_reading_chunks(fulltext())[0]
    notes = focused_notes_for(chunk)
    notes[field] = [{"claim": "one fact", "blockId": "method", "span": 1, "quote": None}]
    with pytest.raises(ValidationError):
        normalize_focused_notes(notes, chunk)


def test_focused_schema_requires_explicit_nullable_categories():
    chunk = make_reading_chunks(fulltext())[0]
    notes = focused_notes_for(chunk)
    del notes["relatedWork"]
    with pytest.raises(ValidationError):
        FocusedChunkNotes.model_validate(notes)


@pytest.mark.parametrize("change", ["omit", "extra", "duplicate"])
def test_focused_representative_notes_still_require_exact_whole_chunk_coverage(change):
    chunk = make_reading_chunks(fulltext())[0]
    notes = focused_notes_for(chunk)
    if change == "omit":
        notes["coveredBlockIds"].pop()
    elif change == "extra":
        notes["coveredBlockIds"].append("never-provided")
    else:
        notes["coveredBlockIds"].append(notes["coveredBlockIds"][0])
    with pytest.raises(PaperEvidenceError, match="exactly"):
        normalize_focused_notes(notes, chunk)


@pytest.mark.parametrize("defect", ["unread", "out_of_range", "invented_quote", "wrong_span_quote"])
def test_focused_notes_use_the_same_original_anchor_guards(defect):
    chunk = make_reading_chunks(fulltext())[0]
    notes = focused_notes_for(chunk)
    anchor = {
        "claim": "A representative method observation.",
        "blockId": "method",
        "span": 1,
        "quote": None,
    }
    if defect == "unread":
        anchor["blockId"] = "unread"
    elif defect == "out_of_range":
        anchor["span"] = 99
    elif defect == "invented_quote":
        anchor.pop("span")
        anchor["quote"] = "A made-up quote that is not in any actual source block."
    else:
        anchor["quote"] = QUOTES["conditions"]
    notes["method"] = anchor
    with pytest.raises(PaperEvidenceError):
        normalize_focused_notes(notes, chunk)


@pytest.mark.parametrize("count", [20, 21])
def test_focused_normalizer_keeps_all_valid_legacy_notes_without_a_hidden_count_cutoff(count):
    chunk = make_reading_chunks(fulltext())[0]
    notes = notes_for(chunk)
    notes["findings"] = [
        {"claim": f"Legacy observation {index}.", "blockId": "method", "span": 1, "quote": None}
        for index in range(count)
    ]
    expected = validate_notes(notes, chunk)
    assert normalize_focused_notes(notes, chunk) == expected
    assert normalize_focused_notes(ChunkNotes.model_validate(notes), chunk) == expected
    assert len(expected["findings"]) == count
    assert [finding["claim"] for finding in expected["findings"]] == [
        finding["claim"] for finding in notes["findings"]
    ]


def test_focused_protocol_and_atomic_card_prompts_preserve_scientific_scope_rules():
    assert "FocusedChunkNotes" in CHUNK_PROMPT
    assert all(field in CHUNK_PROMPT for field in FOCUS_FIELDS)
    assert "不能为数组" in CHUNK_PROMPT and "完整阅读" in CHUNK_PROMPT
    for prompt in [CARD_PROMPT, PAPER_REVISION_PROMPT]:
        assert "同一" in prompt and "span" in prompt
        assert "比较臂" in prompt and "跳过" in prompt
        assert "四舍五入" in prompt and "视觉" in prompt
    assert "代表性结果不必穷尽" in PAPER_REVIEW_PROMPT
    assert "其他基线" in PAPER_REVIEW_PROMPT


def test_card_review_and_revision_use_actual_reading_receipt_instead_of_note_coverage():
    for prompt in (CARD_PROMPT, PAPER_REVIEW_PROMPT, PAPER_REVISION_PROMPT):
        assert "readingScope" in prompt
        assert "程序回执" in prompt or "阅读回执" in prompt
        assert "原全文" in prompt
        assert "视觉" in prompt
    assert "不得因当前目录" in CARD_PROMPT
    assert "partial 状态则必须保留" in PAPER_REVIEW_PROMPT
    assert "不能把未选入目录的已读完整章节写成缺失" in PAPER_REVISION_PROMPT


def source_first_fixture():
    chunks = make_reading_chunks(fulltext())
    notes = notes_for(chunks[0])
    notes["findings"] = [
        {
            "claim": "UNTRUSTED_AI_NOTE_CLAIM_999 " + block["id"],
            "blockId": block["id"],
            "span": 1,
            "quote": None,
        }
        for block in chunks[0]["blocks"]
    ]
    notes["caveats"] = ["UNTRUSTED_AI_CAVEAT_123"]
    catalog = evidence_catalog([notes], chunks)
    draft = card()
    draft.pop("findings")
    draft["findingIds"] = [next(entry["id"] for entry in catalog if entry["blockId"] == "result")]
    return chunks, notes, catalog, draft


def test_evidence_catalog_contains_stable_raw_passages_and_no_ai_claims_or_caveats():
    import json

    chunks, notes, catalog, _ = source_first_fixture()
    before = deepcopy(notes)
    assert [entry["id"] for entry in catalog] == [f"E{i:03}" for i in range(1, len(catalog) + 1)]
    assert all(entry["quote"] == QUOTES[entry["blockId"]] for entry in catalog)
    assert all("claim" not in entry and "caveats" not in entry for entry in catalog)
    assert "UNTRUSTED_AI" not in json.dumps(catalog)
    assert catalog == evidence_catalog([notes], chunks)
    assert notes == before
    notes["findings"][0]["claim"] = "A completely different model interpretation."
    notes["caveats"] = ["Different unreviewed caveat."]
    assert evidence_catalog([notes], chunks) == catalog


def test_catalog_deduplicates_same_anchor_but_keeps_same_text_at_distinct_spans():
    source = {"blocks": [{"id": "repeat", "page": 2, "section": "Method", "text": "word " * 160}]}
    chunks = make_reading_chunks(source)
    notes = notes_for(chunks[0])
    notes["findings"] = [
        {"claim": "A representative observation.", "blockId": "repeat", "span": span, "quote": None}
        for span in [1, 2, 1]
    ]
    catalog = evidence_catalog([notes], chunks)
    assert len(catalog) == 2 and [entry["span"] for entry in catalog] == [1, 2]
    assert catalog[0]["quote"] == catalog[1]["quote"]
    assert [(entry["start"], entry["end"]) for entry in catalog] == [(0, 400), (400, 800)]


def test_catalog_revalidates_all_chunks_and_does_not_create_missing_raw_evidence():
    chunks, notes, _, _ = source_first_fixture()
    with pytest.raises(PaperEvidenceError, match="every supplied chunk"):
        evidence_catalog([], chunks)
    notes["coveredBlockIds"].pop()
    with pytest.raises(PaperEvidenceError, match="exactly"):
        evidence_catalog([notes], chunks)
    empty_notes = notes_for(chunks[0])
    assert evidence_catalog([empty_notes], chunks) == []
    empty_notes["findings"] = [
        {
            "claim": "Invented anchor.",
            "blockId": "method",
            "quote": "This source sentence has never actually been supplied.",
        }
    ]
    with pytest.raises(PaperEvidenceError, match="literal"):
        evidence_catalog([empty_notes], chunks)


def test_card_draft_binds_selected_ids_to_internal_raw_quote_claims_without_ai_rewriting():
    chunks, _, catalog, draft = source_first_fixture()
    before = deepcopy((catalog, draft))
    internal = resolve_card_draft(PaperCardDraft.model_validate(draft), catalog, chunks)
    assert internal["findings"][0]["claim"] == QUOTES["result"]
    assert internal["findings"][0]["quote"] == QUOTES["result"]
    assert "findingIds" not in internal and "status" not in internal
    assert validate_card(internal, chunks) == internal
    assert (catalog, draft) == before


@pytest.mark.parametrize("selection", ["unknown", "duplicate"])
def test_card_draft_rejects_unknown_or_duplicate_evidence_ids(selection):
    chunks, _, catalog, draft = source_first_fixture()
    known = next(entry["id"] for entry in catalog if entry["quote"] == QUOTES["result"])
    draft["findingIds"] = ["unknown"] if selection == "unknown" else [known, known]
    with pytest.raises(PaperEvidenceError):
        resolve_card_draft(draft, catalog, chunks)


def test_draft_support_cannot_reach_source_text_not_provided_in_catalog():
    chunks, _, catalog, draft = source_first_fixture()
    result_only = [entry for entry in catalog if entry["blockId"] == "result"]
    with pytest.raises(PaperEvidenceError, match="evidenceCatalog passages"):
        resolve_card_draft(draft, result_only, chunks)
    draft["support"][0]["quote"] = QUOTES["problem"][:25]
    assert (
        resolve_card_draft(draft, catalog, chunks)["support"][0]["quote"] == QUOTES["problem"][:25]
    )


def test_draft_still_rejects_corrupted_catalog_and_invalid_factual_anchors():
    chunks, _, catalog, draft = source_first_fixture()
    corrupted = deepcopy(catalog)
    corrupted[-1]["quote"] = "A forged quote that is not in the source paper."
    with pytest.raises(PaperEvidenceError, match="literal|selected numbered span"):
        resolve_card_draft(draft, corrupted, chunks)
    with pytest.raises(PaperEvidenceError, match="IDs must be unique"):
        resolve_card_draft(draft, [*catalog, catalog[0]], chunks)
    draft["support"][0]["blockId"] = "unread"
    with pytest.raises(PaperEvidenceError, match="Unknown or unread"):
        resolve_card_draft(draft, catalog, chunks)


def test_finding_text_numbers_are_bound_to_only_this_raw_entry_not_ai_note_or_other_entry():
    _, _, catalog, _ = source_first_fixture()
    entry = next(item for item in catalog if item["blockId"] == "result")
    sentence = "作者报告参考臂12 ms、方法臂10 ms。"
    assert validate_finding_text(sentence, entry) == sentence
    with pytest.raises(PaperEvidenceError) as error:
        validate_finding_text("作者报告999 ms、123 ms、13 ms，另一个条件也为999 ms。", entry)
    assert error.value.new_numbers == ["999", "123", "13"]
    assert all(number in str(error.value) for number in error.value.new_numbers)


@pytest.mark.parametrize(
    ("quote", "claim"),
    [
        (
            "The source reports 1,000.00 items with 1.500 ms latency.",
            "作者报告1000个条目和1.5 ms。",
        ),
        ("Latency is 0.97610 and the count is 752.", "作者报告0.9761和752.0。"),
        ("Batch size ranges from 1–256 in this campaign.", "作者测量batch 1-256。"),
        ("The input range is 1-256 with fixed settings.", "作者测量输入1–256。"),
        ("The valid range is 1.50–2.50 ms.", "作者范围1.5 -2.5 ms。"),
        ("A signed change of −0.50 ms is reported.", "作者变化为-0.5 ms。"),
        ("The reported signed change is -2 ms.", "作者报告−2.0 ms。"),
        ("A literal value of 2.0e-04 is reported.", "作者报告2e-4。"),
    ],
)
def test_finding_numbers_accept_only_equivalent_presentation_formats(quote, claim):
    assert validate_finding_text(claim, {"quote": quote}) == claim


@pytest.mark.parametrize(
    ("quote", "claim", "new_number"),
    [
        ("The result is 1.522 times faster.", "作者报告1.52倍。", "1.52"),
        ("The recorded latency is 0.001 seconds.", "作者报告1 ms。", "1"),
        ("The recorded positive change is 2 ms.", "作者报告−2 ms。", "-2"),
        ("The recorded negative change is −2 ms.", "作者报告2 ms。", "2"),
        ("Batch range is 1–256.", "作者报告1−256。", "-256"),
        ("The literal result is 2e-4.", "作者报告0.0002。", "0.0002"),
    ],
)
def test_finding_numbers_reject_rounding_conversion_new_values_and_sign_flips(
    quote, claim, new_number
):
    with pytest.raises(PaperEvidenceError) as error:
        validate_finding_text(claim, {"quote": quote})
    assert new_number in error.value.new_numbers


def test_finding_sentence_schema_rejects_empty_oversized_or_extra_fields():
    for value in ["", "   ", "x" * 1401]:
        with pytest.raises(ValidationError):
            validate_finding_text(value, {"quote": "Original source contains no numeric claims."})
    with pytest.raises(ValidationError):
        PaperFindingText.model_validate({"claim": "a sentence", "evidenceId": "E001"})


def test_source_first_prompts_select_ids_and_draft_from_one_raw_passage():
    assert "PaperCardDraft" in CARD_PROMPT and "findingIds" in CARD_PROMPT
    assert "PaperCardDraft" in PAPER_REVISION_PROMPT and "不生成 findings" in PAPER_REVISION_PROMPT
    assert "只收到一个原文证据条目" in FINDING_PROMPT
    assert "其他上下文" in FINDING_PROMPT and "单位换算" in FINDING_PROMPT
    assert "数字和单位" in FINDING_PROMPT


def test_catalog_keeps_primary_and_one_raw_neighbor_on_each_side_without_full_block_leak():
    source = {
        "blocks": [
            {
                "id": "measured",
                "page": 3,
                "section": "Correctness",
                "text": "A" * 400 + "B" * 400 + "C" * 400 + "D" * 400 + "x" * 15,
            },
            {"id": "other", "page": 4, "section": "Other", "text": "unselected " * 50},
        ]
    }
    chunks = make_reading_chunks(source)
    note = notes_for(chunks[0])
    note["findings"] = [
        {"claim": "Unreviewed interpretation.", "blockId": "measured", "span": 2, "quote": None}
    ]
    catalog = evidence_catalog([note], chunks)
    assert [entry["span"] for entry in catalog] == [2, 1, 3]
    assert [entry["quote"] for entry in catalog] == ["B" * 400, "A" * 400, "C" * 400]
    assert all(entry["blockId"] == "measured" and entry["page"] == 3 for entry in catalog)
    assert all(entry["section"] == "Correctness" for entry in catalog)
    assert [(entry["start"], entry["end"]) for entry in catalog] == [
        (400, 800),
        (0, 400),
        (800, 1200),
    ]
    assert catalog == evidence_catalog([note], chunks)
    note["findings"].append(
        {"claim": "Another note.", "blockId": "measured", "span": 3, "quote": None}
    )
    expanded = evidence_catalog([note], chunks)
    assert [entry["span"] for entry in expanded] == [2, 1, 3, 4]
    assert len({(entry["blockId"], entry["span"]) for entry in expanded}) == len(expanded)
    assert all(len(entry["quote"]) >= 16 for entry in expanded)


def test_adjacent_catalog_spans_do_not_cross_generated_block_slices():
    chunks = make_reading_chunks(
        {
            "blocks": [
                {
                    "id": "long",
                    "page": 7,
                    "section": "Results",
                    "text": "A" * 800 + "B" * 400 + "C" * 400,
                }
            ]
        },
        max_chars=800,
    )
    notes = [notes_for(chunk) for chunk in chunks]
    block_id = chunks[1]["blocks"][0]["id"]
    notes[1]["findings"] = [{"claim": "A note.", "blockId": block_id, "span": 1, "quote": None}]
    catalog = evidence_catalog(notes, chunks)
    assert [entry["quote"] for entry in catalog] == ["B" * 400, "C" * 400]
    assert all(
        entry["blockId"] == block_id and entry["parentBlockId"] == "long" for entry in catalog
    )
    assert [(entry["start"], entry["end"]) for entry in catalog] == [(800, 1200), (1200, 1600)]


def test_added_neighbor_can_support_card_but_distant_unprovided_span_still_cannot():
    source = {"blocks": [{"id": "source", "text": "A" * 400 + "B" * 400 + "C" * 400 + "D" * 400}]}
    chunks = make_reading_chunks(source)
    notes = notes_for(chunks[0])
    notes["findings"] = [{"claim": "A note.", "blockId": "source", "span": 1, "quote": None}]
    catalog = evidence_catalog([notes], chunks)
    draft = card()
    draft.pop("findings")
    draft["findingIds"] = [next(entry["id"] for entry in catalog if entry["quote"] == "A" * 400)]
    draft["support"] = [
        {"field": field, "blockId": "source", "span": 2, "quote": None}
        for field in ("problem", "method", "conditions", "limitations")
    ]
    assert all(
        anchor["quote"] == "B" * 400
        for anchor in resolve_card_draft(draft, catalog, chunks)["support"]
    )
    draft["support"][0]["span"] = 4
    with pytest.raises(PaperEvidenceError, match="evidenceCatalog passages"):
        resolve_card_draft(draft, catalog, chunks)


@pytest.mark.parametrize(
    "claim",
    [
        "所有单元格均匹配参考输出。",
        "作者报告全部测试通过。",
        "每个配置的输出都一致。",
        "全矩阵测试均正确。",
        "All cells match the reference.",
        "The authors report every test passed.",
        "Each configuration produces identical output.",
        "The entire matrix is correct.",
    ],
)
def test_universal_correctness_requires_actual_execution_scope_even_when_source_says_all(claim):
    with pytest.raises(PaperEvidenceError, match="Universal correctness.*executed or measured"):
        validate_finding_text(
            claim,
            {"quote": "The campaign covered the planned configurations and every cell matches."},
        )


@pytest.mark.parametrize(
    "claim",
    [
        "所有实际运行单元格均匹配参考输出。",
        "实际执行的测试全部通过。",
        "已测配置的每个输出都一致。",
        "已运行测试全部正确。",
        "已执行样本全部通过。",
        "All measured cells match the reference.",
        "Every actually executed test passed.",
        "The evaluated configurations all produce identical output.",
        "Each tested sample is correct.",
        "全部GPU时间来自计算，通信由主机处理。",
        "在路由解码延迟测试中，所提方法在全部点上均快于两个基线。",
        "In latency testing the method is faster at all points.",
        "作者仅报告实际执行配置的结果，不涉及未运行单元。",
    ],
)
def test_measured_scope_and_non_correctness_universals_remain_compatible(claim):
    assert (
        validate_finding_text(claim, {"quote": "Original source contains no numeric claims."})
        == claim
    )


def test_source_context_prompt_only_narrows_scope_and_never_authorizes_other_numbers():
    assert "sourceContext" in FINDING_PROMPT
    assert "不能从 sourceContext 拼入 quote 之外的新结果、数字或比较臂" in FINDING_PROMPT
    assert "all/every" in FINDING_PROMPT
    assert "作者报告”只是归属" in FINDING_PROMPT
    with pytest.raises(PaperEvidenceError, match="New numbers.*256"):
        validate_finding_text(
            "作者报告实际运行的256个配置均通过。",
            {
                "quote": "The measured configurations match the reference.",
                "sourceContext": "The planned matrix has 256 configurations.",
            },
        )


def test_finding_output_prefers_qualitative_explanation_while_literal_numbers_remain_compatible():
    assert "以定性解释为主" in FINDING_PROMPT
    assert "精确测量数字已原样展示在 quote" in FINDING_PROMPT
    assert "不再重述数字、倍率或带数字型号" in FINDING_PROMPT
    assert "精确配置交给 Card 的 conditions/limitations 及其原文 support" in FINDING_PROMPT
    description = PaperFindingText.model_json_schema()["properties"]["claim"]["description"]
    assert "定性解释" in description and "实际执行或已测样本" in description
    claim = "作者在已测配置报告延迟由12 ms降至10 ms。"
    assert (
        validate_finding_text(
            claim, {"quote": "The measured latency decreases from 12 ms to 10 ms."}
        )
        == claim
    )
