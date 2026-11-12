import hashlib

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.operators.search import focus
from sage_vllm_daily.operators.search.source_scope import comparison_scope_hints
from sage_vllm_daily.retrieval.contracts import ScreenCitation, ShortlistDecision

TABLE = "| Step | Baseline | Changed |\n|---|---|---|\n| Decode | 2.0 ms | 1.0 ms |\n"


def test_scope_quotes_include_outside_citation_markers_and_stop_at_new_heading():
    old = "<summary>Historical performance evidence from the pre-rebase implementation</summary>"
    end = "These are historical microbenchmarks, not fresh-head throughput."
    body = f"{old}\n\n{TABLE}\n{end}\n\n</details>\n\n## Current tests\n\n{TABLE}"
    begin = body.index(TABLE)
    (hints,) = comparison_scope_hints(body, TABLE, begin)
    assert [row["quote"] for row in hints["author_limits"]] == [old, end]
    assert all(body[row["start"] : row["end"]] == row["quote"] for row in hints["author_limits"])
    assert not comparison_scope_hints(body, TABLE, body.rindex(TABLE))
    assert not comparison_scope_hints(body, TABLE, begin + 1)


def test_scope_keeps_earlier_local_result_separate_from_later_other_branch():
    current = "Startup improved from 30.0 s to 25.0 s on MI355X."
    body = f"## Validation\n\n{current}\n\nEnd-to-end setup (not run from this branch).\n\n{TABLE}"
    assert not comparison_scope_hints(body, current, body.index(current))
    (hints,) = comparison_scope_hints(body, TABLE, body.index(TABLE))
    assert hints["author_limits"][0]["kind"] == "earlier_revision"


def test_fixture_row_and_hypothetical_weights_do_not_taint_other_comparisons():
    cases = TABLE.replace("Decode", "Decode (dummy weights)")
    body = f"## Test\n\n{cases}\nDerived state from random weights would be meaningless.\n\n{TABLE}"
    (hints,) = comparison_scope_hints(body, cases, body.index(cases))
    assert len(hints["author_limits"]) == 1 and hints["author_limits"][0]["table_row"]
    assert not comparison_scope_hints(body, TABLE, body.index(TABLE))


def test_separate_run_setup_resets_fixture_and_older_scope():
    first = "**Model forward** (measured before the last commit with dummy weights)."
    standalone = "`kernel.lookup` alone, one GPU with a controlled table and cold cache:"
    body = f"{first}\n\n{TABLE}\n{standalone}\n\n{TABLE}"
    (hints,) = comparison_scope_hints(body, TABLE, body.index(TABLE))
    assert {x["kind"] for x in hints["author_limits"]} == {"earlier_revision", "fixture_weights"}
    assert not comparison_scope_hints(body, TABLE, body.rindex(TABLE))


def test_focus_scope_is_opt_in_and_keeps_citations_and_cache_distinct(tmp_path, monkeypatch):
    body = "Validation used dummy weights on the same B200.\n\n" + TABLE
    record = "github:pull:vllm-project/vllm:42"
    citation = ScreenCitation(
        segment_id="s1",
        quote=TABLE,
        start=body.index(TABLE),
        end=len(body),
        sha256=hashlib.sha256(TABLE.encode()).hexdigest(),
        response_id="response",
        source_field="/body",
    )
    decision = ShortlistDecision(
        status="selected", reason="需要细读", citations=[citation], input_sha256="0" * 64
    )
    observed = []

    def ask(config, payload, correction, calls):
        observed.append(payload)
        return focus.FocusReply.model_validate(
            {
                "focus": [
                    {
                        "id": "p1",
                        "category": "resource",
                        "reason": "原文说明当前改动的独立机制",
                        "evidence": ["e1"],
                    }
                ],
                "reserve": [],
            }
        )

    monkeypatch.setattr(focus, "_ask", ask)
    for enabled in (False, True, True):
        result, _ = focus.focus_shortlist(
            [{"record_id": record, "title": "Mechanism and test"}],
            {record: decision},
            ModelConfig("https://example.com", "test"),
            tmp_path,
            read_source=lambda *_: body,
            source_scope_hints=enabled,
        )
        assert result[record].status == "selected" and result[record].citations == [citation]
    assert len(observed) == 2
    default, candidate = observed
    assert "evidence_scope_policy" not in default
    assert default["candidates"][0]["source_excerpts"] == [{"id": "e1", "text": TABLE}]
    (excerpt,) = candidate["candidates"][0]["source_excerpts"]
    assert excerpt["source_role"] == "author_statement"
    assert excerpt["comparison_scope"][0]["author_limits"][0]["kind"] == "fixture_weights"
