"""Pinned upstream sizing vectors and source/history correctness, all offline."""

import json
import re
from dataclasses import replace

import pytest

import research_agent_core as core

PINNED_TOKENS = [
    ("", 0, 0, 0),
    ("hello inference world", 7, 11, 21),
    ("中文推理延迟优化", 8, 10, 24),
    ("中英 mixed KV-cache 3.14ms", 8, 12, 28),
    ("|模型|延迟|\n|A|1.2 ms|", 13, 17, 26),
    ('引号"反斜杠\\换行\n制表\t', 11, 14, 31),
    ('a\\n\\u4e2d"' * 12, 84, 105, 120),
    ("!" * 31, 31, 39, 39),
    ("😀 café résumé", 9, 12, 19),
    ("随机IDabc123_def-0123:4567/89", 9, 14, 31),
    ("漢字カナ한글", 6, 8, 18),
    ("𠀀𐀀", 2, 3, 8),
    ("a" * 500, 125, 250, 500),
    ("\x00\n\r\t", 1, 2, 4),
]


def limits(**changes):
    return core.ContextLimits(
        **(
            dict(
                context_window_tokens=11000,
                output_reserve_tokens=1000,
                request_bytes_limit=1024 * 1024,
            )
            | changes
        )
    )


def evidence_range(page=1):
    return core.EvidenceRange(
        source_ref="source:public", range_spec=f"pages:{page}", content_hash="sha256:public"
    )


@pytest.mark.parametrize(
    "text,estimate,bound,content",
    PINNED_TOKENS,
    ids=[
        "empty",
        "english",
        "chinese",
        "mixed",
        "table",
        "escapes",
        "literal-escapes",
        "punctuation",
        "emoji-accents",
        "identifier",
        "cjk",
        "non-bmp",
        "ascii-500",
        "controls",
    ],
)
def test_pinned_98e702dc_token_vectors(text, estimate, bound, content):
    # Expected values were evaluated from the pinned upstream AST, not this package.
    assert core.estimate_tokens(text) == estimate
    assert core.token_bound(text) == bound
    assert core.content_tokens(text) == content
    messages = [{"role": "user", "content": text}]
    plan = core.build_context_plan(
        messages, {"messages": messages}, limits=limits(), history_revision=0
    )
    assert (
        core.measure_context(messages, {"messages": messages}, plan).estimated_tokens
        == core.FRAME_TOKENS + content
    )


def test_pinned_message_window_frame_and_legacy_packet_capacities():
    messages = [
        {"role": "system", "content": "中文推理延迟优化"},
        {"role": "user", "content": "hello inference world"},
    ]
    assert core.message_tokens(messages) == 1069
    assert core.context_fits(messages, 100, 1169)
    assert not core.context_fits(messages, 101, 1169)
    wire, tokens = core.packet_capacities(
        messages, window=32000, output=8192, request_bytes=128 * 1024
    )
    assert wire == 128 * 1024 - core.size(messages) - 1024
    assert tokens == 32000 - 8192 - 1069
    legacy_wire, legacy_tokens = core.packet_capacities(
        messages, window=32000, output=8192, request_bytes=128 * 1024, legacy_frozen_window=48000
    )
    assert legacy_wire == 48000 - 8192 - 2048 - core.size(messages)
    assert legacy_tokens == tokens


def spans():
    return {
        "a": {
            "sid": "a",
            "sourceKey": "public",
            "page": 1,
            "kind": "text",
            "text": '中文"条件\\n',
            "start": 0,
            "end": 6,
            "textHash": "ignored",
        },
        "b": {"sid": "b", "sourceKey": "public", "page": 2, "kind": "table", "text": "|A|1.2ms|"},
        "c": {"sid": "c", "sourceKey": "public", "page": 3, "kind": "axis", "text": "1 2 3"},
        "d": {"sid": "d", "sourceKey": "public", "page": 4, "kind": "text", "text": ""},
    }


def test_pinned_span_cost_and_coverage_do_not_turn_directory_into_reading():
    rows = spans()
    assert core.input_cost(list(rows.values())) == (205, 159)
    assert "textHash" not in core.span_input(rows["a"])
    assert core.coverage(rows, ["a", "c"], ["a", "b"], ["b"]) == {
        "scanned": [1, 2, 3, 4],
        "sent": [1],
        "cited": [1],
        "verified": [2],
        "directoryOnly": [2, 3, 4],
        "readableBlocks": 2,
        "sentBlocks": 1,
        "full": False,
    }
    assert core.coverage_fractions(
        rows, covered=["a"], sent=["a", "c"], cited=["a", "b"], verified=["b"]
    ) == {"covered": 0.5, "sent": 0.5, "cited": 0.5, "verified": 0.5}
    assert core.coverage({}, []).get("full") is False


@pytest.mark.parametrize("request_bytes,expected", [(128 * 1024, 8), (1024 * 1024, 0)])
def test_pinned_extra_read_planning_uses_separate_wire_capacity(request_bytes, expected):
    assert (
        core.extra_reads((1_000_000, 1000), "中文 query\n", 128000, request_bytes, 8192) == expected
    )
    assert core.extra_reads((10_000_000, 10_000_000), "question", 32000, request_bytes, 8192) == 9


@pytest.mark.parametrize("byte_limit", [128 * 1024, 1024 * 1024])
def test_wire_byte_boundary_is_inclusive_and_does_not_change_token_window(byte_limit):
    messages = [{"role": "user", "content": "公开材料"}]
    # Explicit provider metadata is transport-only; undeclared request fields
    # are rejected by the inline protocol profile.
    payload = {"messages": messages, "metadata": {"padding": ""}}
    payload["metadata"]["padding"] = "x" * (byte_limit - core.measure_payload_bytes(payload))
    plan = core.build_context_plan(
        messages, payload, limits=limits(request_bytes_limit=byte_limit), history_revision=1
    )
    assert core.measure_payload_bytes(payload) == byte_limit
    assert plan.context_window_tokens == 11000
    payload["metadata"]["padding"] += "x"
    with pytest.raises(core.ContextLimitError) as error:
        core.build_context_plan(
            messages, payload, limits=limits(request_bytes_limit=byte_limit), history_revision=1
        )
    assert error.value.measurement.error_code == "request_bytes_exceeded"
    assert error.value.needs_pagination


def test_json_wire_escaping_and_model_text_tokens_are_independent():
    messages = [{"role": "user", "content": '中文"\\\n\x00' * 300}]
    payload = {"messages": messages}
    body = core.serialize_payload(payload)
    ascii_body = core.serialize_payload(payload, ensure_ascii=True)
    assert core.measure_payload_bytes(body) == len(body)
    assert len(ascii_body) > len(body)
    plan = core.build_context_plan(
        messages, body, limits=limits(context_window_tokens=30000), history_revision=0
    )
    raw = core.measure_context(messages, body, plan)
    escaped = core.measure_context(messages, ascii_body, plan)
    assert raw.estimated_tokens == escaped.estimated_tokens == core.message_tokens(messages)
    assert raw.serialized_utf8_bytes < escaped.serialized_utf8_bytes


def test_same_large_material_passes_1mib_but_rejects_128k_without_token_repricing():
    messages = [{"role": "user", "content": "中" * 50000}]
    payload = {"messages": messages, "model": "public-fixture"}
    larger = limits(context_window_tokens=200000)
    plan = core.build_context_plan(messages, payload, limits=larger, history_revision=0)
    assert core.measure_context(messages, payload, plan).admitted
    with pytest.raises(core.ContextLimitError) as error:
        core.build_context_plan(
            messages,
            payload,
            limits=replace(larger, request_bytes_limit=128 * 1024),
            history_revision=0,
        )
    assert error.value.measurement.fits_tokens and not error.value.measurement.fits_bytes


def test_model_window_rejects_independently_and_counts_tools():
    messages = [{"role": "user", "content": "中" * 1000}]
    with pytest.raises(core.ContextLimitError) as error:
        core.build_context_plan(
            messages,
            {"messages": messages},
            limits=limits(context_window_tokens=4000, output_reserve_tokens=500),
            history_revision=0,
        )
    assert error.value.measurement.fits_bytes and not error.value.measurement.fits_tokens
    short = [{"role": "user", "content": "goal"}]
    payload = {"messages": short, "tools": [{"name": "read", "description": "x" * 2000}]}
    with pytest.raises(core.ContextLimitError):
        core.build_context_plan(
            short,
            payload,
            limits=limits(context_window_tokens=2500, output_reserve_tokens=100),
            history_revision=0,
        )
    with pytest.raises(ValueError, match="payload_messages_mismatch"):
        core.build_context_plan(short, {"messages": messages}, limits=limits(), history_revision=0)


def check_partition(index, preview):
    selected = {unit: [] for unit in range(index.location.start, index.location.end + 1)}
    for fragment in preview.fragments:
        assert (
            fragment.text
            == index.units[fragment.unit - index.location.start][
                fragment.start_char : fragment.end_char
            ]
        )
        selected[fragment.unit].append((fragment.start_char, fragment.end_char))
    for omitted in preview.omitted_ranges:
        match = re.fullmatch(r"(?:pages|lines):(\d+);chars:(\d+)-(\d+)", omitted.range_spec)
        assert match is not None
        selected[int(match[1])].append((int(match[2]), int(match[3])))
    for unit, intervals in selected.items():
        position = 0
        for first, last in sorted(intervals):
            assert first == position
            position = last
        assert position == len(index.units[unit - index.location.start])


@pytest.mark.parametrize(
    "text",
    [
        "开头" + "中😀" * 1000 + "结尾",
        json.dumps({"values": ['中文"\\\n' * 30] * 100}, ensure_ascii=False),
    ],
    ids=["unicode-emoji", "escaped-json"],
)
def test_utf8_and_json_previews_are_bounded_and_omissions_exact(text):
    index = core.index_source(text, "source:fixture", "lines:1")
    result = core.truncate_tool_output(text, 700, 700, index.source_ref, "lines:1")
    assert len(result.preview.encode()) <= 700 and result.estimated_tokens <= 700
    assert result.total_bytes == len(text.encode())
    assert json.loads(result.preview)["format"] == "source_fragments"
    assert result.next_cursor and result.omitted_ranges
    assert result.fragments[0].start_char == 0
    assert result.fragments[-1].end_char == len(text)
    check_partition(index, result)
    assert core.ToolPreview.from_dict(result.to_dict()) == result


def test_preview_keeps_head_tail_and_hit_segment_with_program_assigned_lines():
    text = "HEAD\n" + "filler\n" * 30 + "MATCH important condition\n" + "filler\n" * 30 + "TAIL"
    result = core.truncate_tool_output(
        text, 800, 800, "source:hit", "lines:1-63", hit_terms=["MATCH"]
    )
    assert "HEAD" in result.preview and "TAIL" in result.preview and "MATCH" in result.preview
    check_partition(core.index_source(text, "source:hit", "lines:1-63"), result)


def test_full_json_preview_is_unchanged_and_does_not_invent_omissions():
    text = '{"指标":"延迟","value":1.25}'
    result = core.truncate_tool_output(text, 1000, 1000, "source:json", "lines:1")
    assert result.preview == text and json.loads(result.preview)["value"] == 1.25
    assert result.omitted_ranges == () and result.next_cursor is None
    with pytest.raises(ValueError, match="preview_budget_too_small"):
        core.truncate_tool_output(text * 100, 1, 1, "source:json", "lines:1")


def read_all(index, *, requested=None, max_bytes=1200):
    cursor, pieces, seen = None, {}, set()
    for _ in range(2000):
        result = core.read_source_range(
            index,
            max_bytes=max_bytes,
            max_tokens=max_bytes,
            page_or_line_range=requested,
            cursor=cursor,
        )
        assert len(result.preview.encode()) <= max_bytes
        assert json.loads(result.preview)["format"] == "source_fragments"
        for fragment in result.fragments:
            assert (fragment.unit, fragment.start_char) not in seen
            seen.add((fragment.unit, fragment.start_char))
            pieces.setdefault(fragment.unit, []).append(fragment.text)
        cursor = result.next_cursor
        if cursor is None:
            return {unit: "".join(parts) for unit, parts in pieces.items()}
    pytest.fail("cursor failed to terminate")


def test_one_hundred_pages_random_access_and_cursor_union_lose_no_anchors():
    pages = [f"PAGE-{page}: " + "公开材料 中文指标 " * 30 for page in range(1, 101)]
    index = core.index_source("\f".join(pages), "source:hundred-pages", "pages:1-100")
    actual = read_all(index)
    assert set(actual) == set(range(1, 101))
    assert [actual[page] for page in range(1, 101)] == list(index.units)
    for page in (1, 17, 57, 100):
        assert read_all(index, requested=f"pages:{page}") == {page: index.units[page - 1]}
    # A long single page must also progress with character cursors without UTF-8 loss.
    assert read_all(index, requested="pages:57", max_bytes=250)[57] == index.units[56]


def test_cursors_are_bound_to_hash_source_and_requested_range():
    text = "公开材料" * 500
    index = core.index_source(text, "source:a", "pages:1")
    cursor = core.read_source_range(index, max_bytes=300, max_tokens=300).next_cursor
    assert cursor
    for other in (
        core.index_source(text + "改", "source:a", "pages:1"),
        core.index_source(text, "source:b", "pages:1"),
    ):
        with pytest.raises(ValueError, match="cursor"):
            core.read_source_range(other, max_bytes=300, max_tokens=300, cursor=cursor)
    for invalid in ("bad", "r1:%%%", "r1:" + "a" * 3000):
        with pytest.raises(ValueError):
            core.read_source_range(index, max_bytes=300, max_tokens=300, cursor=invalid)
    with pytest.raises(ValueError):
        core.read_source_range(index, max_bytes=300, max_tokens=300, page_or_line_range="pages:2")


def threshold_history(token_count):
    entries = [
        core.HistoryEntry(entry_id="system", role="system", content="S"),
        core.HistoryEntry(entry_id="latest", role="user", content="goal"),
        core.HistoryEntry(entry_id="old-tool", role="tool", content="x" * (token_count - 1030)),
    ]
    return core.make_history_snapshot(
        entries,
        history_revision=7,
        coverage={"covered": 0.5, "sent": 0.4, "cited": 0.1, "verified": 0.1},
    )


@pytest.mark.parametrize(
    "tokens,actions",
    [
        (6999, ()),
        (7000, ("shrink_previews",)),
        (8499, ("shrink_previews",)),
        (8500, ("shrink_previews", "compact_history")),
    ],
)
def test_default_70_and_85_percent_thresholds(tokens, actions):
    snapshot = threshold_history(tokens)
    result = core.compact_history(snapshot, limits=limits())
    assert result.original_estimated_tokens == tokens
    assert result.actions == actions
    assert result.plan.history_revision == snapshot.history_revision
    assert result.input_hash == snapshot.input_hash
    assert result.coverage == snapshot.coverage
    if "compact_history" in actions:
        assert 0.50 <= result.measurement.estimated_tokens / 10000 <= 0.60
        assert result.target_met
    assert core.CompactionResult.from_dict(result.to_dict()) == result


def rich_history():
    return core.make_history_snapshot(
        [
            core.HistoryEntry(entry_id="system", role="system", content="SYSTEM_INSTRUCTIONS"),
            core.HistoryEntry(
                entry_id="old-question", role="user", content="PUBLIC_PREVIOUS_QUESTION"
            ),
            core.HistoryEntry(
                entry_id="evidence",
                role="tool",
                content="RAW_UNVERIFIED_DETAIL " * 700,
                confirmed_facts=("CONFIRMED_WITH_CONDITION",),
                source_ranges=(evidence_range(3),),
            ),
            core.HistoryEntry(
                entry_id="answer", role="assistant", content="PRIOR_VALID_ANSWER " * 200
            ),
            core.HistoryEntry(
                entry_id="scope",
                role="assistant",
                content="SCOPE_TEXT",
                authorization_scope="public-only",
            ),
            core.HistoryEntry(
                entry_id="pending",
                role="assistant",
                content="PENDING_ACTION_CONTEXT",
                pending_actions=("read-page-4",),
            ),
            core.HistoryEntry(
                entry_id="latest",
                role="user",
                content="LATEST_GOAL follow up with the same public materials",
            ),
        ],
        history_revision=4,
        coverage={"covered": 0.5, "sent": 0.25, "cited": 0.25, "verified": 0.25},
    )


def test_compaction_preserves_goals_system_scope_actions_facts_anchors_and_history():
    source = rich_history()
    result = core.compact_history(source, limits=limits())
    assert result.measurement.admitted and result.target_met
    by_id = {entry.entry_id: entry for entry in result.entries}
    for entry in source.entries:
        if entry.entry_id in {"system", "old-question", "scope", "pending", "latest"}:
            assert by_id[entry.entry_id] == entry
    summary = next(entry for entry in result.entries if entry.is_summary)
    assert summary.confirmed_facts == ("CONFIRMED_WITH_CONDITION",)
    assert summary.source_ranges == (evidence_range(3),)
    assert "RAW_UNVERIFIED_DETAIL" not in summary.confirmed_facts
    assert result.coverage == source.coverage
    assert (
        evidence_range(3) in result.plan.omitted_ranges
    )  # pointer survives; raw evidence is not claimed as re-sent
    assert core.compact_history(source, limits=limits()) == result
    installed = core.install_compaction(source, result)
    assert installed.history_revision == 5 and installed.coverage == source.coverage
    assert installed.input_hash != source.input_hash
    assert source.entries[2].content.startswith("RAW_UNVERIFIED_DETAIL")


def test_compaction_cas_conflicts_discard_and_coverage_or_goal_forgery_rejected():
    source = rich_history()
    result = core.compact_history(source, limits=limits())
    newer = core.make_history_snapshot(source.entries, history_revision=5, coverage=source.coverage)
    assert core.install_compaction(newer, result) is None
    changed = core.make_history_snapshot(
        source.entries + (core.HistoryEntry(entry_id="new", role="user", content="new question"),),
        history_revision=4,
        coverage=source.coverage,
    )
    assert core.install_compaction(changed, result) is None
    forged = replace(result, plan=replace(result.plan, coverage={"covered": 1.0, "sent": 1.0}))
    with pytest.raises(ValueError, match="coverage"):
        core.install_compaction(source, forged)
    with pytest.raises(ValueError, match="protected"):
        core.install_compaction(
            source,
            replace(
                result,
                entries=tuple(entry for entry in result.entries if entry.entry_id != "latest"),
            ),
        )


def test_protected_oversize_context_is_rejected_instead_of_truncated():
    source = core.make_history_snapshot(
        [
            core.HistoryEntry(entry_id="system", role="system", content="DO_NOT_TRUNCATE" * 1000),
            core.HistoryEntry(entry_id="latest", role="user", content="LATEST_GOAL"),
        ],
        history_revision=0,
    )
    result = core.compact_history(
        source, limits=limits(context_window_tokens=3000, output_reserve_tokens=500)
    )
    assert result.needs_pagination and result.measurement.error_code == "context_tokens_exceeded"
    assert result.entries == source.entries
    assert core.install_compaction(source, result) is None


def test_configurable_compaction_policy_and_payload_envelope_are_measured():
    source = threshold_history(6000)
    policy = core.CompactionPolicy(shrink_preview_ratio=0.5, compact_ratio=0.6, target_ratio=0.4)
    result = core.compact_history(
        source,
        limits=limits(),
        policy=policy,
        payload_template={"model": "public-model", "max_tokens": 1000},
    )
    assert "compact_history" in result.actions
    body = {
        "model": "public-model",
        "max_tokens": 1000,
        "messages": core.history_messages(result.entries),
    }
    assert result.measurement.serialized_utf8_bytes == core.measure_payload_bytes(body)
    with pytest.raises(ValueError):
        core.CompactionPolicy(shrink_preview_ratio=0.9, compact_ratio=0.7)


def revision(**changes):
    draft = core.index_source(
        "FIRST_SECTION_VALID\nCURRENT_SECTION_VALID\nLAST_SECTION_VALID",
        "draft:original",
        "lines:1-3",
    )
    values = dict(
        draft=draft,
        section_range="lines:2",
        verified_evidence=(
            core.VerifiedExcerpt(location=evidence_range(4), text="VERIFIED_DEVICE_AND_LOAD"),
        ),
        draft_outline="first/current/last",
        constraints=("PRESERVE_BASELINE_AND_UNITS",),
        system_instructions="SYSTEM",
        latest_goal="REPAIR_ONLY_CURRENT_SECTION",
        authorization_scope="public-only",
        limits=limits(),
        history_revision=3,
        coverage={"covered": 0.5, "sent": 0.25},
    )
    return core.prepare_revision_context(**(values | changes))


def test_revision_window_preserves_current_section_verified_evidence_and_full_draft_ref():
    result = revision()
    content = json.loads(result.payload["messages"][1]["content"])
    assert content["current_section"] == "CURRENT_SECTION_VALID\n"
    assert content["verified_evidence"][0]["text"] == "VERIFIED_DEVICE_AND_LOAD"
    assert content["draft_outline"] == "first/current/last"
    assert content["constraints"] == ["PRESERVE_BASELINE_AND_UNITS"]
    assert content["authorization_scope"] == "public-only"
    assert content["full_draft_ref"]["content_hash"] == result.original_draft_hash
    assert len(result.plan.omitted_ranges) == 2
    assert result.measurement.admitted and not result.needs_pagination


@pytest.mark.parametrize("kind", ["bytes", "tokens"])
def test_revision_oversize_returns_local_pagination_without_cutting_first_draft(kind):
    original = "首稿条件与数字不可被截断" * 5000
    draft = core.index_source(original, "draft:valid-original", "lines:1")
    budget = (
        limits(context_window_tokens=500000, request_bytes_limit=128 * 1024)
        if kind == "bytes"
        else limits(context_window_tokens=4000)
    )
    result = revision(draft=draft, section_range="lines:1", limits=budget)
    assert result.needs_pagination
    assert result.measurement.error_code == (
        "request_bytes_exceeded" if kind == "bytes" else "context_tokens_exceeded"
    )
    assert json.loads(result.payload["messages"][1]["content"])["current_section"] == original
    assert draft.text == original and result.original_draft_hash == draft.content_hash
    assert result.plan.coverage == {"covered": 0.5, "sent": 0.25}


def test_installed_compaction_builds_a_frozen_context_plan_at_the_new_revision():
    source = rich_history()
    result = core.compact_history(source, limits=limits())
    installed = core.install_compaction(source, result)
    messages = core.history_messages(installed.entries)
    plan = core.build_context_plan(
        messages,
        {"messages": messages},
        limits=limits(),
        history_revision=installed.history_revision,
        selected_ranges=result.plan.selected_ranges,
        omitted_ranges=result.plan.omitted_ranges,
        coverage=installed.coverage,
    )
    assert isinstance(plan, core.ContextPlan)
    assert plan.history_revision == source.history_revision + 1
    assert plan.coverage == source.coverage


def test_payload_key_order_does_not_change_semantic_message_validation():
    messages = [{"role": "user", "content": "公开材料"}]
    body = json.dumps({"messages": messages}, ensure_ascii=True, sort_keys=True).encode()
    plan = core.build_context_plan(messages, body, limits=limits(), history_revision=0)
    assert core.measure_context(messages, body, plan).serialized_utf8_bytes == len(body)
    with pytest.raises(ValueError):
        core.build_context_plan(
            messages, b'{"messages":[],"bad":NaN}', limits=limits(), history_revision=0
        )
    with pytest.raises(ValueError):
        core.VerifiedExcerpt(location=evidence_range(), text="unverified", verified=False)


def admission_plan():
    return core.ContextPlan(
        **limits(
            context_window_tokens=4000, output_reserve_tokens=500, request_bytes_limit=128 * 1024
        ).to_dict(),
        history_revision=0,
        selected_ranges=(),
        omitted_ranges=(),
        coverage={},
    )


def large_arguments():
    return json.dumps({"excerpt": "中" * 10000}, ensure_ascii=False)


def assert_context_rejected(messages, payload):
    measurement = core.measure_context(messages, payload, admission_plan())
    assert measurement.estimated_tokens >= core.content_tokens(large_arguments())
    assert not measurement.fits_tokens and measurement.fits_bytes
    with pytest.raises(core.ContextLimitError, match="context_tokens_exceeded") as error:
        core.build_context_plan(
            messages,
            payload,
            limits=limits(
                context_window_tokens=4000,
                output_reserve_tokens=500,
                request_bytes_limit=128 * 1024,
            ),
            history_revision=0,
        )
    assert error.value.measurement == measurement
    assert error.value.needs_pagination
    return measurement


def test_native_tool_calls_30015_token_arguments_reject_4000_window():
    arguments = large_arguments()
    assert core.content_tokens(arguments) == 30015
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tool-fixture",
                    "type": "function",
                    "function": {"name": "read_source", "arguments": arguments},
                }
            ],
        }
    ]
    measurement = assert_context_rejected(messages, {"messages": messages})
    assert measurement.estimated_tokens >= 1024 + 30015
    assert measurement.serialized_utf8_bytes == 30171


@pytest.mark.parametrize(
    "field",
    [
        "function_call",
        "name",
        "tool_call_id",
        "structured_content",
        "unknown_extension",
        "structured_type",
    ],
)
def test_all_native_message_fields_and_nested_extensions_are_charged(field):
    arguments = large_arguments()
    message = {"role": "assistant", "content": None}
    if field == "function_call":
        message[field] = {"name": "read_source", "arguments": arguments}
    elif field == "structured_content":
        message["content"] = [{"type": "text", "text": arguments}]
    elif field == "unknown_extension":
        message[field] = {"nested": [{"payload": arguments}]}
    elif field == "structured_type":
        message["type"] = {"unknown": [arguments]}
    else:
        message[field] = arguments
    messages = [message]
    if field in {"unknown_extension", "structured_type"}:
        with pytest.raises(ValueError, match="unsupported_protocol_fields"):
            core.measure_context(messages, {"messages": messages}, admission_plan())
    else:
        assert_context_rejected(messages, {"messages": messages})


@pytest.mark.parametrize(
    "kind", ["function_call", "function_call_output", "structured_function_call_output"]
)
def test_responses_native_inputs_and_tool_outputs_reject_oversize(kind):
    arguments = large_arguments()
    item = {
        "type": "function_call_output" if kind == "structured_function_call_output" else kind,
        "call_id": "call-1",
    }
    if kind == "function_call":
        item.update(name="read_source", arguments=arguments)
    else:
        item["output"] = (
            [{"type": "input_text", "text": arguments}]
            if kind == "structured_function_call_output"
            else arguments
        )
    items = [item]
    assert_context_rejected(
        items, {"input": items, "instructions": "Use the provided tool data", "store": False}
    )


@pytest.mark.parametrize("protocol", ["chat", "legacy_chat", "responses"])
def test_short_native_calls_are_admitted_with_nonzero_protocol_cost(protocol):
    if protocol == "responses":
        items = [
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "read",
                "arguments": '{"page":1}',
            },
            {"type": "function_call_output", "call_id": "call-1", "output": "公开证据"},
        ]
        payload = {"input": items}
    elif protocol == "legacy_chat":
        items = [
            {
                "role": "assistant",
                "content": None,
                "function_call": {"name": "read", "arguments": '{"page":1}'},
            }
        ]
        payload = {"messages": items}
    else:
        items = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"page":1}'},
                    }
                ],
            },
            {"role": "tool", "content": "公开证据", "tool_call_id": "call-1", "name": "read"},
        ]
        payload = {"messages": items}
    plan = core.build_context_plan(items, payload, limits=limits(), history_revision=0)
    measurement = core.measure_context(items, payload, plan)
    assert measurement.admitted and measurement.estimated_tokens > core.FRAME_TOKENS


@pytest.mark.parametrize("field", ["tools", "functions", "instructions", "unmapped_extension"])
def test_top_level_model_fields_and_unknown_extensions_are_not_ignored(field):
    messages = [{"role": "user", "content": "goal"}]
    value = (
        large_arguments()
        if field == "instructions"
        else [{"name": "read", "description": large_arguments()}]
    )
    if field == "unmapped_extension":
        with pytest.raises(ValueError, match="unsupported_request_fields"):
            core.measure_context(messages, {"messages": messages, field: value}, admission_plan())
    else:
        assert_context_rejected(messages, {"messages": messages, field: value})


def test_native_json_arguments_tokens_are_independent_of_outer_http_escaping():
    arguments = json.dumps({"text": '中文"\\\n' * 1200}, ensure_ascii=False)
    items = [{"type": "function_call", "call_id": "call-1", "name": "read", "arguments": arguments}]
    body = core.serialize_payload({"input": items})
    escaped_body = core.serialize_payload({"input": items}, ensure_ascii=True)
    raw = core.measure_context(items, body, admission_plan())
    escaped = core.measure_context(items, escaped_body, admission_plan())
    assert raw.estimated_tokens == escaped.estimated_tokens
    assert raw.estimated_tokens > core.content_tokens(arguments)
    assert raw.serialized_utf8_bytes < escaped.serialized_utf8_bytes
    assert not raw.fits_tokens and not escaped.fits_tokens


@pytest.mark.parametrize(
    "payload",
    [
        {"messages": [], "input": []},
        {"input": {"id": "unmapped-direct-item"}},
        {"messages": [], "previous_response_id": "server-history"},
        {"messages": [], "conversation": {"id": "server-history"}},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "opaque://source"}],
                }
            ]
        },
    ],
)
def test_unmapped_or_opaque_context_protocol_is_explicitly_rejected(payload):
    messages = payload.get("messages", [])
    with pytest.raises(ValueError):
        core.measure_context(messages, payload, admission_plan())


def test_many_empty_messages_cannot_hide_in_the_fixed_text_frame_allowance():
    messages = [{"role": "user", "content": ""} for _ in range(1000)]
    measured = core.measure_context(messages, {"messages": messages}, admission_plan())
    assert measured.fits_bytes and not measured.fits_tokens
    with pytest.raises(core.ContextLimitError, match="context_tokens_exceeded"):
        core.build_context_plan(
            messages,
            {"messages": messages},
            limits=limits(context_window_tokens=4000, output_reserve_tokens=500),
            history_revision=0,
        )


def assert_protocol_rejected(items, payload):
    for prepare in (
        lambda: core.measure_context(items, payload, admission_plan()),
        lambda: core.build_context_plan(
            items, payload, limits=limits(context_window_tokens=1_000_000), history_revision=0
        ),
    ):
        with pytest.raises(ValueError) as error:
            prepare()
        assert not isinstance(error.value, core.ContextLimitError)
        assert "fixture" not in str(error.value)


@pytest.mark.parametrize("file_field", ["file_id", "file_url", "file_data"])
@pytest.mark.parametrize("position", ["content", "item", "output"])
def test_responses_input_file_is_rejected_at_every_protocol_position(file_field, position):
    file = {"type": "input_file", file_field: "file-fixture"}
    if position == "content":
        items = [{"role": "user", "content": [file]}]
    elif position == "output":
        items = [{"type": "function_call_output", "call_id": "call-1", "output": [file]}]
    else:
        items = [file]
    assert_protocol_rejected(items, {"input": items})


@pytest.mark.parametrize(
    "item",
    [
        {"type": "item_reference", "id": "msg-fixture"},
        {"id": "msg-fixture"},
        {"type": "message", "id": "msg-fixture"},
        {"type": "message", "role": "user", "id": "msg-fixture", "content": "inline"},
        {"role": "unknown", "content": "inline"},
        {"role": "user"},
        {"type": "function_call", "id": "fc-fixture"},
        {
            "type": "function_call",
            "name": "read",
            "call_id": "call-1",
            "arguments": {"file_id": "file-fixture"},
        },
        {
            "type": "function_call_output",
            "call_id": "call-1",
            "output": {"file_id": "file-fixture"},
        },
        {"type": "function_call_output", "call_id": "call-1", "output": None},
    ],
)
def test_responses_requires_a_complete_whitelisted_inline_shape(item):
    items = [item]
    assert_protocol_rejected(items, {"input": items})


@pytest.mark.parametrize(
    "kind",
    [
        "item_reference",
        "message_reference",
        "reasoning",
        "web_search_call",
        "code_interpreter_call",
        "custom_future_type",
    ],
)
def test_responses_unknown_item_types_fail_closed(kind):
    items = [{"type": kind, "id": "msg-fixture", "role": "user", "content": "inline"}]
    assert_protocol_rejected(items, {"input": items})


@pytest.mark.parametrize(
    "kind", ["file", "input_file", "image_url", "input_image", "input_audio", "custom_future_type"]
)
@pytest.mark.parametrize("protocol", ["messages", "input"])
def test_chat_and_responses_unknown_content_part_types_fail_closed(kind, protocol):
    items = [
        {"role": "user", "content": [{"type": kind, "text": "inline", "file_id": "file-fixture"}]}
    ]
    assert_protocol_rejected(items, {protocol: items})


@pytest.mark.parametrize(
    "field", ["file_id", "file_url", "file_data", "vector_store_ids", "container_id", "annotations"]
)
def test_even_known_text_parts_cannot_carry_opaque_extra_fields(field):
    items = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "inline", field: "file-fixture"}],
        }
    ]
    assert_protocol_rejected(items, {"input": items})


@pytest.mark.parametrize(
    "field",
    [
        "file_id",
        "file_url",
        "file_data",
        "vector_store_ids",
        "container_id",
        "attachments",
        "id",
        "unknown_extension",
    ],
)
def test_chat_message_protocol_fields_are_an_allowlist(field):
    items = [{"role": "user", "content": "inline", field: "file-fixture"}]
    assert_protocol_rejected(items, {"messages": items})


@pytest.mark.parametrize(
    "field",
    [
        "prompt",
        "prompt_id",
        "previous_response_id",
        "conversation",
        "conversation_id",
        "vector_store_ids",
        "container_id",
        "unknown_input",
    ],
)
@pytest.mark.parametrize("value", [None, {"id": "reference-fixture"}])
def test_unmapped_top_level_fields_are_rejected_even_without_large_inline_text(field, value):
    items = [{"role": "user", "content": "inline"}]
    assert_protocol_rejected(items, {"input": items, field: value})


@pytest.mark.parametrize("role", ["system", "developer", "user", "assistant", "tool", "function"])
@pytest.mark.parametrize(
    "content",
    [
        None,
        "inline text",
        [{"type": "text", "text": "inline text"}],
        [{"type": "input_text", "text": "inline text"}],
        [{"type": "output_text", "text": "inline text"}],
        [{"type": "refusal", "refusal": "inline refusal"}],
    ],
)
def test_whitelisted_chat_roles_and_text_contents_remain_supported(role, content):
    items = [{"role": role, "content": content}]
    payload = {"messages": items}
    plan = core.build_context_plan(items, payload, limits=limits(), history_revision=0)
    assert core.measure_context(items, payload, plan).admitted


@pytest.mark.parametrize("explicit_type", [False, True])
@pytest.mark.parametrize("role", ["system", "developer", "user", "assistant", "tool", "function"])
def test_whitelisted_responses_inline_messages_are_supported(explicit_type, role):
    item = {"role": role, "content": [{"type": "input_text", "text": "inline text"}]}
    if explicit_type:
        item["type"] = "message"
    items = [item]
    payload = {"input": items, "instructions": "Use only inline text", "store": False}
    assert core.build_context_plan(items, payload, limits=limits(), history_revision=0)


@pytest.mark.parametrize("projection", ["literal", "canonical_chat"])
def test_responses_string_input_is_explicit_inline_text(projection):
    text = 'literal data {"id":"msg-fixture","file_id":"file-fixture"}'
    supplied = text if projection == "literal" else [{"role": "user", "content": text}]
    payload = {"input": text, "instructions": "Inline text only"}
    plan = core.build_context_plan(supplied, payload, limits=limits(), history_revision=0)
    measured = core.measure_context(supplied, payload, plan)
    assert (
        measured.admitted
        and measured.estimated_tokens >= core.FRAME_TOKENS + core.content_tokens(text)
    )


@pytest.mark.parametrize("kind", ["text", "input_text", "output_text", "refusal"])
def test_responses_function_outputs_accept_only_real_inline_text_parts(kind):
    key = "refusal" if kind == "refusal" else "text"
    items = [
        {
            "type": "function_call",
            "id": "fc-1",
            "name": "read",
            "arguments": '{"page":1}',
            "call_id": "call-1",
            "status": "completed",
        },
        {
            "type": "function_call_output",
            "call_id": "call-1",
            "output": [{"type": kind, key: "inline result"}],
        },
    ]
    assert core.build_context_plan(items, {"input": items}, limits=limits(), history_revision=0)


@pytest.mark.parametrize(
    "declaration",
    [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "Read inline text",
                "parameters": {"type": "object", "properties": {"file_id": {"type": "string"}}},
                "strict": True,
            },
        },
        {"type": "function", "name": "read", "parameters": {"type": "object"}},
        {"name": "read", "description": "legacy inline function"},
    ],
)
def test_inline_function_declarations_and_literal_schema_keys_are_supported(declaration):
    items = [{"role": "user", "content": "inline"}]
    assert core.build_context_plan(
        items, {"messages": items, "tools": [declaration]}, limits=limits(), history_revision=0
    )
    assert core.build_context_plan(
        items,
        {"messages": items, "functions": [{"name": "read", "parameters": {"type": "object"}}]},
        limits=limits(),
        history_revision=0,
    )


@pytest.mark.parametrize(
    "tool",
    [
        {"type": "file_search", "vector_store_ids": ["store-fixture"]},
        {"type": "code_interpreter", "container_id": "container-fixture"},
        {"type": "function", "function": {"name": "read", "file_id": "file-fixture"}},
        {"type": "future_builtin", "name": "read"},
    ],
)
def test_opaque_or_unmapped_tool_declarations_are_not_inline_functions(tool):
    items = [{"role": "user", "content": "inline"}]
    assert_protocol_rejected(items, {"messages": items, "tools": [tool]})


def test_duplicate_protocol_keys_cannot_hide_a_reference_from_the_validator():
    items = [{"role": "user", "content": "inline"}]
    body = b'{"input":[{"type":"item_reference","id":"msg-fixture"}],"input":[{"role":"user","content":"inline"}]}'
    with pytest.raises(ValueError, match="duplicate_context_field"):
        core.measure_context(items, body, admission_plan())


@pytest.mark.parametrize(
    "message",
    [
        {},
        {"content": "inline"},
        {"role": None, "content": "inline"},
        {"role": "custom_future_role", "content": "inline"},
        {"role": "user", "content": {"type": "text", "text": "inline"}},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "type": "function",
                    "id": "call-1",
                    "function": {"name": "read", "arguments": "{}"},
                    "file_id": "file-fixture",
                }
            ],
        },
    ],
)
def test_chat_roles_and_inline_shapes_are_mandatory(message):
    messages = [message]
    assert_protocol_rejected(messages, {"messages": messages})


@pytest.mark.parametrize("value", [42, {"file_id": "file-fixture"}, [{"text": "inline"}]])
def test_text_parts_require_actual_strings_not_nested_reference_shapes(value):
    messages = [{"role": "user", "content": [{"type": "text", "text": value}]}]
    assert_protocol_rejected(messages, {"messages": messages})


def test_long_responses_string_input_is_counted_before_admission():
    text = "中" * 10000
    measurement = assert_context_rejected(text, {"input": text})
    assert measurement.estimated_tokens == core.FRAME_TOKENS + core.content_tokens(text)
