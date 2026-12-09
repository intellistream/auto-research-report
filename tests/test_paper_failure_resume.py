"""Offline regression for sealed selection, failed INITIAL and reader projections."""

import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_paper_high_value_screen import normal_checkpoint
from test_paper_reader_pipeline import PaperGenerator

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.paper_screening import (
    analysis_failure_coverage,
    sha,
    validate_analysis_failure_coverage,
    validate_selection,
)
from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, AnalysisFailure, AnalysisReceipt
from sage_vllm_daily.daily_report.adapter import adapt_cards
from sage_vllm_daily.daily_report.production import production_input
from sage_vllm_daily.operators.analysis.analyze import (
    analysis_input_digest,
    analysis_policy_fingerprint,
)
from sage_vllm_daily.operators.search._paper_screen_sources import make_source_snapshot_replay
from sage_vllm_daily.orchestration.daily_report import DailyReportFailed, run_daily_report
from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
from sage_vllm_daily.schemas import Analysis, EvidenceCard, LoopGuardConfig

DAY = date(2026, 12, 7)
GUARD = LoopGuardConfig(
    max_rounds=2, max_tokens_per_card=42000, max_tool_calls_per_card=5, max_seconds_per_card=150
)
CONFIG = ModelConfig(
    "https://opencode.ai/inference/go/openai/v1", "deepseek-v4.1-flash", provider="opencode-go"
)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def initial_card(subject, prepared):
    evidence = prepared.evidence_index().get(subject.event_id, [])
    return EvidenceCard(
        event=subject,
        evidence_items=evidence,
        analysis_source="llm",
        model=CONFIG.model,
        analysis=Analysis(
            relevant=True,
            relevance_reason="合成离线推理材料。",
            category="kv_cache",
            problem="缓存准备会影响请求执行。",
            mechanism="Key idea：提前准备缓存。\nDesign：\n1. 在请求执行前准备缓存。",
            evidence_level="none",
            performance_summary=None,
            limitations=[],
            evidence_quotes=[evidence[0].text] if evidence else [],
        ),
    )


def fixture_run(
    tmp_path,
    monkeypatch,
    *,
    count=3,
    prs=0,
    failed_count=1,
    mixed_failures=False,
    day=DAY,
    paper_only=False,
    native_root=None,
    checkpoint_suffix=".analysis",
):
    # These fixtures isolate recovery/provenance with tiny three-paper batches.
    # The default 85% production gate is exercised separately with 108 and 20 items.
    monkeypatch.setenv("SAGE_DAILY_MIN_COMPLETION_RATIO", "0.6")
    old, selection, archive, prepared, _ = normal_checkpoint(
        tmp_path,
        monkeypatch,
        count=count,
        prs=prs,
        day=str(day),
        paper_only=paper_only,
    )
    audit = json.loads(selection.read_bytes())
    assert len(audit["selected_card_ids"]) == count
    initials = [initial_card(subject, prepared) for subject in prepared.subjects]
    failed_cards = initials[-failed_count:] if failed_count else []
    if mixed_failures:
        failed_cards = [
            next(c for c in reversed(initials) if hasattr(c.event, "repository")),
            next(c for c in reversed(initials) if hasattr(c.event, "arxiv_id")),
        ]
    successful = [c for c in initials if c not in failed_cards]
    failures = [AnalysisFailure(event_id=c.card_id, error_type="ValueError") for c in failed_cards]
    fingerprint = analysis_policy_fingerprint(None, CONFIG, GUARD, None)
    failed_ids = {c.card_id for c in failed_cards}
    receipts = [
        AnalysisReceipt(
            event_id=c.card_id,
            status="failed" if c.card_id in failed_ids else "succeeded",
            input_sha256=analysis_input_digest(
                c.event, c.evidence_items, None, body_fallback=False
            ),
            analysis_fingerprint=fingerprint,
            usage={"tokens": 10, "seconds": 1},
            **({"error_type": "ValueError", "retryable": False} if c.card_id in failed_ids else {}),
        )
        for c in initials
    ]
    root = native_root or tmp_path / "native"
    root.mkdir(parents=True)
    cards = []
    for initial in successful:
        card = initial.model_copy(
            deep=True, update={"final_status": "passed", "review_status": "auto_passed"}
        )
        card.report_section = ReportSectionAssignment(
            section_id="papers" if hasattr(card.event, "arxiv_id") else "request_scheduling",
            reason="合成来源栏目。",
            evidence_item_ids=[card.evidence_items[0].item_id],
            status="confirmed",
        )
        cards.append(card)
    path = root / "cards.jsonl"
    path.write_text("".join(c.model_dump_json() + "\n" for c in cards), encoding="utf-8")
    (root / "events.jsonl").write_text(
        "".join(e.model_dump_json() + "\n" for e in prepared.events), encoding="utf-8"
    )
    failure_rows = [f.model_dump(mode="json") for f in failures]
    source_sha = sha((archive / "manifest.json").read_bytes())
    inventory = {
        "day": str(day),
        "cards_sha256": sha(path.read_bytes()),
        "collection_manifest_sha256": source_sha,
        "collection_complete": True,
        "analysis_failures": failure_rows,
        "candidates": [
            {
                "event_id": s.event_id,
                "repository": s.repository,
                "pr_number": s.pr_number,
                "title": s.title,
            }
            for s in prepared.subjects
            if hasattr(s, "repository")
        ],
    }
    write(root / "pr-inventory.json", inventory)
    write(root / "analysis-receipts.json", [r.model_dump(mode="json") for r in receipts])
    write(root / "analysis-failures.json", failure_rows)
    checkpoint = root.with_name(root.name + checkpoint_suffix) / "analysis.json"
    initial = AnalysisCheckpoint(
        **prepared.model_dump(),
        cards=successful,
        failures=failures,
        analysis_fingerprint=fingerprint,
        analysis_receipts=receipts,
        status="failed" if failures else "complete",
    )
    write(checkpoint, initial.model_dump(mode="json"))
    write(
        root / "manifest.json",
        {
            "report_date": str(day),
            "source_sha256": source_sha,
            "analysis_failures": failure_rows,
            "analysis_fingerprint": fingerprint,
            "analysis_progress_path": str(checkpoint),
        },
    )
    failed_events = [
        (c.card_id, c.event.activity_events[0])
        for c in failed_cards
        if hasattr(c.event, "arxiv_id")
    ]
    return SimpleNamespace(**locals())


def validate(run, proof=None, **kwargs):
    return validate_selection(
        run.selection,
        run.path,
        day=kwargs.get("day", DAY),
        collection_path=kwargs.get("collection_path", run.archive),
        coverage_disposition=proof,
        source_snapshot_replay=make_source_snapshot_replay(
            source_supplement_reader=read_source_supplement,
            title_normalizer=_fulltext_title,
        ),
    )


class Reader(PaperGenerator):
    def __init__(self, *, fail=None, failure_kind="protocol"):
        super().__init__()
        self.fail = fail
        self.failure_kind = failure_kind
        self.called = []

    def draft_reader_entry(self, card_id, sources, **kwargs):
        self.called.append(card_id)
        if card_id == self.fail:
            if self.failure_kind == "format":
                raise ValueError("sensitive model output must not enter diagnostics")
            if self.failure_kind == "transport":
                from sage_vllm_daily.agents.harness import HarnessError

                raise HarnessError("sensitive transport details must not enter diagnostics")
            from sage_vllm_daily.daily_report.reader_delivery import ReaderReviewProtocol

            raise ReaderReviewProtocol("reader_evidence_plan_binding")
        return {
            "title_zh": "提前准备缓存以减少请求等待",
            "problem": "请求在执行前需要等待缓存准备。",
            "optimization": "调度器在请求执行之前提前准备缓存。",
            "effects_and_limits": "原文介绍缓存准备机制，未给出此条目的性能测量。",
        }


def test_31_keeps_30_native_and_one_failed_initial_remain_sealed_and_export(tmp_path, monkeypatch):
    run = fixture_run(tmp_path, monkeypatch, count=31)
    before = {p: p.read_bytes() for p in (run.selection, run.path)}
    with pytest.raises(ValueError, match="paper_selection_native_card_missing"):
        validate(run)
    proof = analysis_failure_coverage(run.path, run.selection, day=DAY, collection_path=run.archive)
    assert validate(run, proof) == run.audit
    batch, _ = production_input(
        run.cards,
        DAY,
        direct_reader_writing=True,
        pr_candidates=[],
        analysis_failures=run.failures,
        failed_events=run.failed_events,
        paper_selected_card_ids=run.audit["selected_card_ids"],
        paper_failure_coverage=proof,
    )
    assert len(adapt_cards(batch)) == 30
    assert {p.card_id for p in batch.pending_cards} == run.failed_ids
    generator = Reader()
    output = run_daily_report(
        run.path,
        tmp_path / "report",
        generator,
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["paper_coverage"] == {"selected": 31, "ready": 30, "pending": 1, "conflict": 0}
    delivered_proof = json.loads((output / "paper-failure-coverage.json").read_bytes())
    assert (
        validate_analysis_failure_coverage(
            delivered_proof,
            run.path,
            day=DAY,
            collection_path=run.archive,
            selection_sha256=sha(run.selection.read_bytes()),
        )
        == run.failed_ids
    )
    assert set(generator.called) == {c.card_id for c in run.cards}
    assert manifest["failed_paper_ids"] == sorted(run.failed_ids)
    assert json.loads((output / "diagnostics.json").read_bytes())["missing_paper_ids"] == sorted(
        run.failed_ids
    )
    assert len(json.loads((output / "pending-papers.json").read_bytes())) == 1
    for name in ("report.md", "flow.png", "report.docx"):
        assert (output / name).stat().st_size > 0
    normalized = json.loads((output / "normalized-cards.json").read_bytes())
    assert len(normalized) == manifest["reader_delivery"]["verified"] == 30
    assert not any(row.get("needs_review") for row in normalized)
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize(
    "fault",
    [
        "day",
        "selection_sha",
        "collection_sha",
        "version",
        "unknown_failure",
        "failure_receipt",
        "failure_overlap",
        "paper_in_pr_inventory",
        "duplicate_pr",
        "duplicate_failure",
        "duplicate_event",
        "missing_receipt",
        "no_coverage",
        "unknown_keep",
        "different_day",
    ],
)
def test_failure_coverage_cannot_excuse_unaccounted_or_foreign_papers(tmp_path, monkeypatch, fault):
    run = fixture_run(tmp_path, monkeypatch)
    proof = analysis_failure_coverage(run.path, run.selection, day=DAY, collection_path=run.archive)
    if fault == "no_coverage":
        with pytest.raises(ValueError, match="native_card_missing"):
            validate(run)
        return
    if fault == "different_day":
        with pytest.raises(ValueError):
            validate(run, proof, day=date(2026, 12, 6))
        return
    if fault == "unknown_keep":
        with pytest.raises(ValueError, match="unknown native paper"):
            production_input(
                run.cards,
                DAY,
                direct_reader_writing=True,
                paper_selected_card_ids=["arxiv:2612.99999@v1"],
            )
        return
    if fault == "day":
        proof["day"] = "2026-12-06"
    elif fault == "selection_sha":
        proof["files"]["selection"]["sha256"] = "0" * 64
    else:
        name = "pr-inventory.json"
        value = json.loads((run.root / name).read_bytes())
        if fault == "collection_sha":
            value["collection_manifest_sha256"] = "0" * 64
        elif fault in {"version", "duplicate_event"}:
            name = "events.jsonl"
            rows = [json.loads(line) for line in (run.root / name).read_bytes().splitlines()]
            if fault == "version":
                rows[-1]["version"] = "v2"
            else:
                rows.append(rows[-1])
            (run.root / name).write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
            )
            value = None
        elif fault == "unknown_failure":
            value["analysis_failures"][0]["event_id"] = "arxiv:2612.99999@v1"
        elif fault == "failure_overlap":
            value["analysis_failures"][0]["event_id"] = run.cards[0].card_id
        elif fault == "paper_in_pr_inventory":
            value["candidates"].append(
                {
                    "event_id": next(iter(run.failed_ids)),
                    "repository": "vllm-project/vllm",
                    "pr_number": 1,
                }
            )
        elif fault == "duplicate_pr":
            value["candidates"] = [
                {"event_id": "synthetic-pr", "repository": "vllm-project/vllm", "pr_number": 1}
            ] * 2
        elif fault == "duplicate_failure":
            value["analysis_failures"].append(value["analysis_failures"][0])
        else:
            name = "analysis-receipts.json"
            value = json.loads((run.root / name).read_bytes())
            if fault == "missing_receipt":
                value.pop()
            else:
                value[-1]["status"] = "succeeded"
        if value is not None:
            write(run.root / name, value)
        # Re-sealing a forged local artifact must still fail its cross-file bindings.
        proof["files"][name]["sha256"] = sha((run.root / name).read_bytes())
    with pytest.raises(ValueError):
        validate(run, proof)


@pytest.mark.parametrize("fail_one", [False, True])
def test_selected_escalated_and_relevance_conflicts_reach_reader_once(
    tmp_path, monkeypatch, fail_one
):
    run = fixture_run(tmp_path, monkeypatch, failed_count=0)
    run.cards[0].final_status = run.cards[0].review_status = "escalated"
    run.cards[1].analysis.relevant = False
    run.path.write_text("".join(c.model_dump_json() + "\n" for c in run.cards), encoding="utf-8")
    inventory = json.loads((run.root / "pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = sha(run.path.read_bytes())
    write(run.root / "pr-inventory.json", inventory)
    before = [c.model_dump(mode="json") for c in run.cards]
    batch, _ = production_input(
        run.cards,
        DAY,
        direct_reader_writing=True,
        paper_selected_card_ids=run.audit["selected_card_ids"],
    )
    candidates = adapt_cards(batch)
    assert len(candidates) == len({c.work_id for c in candidates}) == 3
    assert all(c.needs_review for c in candidates)
    reader = Reader(fail=run.cards[0].card_id if fail_one else None)
    output = run_daily_report(
        run.path,
        tmp_path / "report",
        reader,
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
    )
    assert sorted(reader.called) == sorted(c.card_id for c in run.cards)
    assert len(reader.called) == len(set(reader.called))
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["paper_coverage"]["conflict"] == 1
    # Upstream escalation remains pending even when Reader prose passes; the
    # relevance conflict and the ordinary paper can become publication ready.
    expected_ready = {run.cards[1].card_id, run.cards[2].card_id}
    expected_pending = {run.cards[0].card_id}
    normalized = json.loads((output / "normalized-cards.json").read_bytes())
    assert {row["card_id"] for row in normalized} == (
        expected_ready if fail_one else {card.card_id for card in run.cards}
    )
    assert manifest["paper_coverage"]["ready"] == len(expected_ready)
    assert manifest["paper_coverage"]["pending"] == len(expected_pending)
    pending = json.loads((output / "pending-papers.json").read_bytes())
    assert {row["card_id"] for row in pending} == expected_pending
    assert len(pending) == len({row["work_id"] for row in pending})
    assert [c.model_dump(mode="json") for c in run.cards] == before


@pytest.mark.parametrize(
    "kind,code", [("format", "reader_entry_failed"), ("transport", "reader_model_unavailable")]
)
def test_single_selected_paper_format_or_transport_failure_is_safe_pending(
    tmp_path, monkeypatch, kind, code
):
    run = fixture_run(tmp_path, monkeypatch, failed_count=0)
    failed_id = run.cards[0].card_id
    output = run_daily_report(
        run.path,
        tmp_path / "report",
        Reader(fail=failed_id, failure_kind=kind),
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    diagnostics = json.loads((output / "diagnostics.json").read_bytes())
    assert failed_id in diagnostics["reader_pending_papers"]
    assert diagnostics["reader_blockers"][failed_id]["error_code"] == code
    assert "sensitive" not in (output / "diagnostics.json").read_text(encoding="utf-8")
    assert manifest["paper_coverage"]["ready"] == 2
    assert manifest["paper_coverage"]["pending"] == 1


def test_upgraded_pr_and_all_kept_native_papers_are_independent_candidates(tmp_path, monkeypatch):
    run = fixture_run(tmp_path, monkeypatch, prs=1, failed_count=0)
    pr = next(c for c in run.cards if hasattr(c.event, "repository"))
    papers = [c for c in run.cards if hasattr(c.event, "arxiv_id")]
    pr.final_status = pr.review_status = "escalated"
    papers[0].final_status = papers[0].review_status = "escalated"
    papers[1].analysis.relevant = False
    before = [c.model_dump(mode="json") for c in run.cards]
    batch, _ = production_input(
        run.cards,
        DAY,
        direct_reader_writing=True,
        pr_candidates=run.inventory["candidates"],
        paper_selected_card_ids=run.audit["selected_card_ids"],
    )
    shown = adapt_cards(batch)
    assert {c.card_id for c in shown} == {c.card_id for c in run.cards}
    assert len(shown) == len({c.work_id for c in shown}) == 4
    assert all(
        c.needs_review
        for c in shown
        if c.card_id in {pr.card_id, papers[0].card_id, papers[1].card_id}
    )
    assert [c.model_dump(mode="json") for c in run.cards] == before


@pytest.mark.parametrize("day", [date(2026, 12, 3), date(2026, 12, 4)])
def test_legacy_without_selection_retains_old_paper_and_pr_projection(tmp_path, monkeypatch, day):
    run = fixture_run(tmp_path, monkeypatch, prs=1, failed_count=0, day=day)
    paper_cards = [c for c in run.cards if hasattr(c.event, "arxiv_id")]
    pr = next(c for c in run.cards if hasattr(c.event, "repository"))
    pr.final_status = pr.review_status = "escalated"
    paper_cards[0].final_status = paper_cards[0].review_status = "escalated"
    paper_cards[1].analysis.relevant = False
    before = [c.model_dump(mode="json") for c in run.cards]
    batch, _ = production_input(
        run.cards, day, direct_reader_writing=True, pr_candidates=run.inventory["candidates"]
    )
    shown = adapt_cards(batch)
    assert {c.card_id for c in shown} == {pr.card_id, paper_cards[2].card_id}
    assert batch.pending_papers_in_body is False
    assert pr.card_id in {c.card_id for c in batch.pending_cards}
    assert paper_cards[0].card_id in {c.card_id for c in batch.pending_cards}
    assert [c.model_dump(mode="json") for c in run.cards] == before


def test_missing_paper_error_keeps_safe_code_and_id(tmp_path, monkeypatch):
    run = fixture_run(tmp_path, monkeypatch)
    (run.root / "analysis-receipts.json").unlink()
    output = tmp_path / "failed-report"
    with pytest.raises(DailyReportFailed):
        run_daily_report(
            run.path,
            output,
            Reader(),
            day=DAY,
            source_collection_path=run.archive,
            direct_reader_writing=True,
            paper_selection_checkpoint=run.selection,
        )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["error_code"] == "paper_selection_native_card_missing"
    assert manifest["missing_paper_ids"] == sorted(run.failed_ids)
    assert (
        json.loads((output / "diagnostics.json").read_bytes())["error_code"]
        == manifest["error_code"]
    )


def test_paper_only_failure_uses_initial_receipts_without_a_pr_inventory(tmp_path, monkeypatch):
    run = fixture_run(tmp_path, monkeypatch, paper_only=True)
    (run.root / "pr-inventory.json").unlink()
    proof = analysis_failure_coverage(run.path, run.selection, day=DAY, collection_path=run.archive)
    assert validate(run, proof) == run.audit
    output = run_daily_report(
        run.path,
        tmp_path / "report",
        Reader(),
        day=DAY,
        source_collection_path=run.archive,
        direct_reader_writing=True,
        paper_selection_checkpoint=run.selection,
    )
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["paper_coverage"] == {"selected": 3, "ready": 2, "pending": 1, "conflict": 0}
    assert manifest["handoff_mode"] == "paper_source_bound_reader"


def test_mixed_archive_cannot_omit_its_pr_inventory_for_failure_coverage(tmp_path, monkeypatch):
    run = fixture_run(tmp_path, monkeypatch, prs=1)
    (run.root / "pr-inventory.json").unlink()
    with pytest.raises(ValueError, match="coverage_pr_inventory"):
        analysis_failure_coverage(run.path, run.selection, day=DAY, collection_path=run.archive)


def seal_terminal(run):
    """Create genuine INITIAL-to-terminal review records and their untouched cost parent."""
    from sage_vllm_daily.schemas import ReviewVerdict

    logs = []
    for card, original in zip(run.cards, run.successful, strict=True):
        verdict = ReviewVerdict(
            card_id=card.card_id, round=1, decision="pass", issues=[], claim_checks=[]
        )
        card.round, card.review_history = 1, [verdict]
        logs.append(
            {
                "card_id": card.card_id,
                "round": 1,
                "before": original.model_dump(mode="json"),
                "after": card.model_dump(mode="json"),
                "verdict": verdict.model_dump(mode="json"),
                "guard": None,
                "usage": {"tokens": 30, "seconds": 2.0, "tool_calls": 1},
            }
        )
    run.path.write_bytes(b"".join(c.model_dump_json().encode() + b"\r\n" for c in run.cards))
    (run.root / "review_log.jsonl").write_bytes(
        b"".join(json.dumps(row).encode() + b"\r\n" for row in logs)
    )
    (run.root / "trace.jsonl").write_text('{"synthetic": true}\n', encoding="utf-8")
    inventory = json.loads((run.root / "pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = sha(run.path.read_bytes())
    write(run.root / "pr-inventory.json", inventory)
    manifest = json.loads((run.root / "manifest.json").read_bytes())
    manifest.update(
        mode="live",
        review_enabled=True,
        review_mode="rule_and_llm",
        status="daily_report_failed",
        review_guard=GUARD.model_dump(),
        paper_selection={"path": str(run.selection), "sha256": sha(run.selection.read_bytes())},
        analysis_accounting={
            "complete": True,
            "inputs": len(run.initials),
            "succeeded": len(run.successful),
            "reused": 0,
            "failed": len(run.failures),
            "untracked": 0,
        },
    )
    write(run.root / "manifest.json", manifest)


def recovery_plan(run, tmp_path, *, reader=False, job_day=True):
    from test_daily_guidance_entrypoint import scheduler

    old = json.loads(run.old.read_bytes())
    reader_dir = run.root / "daily-report"
    reader_dir.mkdir(exist_ok=True)
    write(reader_dir / "manifest.json", {"status": "failed"})
    instance = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            Path(__file__).resolve().parents[1],
            tmp_path / "font.ttf",
            tmp_path / "secrets.json",
            ("python", "entrypoint.py"),
        )
    )
    record = {
        "resume": {
            "analysis_checkpoint": str(run.checkpoint),
            "reader_checkpoint": str(reader_dir),
        },
        "paper_selection_sha256": sha(run.selection.read_bytes()),
        "paper_selection": {
            "path": str(run.old),
            "sha256": sha(run.old.read_bytes()),
            "mode": "normal",
            "status": "pending",
            "pending_card_ids": old["pending_card_ids"],
        },
    }
    # Match Scheduler.run_once's job.json and separate state/attempt metadata.
    # The production attempt-0002 command used the isolated entrypoint form.
    attempt = run.root.parents[2]
    original_command = [
        "python",
        "-I",
        "-B",
        str(tmp_path / "release" / "entrypoint.py"),
        "run",
        "--date",
        str(DAY),
        "--backend",
        "opencode-go",
        "--daily-report",
        "--direct-reader-writing",
        "--one-event-per-work",
        "--font-file",
        str(instance.config.font_file),
        "--output",
        str(attempt / "generate"),
        "--collection",
        str(run.archive),
        "--paper-high-value-screen",
        "--paper-selection-checkpoint",
        str(run.selection),
        "--paper-selection-sha256",
        sha(run.selection.read_bytes()),
    ]
    selection_binding = {
        "paper_selection_checkpoint": str(run.selection),
        "paper_selection_sha256": sha(run.selection.read_bytes()),
        "paper_selection_pending_proof": record["paper_selection"],
    }
    job = {
        "job_id": "00cabc5a0bd14cff947afcd5b8cd4833",
        "day": str(DAY),
        "data_dir": str(instance.root),
        "command": original_command,
        "cwd": str(instance.config.source_dir),
        "env_file": str(instance.config.env_file),
        "timeout": instance.config.process_timeout_seconds,
        "max_log_bytes": instance.config.max_log_bytes,
        **selection_binding,
    }
    if not job_day:
        job.pop("day")
    write(attempt / "job.json", job)
    metadata = {
        "job_id": job["job_id"],
        "phase": "generate",
        "attempt_dir": str(attempt),
        "output_root": str(attempt / "generate"),
        "started_at": "2026-12-08T09:05:16.590810+00:00",
        "command": original_command,
        "generator_commit": instance.config.generator_commit,
        **selection_binding,
    }
    record.update(metadata, attempts=[metadata.copy()], job_file=str(attempt / "job.json"))
    if reader:
        for name in ("reader-entries.json", "reader-delivery.json"):
            write(reader_dir / name, {run.cards[0].card_id: {"synthetic": "retained"}})
        write(
            reader_dir / "manifest.json",
            {"paper_selection_sha256": sha(run.selection.read_bytes())},
        )
    command, output, phase = instance._plan(
        str(DAY),
        record,
        tmp_path / "attempt",
        None,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
    )
    return command, output, phase, record, instance


def test_scheduler_ignores_empty_and_malformed_reader_products(tmp_path, monkeypatch):
    run = fixture_run(
        tmp_path,
        monkeypatch,
        native_root=tmp_path / "old-attempt" / "generate" / str(DAY) / "live-original",
    )
    seal_terminal(run)
    command, _, _, record, instance = recovery_plan(run, tmp_path)
    assert "--reader-checkpoint" not in command
    reader_dir = run.root / "daily-report"
    for value in (
        {},
        {run.cards[0].card_id: {"source_sha256": None}},
        {run.cards[0].card_id: {"synthetic": "not a reader artifact"}},
    ):
        for name in ("reader-entries.json", "reader-delivery.json"):
            write(reader_dir / name, value)
        write(
            reader_dir / "manifest.json",
            {"paper_selection_sha256": sha(run.selection.read_bytes())},
        )
        command, _, _ = instance._plan(
            str(DAY),
            record,
            tmp_path / "attempt",
            None,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=sha(run.selection.read_bytes()),
        )
        assert "--reader-checkpoint" not in command


def test_legacy_job_fixture_matches_the_actual_scheduler_writer(tmp_path, monkeypatch):
    from test_daily_guidance_entrypoint import scheduler
    from test_paper_screen_scheduler import fake_worker

    run = fixture_run(
        tmp_path,
        monkeypatch,
        native_root=tmp_path / "attempt-0002" / "generate" / str(DAY) / "live-original",
        checkpoint_suffix=".failed",
    )
    seal_terminal(run)
    _, _, _, record, instance = recovery_plan(run, tmp_path)
    original_job = json.loads((run.root.parents[2] / "job.json").read_bytes())
    record.update(status="review_blocked", automatic_attempts=1, source_qa="pending")
    instance.config.font_file.write_bytes(b"offline-font")
    instance.save(
        {
            "schema_version": 1,
            "generator_commit": instance.config.generator_commit,
            "days": {str(DAY): record},
        }
    )
    calls = fake_worker(instance, monkeypatch)
    result = instance.run_once(
        DAY,
        retry=True,
        paper_selection_checkpoint=run.selection,
        now=datetime(2026, 12, 8, tzinfo=timezone.utc),
    )
    actual_job = scheduler.read_json(Path(result["job_file"]))
    assert len(calls) == 1
    assert set(original_job) == set(actual_job)
    assert {"phase", "attempt_dir", "output_root"}.isdisjoint(actual_job)
    # A later attempt in state must not replace the INITIAL's original job owner.
    command, _, phase = instance._plan(
        str(DAY),
        result,
        tmp_path / "another-retry",
        None,
        paper_selection_checkpoint=run.selection,
        paper_selection_sha256=sha(run.selection.read_bytes()),
    )
    assert phase == "generate" and command[command.index("--analysis-checkpoint") + 1] == str(
        run.checkpoint
    )


@pytest.mark.parametrize("binding", ["manifest", "legacy_job", "legacy_job_no_day"])
def test_cli_scheduler_selection_and_analysis_reuse_60_and_retry_only_2(
    tmp_path, monkeypatch, binding
):
    import sys

    from sage.foundation import MapFunction

    from sage_vllm_daily import cli
    from sage_vllm_daily.agents.research import ResearchAgent
    from sage_vllm_daily.operators.analysis.explode import ExplodeCards
    from sage_vllm_daily.operators.report.collect import CollectCards
    from sage_vllm_daily.orchestration import analysis_recovery as recovery
    from sage_vllm_daily.orchestration import daily, daily_report
    from sage_vllm_daily.schemas import ReviewVerdict

    native_root = tmp_path / "old-attempt" / "generate" / str(DAY) / "live-original"
    run = fixture_run(
        tmp_path,
        monkeypatch,
        count=31,
        prs=31,
        failed_count=2,
        mixed_failures=True,
        native_root=native_root,
        checkpoint_suffix=".failed",
    )
    seal_terminal(run)
    if binding.startswith("legacy_job"):
        manifest = json.loads((run.root / "manifest.json").read_bytes())
        manifest.pop("paper_selection")
        write(run.root / "manifest.json", manifest)
    command, output, phase, record, _ = recovery_plan(
        run, tmp_path, job_day=binding != "legacy_job_no_day"
    )
    assert phase == "generate" and command[2] == "run"
    assert command[command.index("--analysis-checkpoint") + 1] == str(run.checkpoint)
    assert "--reader-checkpoint" not in command
    assert command[command.index("--paper-selection-checkpoint") + 1] == str(run.selection)
    assert record["resume"]["analysis_checkpoint"] == str(run.checkpoint)
    before = {
        p: p.read_bytes()
        for p in [
            run.selection,
            run.checkpoint,
            run.root.parents[2] / "job.json",
            *run.root.iterdir(),
        ]
        if p.is_file()
    }
    calls, reviewed, downstream = [], [], []

    def analyze(self, event, evidence, **kwargs):
        calls.append(event.event_id)
        return initial_card(event, run.prepared)

    monkeypatch.setattr(ResearchAgent, "analyze", analyze)
    monkeypatch.setattr(
        ResearchAgent,
        "section_classifier",
        lambda self: SimpleNamespace(
            propose=lambda event, items, **kwargs: ReportSectionAssignment(
                section_id="papers" if hasattr(event, "arxiv_id") else "request_scheduling",
                reason="离线栏目校验。",
                evidence_item_ids=[item.item_id for item in items],
                status="confirmed",
            ),
        ),
    )
    monkeypatch.setattr(daily.ModelConfig, "for_report", lambda _: CONFIG)
    monkeypatch.setattr(daily, "personal_api_key", lambda _: "offline-synthetic-key")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "offline-synthetic-key")

    class OfflineReview(MapFunction):
        def __init__(self, run_id, guard, terminal):
            super().__init__()
            self.run_id, self.guard, self.terminal = run_id, guard, terminal

        def execute(self, batch):
            messages = ExplodeCards(self.run_id, self.guard, terminal_reuse=self.terminal).execute(
                batch
            )
            collector, result = CollectCards(), None
            for msg in messages:
                if msg.status not in {"passed", "escalated"}:
                    reviewed.append(msg.card.card_id)
                    before_card = msg.card.model_dump(mode="json")
                    verdict = ReviewVerdict(
                        card_id=msg.card.card_id,
                        round=1,
                        decision="pass",
                        issues=[],
                        claim_checks=[],
                    )
                    msg.card.round = msg.round = 1
                    msg.card.review_history = [verdict]
                    msg.card.final_status, msg.card.review_status, msg.status = (
                        "passed",
                        "auto_passed",
                        "passed",
                    )
                    msg.review_log = [
                        {
                            "card_id": msg.card.card_id,
                            "round": 1,
                            "before": before_card,
                            "after": msg.card.model_dump(mode="json"),
                            "verdict": verdict.model_dump(mode="json"),
                            "guard": None,
                            "usage": {"tokens": 25, "seconds": 2.0, "tool_calls": 1},
                        }
                    ]
                value = collector.execute(msg)
                if value is not None:
                    result = value
            return result

    monkeypatch.setattr(
        daily,
        "build_card_review_graph",
        lambda env, analyzed, run_id, guard, **kwargs: analyzed.map(
            OfflineReview, run_id, guard, kwargs["terminal_reuse"]
        ),
    )

    def assemble(cards, destination, generator, **kwargs):
        downstream.append(kwargs)
        assert kwargs["reader_checkpoint"] is None
        assert kwargs["paper_selection_sha256"] == sha(run.selection.read_bytes())
        destination.mkdir(parents=True)
        write(destination / "manifest.json", {"status": "complete"})

    monkeypatch.setattr(daily_report, "run_daily_report", assemble)
    pipeline = daily.run_pipeline
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        lambda *args, **kwargs: pipeline(*args, **kwargs, daily_report_generator=Reader()),
    )
    monkeypatch.setattr(sys, "argv", ["sage-daily", *command[2:]])
    assert cli.main() == 0
    assert set(calls) == set(reviewed) == run.failed_ids and len(calls) == len(reviewed) == 2
    assert len(downstream) == 1
    checkpoint = AnalysisCheckpoint.model_validate_json(
        next(output.rglob("*.analysis/analysis.json")).read_bytes()
    )
    assert [r.status for r in checkpoint.analysis_receipts].count("reused") == 60
    assert [r.status for r in checkpoint.analysis_receipts].count("succeeded") == 2
    parent_rows = recovery.rows(run.path.read_bytes())
    current = next(p for p in output.rglob("cards.jsonl") if p.parent.name.startswith("live-"))
    new_rows = recovery.rows(current.read_bytes())
    assert all(new_rows[cid][1] == row[1] for cid, row in parent_rows.items())
    proof = json.loads((current.parent / recovery.PROOF).read_bytes())
    saved_manifest = json.loads((current.parent / "manifest.json").read_bytes())
    assert saved_manifest["initial_analysis_reuse"]["paper_selection_binding"]["source"] == (
        "scheduled_job" if binding.startswith("legacy_job") else "parent_manifest"
    )
    assert proof["prior_usage"]["tokens"] == 60 * 30 + 2 * 10
    assert proof["attempt_usage"]["tokens"] == 2 * 25
    assert proof["cumulative_usage"]["tokens"] == 1870
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("consumer", ["runtime", "scheduler"])
@pytest.mark.parametrize(
    "fault",
    [
        "missing_command",
        "missing_job_id",
        "blank_job_id",
        "empty_command",
        "nonstring_command",
        "missing_run",
        "wrong_date",
        "wrong_sha",
        "wrong_output",
        "wrong_collection",
        "wrong_selection",
        "duplicate_output",
        "duplicate_sha",
        "duplicate_date",
        "duplicate_collection",
        "duplicate_selection",
        "equals_output",
        "missing_flag_value",
        "wrong_attempt_dir",
        "wrong_output_root",
        "wrong_phase",
    ],
)
def test_original_scheduled_job_must_bind_the_exact_analysis_run(
    tmp_path, monkeypatch, consumer, fault
):
    from sage_vllm_daily.orchestration import analysis_recovery as recovery
    from sage_vllm_daily.orchestration.daily import _validate_selection_analysis_resume
    from sage_vllm_daily.retrieval.storage import replay_collection

    run = fixture_run(
        tmp_path,
        monkeypatch,
        prs=1,
        native_root=tmp_path / "attempt-0002" / "generate" / str(DAY) / "live-original",
        checkpoint_suffix=".failed",
    )
    seal_terminal(run)
    _, _, _, record, instance = recovery_plan(run, tmp_path)
    manifest = json.loads((run.root / "manifest.json").read_bytes())
    manifest.pop("paper_selection")
    write(run.root / "manifest.json", manifest)
    terminal = recovery.load_terminal_reuse(
        run.checkpoint, day=DAY, source_sha256=run.source_sha, guard=GUARD
    )
    assert terminal is not None  # All negatives retain the genuine review/cost parent chain.
    job_path = run.root.parents[2] / "job.json"
    job = json.loads(job_path.read_bytes())
    command = job["command"]
    if fault.startswith("missing_") and fault != "missing_run" and fault != "missing_flag_value":
        job.pop(fault.removeprefix("missing_"))
    elif fault == "blank_job_id":
        job["job_id"] = " "
    elif fault == "empty_command":
        job["command"] = []
    elif fault == "nonstring_command":
        command.append(42)
    elif fault == "missing_run":
        command[command.index("run")] = "unrelated"
    elif fault in {"wrong_attempt_dir", "wrong_output_root", "wrong_phase"}:
        job[fault.removeprefix("wrong_")] = (
            "assemble" if fault == "wrong_phase" else str(tmp_path / "unrelated")
        )
    elif fault == "equals_output":
        command.append(f"--output={tmp_path / 'unrelated'}")
    elif fault == "missing_flag_value":
        command.pop()  # --paper-selection-sha256 is left without its value.
    else:
        key = fault.split("_", 1)[1]
        flag = {
            "date": "--date",
            "sha": "--paper-selection-sha256",
            "output": "--output",
            "collection": "--collection",
            "selection": "--paper-selection-checkpoint",
        }[key]
        index = command.index(flag) + 1
        if fault.startswith("duplicate_"):
            command += [flag, command[index]]
        else:
            command[index] = (
                "0" * 64
                if key == "sha"
                else "2026-12-06"
                if key == "date"
                else str(tmp_path / "unrelated")
            )
    write(job_path, job)
    before = {p: p.read_bytes() for p in (job_path, run.selection, run.checkpoint, run.path)}
    with pytest.raises(ValueError):
        if consumer == "runtime":
            _validate_selection_analysis_resume(
                run.initial,
                terminal,
                collection=replay_collection(run.archive),
                collection_path=run.archive,
                day=DAY,
                max_events=20,
                one_event_per_work=True,
                config=CONFIG,
                guard=GUARD,
                selection=run.audit,
                paper_selection_checkpoint=run.selection,
                selection_sha256=sha(run.selection.read_bytes()),
                reader_checkpoint=None,
            )
        else:
            instance._plan(
                str(DAY),
                record,
                tmp_path / "retry-attempt",
                None,
                paper_selection_checkpoint=run.selection,
                paper_selection_sha256=sha(run.selection.read_bytes()),
            )
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize(
    "fault",
    [
        "job_id",
        "state_job_id",
        "attempt_job_id",
        "state_attempt_dir",
        "attempt_attempt_dir",
        "state_output_root",
        "attempt_output_root",
        "state_command",
        "attempt_command",
        "missing_attempt",
        "duplicate_attempt",
    ],
)
def test_scheduler_checks_original_job_against_retained_state_and_attempt(
    tmp_path, monkeypatch, fault
):
    run = fixture_run(
        tmp_path,
        monkeypatch,
        native_root=tmp_path / "attempt-0002" / "generate" / str(DAY) / "live-original",
        checkpoint_suffix=".failed",
    )
    seal_terminal(run)
    _, _, _, record, instance = recovery_plan(run, tmp_path)
    job_path = run.root.parents[2] / "job.json"
    if fault == "job_id":
        job = json.loads(job_path.read_bytes())
        job["job_id"] = "forged-job"
        write(job_path, job)
    elif fault == "missing_attempt":
        record["attempts"] = []
    elif fault == "duplicate_attempt":
        record["attempts"].append(record["attempts"][0].copy())
    else:
        owner, field = fault.split("_", 1)
        target = record if owner == "state" else record["attempts"][0]
        target[field] = ["unrelated"] if field == "command" else str(tmp_path / "unrelated")
    with pytest.raises(ValueError):
        instance._plan(
            str(DAY),
            record,
            tmp_path / "retry-attempt",
            None,
            paper_selection_checkpoint=run.selection,
            paper_selection_sha256=sha(run.selection.read_bytes()),
        )


@pytest.mark.parametrize(
    "fault",
    [
        "policy",
        "evidence",
        "event",
        "selection_sha",
        "foreign_reader",
        "empty_reader",
        "no_lineage",
    ],
)
def test_selection_analysis_resume_rejects_changed_initial_and_foreign_reader(
    tmp_path, monkeypatch, fault
):
    from sage_vllm_daily.orchestration import analysis_recovery as recovery
    from sage_vllm_daily.orchestration.daily import _validate_selection_analysis_resume
    from sage_vllm_daily.retrieval.storage import replay_collection

    run = fixture_run(tmp_path, monkeypatch, prs=1)
    seal_terminal(run)
    plan = recovery.load_terminal_reuse(
        run.checkpoint, day=DAY, source_sha256=run.source_sha, guard=GUARD
    )
    prior = run.initial.model_copy(deep=True)
    checksum, reader = sha(run.selection.read_bytes()), None
    if fault == "policy":
        prior.analysis_fingerprint = "0" * 64
    elif fault == "evidence":
        prior.evidence[0].item.text += " changed"
    elif fault == "event":
        prior.subjects[0].title += " changed"
    elif fault == "selection_sha":
        checksum = "0" * 64
    elif fault == "no_lineage":
        plan = None
    else:
        reader = (
            tmp_path / "foreign-reader" if fault == "foreign_reader" else run.root / "daily-report"
        )
        reader.mkdir()
    with pytest.raises(ValueError):
        _validate_selection_analysis_resume(
            prior,
            plan,
            collection=replay_collection(run.archive),
            collection_path=run.archive,
            day=DAY,
            max_events=20,
            one_event_per_work=True,
            config=CONFIG,
            guard=GUARD,
            selection=run.audit,
            paper_selection_checkpoint=run.selection,
            selection_sha256=checksum,
            reader_checkpoint=reader,
        )
