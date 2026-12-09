"""Cross-date journal, byte-unit and preview-budget regressions, fully offline."""

import copy
import json
from pathlib import Path

import pytest
import test_reader_publication as publication_fixtures
import test_resolve_paper_screen_once as resolver
from test_coverage_arxiv_announcements import gate
from test_coverage_upstream_resolution import resolved_fixture, scheduler_bundle
from test_daily_hybrid_routing import FakeClient
from test_daily_report import fixture
from test_paper_publication_projection import sealed_selection
from test_production_daily_report import DAY
from test_reader_publication import FIELDS_VALUE, SOURCES, native_review, old_card
from test_upstream_resolution_stage import generator, reply_for

from sage_vllm_daily.agents.harness import Trace
from sage_vllm_daily.contracts import paper_screening as contract
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.generation import ReplayGenerator
from sage_vllm_daily.daily_report.model_routing import HybridModelGenerator
from sage_vllm_daily.daily_report.publication import decide_publication, receipt_from_native
from sage_vllm_daily.daily_report.reader import reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _display_numbers_anchored,
    _display_quantity_text,
    _unanchored_fact_numbers,
    bind_reader_evidence,
    reader_evidence_number_gaps,
    review_passages,
)
from sage_vllm_daily.operators.search import paper_high_value as operator
from sage_vllm_daily.orchestration.daily_report import run_daily_report

card = publication_fixtures.card
pipeline = publication_fixtures.pipeline


@pytest.mark.parametrize("amount", [43, 46, 64])
@pytest.mark.parametrize("unit", [" B", "B/token", "B per token", " bytes"])
def test_bytes_bind_literal_chinese_in_plan_and_display(amount, unit):
    fact, source = f"每项占用{amount}字节。", f"The header uses {amount}{unit}"
    assert not _unanchored_fact_numbers(fact, source)
    assert not _unanchored_fact_numbers(source, fact)
    assert _display_numbers_anchored(fact, source)
    sources = {"paper": source}
    _, catalog = review_passages(sources)
    bind_reader_evidence(
        {"result": {"scope": "behavior", "fact": fact, "citations": ["p1"]}, "boundary": None},
        sources,
        catalog=catalog,
    )


@pytest.mark.parametrize(
    ("fact", "source"),
    [
        ("43 B", "44 B"),
        ("43 B", "43 KB"),
        ("43 字节", "43 KB"),
        ("43 KB", "43 B"),
        ("430亿", "43 B"),
        ("7B parameters", "7 字节"),
        ("7 字节", "7B parameters"),
    ],
)
def test_bytes_cannot_bind_wrong_values_scales_or_billions(fact, source):
    assert _unanchored_fact_numbers(fact, source)
    assert not _display_numbers_anchored(fact, source)
    _, catalog = review_passages({"paper": source})
    with pytest.raises(ReaderReviewProtocol, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(
            {"result": {"scope": "behavior", "fact": fact, "citations": ["p1"]}, "boundary": None},
            {"paper": source},
            catalog=catalog,
        )


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("7B", 7_000_000_000),
        ("7B.", 7_000_000_000),
        ("70B", 70_000_000_000),
        ("1.5B tokens", 1_500_000_000),
        ("5B parameters", 5_000_000_000),
        ("$43B", 43_000_000_000),
        ("$43 B", 43_000_000_000),
        ("5 B parameters", 5_000_000_000),
    ],
)
def test_explicit_billions_retain_their_scale(source, count):
    assert str(count) in _display_quantity_text(source)
    assert not _unanchored_fact_numbers(str(count), source)


def test_byte_scale_gap_hints_correct_source_without_changing_citations():
    sources = {"wrong": "A header uses 43 KB", "right": "The header uses 43 B"}
    _, catalog = review_passages(sources)
    reply = {
        "result": {"scope": "behavior", "fact": "头部占用43字节。", "citations": ["p1"]},
        "boundary": None,
    }
    assert reader_evidence_number_gaps(reply, sources, catalog=catalog) == [
        {
            "kind": "result",
            "missing_numbers": ["bytes:43"],
            "citations": ["p1"],
            "candidate_citations": ["p2"],
            "candidate_number_matches": {"p2": ["bytes:43"]},
        }
    ]
    assert reply["result"]["citations"] == ["p1"]
    with pytest.raises(ReaderReviewProtocol, match="reader_evidence_unanchored_number"):
        bind_reader_evidence(reply, sources, catalog=catalog)


@pytest.mark.parametrize(
    "signal", ["complete", "pending_cards", "pending_papers", "provisional_locations"]
)
def test_export_reserves_deep_summary_budget_for_complete_draft(tmp_path, signal):
    batch, replies = fixture()
    if signal.startswith("pending_"):
        pending = next(
            card
            for card in adapt_cards(batch)
            if (card.source_type == "paper") == (signal == "pending_papers")
        ).model_copy(deep=True)
        pending.card_id = pending.work_id = "pending-offline"
        pending.needs_review = True
        batch.pending_in_body = False
        batch.pending_cards.append(pending)
    elif signal == "provisional_locations":
        batch.cards[1]["report_content"]["location_basis"] = "title_hint"
        batch.cards[1]["display_needs_review"] = True
    flash, deep = FakeClient(), FakeClient(deep=True)
    flash.trace, deep.trace = Trace(), Trace()

    class Exporter(HybridModelGenerator):
        def group(self, chapter, cards):
            return ReplayGenerator(replies).group(chapter, cards)

        def summarize(self, entries):
            self._generate(
                "summary_day", {"entries": entries}, "daily-summary:bound", require_json=True
            )
            return replies["summary"]

    model = Exporter(flash, deep, state_dir=tmp_path / "budget")
    source = tmp_path / "input.json"
    source.write_text(batch.model_dump_json(), encoding="utf-8")
    result = run_daily_report(source, tmp_path / "export", model, synthetic=True)
    state = json.loads((tmp_path / "budget/state.json").read_bytes())
    expected = int(signal == "complete")
    assert len(deep.calls) == state["deep_calls"] == state["summary_calls"] == expected
    assert len(flash.calls) == 1 - expected
    assert json.loads((result / "manifest.json").read_bytes())["status"] != "failed"
    if signal != "complete":
        complete, _ = fixture()
        complete_source = tmp_path / "complete.json"
        complete_source.write_text(complete.model_dump_json(), encoding="utf-8")
        run_daily_report(complete_source, tmp_path / "complete-export", model, synthetic=True)
        state = json.loads((tmp_path / "budget/state.json").read_bytes())
        assert len(deep.calls) == state["deep_calls"] == state["summary_calls"] == 1
        assert len(flash.calls) == 1
        assert model.routes[-1]["reason"] == "global_summary"


@pytest.mark.parametrize("day", ["2026-12-03", "2026-12-04", "2026-12-07"])
def test_contextless_v1_journal_preserved_and_bound_for_v2_screen(tmp_path, monkeypatch, day):
    original = resolver.original(tmp_path, monkeypatch, day=day)
    audit, inputs = resolver.validate(original)
    cards, archive = inputs["parent_cards_ref"]["path"], inputs["collection"]["path"]
    # Reproduce the v1 journal shape using a real, offline-bound model reply.
    # Keep the old fingerprint namespace; new policy must judge afresh.
    row = audit["decisions"][0]
    cid = row["card_id"]
    legacy_fp = contract.candidate_fingerprint(
        cid,
        inputs["candidates"][cid],
        inputs["history_sha256"],
        inputs["model_fingerprint"],
        policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256,
    )
    state = tmp_path / "v1-state"
    directory = state / "paper-screening" / day / legacy_fp
    directory.mkdir(parents=True)
    original_path = Path(row["attempt_journal_refs"][0]["path"])
    old_path = directory / original_path.name
    journal = json.loads(original_path.read_bytes())
    journal["fingerprint"] = legacy_fp
    del journal["reply_context"]
    before = contract.canonical(journal)
    old_path.write_bytes(before)
    # No final: unfinished/obsolete v1 journals must never become v2 cache hits.
    path = operator._screen(
        cards,
        day=day,
        collection_path=archive,
        reader_checkpoint=None,
        state_dir=state,
        output_dir=tmp_path / "v2-run",
        config=resolver.CONFIG,
    )
    new, _ = resolver.validate(path)
    fresh = new["decisions"][0]
    assert fresh["input_fingerprint"] != legacy_fp and not fresh["cache_hit"]
    assert old_path.read_bytes() == before
    assert fresh["usage"]["prior"] == row["usage"]["cumulative"]
    assert fresh["billing"]["prior"] == row["billing"]["cumulative"]
    assert fresh["superseded_usage_refs"][0]["path"] == str(old_path)


@pytest.mark.parametrize("day", ["2026-12-03", "2026-12-04", "2026-12-07"])
def test_different_candidate_journal_replays_its_own_context(tmp_path, monkeypatch, day):
    original = resolver.original(tmp_path, monkeypatch, day=day)
    audit, inputs = resolver.validate(original)
    ref = audit["decisions"][0]["attempt_journal_refs"][0]
    before = Path(ref["path"]).read_bytes()
    rows = contract.load_items(inputs["parent_cards_ref"]["path"])
    rows[0]["evidence_items"][1]["text"] = resolver.TEXT.replace("100 ms", "101 ms")
    resolver.model(monkeypatch, "keep")
    path = operator._screen(
        rows,
        day=day,
        collection_path=inputs["collection"]["path"],
        reader_checkpoint=None,
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "changed-v2",
        config=resolver.CONFIG,
    )
    fresh, _ = resolver.validate(path)
    row = fresh["decisions"][0]
    assert row["input_fingerprint"] != audit["decisions"][0]["input_fingerprint"]
    assert row["superseded_usage_refs"] == [ref]
    assert Path(ref["path"]).read_bytes() == before
    assert row["usage"]["prior"] == audit["usage"]["cumulative"]


def test_same_fingerprint_context_tampering_stays_fatal(tmp_path, monkeypatch):
    _, _, _, _, _, path = sealed_selection(tmp_path, monkeypatch)
    audit = json.loads(path.read_bytes())
    inputs = json.loads(Path(audit["inputs_ref"]["path"]).read_bytes())
    row = audit["decisions"][0]
    ref = copy.deepcopy(row["attempt_journal_refs"][0])
    journal = json.loads(Path(ref["path"]).read_bytes())
    journal["reply_context"]["omitted_source_ids"] = ["forged"]
    Path(ref["path"]).write_bytes(contract.canonical(journal))
    ref["sha256"] = contract.sha(Path(ref["path"]).read_bytes())
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_context$"):
        contract._validate_journal(
            ref, row["input_fingerprint"], None, candidate=inputs["candidates"][row["card_id"]]
        )


@pytest.mark.parametrize(
    "candidate_supplied", [True, False], ids=["same-fingerprint", "superseded"]
)
@pytest.mark.parametrize(
    ("key", "remove_key", "invalid_value"),
    [
        ("substantive_sources", True, None),
        ("omitted_source_ids", True, None),
        ("unknown_context_key", False, None),
        ("sources", False, None),
        ("source_order", False, None),
        ("source_kinds", False, None),
        ("substantive_sources", False, None),
        ("substantive_sources", False, 0),
        ("substantive_sources", False, 1),
        ("substantive_sources", False, []),
        ("omitted_source_ids", False, None),
    ],
)
def test_journal_reply_context_rejects_invalid_shape(
    tmp_path, monkeypatch, candidate_supplied, key, remove_key, invalid_value
):
    audit, inputs = resolver.validate(resolver.original(tmp_path, monkeypatch))
    row = audit["decisions"][0]
    ref = copy.deepcopy(row["attempt_journal_refs"][0])
    journal = json.loads(Path(ref["path"]).read_bytes())
    if remove_key:
        del journal["reply_context"][key]
    else:
        journal["reply_context"][key] = invalid_value
    raw = contract.canonical(journal)
    Path(ref["path"]).write_bytes(raw)
    ref["sha256"] = contract.sha(raw)
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_context$"):
        contract._validate_journal(
            ref,
            row["input_fingerprint"] if candidate_supplied else None,
            None,
            candidate=inputs["candidates"][row["card_id"]] if candidate_supplied else None,
        )


@pytest.mark.parametrize("bound_history", [False, True])
@pytest.mark.parametrize(
    "missing_key",
    ["sources", "source_order", "source_kinds", "substantive_sources", "omitted_source_ids"],
)
def test_contextless_journal_rejects_incomplete_candidate(
    tmp_path, monkeypatch, bound_history, missing_key
):
    audit, inputs = resolver.validate(resolver.original(tmp_path, monkeypatch))
    row = audit["decisions"][0]
    ref = copy.deepcopy(row["attempt_journal_refs"][0])
    journal = json.loads(Path(ref["path"]).read_bytes())
    del journal["reply_context"]
    raw = contract.canonical(journal)
    Path(ref["path"]).write_bytes(raw)
    ref["sha256"] = contract.sha(raw)
    candidate = inputs["candidates"][row["card_id"]]
    del candidate[missing_key]
    if bound_history:
        historical_path = tmp_path / "incomplete-historical-inputs.json"
        historical_raw = contract.canonical(inputs)
        historical_path.write_bytes(historical_raw)
        ref["candidate_inputs_ref"] = {
            "path": str(historical_path),
            "sha256": contract.sha(historical_raw),
        }
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_context$"):
        contract._validate_journal(ref, None, None, candidate=None if bound_history else candidate)


def _rewrite_journal(ref, journal):
    raw = contract.canonical(journal)
    Path(ref["path"]).write_bytes(raw)
    ref["sha256"] = contract.sha(raw)


def _historical_exclude_journal(
    tmp_path, *, cid="arxiv:2612.05654@v1", policy=None, reply_hash=True
):
    policy = contract.LEGACY_KEEP_POLICY_SHA256 if policy is None else policy
    candidate = {
        "title": "Synthetic historical paper",
        "version": "v1",
        "sources": {"abstract": resolver.TEXT, "section": "The method reuses existing kernels."},
        "source_kinds": {"abstract": "abstract", "section": "section"},
        "source_order": ["abstract", "section"],
        "omitted_source_ids": [],
        "substantive_sources": True,
    }
    candidate["source_sha256"] = contract.source_digest(
        candidate["sources"], candidate["source_order"]
    )
    inputs = {
        "candidates": {cid: candidate},
        "history_sha256": contract.digest({}),
        "model_fingerprint": contract.digest("synthetic-offline-model"),
    }
    fingerprint = contract.candidate_fingerprint(
        cid, candidate, inputs["history_sha256"], inputs["model_fingerprint"], policy_sha256=policy
    )
    raw = contract.canonical(inputs)
    inputs_path = tmp_path / "historical-inputs.json"
    inputs_path.write_bytes(raw)
    reply = json.dumps(
        {
            "status": "exclude",
            "impact": "local",
            "support": "partial",
            "novelty": "unclear",
            "reason": "仅套用既有方法，缺少独立执行机制。",
            "mechanism": "复用已有内核。",
            "boundary": "仅依据当前固定版本材料。",
            "citations": [{"source_ref": "s1", "quote": resolver.TEXT}],
        },
        ensure_ascii=False,
    )
    calls = []
    for attempt in (1, 2):
        trace = [
            {
                "args": {},
                "billing_source": "synthetic-offline",
                "card_id": cid,
                "completion_tokens": 10 * attempt,
                "kind": "llm",
                "model": "synthetic-offline-model",
                "prompt_tokens": 20 * attempt,
                "reasoning_effort": "high",
                "reasoning_tokens": 0,
                "request_hash": contract.digest([cid, attempt]),
                "role": "paper-screen",
                "round": attempt,
                "status": "ok",
                "step": "paper-screen",
                "tokens": 30 * attempt,
                "tool": None,
                "usage_estimated": False,
                "elapsed_seconds": 0.25 * attempt,
                "go_allowance_usd": 0.001 * attempt,
            }
        ]
        if reply_hash:
            trace[0]["reply_sha256"] = contract.sha(reply.encode())
        calls.append(
            {
                "attempt": attempt,
                "reply": reply,
                "error_code": "paper_selection_exclude_uncertain",
                "trace": trace,
                "usage": {"tokens": 30 * attempt, "requests": 1, "seconds": 0.25 * attempt},
                "billing": contract.billing_from_trace(trace),
            }
        )
    journal = {
        "fingerprint": fingerprint,
        "decision": contract.pending_decision(cid),
        "calls": calls,
        "usage": contract._usage_sum([call["usage"] for call in calls]),
        "billing": contract.billing_sum([call["billing"] for call in calls]),
    }
    directory = tmp_path / fingerprint
    directory.mkdir()
    ref = {
        "path": str(directory / "attempt-0001.json"),
        "candidate_inputs_ref": {"path": str(inputs_path), "sha256": contract.sha(raw)},
        "candidate_policy_sha256": policy,
    }
    _rewrite_journal(ref, journal)
    return inputs, candidate, ref, journal


@pytest.mark.parametrize("mode", ["reply-context", "candidate", "historical-inputs"])
@pytest.mark.parametrize(
    "field",
    ["sources", "source_kinds", "source_order", "omitted_source_ids", "substantive_sources"],
)
@pytest.mark.parametrize("leaf", [None, 7, [], {}], ids=["null", "int", "list", "dict"])
def test_journal_context_rejects_nested_leaf_types(tmp_path, mode, field, leaf):
    inputs, candidate, ref, journal = _historical_exclude_journal(tmp_path)
    invalid = {"abstract": leaf} if field in {"sources", "source_kinds"} else [leaf]
    if field == "substantive_sources":
        invalid = leaf
    if mode == "reply-context":
        journal["reply_context"] = {
            key: candidate[key]
            for key in (
                "sources",
                "source_kinds",
                "source_order",
                "omitted_source_ids",
                "substantive_sources",
            )
        }
        journal["reply_context"][field] = invalid
        ref.pop("candidate_inputs_ref")
        supplied = None
    else:
        candidate[field] = invalid
        supplied = candidate if mode == "candidate" else None
        if mode == "candidate":
            ref.pop("candidate_inputs_ref")
        else:
            raw = contract.canonical(inputs)
            Path(ref["candidate_inputs_ref"]["path"]).write_bytes(raw)
            ref["candidate_inputs_ref"]["sha256"] = contract.sha(raw)
    _rewrite_journal(ref, journal)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    candidate_before = copy.deepcopy(candidate)
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_context$"):
        contract._validate_journal(ref, None, None, candidate=supplied)
    assert candidate == candidate_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("field", ["sources", "source_kinds"])
@pytest.mark.parametrize("key", [None, 7, False])
def test_contextless_candidate_rejects_nonstring_source_keys(tmp_path, field, key):
    _, candidate, ref, journal = _historical_exclude_journal(tmp_path)
    # JSON object keys are always strings; non-string keys can only arrive in Python candidates.
    ref.pop("candidate_inputs_ref")
    candidate[field] = {key: "otherwise valid text"}
    before = copy.deepcopy(candidate)
    raw = Path(ref["path"]).read_bytes()
    with pytest.raises(ValueError, match="^paper_selection_journal_reply_context$"):
        contract._validate_journal(ref, journal["fingerprint"], None, candidate=candidate)
    assert candidate == before and Path(ref["path"]).read_bytes() == raw


@pytest.mark.parametrize("mode", ["reply-context", "candidate", "historical-inputs"])
def test_journal_context_allows_empty_sources(tmp_path, mode):
    inputs, candidate, ref, journal = _historical_exclude_journal(tmp_path)
    context = {
        "sources": {},
        "source_kinds": {},
        "source_order": [],
        "omitted_source_ids": [],
        "substantive_sources": False,
    }
    candidate.update(context)
    journal.update(
        decision=contract.pending_decision(journal["decision"]["card_id"], no_material=True),
        calls=[],
        usage=contract._usage_sum([]),
        billing=contract.billing_sum([]),
    )
    journal["fingerprint"] = contract.candidate_fingerprint(
        journal["decision"]["card_id"],
        candidate,
        inputs["history_sha256"],
        inputs["model_fingerprint"],
        policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256,
    )
    if mode == "historical-inputs":
        raw = contract.canonical(inputs)
        Path(ref["candidate_inputs_ref"]["path"]).write_bytes(raw)
        ref["candidate_inputs_ref"]["sha256"] = contract.sha(raw)
    else:
        ref.pop("candidate_inputs_ref")
        if mode == "reply-context":
            journal["reply_context"] = context
    _rewrite_journal(ref, journal)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    candidate_before = copy.deepcopy(candidate)
    assert (
        contract._validate_journal(
            ref, None, None, candidate=candidate if mode == "candidate" else None
        )
        == journal
    )
    assert candidate == candidate_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("cid", ["arxiv:2612.05654@v1", "arxiv:2612.05830@v1"])
@pytest.mark.parametrize("mode", ["candidate", "superseded"])
@pytest.mark.parametrize("reply_hash", [True, False], ids=["hashed", "0c15"])
def test_legacy_exclude_uncertain_replays_pending_with_full_ledger(
    tmp_path, monkeypatch, cid, mode, reply_hash
):
    inputs, candidate, ref, journal = _historical_exclude_journal(
        tmp_path, cid=cid, reply_hash=reply_hash
    )
    assert "reply_context" not in journal
    assert all(bool(call["trace"]) for call in journal["calls"])
    assert all(("reply_sha256" in call["trace"][0]) == reply_hash for call in journal["calls"])
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    candidate_before = copy.deepcopy(candidate)
    # Direct candidates still need the sealed inputs to prove the policy fingerprint.
    replay = contract._validate_journal(
        ref,
        journal["fingerprint"] if mode == "candidate" else None,
        None,
        candidate=candidate if mode == "candidate" else None,
    )
    assert replay == journal and replay["decision"]["status"] == "pending"
    assert replay["usage"] == {"tokens": 90, "requests": 2, "seconds": 0.75}
    assert replay["billing"]["reported_go_allowance_usd"] == 0.003
    assert replay["billing"]["reported_request_count"] == 2
    for call in journal["calls"]:
        assert contract.decision_from_reply(call["reply"], cid, candidate)["status"] == "exclude"
        with pytest.raises(ValueError, match="^paper_selection_exclude_uncertain$"):
            contract.decision_from_reply(
                call["reply"], cid, candidate, policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256
            )
    if mode == "superseded":
        calls = resolver.model(monkeypatch, "keep")
        fingerprint, directory, policy = operator._cache_location(
            tmp_path, cid, candidate, inputs["history_sha256"], inputs["model_fingerprint"]
        )
        assert fingerprint != journal["fingerprint"] and policy == contract.POLICY_SHA256
        fresh = operator.screen_one_candidate(
            cid,
            candidate,
            fingerprint=fingerprint,
            directory=directory,
            config=resolver.CONFIG,
            history={},
            superseded_refs=[ref],
            decision_policy=policy,
        )
        assert len(calls) == 1 and not fresh["cache_hit"] and fresh["status"] == "keep"
        assert fresh["superseded_usage_refs"] == [ref] and not fresh["cache_lineage"]
        assert fresh["usage"]["prior"] == journal["usage"]
        assert fresh["billing"]["prior"] == journal["billing"]
        assert fresh["usage"]["cumulative"] == contract._usage_sum(
            [journal["usage"], fresh["usage"]["attempt"]]
        )
        assert fresh["billing"]["cumulative"] == contract.billing_sum(
            [journal["billing"], fresh["billing"]["attempt"]]
        )
    assert candidate == candidate_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("cid", ["arxiv:2612.05702@v1", "arxiv:2612.05168@v1"])
@pytest.mark.parametrize("mode", ["candidate", "superseded"])
def test_legacy_hashless_exclusion_then_success_replays_full_ledger(tmp_path, cid, mode):
    _, candidate, ref, journal = _historical_exclude_journal(tmp_path, cid=cid, reply_hash=False)
    last = journal["calls"][-1]
    answer = json.loads(last["reply"])
    answer["novelty"] = "independent"
    last["reply"] = json.dumps(answer, ensure_ascii=False)
    last["error_code"] = None
    journal["decision"] = contract.decision_from_reply(
        last["reply"], cid, candidate, policy_sha256=contract.LEGACY_KEEP_POLICY_SHA256
    )
    _rewrite_journal(ref, journal)
    assert "reply_context" not in journal
    assert all(
        call["trace"] and "reply_sha256" not in call["trace"][0] for call in journal["calls"]
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    candidate_before = copy.deepcopy(candidate)
    replay = contract._validate_journal(
        ref,
        journal["fingerprint"] if mode == "candidate" else None,
        None,
        candidate=candidate if mode == "candidate" else None,
    )
    assert replay == journal and replay["decision"]["status"] == "exclude"
    assert replay["usage"] == {"tokens": 90, "requests": 2, "seconds": 0.75}
    assert replay["billing"]["reported_go_allowance_usd"] == 0.003
    assert replay["billing"]["reported_request_count"] == 2
    assert candidate == candidate_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("empty-trace", "journal_reply_trace"),
        ("non-llm-trace", "journal_reply_trace"),
        ("trace-tokens", "call_usage"),
        ("trace-billing", "call_billing"),
        ("negative-tokens", "usage_values"),
        ("empty-reply", "journal_reply_trace"),
        ("blank-reply", "journal_reply_trace"),
        ("nonstring-reply", "journal_reply_trace"),
    ],
)
def test_legacy_hashless_exclusion_requires_reply_and_valid_trace(tmp_path, change, expected):
    _, _, ref, journal = _historical_exclude_journal(tmp_path, reply_hash=False)
    call = journal["calls"][0]
    if change in {"empty-trace", "non-llm-trace"}:
        if change == "empty-trace":
            call["trace"] = []
        else:
            call["trace"][0]["kind"] = "tool"
        call["usage"] = {
            "tokens": sum(record.get("tokens", 0) for record in call["trace"]),
            "requests": 0,
            "seconds": sum(record.get("elapsed_seconds", 0) for record in call["trace"]),
        }
        call["billing"] = contract.billing_from_trace(call["trace"])
        journal["usage"] = contract._usage_sum([row["usage"] for row in journal["calls"]])
        journal["billing"] = contract.billing_sum([row["billing"] for row in journal["calls"]])
    elif change == "trace-tokens":
        call["trace"][0]["tokens"] += 1
    elif change == "trace-billing":
        call["trace"][0]["go_allowance_usd"] += 0.01
    elif change == "negative-tokens":
        call["trace"][0]["tokens"] = -1
    else:
        call["reply"] = {"empty-reply": "", "blank-reply": " ", "nonstring-reply": None}[change]
    _rewrite_journal(ref, journal)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    with pytest.raises(ValueError, match=f"^paper_selection_{expected}$"):
        contract._validate_journal(ref, None, None)
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize(
    ("impact", "novelty", "support", "current_error", "legacy_error"),
    [
        ("local", "unclear", "partial", None, "exclude_uncertain"),
        ("unclear", "repeated", "partial", None, "exclude_uncertain"),
        ("unclear", "unclear", "partial", "exclude_axes", "exclude_uncertain"),
        ("material", "independent", "partial", "exclude_axes", None),
        ("local", "independent", "partial", None, None),
        ("material", "repeated", "partial", None, None),
        ("local", "independent", "insufficient", None, "decision_axes"),
    ],
)
def test_reply_validation_preserves_current_and_exact_legacy_rules(
    tmp_path, impact, novelty, support, current_error, legacy_error
):
    _, candidate, _, journal = _historical_exclude_journal(tmp_path)
    cid = journal["decision"]["card_id"]
    reply = json.loads(journal["calls"][0]["reply"])
    reply.update(impact=impact, novelty=novelty, support=support)
    reply["citations"] = [{"source_ref": "s2", "quote": candidate["sources"]["section"]}]
    raw = json.dumps(reply)
    for kwargs, error in (
        ({}, current_error),
        ({"policy_sha256": contract.POLICY_SHA256}, current_error),
        ({"policy_sha256": contract.LEGACY_KEEP_POLICY_SHA256}, legacy_error),
    ):
        if error:
            with pytest.raises(ValueError, match=f"^paper_selection_{error}$"):
                contract.decision_from_reply(raw, cid, candidate, **kwargs)
        else:
            assert (
                contract.decision_from_reply(raw, cid, candidate, **kwargs)["status"] == "exclude"
            )


@pytest.mark.parametrize("supplied", [False, True], ids=["bound-inputs", "candidate"])
@pytest.mark.parametrize("reply_hash", [True, False], ids=["hashed", "0c15"])
@pytest.mark.parametrize(
    "change",
    [
        "current-policy",
        "legacy-valid-reply",
        "legacy-invalid-axis",
        "forged-quote",
        "forged-source",
        "malformed-json",
        "duplicate-key",
        "reply-without-rehash",
        "trace-hash",
        "multiple-reply-hashes",
        "context-missing-reply-hash",
        "journal-hash",
        "historical-input-hash",
        "source-order",
        "wrong-policy",
        "unknown-policy",
        "unbound-policy",
        "wrong-error",
        "missing-error",
        "wrong-identity",
        "zero-request-exclude",
    ],
)
def test_legacy_exclude_uncertain_rejects_forged_replay(tmp_path, supplied, reply_hash, change):
    policy = contract.POLICY_SHA256 if change == "current-policy" else None
    inputs, candidate, ref, journal = _historical_exclude_journal(
        tmp_path, policy=policy, reply_hash=reply_hash
    )
    expected = "journal_reply_invalid|journal_reply_decision"
    if change in {"current-policy", "unbound-policy"} and not reply_hash:
        expected = "journal_reply_trace"
    if change in {"legacy-valid-reply", "legacy-invalid-axis", "forged-quote", "forged-source"}:
        for call in journal["calls"]:
            reply = json.loads(call["reply"])
            if change.startswith("legacy-"):
                reply["novelty"] = (
                    "independent" if change == "legacy-valid-reply" else "incremental"
                )
            elif change == "forged-quote":
                reply["citations"][0]["quote"] = "This quote is not present in any bound source."
            else:
                reply["citations"][0]["source_ref"] = "s9"
            call["reply"] = json.dumps(reply)
    elif change in {
        "malformed-json",
        "duplicate-key",
        "reply-without-rehash",
        "trace-hash",
        "multiple-reply-hashes",
        "context-missing-reply-hash",
    }:
        call = journal["calls"][0]
        if change == "malformed-json":
            call["reply"] = "{invalid"
        elif change == "duplicate-key":
            call["reply"] = '{"status":"keep",' + call["reply"][1:]
        elif change == "reply-without-rehash":
            call["trace"][0]["reply_sha256"] = contract.sha(call["reply"].encode())
            call["reply"] += " "
        elif change == "trace-hash":
            call["trace"][0]["reply_sha256"] = "0" * 64
        elif change == "multiple-reply-hashes":
            call["trace"][0]["reply_sha256"] = contract.sha(call["reply"].encode())
            call["trace"].append({"reply_sha256": call["trace"][0]["reply_sha256"]})
        else:
            call["trace"][0].pop("reply_sha256", None)
            journal["reply_context"] = {
                key: candidate[key]
                for key in (
                    "sources",
                    "source_kinds",
                    "source_order",
                    "omitted_source_ids",
                    "substantive_sources",
                )
            }
        if change not in {"malformed-json", "duplicate-key"}:
            expected = "journal_reply_trace"
    elif change == "historical-input-hash":
        path = Path(ref["candidate_inputs_ref"]["path"])
        path.write_bytes(path.read_bytes() + b" ")
        expected = "reference_changed"
    elif change == "source-order":
        candidate["source_order"].reverse()
        raw = contract.canonical(inputs)
        Path(ref["candidate_inputs_ref"]["path"]).write_bytes(raw)
        ref["candidate_inputs_ref"]["sha256"] = contract.sha(raw)
        expected = "journal_candidate_fingerprint"
    elif change in {"wrong-policy", "unknown-policy"}:
        ref["candidate_policy_sha256"] = (
            contract.POLICY_SHA256 if change == "wrong-policy" else "0" * 64
        )
        expected = (
            "journal_candidate_fingerprint" if change == "wrong-policy" else "decision_policy"
        )
    elif change == "unbound-policy":
        ref.pop("candidate_inputs_ref")
        journal["reply_context"] = {
            key: candidate[key]
            for key in (
                "sources",
                "source_kinds",
                "source_order",
                "omitted_source_ids",
                "substantive_sources",
            )
        }
    elif change in {"wrong-error", "missing-error"}:
        for call in journal["calls"]:
            call["error_code"] = (
                "paper_selection_citation_literal" if change == "wrong-error" else None
            )
    elif change == "wrong-identity":
        cid = journal["decision"]["card_id"]
        other = "arxiv:2612.00001@v1"
        journal["decision"]["card_id"] = other
        inputs["candidates"][other] = inputs["candidates"].pop(cid)
        raw = contract.canonical(inputs)
        Path(ref["candidate_inputs_ref"]["path"]).write_bytes(raw)
        ref["candidate_inputs_ref"]["sha256"] = contract.sha(raw)
        expected = "journal_candidate_fingerprint"
    elif change == "zero-request-exclude":
        answer = json.loads(journal["calls"][0]["reply"])
        answer["novelty"] = "independent"
        journal.update(
            decision=contract.decision_from_reply(
                json.dumps(answer), journal["decision"]["card_id"], candidate
            ),
            calls=[],
            usage=contract._usage_sum([]),
            billing=contract.billing_sum([]),
        )
        expected = "journal_reply_decision"
    if change not in {
        "reply-without-rehash",
        "trace-hash",
        "multiple-reply-hashes",
        "context-missing-reply-hash",
    }:
        for call in journal["calls"]:
            if "reply_sha256" in call["trace"][0]:
                call["trace"][0]["reply_sha256"] = contract.sha(call["reply"].encode())
    _rewrite_journal(ref, journal)
    if change == "journal-hash":
        ref["sha256"] = "0" * 64
        expected = "reference_changed"
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    candidate_before = copy.deepcopy(candidate)
    with pytest.raises(ValueError, match=f"^paper_selection_({expected})$"):
        contract._validate_journal(ref, None, None, candidate=candidate if supplied else None)
    assert candidate == candidate_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize(
    "mode", ["preview", "other", "", False, 1, [], {}, "publication", None, "absent"]
)
def test_scheduler_requires_publication_summary_mode(tmp_path, mode):
    data = resolved_fixture(tmp_path / "bound")
    _, day_root, _, scheduler, assembly, day = scheduler_bundle(tmp_path, data)
    manifest_path = assembly / day / "live-regression/daily-report/manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    if mode == "absent":
        manifest.pop("summary_mode", None)
    else:
        manifest["summary_mode"] = mode
    manifest_path.write_bytes(contract.canonical(manifest))
    if mode is None or mode in ("publication", "absent"):
        result = scheduler["check_program_output"](assembly, day, day_root, require_arxiv=True)
        assert result["candidate_coverage_proof"]["paper_counts"]["included"] == 1
    else:
        with pytest.raises(scheduler["GateError"], match="summary_mode"):
            scheduler["check_program_output"](assembly, day, day_root, require_arxiv=True)


@pytest.mark.parametrize("source_has_condition", [False, True])
def test_condition_absence_instruction_and_offline_resolution(source_has_condition):
    fields = {
        **FIELDS_VALUE,
        "effects_and_limits": "接收端可以复用已有块；冻结来源未披露模型名，不能外推到特定模型。",
    }
    sources = {"body": SOURCES["body"] + (" Model: Qwen3." if source_has_condition else "")}
    upstream = old_card(
        "node_error",
        [
            {
                "issue_id": "model",
                "issue_type": "condition_missing",
                "field": "performance",
                "claim": "模型名缺失",
            }
        ],
    )
    reply = reply_for(upstream, fields, sources)
    condition = reply["upstream_resolutions"][1]
    condition.update(
        status="still_applicable" if source_has_condition else "resolved_by_reader_evidence",
        basis="reader_evidence",
        claim_check_ids=["field:effects_and_limits"],
        reason="冻结来源写明模型，正文漏写。"
        if source_has_condition
        else "冻结来源确实未披露模型，当前效果与局限明确说明，未外推。",
    )
    if source_has_condition:
        reply["upstream_resolutions"][0]["status"] = "still_applicable"
    model, flash, deep = generator(reply)
    native = model.resolve_upstream_alerts(
        "pr", native_review(fields, sources), fields, sources, upstream_card=upstream
    )
    prompt = flash.calls[0]["messages"][0]["content"]
    assert "For condition_missing" in prompt
    assert "entire frozen source" in " ".join(prompt.split())
    assert "still_applicable" in prompt
    assert not deep.calls
    decision = decide_publication(
        "pr",
        receipt_from_native(native, fields, sources, upstream_card=upstream),
        fields,
        sources,
        upstream_card=upstream,
    )
    assert (decision.status == "ready") is not source_has_condition


def test_cleared_upstream_pending_uses_final_kimi_summary(pipeline, tmp_path):
    source, archive, _, reader_type = pipeline(escalating=True)
    flash, deep = FakeClient(), FakeClient(deep=True)
    flash.trace, deep.trace = Trace(), Trace()

    class Exporter(reader_type, HybridModelGenerator):
        def __init__(self):
            HybridModelGenerator.__init__(self, flash, deep)
            self.payloads = []
            self.reader_summary_review = reader_type.reader_summary_review

        def confirm_reader_section(self, card_id, title, sources, *, candidate):
            sid = next(iter(sources))
            return {
                "source_sha256": reader_source_hash(sources),
                "section_id": "request_scheduling",
                "source_id": sid,
                "quote": sources[sid],
                "reason": "原文说明缓存传输。",
            }

        def summarize_reader(self, entries):
            self._generate(
                "summary_day", {"entries": entries}, "daily-summary:bound", require_json=True
            )
            return self.summarize(entries)

    model = Exporter()
    result = run_daily_report(
        source,
        tmp_path / "released",
        model,
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    manifest = json.loads((result / "manifest.json").read_bytes())
    assert manifest["upstream_pending_cards"] == 1
    assert manifest["pending_cards"] == manifest["provisional_locations"] == 0
    assert model._summary_calls == model._deep_calls == len(deep.calls) == 1
    assert manifest["summary_mode"] == "publication"


@pytest.mark.parametrize(
    ("display", "source", "accepted"),
    [
        ("43 字节", "43 B", True),
        ("46 字节", "46 B", True),
        ("43 B", "44 B", False),
        ("43 B", "43 KB", False),
        ("70亿参数", "7B parameters", True),
        ("7 字节", "7B parameters", False),
    ],
)
def test_standalone_bytes_and_billions_match_native(display, source, accepted):
    from sage_vllm_daily.daily_report.reader_delivery import _validate_display_evidence

    sources = {"body": source}
    citations = [{"source_id": "body", "quote": source, "start": 0, "end": len(source)}]
    for validate, error in [
        (_validate_display_evidence, ReaderReviewProtocol),
        (gate._claim_validate_display_evidence, gate._claim_ReaderReviewProtocol),
    ]:
        if accepted:
            validate(display, citations, sources)
        else:
            with pytest.raises(error, match="number_mismatch"):
                validate(display, citations, sources)
