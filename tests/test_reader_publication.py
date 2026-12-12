"""Release authority is current evidence, with explicit historical reconciliation."""

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
import test_card_report_content as content_fixtures
from pydantic import ValidationError
from test_production_daily_report import DAY, Generator

from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.daily_report.publication import (
    READER_VALIDATOR_VERSION,
    AlertResolution,
    DiagnosticCategory,
    ReaderReceipt,
    ResolutionStatus,
    aggregate_publication,
    decide_publication,
    map_diagnostic,
    project_candidate_outcomes,
    receipt_from_native,
    upstream_alerts,
    upstream_history_hash,
)
from sage_vllm_daily.daily_report.reader import FIELDS, reader_source_hash
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    bind_reader_review,
    review_passages,
)
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.retrieval.contracts import Window
from sage_vllm_daily.schemas import ReviewIssue, ReviewVerdict

card = content_fixtures.card
FIELDS_VALUE = {
    "title_zh": "只传输缺失的缓存块",
    "problem": "每轮会反复传输已经保存的缓存块。",
    "optimization": "发送端只传输接收端缺失的缓存块。",
    "effects_and_limits": "接收端可以直接复用已有缓存块。",
}
SOURCES = {"body": "Only missing cache blocks are sent, and existing blocks are reused."}


def native_review(fields=None, sources=None):
    fields, sources = fields or FIELDS_VALUE, sources or SOURCES
    _, catalog = review_passages(sources)
    return bind_reader_review(
        {
            "fields": {key: {"ok": True, "citations": list(catalog)} for key in fields},
            "key_facts": [
                {
                    "kind": "result",
                    "present": True,
                    "fact": "接收端可以复用已有块。",
                    "citations": list(catalog),
                    "display_quote": fields["effects_and_limits"],
                }
            ],
        },
        fields,
        sources,
        catalog=catalog,
    )


def old_card(reason="no_progress: targeted repair did not change the card", issues=()):
    return {
        "final_status": "escalated",
        "review_status": "escalated",
        "review_history": [{"escalate_reason": reason, "issues": list(issues), "claim_checks": []}],
        "original_payload": {"kept": [1, 2, 3]},
    }


def resolutions(card):
    return [
        AlertResolution(
            alert_id=alert.alert_id,
            status=ResolutionStatus.RESOLVED,
            claim_check_ids=tuple("field:" + key for key in FIELDS),
            reason="独立校验器已用当前逐字段原文引证复核替代稿，原告警所述旧断言已改正。",
        ).model_dump(mode="json")
        for alert in upstream_alerts(card)
    ]


def receipt(card=None, *, resolved=True):
    native = native_review()
    if card and resolved:
        native["upstream_resolutions"] = resolutions(card)
        native["upstream_history_hash"] = upstream_history_hash(card)
    return receipt_from_native(native, FIELDS_VALUE, SOURCES, upstream_card=card)


@pytest.mark.parametrize(
    ("reason", "category"),
    [
        ("budget: tokens limit reached", "runtime_budget"),
        ("budget: seconds limit reached", "runtime_budget"),
        ("node_error: ReviewAgentNode (RuntimeError)", "runtime_budget"),
        ("max_rounds: one targeted repair was already attempted", "runtime_budget"),
        ("no_progress: targeted repair did not change the card", "binding"),
        ("unanchored_repair: a blocking issue has no actionable source anchor", "binding"),
        ("oscillation: analysis content repeats a previous round", "binding"),
        ("reader_review_disjoint_display_spans", "binding"),
        ("format", "format"),
        ("number_mismatch", "fact_conflict"),
        ("overclaim", "fact_conflict"),
        ("condition_missing", "evidence_gap"),
        ("unsupported", "evidence_gap"),
        ("search_exhausted: no sources", "evidence_gap"),
    ],
)
def test_diagnostic_whitelist(reason, category):
    diagnostic = map_diagnostic(reason)
    assert diagnostic.recognized and diagnostic.category == category
    assert len(DiagnosticCategory) == 5


@pytest.mark.parametrize(
    "reason", ["no_progress", "budget: tokens limit reached", "unanchored_repair"]
)
def test_escalated_history_released_only_with_explicit_evidence_for_every_alert(reason):
    card = old_card(
        reason,
        [
            {"issue_type": "number_mismatch", "field": "performance", "claim": "旧稿数字不对"},
            {"issue_type": "condition_missing", "field": "conditions", "claim": "旧稿缺条件"},
        ],
    )
    before = copy.deepcopy(card)
    checked = receipt(card)
    decision = decide_publication("pr", checked, FIELDS_VALUE, SOURCES, upstream_card=card)
    assert decision.status == "ready"
    assert len(checked.upstream_resolutions) == len(checked.upstream_alerts) == 3
    assert card == before == json.loads(checked.upstream_card_json)
    assert card["final_status"] == card["review_status"] == "escalated"
    assert ReaderReceipt.model_validate_json(checked.model_dump_json()) == checked
    with pytest.raises(ValidationError, match="frozen"):
        checked.claim_checks[0].evidence[0].quote = "changed"


@pytest.mark.parametrize(
    "fault",
    ["missing", "applicable", "unresolved", "empty_evidence", "wrong_field", "extra", "duplicate"],
)
def test_unresolved_old_number_conflict_cannot_be_bypassed_by_verified(fault):
    card = old_card(
        "budget: tokens limit reached",
        [
            {
                "issue_type": "number_mismatch",
                "field": "performance",
                "claim": "单台 GB10 支持 42 层 14 GiB",
            },
        ],
    )
    checked = receipt(card)
    rows = list(checked.upstream_resolutions)
    if fault == "missing":
        rows.pop()
    elif fault in {"applicable", "unresolved"}:
        rows[-1] = rows[-1].model_copy(
            update={
                "status": ResolutionStatus.APPLICABLE
                if fault == "applicable"
                else ResolutionStatus.UNRESOLVED
            }
        )
    elif fault in {"empty_evidence", "wrong_field"}:
        rows[-1] = rows[-1].model_copy(
            update={"claim_check_ids": () if fault == "empty_evidence" else ("field:title_zh",)}
        )
    elif fault == "extra":
        rows.append(rows[-1].model_copy(update={"alert_id": "foreign"}))
    else:
        rows.append(rows[-1])
    checked = checked.model_copy(update={"upstream_resolutions": tuple(rows)})
    decision = decide_publication("pr", checked, FIELDS_VALUE, SOURCES, upstream_card=card)
    assert decision.status != "ready"
    if fault not in {"extra", "duplicate"}:
        assert decision.status == "expert_required"


def test_explicit_not_in_display_still_requires_current_evidence():
    card = old_card(
        "unanchored_repair",
        [
            {"issue_type": "unsupported", "field": "performance", "claim": "旧版吞吐提高三倍"},
        ],
    )
    checked = receipt(card)
    rows = list(checked.upstream_resolutions)
    rows[-1] = rows[-1].model_copy(update={"basis": "not_in_display"})
    checked = checked.model_copy(update={"upstream_resolutions": tuple(rows)})
    assert (
        decide_publication("pr", checked, FIELDS_VALUE, SOURCES, upstream_card=card).status
        == "ready"
    )
    rows[-1] = rows[-1].model_copy(update={"claim_check_ids": ()})
    assert (
        decide_publication(
            "pr",
            checked.model_copy(update={"upstream_resolutions": tuple(rows)}),
            FIELDS_VALUE,
            SOURCES,
            upstream_card=card,
        ).status
        == "blocked"
    )


@pytest.mark.parametrize("category", list(DiagnosticCategory)[:4])
def test_current_blocking_claim_never_released_even_with_verified(category):
    checked = receipt()
    conflict = checked.claim_checks[-1].model_copy(
        update={
            "verdict": "failed",
            "category": category,
            "resolution": ResolutionStatus.APPLICABLE,
            "claim": "把双台 DGX Spark 的 42 层和 14 GiB 串到单台 GB10",
        }
    )
    checked = checked.model_copy(update={"claim_checks": (*checked.claim_checks[:-1], conflict)})
    decision = decide_publication("pr", checked, FIELDS_VALUE, SOURCES)
    assert decision.status == ("expert_required" if category == "fact_conflict" else "blocked")
    assert category in decision.categories


@pytest.mark.parametrize("key", ["source_hash", "fields_hash", "validator_version"])
@pytest.mark.parametrize("value", ["", "tampered"])
def test_missing_or_changed_hashes_and_validator_are_blocked(key, value):
    checked = receipt().model_copy(update={key: value})
    assert decide_publication("pr", checked, FIELDS_VALUE, SOURCES).status == "blocked"


@pytest.mark.parametrize("target", [*FIELDS, "source", "validator", "history"])
def test_receipt_invalidates_when_any_bound_input_changes(target):
    card = old_card()
    checked = receipt(card)
    fields, sources, options = dict(FIELDS_VALUE), dict(SOURCES), {"upstream_card": card}
    if target in FIELDS:
        fields[target] += "改成 999 GiB。"
    elif target == "source":
        sources["body"] += "Changed evidence."
    elif target == "validator":
        options["validator_version"] = "next-validator"
    else:
        card["review_history"].append({"issues": [{"issue_type": "number_mismatch"}]})
    assert decide_publication("pr", checked, fields, sources, **options).status == "blocked"


@pytest.mark.parametrize(
    "reason", ["unknown_stop", "unknown_node_error: ReviewAgentNode (RuntimeError)", "", None]
)
def test_unknown_reason_is_manual_review_even_with_fabricated_resolution(reason):
    card = old_card(reason)
    checked = receipt(card)
    decision = decide_publication("pr", checked, FIELDS_VALUE, SOURCES, upstream_card=card)
    assert decision.status == "expert_required"
    assert any(not alert.diagnostic.recognized for alert in checked.upstream_alerts)


def test_budget_is_retryable_separately_from_facts_and_unknown_failures():
    card = old_card("budget: tokens limit reached")
    decision = decide_publication("pr", None, FIELDS_VALUE, SOURCES, upstream_card=card)
    assert decision.status == "retryable"
    assert decision.categories == (DiagnosticCategory.RUNTIME_BUDGET,)
    assert (
        decide_publication(
            "pr", None, FIELDS_VALUE, SOURCES, failure="budget: tokens limit reached"
        ).status
        == "retryable"
    )
    assert (
        decide_publication("pr", receipt(), FIELDS_VALUE, SOURCES, failure="unexpected").status
        == "expert_required"
    )


def test_native_verified_cannot_override_failed_field_or_reuse_stale_resolutions():
    native = native_review()
    native["fields"]["effects_and_limits"].update(
        ok=False, diagnostic_code="fact_conflict", note="设备串线"
    )
    checked = receipt_from_native(native, FIELDS_VALUE, SOURCES)
    assert decide_publication("pr", checked, FIELDS_VALUE, SOURCES).status == "expert_required"
    card = old_card()
    native = native_review()
    native["upstream_resolutions"] = resolutions(card)
    native["upstream_history_hash"] = "different-upstream-card"
    checked = receipt_from_native(native, FIELDS_VALUE, SOURCES, upstream_card=card)
    assert (
        decide_publication("pr", checked, FIELDS_VALUE, SOURCES, upstream_card=card).status
        == "blocked"
    )


def test_twenty_ready_prs_are_not_lost_to_three_precise_omissions():
    checked = receipt()
    decisions = [
        decide_publication(f"pr-{index}", checked, FIELDS_VALUE, SOURCES) for index in range(20)
    ]
    for category in (
        DiagnosticCategory.FACT_CONFLICT,
        DiagnosticCategory.EVIDENCE_GAP,
        DiagnosticCategory.BINDING,
    ):
        claim = checked.claim_checks[-1].model_copy(
            update={"verdict": "failed", "category": category}
        )
        bad = checked.model_copy(update={"claim_checks": (*checked.claim_checks[:-1], claim)})
        decisions.append(decide_publication(category.value, bad, FIELDS_VALUE, SOURCES))
    issue = aggregate_publication(decisions)
    assert len(issue.ready_items) == 20 and len(issue.missing_items) == 3
    assert {row.item_id: row.status.value for row in issue.missing_items} == {
        "fact_conflict": "expert_required",
        "evidence_gap": "blocked",
        "binding": "blocked",
    }
    assert issue.retryable_items == ()


@pytest.fixture
def pipeline(card, tmp_path, monkeypatch):
    def setup(count=1, *, escalating=False):
        cards = []
        for index in range(count):
            current = card.model_copy(deep=True)
            current.event.event_id = f"synthetic-publication-{index}"
            current.event.pr_number += index
            current.evidence_items[0].text = SOURCES["body"]
            current.report_section = ReportSectionAssignment(
                section_id="request_scheduling",
                reason="合成定位",
                evidence_item_ids=["body"],
                status="confirmed",
            )
            if escalating:
                current.round = 1
                current.final_status = current.review_status = "escalated"
                current.review_history = [
                    ReviewVerdict(
                        card_id=current.card_id,
                        round=1,
                        decision="escalate",
                        escalate_reason="no_progress: targeted repair did not change the card",
                        issues=[
                            ReviewIssue(
                                issue_id="old-number",
                                card_id=current.card_id,
                                field="performance",
                                claim="旧稿数字不正确",
                                issue_type="number_mismatch",
                                target="research",
                                severity="major",
                                source="rule",
                            )
                        ],
                        claim_checks=[],
                    )
                ]
            cards.append(current)
        source = tmp_path / "cards.jsonl"
        source.write_text(
            "".join(current.model_dump_json() + "\n" for current in cards), encoding="utf-8"
        )
        archive = tmp_path / "archive"
        archive.mkdir()
        (archive / "manifest.json").write_text("{}", encoding="utf-8")
        collection = SimpleNamespace(
            request=SimpleNamespace(
                window=Window.for_day(DAY), sources=[SimpleNamespace(source_type="github")]
            ),
            records=[],
            materials=[],
        )
        monkeypatch.setattr(
            "sage_vllm_daily.retrieval.storage.replay_collection", lambda _: collection
        )
        source.with_name("pr-inventory.json").write_text(
            json.dumps(
                {
                    "day": DAY.isoformat(),
                    "cards_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "collection_manifest_sha256": hashlib.sha256(
                        (archive / "manifest.json").read_bytes()
                    ).hexdigest(),
                    "collection_complete": True,
                    "analysis_failures": [],
                    "candidates": [
                        {
                            "repository": current.event.repository,
                            "pr_number": current.event.pr_number,
                            "title": current.event.title,
                            "event_id": current.card_id,
                        }
                        for current in cards
                    ],
                }
            ),
            encoding="utf-8",
        )
        originals = {current.card_id: current for current in cards}

        class ReaderGenerator(Generator):
            reader_projection = reader_view = plain_chinese = True
            reader_summary_review = [{"text": "合成归纳。", "source_ids": ["s1"]}]

            def write_reader_entry(self, card_id, sources):
                return dict(FIELDS_VALUE)

            def audit_reader_entry(self, card_id, fields, sources):
                native = native_review(fields, sources)
                native["upstream_resolutions"] = resolutions(originals[card_id])
                native["upstream_history_hash"] = upstream_history_hash(originals[card_id])
                return fields, native

        return source, archive, cards, ReaderGenerator

    return setup


def test_real_pipeline_releases_escalated_projection_and_preserves_archive(pipeline, tmp_path):
    source, archive, cards, generator = pipeline(escalating=True)
    before = source.read_bytes()
    output = run_daily_report(
        source,
        tmp_path / "released",
        generator(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert [row["item_id"] for row in issue["ready_items"]] == [cards[0].card_id]
    assert (output / "cards.jsonl").read_bytes() == source.read_bytes() == before
    assert json.loads((output / "pending.json").read_bytes())[0]["status"] == "escalated"
    assert json.loads((output / "candidate-outcomes.json").read_bytes())[0]["status"] == "included"
    report = json.loads((output / "report.json").read_bytes())
    shown = next(
        entry["card"]
        for chapter in report["chapters"]
        for group in chapter["groups"]
        for entry in group["entries"]
    )
    assert not shown.get("needs_review", False)


@pytest.mark.parametrize("tamper", ["fields", "body", "source", "validator"])
def test_final_check_precedes_candidate_inclusion_after_layout(
    pipeline, tmp_path, monkeypatch, tamper
):
    source, archive, _, generator = pipeline()
    from sage_vllm_daily.daily_report import titles

    prepare = titles.prepare_batch

    def changed(batch, *args):
        result = prepare(batch, *args)
        if tamper == "fields":
            result.pending_cards[0].content.effects_and_limits += "变为 999 GiB。"
        elif tamper == "body":
            result.pending_cards[0].content.body = "未经读者稿收据审查的另一个正文。"
        return result

    monkeypatch.setattr(titles, "prepare_batch", changed)

    class Tampered(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            final, native = super().audit_reader_entry(card_id, fields, sources)
            if tamper == "source":
                native["source_sha256"] = "wrong-source"
            elif tamper == "validator":
                native["validator_version"] = "wrong-validator"
            return final, native

    output = tmp_path / "tampered"
    if tamper in {"fields", "body"}:
        with pytest.raises(DailyReportFailed):
            run_daily_report(
                source,
                output,
                Tampered(),
                day=DAY,
                source_collection_path=archive,
                direct_reader_writing=True,
            )
    else:
        run_daily_report(
            source,
            output,
            Tampered(),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
        )
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert len(issue["blocked_items"]) == 1 and issue["ready_items"] == []
    assert json.loads((output / "candidate-outcomes.json").read_bytes())[0]["status"] == "pending"


def test_real_isolation_keeps_ready_pr_and_precise_binding_failure(pipeline, tmp_path, monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    source, archive, cards, generator = pipeline(2)

    class PartlyBound(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[1].card_id:
                raise ReaderReviewProtocol("reader_review_disjoint_display_spans")
            return super().audit_reader_entry(card_id, fields, sources)

    output = run_daily_report(
        source,
        tmp_path / "isolated",
        PartlyBound(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert len(issue["ready_items"]) == len(issue["blocked_items"]) == 1
    assert issue["blocked_items"][0]["categories"] == ["binding"]
    report = json.loads((output / "report.json").read_bytes())
    assert set(report["numbers"]) == {card.card_id for card in cards}
    assert cards[1].card_id not in (report["coverage_notice"] or "")
    assert "部分条目仍待复核。" in "".join(report["reader_notes"])
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert cards[1].card_id in {row["card_id"] for row in checklist}
    rows = json.loads((output / "candidate-outcomes.json").read_bytes())
    assert [row["status"] for row in rows] == ["included", "pending"]


def test_real_twenty_ready_plus_hardware_evidence_and_binding_omissions(pipeline, tmp_path):
    source, archive, cards, generator = pipeline(23)
    failing = dict(
        zip(
            [card.card_id for card in cards[-3:]],
            ["fact_conflict", "evidence_gap", "binding"],
            strict=True,
        )
    )

    class ThreeFailures(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            final, native = super().audit_reader_entry(card_id, fields, sources)
            if card_id in failing:
                # Deliberately force a dishonest summary status. Individual
                # verdicts still have to defeat this downstream inclusion attempt.
                native["status"] = "verified"
                native["fields"]["effects_and_limits"].update(
                    ok=False,
                    diagnostic_code=failing[card_id],
                    note="合成阻断项。",
                )
            return final, native

    output = run_daily_report(
        source,
        tmp_path / "twenty-ready",
        ThreeFailures(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert len(issue["ready_items"]) == 20
    omissions = issue["expert_required_items"] + issue["blocked_items"]
    assert {row["item_id"] for row in omissions} == set(failing)
    assert all(failing[row["item_id"]] in row["categories"] for row in omissions)
    report = json.loads((output / "report.json").read_bytes())
    assert set(report["numbers"]) == {card.card_id for card in cards} - {
        cid for cid, category in failing.items() if category == "fact_conflict"
    }
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert (manifest["written_cards"], manifest["expected_cards"]) == (22, 23)
    rows = json.loads((output / "candidate-outcomes.json").read_bytes())
    assert sum(row["status"] == "included" for row in rows) == 20
    assert sum(row["status"] == "pending" for row in rows) == 3
    assert all(identity not in (report["coverage_notice"] or "") for identity in failing)
    assert "部分条目仍待复核。" in "".join(report["reader_notes"])
    checklist = json.loads((output / "review-checklist.json").read_bytes())
    assert set(failing) <= {row["card_id"] for row in checklist}


def test_real_budget_failure_is_retryable_and_retains_complete_drafts(
    pipeline, tmp_path, monkeypatch
):
    from sage_vllm_daily.agents.harness import BudgetExceeded

    source, archive, cards, generator = pipeline(2)

    class Exhausted(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[1].card_id:
                raise BudgetExceeded("tokens", {"tokens": 100})
            return super().audit_reader_entry(card_id, fields, sources)

    run_daily_report(
        source,
        tmp_path / "legacy-stop",
        Exhausted(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    output = run_daily_report(
        source,
        tmp_path / "retryable",
        Exhausted(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert len(issue["ready_items"]) == len(issue["retryable_items"]) == 1
    assert issue["retryable_items"][0]["categories"] == ["runtime_budget"]
    assert issue["expert_required_items"] == issue["blocked_items"] == []


def test_candidate_projection_never_includes_absent_release_authority():
    from sage_vllm_daily.contracts.daily_report import PROutcome

    row = PROutcome(
        candidate={
            "repository": "vllm-project/vllm",
            "pr_number": 1,
            "title": "合成条目",
            "event_id": "pr",
        },
        status="included",
        reason="旧状态",
    )
    assert project_candidate_outcomes([row], None)[0].status == "pending"
    decision = decide_publication("pr", receipt(), FIELDS_VALUE, SOURCES)
    assert (
        project_candidate_outcomes([row], aggregate_publication([decision]))[0].status == "included"
    )
    assert row.reason == "旧状态"


def test_stored_receipts_are_rechecked_on_replay(pipeline, tmp_path):
    from sage_vllm_daily.daily_report.generation import ReplayGenerator

    source, archive, cards, generator = pipeline()
    output = run_daily_report(
        source,
        tmp_path / "original",
        generator(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
    )
    responses = json.loads((output / "responses.json").read_bytes())
    responses["reader_receipts"][cards[0].card_id]["validator_version"] = "stale"
    replay = tmp_path / "replay"
    with pytest.raises(DailyReportFailed):
        run_daily_report(
            source,
            replay,
            ReplayGenerator(responses),
            day=DAY,
            source_collection_path=archive,
            direct_reader_writing=True,
        )
    issue = json.loads((replay / "publication-decisions.json").read_bytes())
    assert issue["ready_items"] == []
    assert issue["blocked_items"][0]["reasons"] == ["validator_version_mismatch"]
    assert json.loads((replay / "candidate-outcomes.json").read_bytes())[0]["status"] == "pending"


def test_hardware_cross_wiring_with_current_hashes_and_forced_verified_needs_expert():
    fields = {**FIELDS_VALUE, "effects_and_limits": "单台 GB10 可运行 42 层，缓存占用 14 GiB。"}
    sources = {"body": "On two DGX Spark systems (TP=2 + EP + DFly 5), 42 layers use 14 GiB."}
    card = old_card(
        "budget: tokens limit reached",
        [
            {
                "issue_type": "number_mismatch",
                "field": "performance",
                "claim": fields["effects_and_limits"],
            }
        ],
    )
    with pytest.raises(ReaderReviewProtocol, match="fact_conflict"):
        native_review(fields, sources)
    # The binder now rejects this forgery. Build a valid receipt first, then
    # explicitly forge its display and hash to exercise final publication too.
    native = native_review(sources=sources)
    native["fields_sha256"] = reader_source_hash(fields)
    native["key_facts"][0]["display_quote"] = fields["effects_and_limits"]
    native["status"] = "verified"
    checked = receipt_from_native(native, fields, sources, upstream_card=card)
    assert checked.fields_hash == reader_source_hash(fields)
    assert checked.source_hash == reader_source_hash(sources)
    assert checked.validator_version == READER_VALIDATOR_VERSION
    decision = decide_publication("hardware-pr", checked, fields, sources, upstream_card=card)
    assert decision.status == "expert_required"
    assert "fact_conflict" in decision.categories


@pytest.mark.parametrize(
    "fault", ["no_evidence", "foreign_source", "changed_offset", "partial_field", "no_key_facts"]
)
def test_incomplete_or_foreign_claim_evidence_is_blocked(fault):
    checked = receipt()
    rows = list(checked.claim_checks)
    if fault == "no_key_facts":
        rows = [row for row in rows if row.kind == "field"]
    elif fault == "no_evidence":
        rows[0] = rows[0].model_copy(update={"evidence": ()})
    elif fault in {"foreign_source", "changed_offset"}:
        anchor = (
            rows[0]
            .evidence[0]
            .model_copy(
                update={"source_id": "foreign"} if fault == "foreign_source" else {"start": 1}
            )
        )
        rows[0] = rows[0].model_copy(update={"evidence": (anchor,)})
    else:
        anchor = (
            rows[0].display[0].model_copy(update={"end": 1, "quote": FIELDS_VALUE["title_zh"][:1]})
        )
        rows[0] = rows[0].model_copy(update={"display": (anchor,), "claim": anchor.quote})
    decision = decide_publication(
        "pr", checked.model_copy(update={"claim_checks": tuple(rows)}), FIELDS_VALUE, SOURCES
    )
    assert decision.status == "blocked"


def test_isolated_failure_replays_without_retrying_its_validator(pipeline, tmp_path, monkeypatch):
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.5")
    from sage_vllm_daily.daily_report.generation import ReplayGenerator

    source, archive, cards, generator = pipeline(2)

    class Failed(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            if card_id == cards[1].card_id:
                raise ReaderReviewProtocol("reader_review_disjoint_display_spans")
            return super().audit_reader_entry(card_id, fields, sources)

    options = {
        "day": DAY,
        "source_collection_path": archive,
        "direct_reader_writing": True,
        "isolate_reader_failures": True,
    }
    output = run_daily_report(source, tmp_path / "first-isolated", Failed(), **options)
    responses = json.loads((output / "responses.json").read_bytes())
    replay = run_daily_report(
        source, tmp_path / "replayed-isolated", ReplayGenerator(responses), **options
    )
    assert json.loads((replay / "publication-decisions.json").read_bytes()) == json.loads(
        (output / "publication-decisions.json").read_bytes()
    )


@pytest.mark.parametrize(
    "reason,category",
    [
        ("format", "format"),
        ("runtime_budget", "runtime_budget"),
        ("number_mismatch", "fact_conflict"),
    ],
)
@pytest.mark.parametrize("current", [True, False])
def test_new_unverified_failure_reason_is_visible_but_history_never_gets_a_version(
    reason, category, current
):
    native = {
        "status": "unverified",
        "source_sha256": reader_source_hash(SOURCES),
        "fields_sha256": reader_source_hash(FIELDS_VALUE),
        "reason": reason,
    }
    if current:
        native["validator_version"] = READER_VALIDATOR_VERSION
    original = copy.deepcopy(native)
    checked = receipt_from_native(native, FIELDS_VALUE, SOURCES)
    assert native == original and checked.status == "unverified"
    decision = decide_publication("fresh-failure", checked, FIELDS_VALUE, SOURCES, failure=reason)
    assert decision.status != "ready"
    if current:
        assert checked.validator_version == READER_VALIDATOR_VERSION
        assert reason in decision.reasons and decision.reasons.count(reason) == 1
        assert category in decision.categories
        assert "validator_version_mismatch" not in decision.reasons
    else:
        assert checked.validator_version == ""
        assert decision.reasons == ("validator_version_mismatch",)


def test_repeated_format_diagnostics_are_deduplicated_without_clearing_the_block():
    checked = receipt()
    diagnostic = map_diagnostic("format")
    checked = checked.model_copy(update={"diagnostics": (diagnostic, diagnostic)})
    decision = decide_publication("bad-format", checked, FIELDS_VALUE, SOURCES, failure="format")
    assert decision.status == "blocked"
    assert decision.reasons == ("format",) and decision.categories == (DiagnosticCategory.FORMAT,)


def test_new_orchestration_adapter_failure_gets_current_bound_unverified_receipt(
    pipeline, tmp_path
):
    source, archive, cards, generator = pipeline()

    class Malformed(generator):
        def audit_reader_entry(self, card_id, fields, sources):
            final, native = super().audit_reader_entry(card_id, fields, sources)
            native["status"] = "unverified"
            native["upstream_resolutions"] = [{"unexpected": "malformed"}]
            return final, native

    output = tmp_path / "fresh-adapter-failure"
    run_daily_report(
        source,
        output,
        Malformed(),
        day=DAY,
        source_collection_path=archive,
        direct_reader_writing=True,
        isolate_reader_failures=True,
    )
    saved = json.loads((output / "reader-receipts.json").read_bytes())[cards[0].card_id]
    assert (
        saved["status"] == "unverified" and saved["validator_version"] == READER_VALIDATOR_VERSION
    )
    assert saved["source_hash"] and saved["fields_hash"]
    issue = json.loads((output / "publication-decisions.json").read_bytes())
    assert not issue["ready_items"]
    decisions = issue["blocked_items"] + issue["expert_required_items"] + issue["retryable_items"]
    assert len(decisions) == 1 and "format" in decisions[0]["reasons"]
    assert "validator_version_mismatch" not in decisions[0]["reasons"]
