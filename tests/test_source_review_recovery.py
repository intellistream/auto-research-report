"""Offline contracts for real-initial projection and source-bound native review.

The private production archive is never a fixture. These clearly synthetic
archives exercise the same typed handoffs, HTML parser, graph and persistence.
"""

import copy
import hashlib
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from sage_vllm_daily.agents import Budget
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.contracts.stages import AnalysisCheckpoint, AnalysisReceipt, EvidenceAttachment
from sage_vllm_daily.orchestration import source_review as recovery
from sage_vllm_daily.retrieval.contracts import Window
from sage_vllm_daily.runtime.card import GraphTrace
from sage_vllm_daily.schemas import (
    Analysis,
    ClaimCheck,
    EvidenceCard,
    EvidenceItem,
    PaperEvent,
    PaperSubject,
    ReviewIssue,
    ReviewVerdict,
    RevisionNote,
    Snapshot,
)

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
DAY = date(2026, 12, 2)
CONFIG = ModelConfig("https://offline.invalid/v1", "deepseek-v4.1-flash", provider="opencode-go")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return sha(path.read_bytes())


def card(number):
    identifier = f"2612.{number:05d}"
    activity = PaperEvent(
        event_id=f"arxiv:{identifier}@v1:event",
        arxiv_id=identifier,
        version="v1",
        title=f"Synthetic paper {number}",
        url=f"https://arxiv.org/abs/{identifier}v1",
        event_type="publication",
        occurred_at=NOW,
        observed_at=NOW,
        abstract="Synthetic abstract.",
        provenance="arxiv",
    )
    subject = PaperSubject(
        subject_id=f"arxiv:{identifier}@v1",
        arxiv_id=identifier,
        version="v1",
        title=activity.title,
        url=activity.url,
        observed_at=NOW,
        provenance="arxiv",
        activity_events=[activity],
    )
    item = EvidenceItem(
        item_id=f"abstract:{number}",
        source_type="arxiv_abstract",
        locator=str(activity.url),
        text=activity.abstract,
        retrieved_at=NOW,
        retrieved_round=0,
    )
    return EvidenceCard(
        event=subject,
        analysis=Analysis(
            relevant=False,
            relevance_reason="Original scope assessment.",
            category="other",
            problem="",
            mechanism="",
            evidence_level="none",
            performance_summary=None,
            limitations=[],
            evidence_quotes=[],
        ),
        analysis_source="llm",
        model=CONFIG.model,
        evidence_items=[item],
    )


def verdict(item, decision="escalate", round_number=1):
    issue = ReviewIssue(
        issue_id="scope",
        card_id=item.card_id,
        field="relevance",
        claim="Original unresolved relevance issue.",
        issue_type="unsupported",
        severity="major",
        target="human",
        source="rule",
    )
    return ReviewVerdict(
        card_id=item.card_id,
        round=round_number,
        decision=decision,
        issues=[issue] if decision != "pass" else [],
        claim_checks=[],
        escalate_reason="Original unresolved scope" if decision == "escalate" else None,
    )


@pytest.fixture
def archive(tmp_path, monkeypatch):
    parent, initial_dir = tmp_path / "parent", tmp_path / "initial"
    sources, collection = tmp_path / "sources", tmp_path / "collection"
    parent.mkdir()
    sources.mkdir()
    initial_cards = [card(number) for number in range(1, 33)]
    events = [c.event.activity_events[0] for c in initial_cards]
    receipts = [
        AnalysisReceipt(
            event_id=c.card_id,
            status="succeeded",
            input_sha256="a" * 64,
            analysis_fingerprint="f" * 64,
            usage={"tokens": 10, "tool_calls": 0, "seconds": 1.0},
        )
        for c in initial_cards
    ]
    checkpoint = AnalysisCheckpoint(
        snapshot=Snapshot(collection_complete=True, events=events),
        events=events,
        subjects=[c.event for c in initial_cards],
        evidence=[
            EvidenceAttachment(
                event_id=c.card_id,
                record_id="arxiv:" + c.event.arxiv_id,
                material_id=c.evidence_items[0].item_id,
                sha256=sha(c.evidence_items[0].text.encode()),
                item=c.evidence_items[0],
            )
            for c in initial_cards
        ],
        status="complete",
        cards=initial_cards,
        failures=[],
        analysis_fingerprint="f" * 64,
        analysis_receipts=receipts,
    )
    initial_path = initial_dir / "analysis.json"
    initial_sha = write_json(initial_path, checkpoint.model_dump(mode="json"))
    terminal = []
    for index, item in enumerate(initial_cards):
        decisions = [verdict(item, "revise"), verdict(item, round_number=2)]
        values = item.model_dump(mode="json")
        values.update(
            round=2,
            final_status="escalated" if index < 5 else "passed",
            review_status="escalated" if index < 5 else "auto_passed",
            review_history=[v.model_dump(mode="json") for v in decisions]
            if index < 5
            else [verdict(item, "pass", 2).model_dump(mode="json")],
        )
        terminal.append(EvidenceCard.model_validate(values))
    parent_cards = parent / "cards.jsonl"
    # Whitespace/line endings are deliberately distinct on protected rows.
    parent_cards.write_bytes(
        b"".join(
            json.dumps(c.model_dump(mode="json"), ensure_ascii=False, indent=None if i < 5 else 1)
            .replace("\n", " ")
            .encode()
            + b"\r\n"
            for i, c in enumerate(terminal)
        )
    )
    source_sha = write_json(collection / "manifest.json", {"synthetic_collection": True})
    contents = {
        "manifest.json": {
            "report_date": str(DAY),
            "source_sha256": source_sha,
            "analysis_fingerprint": "f" * 64,
        },
        "analysis-receipts.json": [r.model_dump(mode="json") for r in receipts],
        "analysis-failures.json": [],
        "daily-report/manifest.json": {"analysis_failures": 0},
        "daily-report/report.json": {"date": str(DAY)},
        "daily-report/pending-papers.json": [{"card_id": c.card_id} for c in terminal[:5]],
        "daily-report/pr-inventory.json": {
            "day": str(DAY),
            "cards_sha256": sha(parent_cards.read_bytes()),
            "collection_manifest_sha256": source_sha,
            "analysis_failures": [],
            "candidates": [{"unchanged": True}],
            "ledger": {"unchanged": True},
        },
        "daily-report/selection.json": {"pending_entries": []},
    }
    files = {name: write_json(parent / name, value) for name, value in contents.items()}
    for name, rows in (
        (
            "review_log.jsonl",
            [
                {
                    "card_id": c.card_id,
                    "round": r,
                    "usage": {
                        "tokens": r * 100,
                        "tool_calls": r,
                        "seconds": r * 2.0,
                    },
                }
                for c in terminal
                for r in (1, 2)
            ],
        ),
        ("trace.jsonl", [{"synthetic": True}]),
    ):
        (parent / name).write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
        files[name] = sha((parent / name).read_bytes())
    write_json(parent / "writing-audit.json", [{"card_id": c.card_id} for c in terminal])
    acquisition, source_files = [], {}
    for c in terminal[:5]:
        name = c.event.arxiv_id + "v1.html"
        raw = (
            f"<html><body>arXiv:{c.event.arxiv_id}v1<h1>{c.event.title}</h1>"
            '<section id="S1"><h2>1 Method</h2><p>Synthetic whole section.</p>'
            "</section></body></html>"
        ).encode()
        (sources / name).write_bytes(raw)
        source_files[name] = sha(raw)
        acquisition.append(
            {
                "requested_url": f"https://arxiv.org/html/{c.event.arxiv_id}v1",
                "final_url": f"https://arxiv.org/html/{c.event.arxiv_id}v1",
                "versioned_id": c.event.arxiv_id + "v1",
                "http_status": 200,
                "redirects": [],
                "error": None,
                "body_file": name,
                "body_sha256": sha(raw),
                "body_bytes": len(raw),
                "started_at_utc": NOW.isoformat(),
                "finished_at_utc": NOW.isoformat(),
            }
        )
    source_files["acquisition.json"] = write_json(sources / "acquisition.json", acquisition)
    targets = {}
    lines = parent_cards.read_bytes().splitlines(keepends=True)
    for c, line in zip(terminal[:5], lines, strict=False):
        spec = {
            "body": c.event.arxiv_id + "v1.html",
            "http_receipts": "acquisition.json",
            "locators": ["S1"],
        }
        items, _ = recovery.read_source_supplement(c, sources, source_files, spec)
        targets[c.card_id] = {
            "parent_line_sha256": sha(line),
            "last_issue_ids": ["scope"],
            "analysis_fields": {},
            "source": spec,
            "source_refs": [
                {
                    "locator": items[0].locator,
                    "text_sha256": sha(items[0].text.encode()),
                    "quote": "Synthetic whole section.",
                    "fields": [],
                }
            ],
        }
    seed = {
        "schema_version": recovery.SCHEMA,
        "day": str(DAY),
        "parent_cards_sha256": sha(parent_cards.read_bytes()),
        "initial_checkpoint": {"path": str(initial_path), "sha256": initial_sha},
        "parent_report": {"path": str(parent), "files_sha256": files},
        "source_collection_manifest_sha256": source_sha,
        "source_root": str(sources),
        "source_files": source_files,
        "targets": targets,
    }
    from sage_vllm_daily.retrieval import storage

    monkeypatch.setattr(
        storage,
        "replay_collection",
        lambda path: SimpleNamespace(
            status="complete", request=SimpleNamespace(window=Window.for_day(DAY))
        ),
    )
    return SimpleNamespace(
        parent=parent,
        cards=parent_cards,
        initial=initial_path,
        collection=collection,
        sources=sources,
        seed=seed,
        config=CONFIG,
        tmp=tmp_path,
    )


def validate(a, seed=None):
    return recovery.validate_source_review(
        a.cards, a.initial, a.parent, a.collection, seed or a.seed, a.config
    )


@pytest.fixture
def failed_reader_archive(archive):
    """A synthetic sealed source stage followed by a real-shaped reader failure."""
    from sage_vllm_daily.daily_report.reader import reader_source_hash, reader_sources

    a = archive
    cards = [EvidenceCard.model_validate_json(line) for line in a.cards.read_bytes().splitlines()]
    # One passed paper has only a missing reader effect; another has an
    # unverified delivery. Neither becomes an upstream source-review target.
    for index in (5, 6):
        values = cards[index].model_dump(mode="json")
        values["analysis"].update(
            relevant=True,
            problem="测试场景存在重复计算。",
            mechanism="Key idea：复用已有结果。\nDesign：\n1. 复用计算。",
            evidence_quotes=["Synthetic abstract."],
        )
        cards[index] = EvidenceCard.model_validate(values)
    a.cards.write_bytes(b"".join(c.model_dump_json().encode() + b"\n" for c in cards))
    a.seed["parent_cards_sha256"] = sha(a.cards.read_bytes())
    for c, line in zip(cards[:5], a.cards.read_bytes().splitlines(keepends=True), strict=False):
        a.seed["targets"][c.card_id]["parent_line_sha256"] = sha(line)
    logs = [json.loads(line) for line in (a.parent / "review_log.jsonl").read_bytes().splitlines()]
    by_id = {c.card_id: c for c in cards}
    for row in logs:
        if row["round"] == 2:
            c = by_id[row["card_id"]]
            row.update(
                after=c.model_dump(mode="json"),
                verdict=c.review_history[-1].model_dump(mode="json"),
            )
    (a.parent / "review_log.jsonl").write_bytes(
        b"".join(json.dumps(row).encode() + b"\n" for row in logs)
    )
    files = a.seed["parent_report"]["files_sha256"]
    files["review_log.jsonl"] = sha((a.parent / "review_log.jsonl").read_bytes())
    report_json = a.parent / "daily-report/report.json"
    report_json.unlink()
    files.pop("daily-report/report.json")
    a.seed["parent_report"]["mode"] = "failed_reader"
    manifest = json.loads((a.parent / "manifest.json").read_bytes())
    manifest.update(
        status="daily_report_failed",
        daily_report_error_type="DailyReportFailed",
        mode="live",
        review_enabled=True,
        review_mode="rule_and_llm",
        analysis_accounting={
            "complete": True,
            "inputs": 32,
            "succeeded": 32,
            "reused": 0,
            "failed": 0,
            "untracked": 0,
        },
    )
    files["manifest.json"] = write_json(a.parent / "manifest.json", manifest)
    pending = [{"card_id": c.card_id} for c in cards[:6]]
    a.reader_only_id = cards[5].card_id
    a.unverified_id = cards[6].card_id
    a.reader_sources = reader_sources(cards[5], {})
    fields = {
        "title_zh": "测试执行条件",
        "problem": "测试场景存在重复计算。",
        "optimization": "复用已经计算完成的结果。",
    }
    drafts = {
        c.card_id: {
            "source_sha256": reader_source_hash(reader_sources(c, {})),
            "fields": dict(fields),
        }
        for c in cards[5:7]
    }
    drafts[a.unverified_id]["fields"]["effects_and_limits"] = "实验仅验证测试场景的执行结果。"
    delivery = {
        a.unverified_id: {
            "receipt": {
                "status": "unverified",
                "source_sha256": drafts[a.unverified_id]["source_sha256"],
                "reason": "reader_review_disjoint_display_spans",
            }
        }
    }
    deferred = {
        a.reader_only_id: {"fields": ["effects_and_limits"], "sources": list(a.reader_sources)}
    }
    diagnostics = {
        "reader_source_sha256": a.seed["source_collection_manifest_sha256"],
        "reader_blockers": deferred,
        "deferred_reader_papers": deferred,
    }
    inventory = json.loads((a.parent / "daily-report/pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = a.seed["parent_cards_sha256"]
    docs = {
        "daily-report/pending-papers.json": pending,
        "daily-report/pr-inventory.json": inventory,
        "daily-report/reader-entries.json": drafts,
        "daily-report/reader-delivery.json": delivery,
        "daily-report/diagnostics.json": diagnostics,
        "daily-report/candidate-outcomes.json": [],
    }
    for name, value in docs.items():
        files[name] = write_json(a.parent / name, value)
    (a.parent / "daily-report/cards.jsonl").write_bytes(a.cards.read_bytes())
    files["daily-report/cards.jsonl"] = sha(a.cards.read_bytes())
    artifacts = {
        name.removeprefix("daily-report/"): digest
        for name, digest in files.items()
        if name.startswith("daily-report/") and name != "daily-report/manifest.json"
    }
    failed = {
        "analysis_failures": 0,
        "status": "failed",
        "stage": "reader_projection",
        "error_type": "ReportCheckFailed",
        "error_code": "direct_reader_verification_incomplete",
        "reader_entries_completed": 1,
        "pending_papers": len(pending),
        "check_details": {"entries": {a.unverified_id: "unverified"}},
        "artifacts": artifacts,
    }
    files["daily-report/manifest.json"] = write_json(
        a.parent / "daily-report/manifest.json", failed
    )
    return a


def rebind_failed_document(a, name, value):
    """Bind a synthetic mutation at both layers, so semantic guards are tested."""
    files = a.seed["parent_report"]["files_sha256"]
    files[name] = write_json(a.parent / name, value)
    if name.startswith("daily-report/") and name != "daily-report/manifest.json":
        manifest = json.loads((a.parent / "daily-report/manifest.json").read_bytes())
        manifest["artifacts"][name.removeprefix("daily-report/")] = files[name]
        files["daily-report/manifest.json"] = write_json(
            a.parent / "daily-report/manifest.json", manifest
        )


def test_failed_reader_parent_projects_only_upstream_source_pending(failed_reader_archive):
    a = failed_reader_archive
    before = {p: p.read_bytes() for p in a.parent.rglob("*") if p.is_file()}
    plan = validate(a)
    assert len(plan.targets) == 5 and a.reader_only_id not in plan.targets
    assert a.reader_only_id in plan.parent_rows
    assert len(plan.initial.cards) == 32 and len(plan.projection.cards) == 5
    assert before == {p: p.read_bytes() for p in before}
    assert not (a.parent / "daily-report/report.json").exists()


@pytest.mark.parametrize(
    "change",
    [
        "no_mode",
        "wrong_stage",
        "wrong_error",
        "wrong_native_status",
        "artifact_omitted",
        "required_artifact_omitted",
        "artifact_digest",
        "native_card_copy",
        "terminal_log",
        "source_target_omitted",
        "reader_as_source",
        "false_as_reader",
        "missing_deferred",
        "reader_source",
        "reader_fields",
        "verified_as_deferred",
        "omitted_source_pending",
        "fake_report",
    ],
)
def test_failed_reader_parent_rejects_unproven_scope_or_artifacts(failed_reader_archive, change):
    a = failed_reader_archive

    def load(name):
        return json.loads((a.parent / name).read_bytes())

    if change == "no_mode":
        a.seed["parent_report"].pop("mode")
    elif change in {"wrong_stage", "wrong_error", "artifact_digest"}:
        doc = load("daily-report/manifest.json")
        if change == "wrong_stage":
            doc["stage"] = "summary"
        elif change == "wrong_error":
            doc["error_code"] = "unknown_failure"
        else:
            doc["artifacts"]["diagnostics.json"] = "0" * 64
        rebind_failed_document(a, "daily-report/manifest.json", doc)
    elif change == "wrong_native_status":
        doc = load("manifest.json")
        doc["status"] = "complete"
        rebind_failed_document(a, "manifest.json", doc)
    elif change == "artifact_omitted":
        a.seed["parent_report"]["files_sha256"].pop("daily-report/candidate-outcomes.json")
    elif change == "required_artifact_omitted":
        a.seed["parent_report"]["files_sha256"].pop("daily-report/diagnostics.json")
    elif change == "native_card_copy":
        path = a.parent / "daily-report/cards.jsonl"
        path.write_bytes(path.read_bytes() + b"\n")
        files = a.seed["parent_report"]["files_sha256"]
        files["daily-report/cards.jsonl"] = sha(path.read_bytes())
        doc = load("daily-report/manifest.json")
        doc["artifacts"]["cards.jsonl"] = sha(path.read_bytes())
        rebind_failed_document(a, "daily-report/manifest.json", doc)
    elif change == "terminal_log":
        path = a.parent / "review_log.jsonl"
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        rows[-1]["after"]["analysis"]["relevance_reason"] = "Forged final state"
        path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
        a.seed["parent_report"]["files_sha256"]["review_log.jsonl"] = sha(path.read_bytes())
    elif change == "source_target_omitted":
        a.seed["targets"].pop(next(iter(a.seed["targets"])))
    elif change == "reader_as_source":
        a.seed["targets"][a.reader_only_id] = copy.deepcopy(next(iter(a.seed["targets"].values())))
    elif change in {"false_as_reader", "omitted_source_pending"}:
        doc = load("daily-report/pending-papers.json")
        if change == "false_as_reader":
            doc[-1] = {"card_id": "arxiv:2612.00008@v1"}
        else:
            doc.pop(0)
        rebind_failed_document(a, "daily-report/pending-papers.json", doc)
    elif change == "missing_deferred":
        doc = load("daily-report/diagnostics.json")
        doc["deferred_reader_papers"] = {}
        rebind_failed_document(a, "daily-report/diagnostics.json", doc)
    elif change in {"reader_source", "reader_fields"}:
        doc = load("daily-report/reader-entries.json")
        if change == "reader_source":
            doc[a.reader_only_id]["source_sha256"] = "0" * 64
        else:
            doc[a.reader_only_id]["fields"]["effects_and_limits"] = "实验验证了测试场景的结果。"
        rebind_failed_document(a, "daily-report/reader-entries.json", doc)
    elif change == "verified_as_deferred":
        doc = load("daily-report/reader-delivery.json")
        doc[a.reader_only_id] = {"receipt": {"status": "verified", "source_sha256": reader_hash(a)}}
        rebind_failed_document(a, "daily-report/reader-delivery.json", doc)
        manifest = load("daily-report/manifest.json")
        manifest["reader_entries_completed"] = 2
        rebind_failed_document(a, "daily-report/manifest.json", manifest)
    elif change == "fake_report":
        rebind_failed_document(a, "daily-report/report.json", {"synthetic_substitute": True})
    with pytest.raises(recovery.SourceReviewError):
        validate(a)


def reader_hash(a):
    from sage_vllm_daily.daily_report.reader import reader_source_hash

    return reader_source_hash(a.reader_sources)


def test_genuine_projection_preserves_receipts_and_does_not_double_charge_initial(archive):
    plan = validate(archive)
    assert len(plan.initial.cards) == len(plan.projection.snapshot.events) == 32
    assert len(plan.projection.cards) == len(plan.projection.subjects) == 5
    assert all(c.round == 0 and not c.review_history for c in plan.projection.cards)
    assert plan.projection.analysis_receipts == plan.initial.analysis_receipts[:5]
    assert plan.prior_usage == {
        c.card_id: {"tokens": 200, "tool_calls": 2, "seconds": 4.0} for c in plan.projection.cards
    }


@pytest.mark.parametrize(
    "change",
    [
        "line",
        "extra",
        "issue",
        "unrelated",
        "no_op",
        "quote",
        "source_hash",
        "day",
        "relative_path",
        "no_source",
    ],
)
def test_invalid_seed_rejected_before_native_stage(archive, change):
    seed = copy.deepcopy(archive.seed)
    target = next(iter(seed["targets"].values()))
    if change == "line":
        target["parent_line_sha256"] = "0" * 64
    elif change == "extra":
        seed["targets"]["arxiv:2612.99999@v1"] = copy.deepcopy(target)
    elif change == "issue":
        target["last_issue_ids"] = ["different"]
    elif change == "unrelated":
        target["analysis_fields"] = {"limitations": ["New value"]}
    elif change == "no_op":
        target["analysis_fields"] = {"relevant": False}
    elif change == "quote":
        target["source_refs"][0]["quote"] = "Invented text"
    elif change == "source_hash":
        target["source_refs"][0]["text_sha256"] = "0" * 64
    elif change == "day":
        seed["day"] = "2026-12-01"
    elif change == "relative_path":
        seed["initial_checkpoint"]["path"] = "analysis.json"
    else:
        target["source"]["locators"] = []
    with pytest.raises(ValueError):
        validate(archive, seed)
    assert not (archive.tmp / "output").exists()


@pytest.mark.parametrize("change", ["terminal", "fingerprint", "receipts", "reused"])
def test_initial_checkpoint_cannot_be_faked_from_terminal_or_other_analysis(archive, change):
    raw = json.loads(archive.initial.read_bytes())
    if change == "terminal":
        raw["cards"][0] = json.loads(archive.cards.read_bytes().splitlines()[0])
    elif change == "fingerprint":
        raw["analysis_fingerprint"] = "e" * 64
        for r in raw["analysis_receipts"]:
            r["analysis_fingerprint"] = "e" * 64
    elif change == "receipts":
        raw["analysis_receipts"][0]["usage"]["tokens"] += 1
    else:
        raw["analysis_receipts"][0]["status"] = "reused"
        archive.seed["parent_report"]["files_sha256"]["analysis-receipts.json"] = write_json(
            archive.parent / "analysis-receipts.json", raw["analysis_receipts"]
        )
    archive.seed["initial_checkpoint"]["sha256"] = write_json(archive.initial, raw)
    with pytest.raises(ValueError):
        validate(archive)


def test_false_pending_promotion_requires_full_referenced_substantive_proposal(archive):
    target = next(iter(archive.seed["targets"].values()))
    patch = {
        "relevant": True,
        "relevance_reason": "Proposed source-based interpretation.",
        "category": "other",
        "problem": "源中任务存在执行代价。",
        "mechanism": "Key idea：沿原文执行。\nDesign：\n1. 复核同版方法。",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": [],
        "evidence_quotes": ["Synthetic whole section."],
    }
    target["analysis_fields"] = patch
    target["source_refs"][0]["fields"] = list(patch)
    assert validate(archive).seed["targets"] == archive.seed["targets"]
    del patch["problem"]
    with pytest.raises(ValueError, match="complete substantive"):
        validate(archive)


@pytest.mark.parametrize(
    "mechanism,expected",
    [
        ("A source-grounded but unstructured method description.", "must start with"),
        ("Key idea：原文方法。", "numbered Design list"),
        ("Key idea：原文方法。\nDesign：\n1.", "numbered Design list"),
    ],
)
def test_full_candidate_preflight_rejects_invalid_paper_shape_without_output_or_model(
    archive, monkeypatch, mechanism, expected
):
    target = next(iter(archive.seed["targets"].values()))
    target["analysis_fields"] = {
        "relevant": True,
        "relevance_reason": "Proposed source-based interpretation.",
        "category": "other",
        "problem": "源中任务存在执行代价。",
        "mechanism": mechanism,
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": [],
        "evidence_quotes": ["Synthetic whole section."],
    }
    target["source_refs"][0]["fields"] = list(target["analysis_fields"])
    # The old Analysis-only preflight accepted each of these values.
    Analysis.model_validate(target["analysis_fields"])
    monkeypatch.setattr(recovery, "_run_native", lambda *args: pytest.fail("native must not start"))
    before = archive.cards.read_bytes()
    output = archive.tmp / "invalid-proposal-output"
    with pytest.raises(ValueError, match=expected):
        recovery.resume_source_review(
            archive.cards,
            archive.initial,
            archive.parent,
            archive.collection,
            archive.seed,
            output,
            CONFIG,
        )
    assert not output.exists() and not output.with_name(output.name + ".pending").exists()
    assert archive.cards.read_bytes() == before


@pytest.mark.parametrize("change", ["version", "redirect", "title", "missing_locator", "limit"])
def test_fixed_source_identity_and_whole_source_limit_stay_strict(archive, change):
    plan = validate(archive)
    identity = plan.targets[0]
    parent = plan.parent_rows[identity][0]
    spec = copy.deepcopy(plan.seed["targets"][identity]["source"])
    body = archive.sources / spec["body"]
    receipt_path = archive.sources / "acquisition.json"
    receipts = json.loads(receipt_path.read_bytes())
    if change == "redirect":
        receipts[0]["redirects"] = ["https://arxiv.org/other"]
    elif change == "missing_locator":
        spec["locators"] = ["S999"]
    else:
        text = body.read_text("utf-8")
        if change == "version":
            text = text.replace("arXiv:2612.00001v1", "arXiv:2612.00001v2")
        elif change == "title":
            text = text.replace(parent.event.title, "Different paper")
        else:
            text = text.replace("Synthetic whole section.", "x" * 16001)
        body.write_text(text, encoding="utf-8")
        archive.seed["source_files"][body.name] = sha(body.read_bytes())
        receipts[0]["body_sha256"] = sha(body.read_bytes())
        receipts[0]["body_bytes"] = len(body.read_bytes())
    archive.seed["source_files"][receipt_path.name] = write_json(receipt_path, receipts)
    with pytest.raises(ValueError):
        recovery.read_source_supplement(parent, archive.sources, archive.seed["source_files"], spec)


def synthetic_native(plan, output, config):
    """Unit-only native producer substitute; real hook is exercised for every card."""
    hook = recovery._ExpertProposal(plan, output, "offline-test")
    results, logs = [], []
    for initial in plan.projection.cards:
        initial = initial.model_copy(deep=True, update={"round": 1})
        budget = Budget.from_config(initial.card_id, recovery.GUARD, clock=lambda: 0.0)
        message = SimpleNamespace(
            run_id="offline-test",
            round=1,
            card=initial,
            budget=budget,
            record={},
            context=SimpleNamespace(batch={"trace": GraphTrace()}),
        )
        hook(message)
        result = message.card.model_dump(mode="json")
        v = verdict(message.card)
        result.update(
            final_status="escalated",
            review_status="escalated",
            review_history=[v.model_dump(mode="json")],
        )
        results.append(EvidenceCard.model_validate(result))
        logs.append(
            {
                "card_id": initial.card_id,
                "round": 1,
                "usage": {"tokens": 12, "tool_calls": 2, "seconds": 1.0},
                "verdict": v.model_dump(mode="json"),
            }
        )
    native = output / "native"
    native.mkdir()
    write_json(
        native / "manifest.json",
        {
            "model": CONFIG.model,
            "review_guard": recovery.GUARD.model_dump(mode="json"),
            "source_review_seed_sha256": recovery._sha(recovery._canonical(plan.seed)),
            "initial_receipts_are_inherited_projection": True,
            "kimi_or_summary_invoked": False,
        },
    )
    write_json(
        native / "analysis-receipts.json",
        [row.model_dump(mode="json") for row in plan.projection.analysis_receipts],
    )
    write_json(native / "analysis-failures.json", [])
    (native / "trace.jsonl").write_bytes(b"")
    (native / "cards.jsonl").write_bytes(
        b"".join(c.model_dump_json().encode() + b"\n" for c in results)
    )
    (native / "review_log.jsonl").write_bytes(
        b"".join(json.dumps(r).encode() + b"\n" for r in logs)
    )
    return native


def pending_result(archive, output):
    with pytest.raises(recovery.SourceReviewPending) as error:
        recovery.resume_source_review(
            archive.cards,
            archive.initial,
            archive.parent,
            archive.collection,
            archive.seed,
            output,
            CONFIG,
        )
    assert error.value.pending_ids
    assert error.value.checkpoint_path == output
    return error.value.result_path


def test_merge_preserves_27_raw_lines_and_full_audit_and_retains_real_escalations(
    archive, monkeypatch
):
    before = archive.cards.read_bytes()
    monkeypatch.setattr(recovery, "_run_native", synthetic_native)
    result = pending_result(archive, archive.tmp / "output")
    assert result.read_bytes().splitlines(keepends=True)[5:] == before.splitlines(keepends=True)[5:]
    assert archive.cards.read_bytes() == before
    assert (result.parent / "analysis-receipts.json").read_bytes() == (
        archive.parent / "analysis-receipts.json"
    ).read_bytes()
    inventory = json.loads((result.parent / "pr-inventory.json").read_bytes())
    old_inventory = json.loads((archive.parent / "daily-report/pr-inventory.json").read_bytes())
    assert inventory == old_inventory | {"cards_sha256": sha(result.read_bytes())}
    lineage = json.loads((result.parent / "source-review-lineage.json").read_bytes())
    assert len(lineage["protected_line_sha256"]) == 27
    assert all(v["tokens"] == 212 for v in lineage["cumulative_usage"].values())
    assert all(v["final_status"] == "escalated" for v in lineage["outcomes"].values())
    assert lineage["model_state_opened_or_modified"] is False
    assert len(json.loads((result.parent / "writing-audit.json").read_bytes())) == 27


def test_native_failure_keeps_original_inputs_and_real_failure(archive, monkeypatch):
    def fail(*args):
        raise RuntimeError("offline simulated native failure")

    monkeypatch.setattr(recovery, "_run_native", fail)
    before = archive.cards.read_bytes()
    with pytest.raises(recovery.SourceReviewError, match="failure audit retained"):
        recovery.resume_source_review(
            archive.cards,
            archive.initial,
            archive.parent,
            archive.collection,
            archive.seed,
            archive.tmp / "output",
            CONFIG,
        )
    failure = json.loads((archive.tmp / "output.pending/failure.json").read_bytes())
    assert failure["status"] == "failed_unapproved" and not failure["native_approval"]
    assert archive.cards.read_bytes() == before
    assert not (archive.tmp / "output").exists()


@pytest.mark.parametrize("place", ["parent", "initial", "sources", "collection", "existing"])
def test_output_cannot_overwrite_inputs_or_existing_stage(archive, place):
    output = getattr(archive, place, archive.tmp / "existing")
    if place == "initial":
        output = output.parent
    if place == "existing":
        output.mkdir()
    with pytest.raises(ValueError):
        recovery.resume_source_review(
            archive.cards,
            archive.initial,
            archive.parent,
            archive.collection,
            archive.seed,
            output / "new" if place != "existing" else output,
            CONFIG,
        )


@pytest.mark.parametrize("seconds", [True, float("nan"), float("inf"), -1.0])
def test_unknown_or_nonfinite_usage_never_becomes_zero(seconds):
    with pytest.raises(ValueError):
        recovery._usage({"tokens": 0, "tool_calls": 0, "seconds": seconds})


def test_first_review_hook_uses_real_graph_once_without_resetting_parent(
    archive, card_graph_runner
):
    plan = validate(archive)
    output = archive.tmp / "hook"
    output.mkdir()
    hook = recovery._ExpertProposal(plan, output, "test-run")
    parents = archive.cards.read_bytes()
    item = plan.projection.cards[0]
    calls = []

    def run_hook(message):
        hook(message)
        calls.append(message.card.model_copy(deep=True))

    class NativeFailure:
        def review(self, card, round):
            raise RuntimeError("Offline graph failure after source proposal")

    batch = card_graph_runner(
        {
            "cards": [item],
            "budgets": {
                item.card_id: Budget.from_config(item.card_id, recovery.GUARD, clock=lambda: 0.0)
            },
        },
        recovery.GUARD,
        reviewer=NativeFailure(),
        before_first_review_hook=run_hook,
    )
    assert len(calls) == 1 and calls[0].round == 1 and not calls[0].review_history
    assert len(calls[0].evidence_items) == 2
    assert batch["cards"][0].final_status == "escalated"
    assert batch["review_log"][0]["guard"] == "node_error"
    assert archive.cards.read_bytes() == parents


def test_real_sage_review_and_save_run_handoff_with_offline_native_reviewer(archive, monkeypatch):
    from sage_vllm_daily.agents.section import SectionClassifier
    from sage_vllm_daily.contracts.report_sections import ReportSectionAssignment
    from sage_vllm_daily.operators.review.review import ReviewAgentNode

    calls = []

    class OfflineNative:
        def review(self, candidate, round):
            calls.append(candidate.card_id)
            assert round == 1 and not candidate.review_history
            assert len(candidate.evidence_items) == 2
            return verdict(candidate)

    def classify(self, candidate):
        return candidate.model_copy(
            update={
                "report_section": ReportSectionAssignment(
                    section_id="decode",
                    reason="Offline candidate placement",
                    evidence_item_ids=[candidate.evidence_items[0].item_id],
                )
            }
        )

    monkeypatch.setattr(SectionClassifier, "verify", classify)
    monkeypatch.setattr(ReviewAgentNode, "make_agent", lambda self, message: OfflineNative())
    path = pending_result(archive, archive.tmp / "real-graph-output")
    assert set(calls) == set(archive.seed["targets"]) and len(calls) == 5
    native = path.parent.parent / "native"
    assert (native / "manifest.json").is_file()
    assert (native / "trace.jsonl").is_file()
    saved = json.loads((native / "manifest.json").read_bytes())
    assert saved["research_model_requests"] == 0
    assert saved["review_guard"]["max_tokens_per_card"] == 42000
    assert saved["initial_receipts_are_inherited_projection"] is True
    assert saved["kimi_or_summary_invoked"] is False


def native_outcomes(passed_ids, calls):
    def run(plan, output, config):
        calls.append(tuple(c.card_id for c in plan.projection.cards))
        native = synthetic_native(plan, output, config)
        rows = recovery._card_rows((native / "cards.jsonl").read_bytes())
        logs = [
            json.loads(line) for line in (native / "review_log.jsonl").read_bytes().splitlines()
        ]
        results = []
        for identity, (item, _) in rows.items():
            if identity in passed_ids:
                v = verdict(item, "pass")
                item = item.model_copy(
                    update={
                        "final_status": "passed",
                        "review_status": "auto_passed",
                        "review_history": [v],
                    }
                )
                next(row for row in logs if row["card_id"] == identity)["verdict"] = v.model_dump(
                    mode="json"
                )
            results.append(item)
        (native / "cards.jsonl").write_bytes(
            b"".join(c.model_dump_json().encode() + b"\n" for c in results)
        )
        (native / "review_log.jsonl").write_bytes(
            b"".join(json.dumps(row).encode() + b"\n" for row in logs)
        )
        return native

    return run


def previous_seed(archive, checkpoint):
    seed = copy.deepcopy(archive.seed)
    seed["previous_source_review"] = {
        "path": str(checkpoint),
        "sha256": sha((checkpoint / "merged/source-review-lineage.json").read_bytes()),
    }
    return seed


def previous_scope_stage(a, monkeypatch, *, sticky=False):
    """Synthetic prior true parent -> one native-supported false pending result."""
    from sage_vllm_daily.agents.paper_policy import PAPER_RELEVANCE_POLICY
    from sage_vllm_daily.review.rules import performance_signal

    rows = recovery._card_rows(a.cards.read_bytes())
    identity = next(iter(a.seed["targets"]))
    parent = rows[identity][0].model_copy(deep=True)
    parent.analysis = parent.analysis.model_copy(
        update={
            "relevant": True,
            "problem": "测试任务存在重复执行。",
            "mechanism": "Key idea：沿原文执行。\nDesign：\n1. 复核同版方法。",
            "evidence_quotes": ["Synthetic abstract."],
        }
    )
    if sticky:
        parent.revision_notes["scope"] = RevisionNote(
            status="cannot_fix", explanation="Synthetic sticky issue"
        )
    a.cards.write_bytes(
        b"".join(
            parent.model_dump_json().encode() + b"\n" if cid == identity else line
            for cid, (_, line) in rows.items()
        )
    )
    a.seed["parent_cards_sha256"] = sha(a.cards.read_bytes())
    a.seed["targets"][identity]["parent_line_sha256"] = sha(
        a.cards.read_bytes().splitlines(keepends=True)[0]
    )
    inventory = json.loads((a.parent / "daily-report/pr-inventory.json").read_bytes())
    inventory["cards_sha256"] = a.seed["parent_cards_sha256"]
    a.seed["parent_report"]["files_sha256"]["daily-report/pr-inventory.json"] = write_json(
        a.parent / "daily-report/pr-inventory.json", inventory
    )
    target = a.seed["targets"][identity]
    target["analysis_fields"] = {
        "relevant": False,
        "relevance_reason": "Only synthetic scientific codec execution is evaluated.",
    }
    body = a.sources / target["source"]["body"]
    body.write_text(
        body.read_text()
        .replace(
            "Synthetic whole section.",
            "Synthetic whole section. Throughput increases from 1 GB/s to 2 GB/s.",
        )
        .replace(
            "</body>",
            '<section id="S2"><h2>2 Scope</h2><p>Scientific codec scope.</p></section></body>',
        ),
        encoding="utf-8",
    )
    receipts = json.loads((a.sources / "acquisition.json").read_bytes())
    receipts[0].update(body_sha256=sha(body.read_bytes()), body_bytes=len(body.read_bytes()))
    a.seed["source_files"][body.name] = sha(body.read_bytes())
    a.seed["source_files"]["acquisition.json"] = write_json(
        a.sources / "acquisition.json", receipts
    )
    target["source"]["locators"] = ["S1", "S2"]
    items, _ = recovery.read_source_supplement(
        parent, a.sources, a.seed["source_files"], target["source"]
    )
    target["source_refs"][0].update(
        text_sha256=sha(items[0].text.encode()), fields=list(target["analysis_fields"])
    )

    def native(plan, output, config):
        path = native_outcomes(set(plan.targets) - {identity}, [])(plan, output, config)
        native_rows = recovery._card_rows((path / "cards.jsonl").read_bytes())
        current = native_rows[identity][0]
        signal, context = current.evidence_items[-2:]
        issue = ReviewIssue(
            card_id=identity,
            issue_id="temporary",
            field="relevance",
            claim="证据含性能测量：" + performance_signal(signal.text),
            issue_type="unsupported",
            severity="blocker",
            target="research",
            source="rule",
        )
        issue = issue.model_copy(update={"issue_id": "rule-" + issue.fingerprint})
        check = ClaimCheck(
            field="relevance",
            claim=recovery._canonical(
                {"relevant": False, "relevance_reason": current.analysis.relevance_reason}
            ).decode(),
            verdict="supported",
            evidence_item_ids=[current.evidence_items[0].item_id, signal.item_id, context.item_id],
        )
        stage_verdict = ReviewVerdict(
            card_id=identity, round=1, decision="revise", issues=[issue], claim_checks=[check]
        )
        terminal = stage_verdict.model_copy(
            update={
                "decision": "escalate",
                "escalate_reason": "max_rounds: synthetic safety ceiling",
            }
        )
        current = current.model_copy(update={"review_history": [terminal]})
        (path / "cards.jsonl").write_bytes(
            b"".join(
                current.model_dump_json().encode() + b"\n" if cid == identity else line
                for cid, (_, line) in native_rows.items()
            )
        )
        logs = [json.loads(line) for line in (path / "review_log.jsonl").read_bytes().splitlines()]
        record = next(row for row in logs if row["card_id"] == identity)
        record.update(
            verdict=terminal.model_dump(mode="json"),
            review_verdict=stage_verdict.model_dump(mode="json"),
        )
        (path / "review_log.jsonl").write_bytes(
            b"".join(json.dumps(row).encode() + b"\n" for row in logs)
        )
        (path / "trace.jsonl").write_text(
            json.dumps(
                {
                    "card_id": identity,
                    "round": 1,
                    "node": "ReviewAgentNode",
                    "kind": "llm",
                    "role": "review",
                    "model": CONFIG.model,
                    "status": "validated",
                    "tokens": 12,
                }
            )
            + "\n"
        )
        return path

    monkeypatch.setattr(recovery, "_run_native", native)
    first = pending_result(a, a.tmp / "scope-first")
    root = first.parent.parent
    seed = previous_seed(a, root)
    pending, line = recovery._card_rows((root / "native/cards.jsonl").read_bytes())[identity]
    signal, context = pending.evidence_items[-2:]

    def item_ref(item):
        return {
            "item_id": item.item_id,
            "locator": item.locator,
            "text_sha256": sha(item.text.encode()),
        }

    quote = "Scientific codec scope."
    seed["rule_applicability_parent"] = {
        "mode": "previous_pending",
        "lineage_sha256": seed["previous_source_review"]["sha256"],
        "native_cards_sha256": sha((root / "native/cards.jsonl").read_bytes()),
        "native_manifest_sha256": sha((root / "native/manifest.json").read_bytes()),
    }
    seed["rule_applicability"] = {
        "schema_version": "paper-rule-applicability/1",
        "reviewer": "Synthetic source auditor",
        "reviewed_at": NOW.isoformat(),
        "paper_policy_sha256": sha(PAPER_RELEVANCE_POLICY.encode()),
        "parent_cards_sha256": seed["rule_applicability_parent"]["native_cards_sha256"],
        "parent_report_manifest_sha256": seed["rule_applicability_parent"][
            "native_manifest_sha256"
        ],
        "entries": [
            {
                "card_id": identity,
                "parent_line_sha256": sha(line),
                "rule_fingerprint": pending.review_history[0].issues[0].fingerprint,
                "claim": pending.review_history[0].issues[0].claim,
                "rationale": "Synthetic source-bound scope finding.",
                "signal_item": item_ref(signal),
                "fulltext_context": item_ref(context)
                | {
                    "quote": quote,
                    "start": context.text.index(quote),
                    "end": context.text.index(quote) + len(quote),
                },
            }
        ],
    }
    return seed, root, identity


def reseal_scope_stage(seed, root):
    """Rebind a synthetic mutation to exercise semantic guards beyond file hashes."""
    lineage_path = root / "merged/source-review-lineage.json"
    lineage = json.loads(lineage_path.read_bytes())
    lineage["files_sha256"] = {
        p.relative_to(root).as_posix(): sha(p.read_bytes())
        for p in root.rglob("*")
        if p.is_file() and p != lineage_path
    }
    lineage["native_cards_sha256"] = sha((root / "native/cards.jsonl").read_bytes())
    lineage["merged_cards_sha256"] = sha((root / "merged/cards.jsonl").read_bytes())
    write_json(lineage_path, lineage)
    seed["previous_source_review"]["sha256"] = sha(lineage_path.read_bytes())
    seed["rule_applicability_parent"].update(
        lineage_sha256=sha(lineage_path.read_bytes()),
        native_cards_sha256=lineage["native_cards_sha256"],
        native_manifest_sha256=sha((root / "native/manifest.json").read_bytes()),
    )
    seed["rule_applicability"]["parent_cards_sha256"] = lineage["native_cards_sha256"]
    seed["rule_applicability"]["parent_report_manifest_sha256"] = seed["rule_applicability_parent"][
        "native_manifest_sha256"
    ]


def test_previous_pending_scope_uses_real_distinct_parent_and_reuses_passes(archive, monkeypatch):
    seed, root, identity = previous_scope_stage(archive, monkeypatch)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    monkeypatch.setattr(
        recovery, "_run_native", lambda *args: pytest.fail("CPU preflight cannot review")
    )
    plan = validate(archive, seed)
    assert plan.active_targets == (identity,) and len(plan.reused_rows) == 4
    assert plan.parent_rows[identity][0].analysis.relevant is True
    assert plan.previous_rows[identity][0].analysis.relevant is False
    assert plan.previous_usage[identity]["tokens"] == 212
    assert all(
        plan.parent_rows[cid][1] == line
        for cid, (_, line) in recovery._card_rows(archive.cards.read_bytes()).items()
    )
    applicability = recovery._applicability(plan, archive.tmp / "unused.jsonl")
    assert applicability.authorization["parent_cards_sha256"] != plan.seed["parent_cards_sha256"]
    assert list(applicability.entries) == [identity] and not (archive.tmp / "unused.jsonl").exists()
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize(
    "change",
    [
        "no_previous",
        "no_auth",
        "failed_native",
        "ancestor_hash",
        "cards_hash",
        "manifest_hash",
        "original_hash_disguise",
        "changed_pending_proposal",
        "passed_auth",
        "no_t7",
        "unsupported",
        "forged_t7",
        "no_abstract",
        "no_fulltext",
        "wrong_context",
        "no_call",
        "no_generic",
    ],
)
def test_previous_pending_scope_rejects_forged_or_ineligible_context(archive, monkeypatch, change):
    seed, root, identity = previous_scope_stage(archive, monkeypatch)
    if change == "no_previous":
        seed.pop("previous_source_review")
    elif change == "no_auth":
        seed.pop("rule_applicability")
    elif change == "failed_native":
        seed["previous_source_review"] = failed_reference(root)
    elif change in {"ancestor_hash", "cards_hash", "manifest_hash"}:
        key = {
            "ancestor_hash": "lineage_sha256",
            "cards_hash": "native_cards_sha256",
            "manifest_hash": "native_manifest_sha256",
        }[change]
        seed["rule_applicability_parent"][key] = "0" * 64
    elif change == "original_hash_disguise":
        seed["rule_applicability"]["parent_cards_sha256"] = seed["parent_cards_sha256"]
    elif change == "changed_pending_proposal":
        seed["targets"][identity]["source_refs"][0]["quote"] = "whole section."
    elif change == "passed_auth":
        seed["rule_applicability"]["entries"][0]["card_id"] = list(seed["targets"])[1]
    else:
        logs = [
            json.loads(line)
            for line in (root / "native/review_log.jsonl").read_bytes().splitlines()
        ]
        record = next(r for r in logs if r["card_id"] == identity)
        if change == "no_t7":
            record.pop("review_verdict")
        elif change in {"unsupported", "forged_t7"}:
            record["review_verdict"]["claim_checks"][0]["verdict"] = "unsupported"
            if change == "unsupported":
                record["verdict"]["claim_checks"][0]["verdict"] = "unsupported"
        elif change in {"no_abstract", "no_fulltext", "wrong_context"}:
            refs = record["review_verdict"]["claim_checks"][0]["evidence_item_ids"]
            selected = (
                refs[1:]
                if change == "no_abstract"
                else refs[:1]
                if change == "no_fulltext"
                else refs[:2]
            )
            record["review_verdict"]["claim_checks"][0]["evidence_item_ids"] = selected
            record["verdict"]["claim_checks"][0]["evidence_item_ids"] = selected
        elif change == "no_generic":
            record["verdict"]["issues"] = []
            record["review_verdict"]["issues"] = []
        if change not in {"no_t7", "forged_t7", "no_call"}:
            for name in ("native/cards.jsonl", "merged/cards.jsonl"):
                rows = recovery._card_rows((root / name).read_bytes())
                c = rows[identity][0].model_copy(
                    update={"review_history": [ReviewVerdict.model_validate(record["verdict"])]}
                )
                (root / name).write_bytes(
                    b"".join(
                        c.model_dump_json().encode() + b"\n" if cid == identity else line
                        for cid, (_, line) in rows.items()
                    )
                )
            seed["rule_applicability"]["entries"][0]["parent_line_sha256"] = sha(
                recovery._card_rows((root / "native/cards.jsonl").read_bytes())[identity][1]
            )
        (root / "native/review_log.jsonl").write_bytes(
            b"".join(json.dumps(r).encode() + b"\n" for r in logs)
        )
        if change == "no_call":
            (root / "native/trace.jsonl").write_bytes(b"")
        reseal_scope_stage(seed, root)
    monkeypatch.setattr(
        recovery, "_run_native", lambda *args: pytest.fail("must reject before native")
    )
    with pytest.raises(ValueError):
        validate(archive, seed)


def test_previous_pending_keeps_original_cannot_fix_boundary(archive, monkeypatch):
    seed, _, _ = previous_scope_stage(archive, monkeypatch, sticky=True)
    with pytest.raises(ValueError, match="exact generic rule"):
        validate(archive, seed)


def test_pending_stage_is_sealed_and_resume_only_reviews_unresolved_targets(archive, monkeypatch):
    calls = []
    identities = tuple(archive.seed["targets"])
    monkeypatch.setattr(recovery, "_run_native", native_outcomes(set(identities[:2]), calls))
    first = pending_result(archive, archive.tmp / "first")
    original = first.read_bytes()
    first_rows = recovery._card_rows(original)
    seed = previous_seed(archive, first.parent.parent)
    plan = validate(archive, seed)
    assert plan.active_targets == identities[2:] and tuple(plan.reused_rows) == identities[:2]
    assert len(plan.projection.cards) == 3 and len(plan.projection.snapshot.events) == 32
    monkeypatch.setattr(recovery, "_run_native", native_outcomes(set(identities), calls))
    second = recovery.resume_source_review(
        archive.cards,
        archive.initial,
        archive.parent,
        archive.collection,
        seed,
        archive.tmp / "second",
        CONFIG,
    )
    assert calls == [identities, identities[2:]]
    rows = recovery._card_rows(second.read_bytes())
    assert all(rows[cid][1] == first_rows[cid][1] for cid in identities[:2])
    assert first.read_bytes() == original
    lineage = json.loads((second.parent / "source-review-lineage.json").read_bytes())
    assert all(lineage["cumulative_usage"][cid]["tokens"] == 212 for cid in identities[:2])
    assert all(lineage["cumulative_usage"][cid]["tokens"] == 224 for cid in identities[2:])
    # A third stage can reuse all five real passes without opening any reviewer.
    again = previous_seed(archive, second.parent.parent)
    monkeypatch.setattr(
        recovery, "_run_native", lambda *args: pytest.fail("no native call is needed")
    )
    third = recovery.resume_source_review(
        archive.cards,
        archive.initial,
        archive.parent,
        archive.collection,
        again,
        archive.tmp / "third",
        CONFIG,
    )
    assert third.read_bytes() == second.read_bytes()


@pytest.mark.parametrize(
    "change", ["file", "lineage_sha", "changed_pass", "changed_source", "missing_file"]
)
def test_previous_checkpoint_reuse_rejects_mutation_before_native(archive, monkeypatch, change):
    identities = tuple(archive.seed["targets"])
    monkeypatch.setattr(recovery, "_run_native", native_outcomes({identities[0]}, []))
    first = pending_result(archive, archive.tmp / "first")
    seed = previous_seed(archive, first.parent.parent)
    if change == "file":
        (first.parent.parent / "native/trace.jsonl").write_text("{}\n", encoding="utf-8")
    elif change == "lineage_sha":
        seed["previous_source_review"]["sha256"] = "0" * 64
    elif change == "changed_pass":
        target = seed["targets"][identities[0]]
        target["source_refs"][0]["quote"] = "whole section."
    elif change == "changed_source":
        seed["source_files"]["acquisition.json"] = "0" * 64
    else:
        (first.parent.parent / "native/manifest.json").unlink()
    with pytest.raises(ValueError):
        validate(archive, seed)


@pytest.fixture
def failed_native_archive(archive):
    plan = validate(archive)
    identities = tuple(plan.targets)
    root = archive.tmp / "failed-native-stage"
    root.mkdir()
    write_json(root / "seed.json", plan.seed)
    native_outcomes({identities[0], identities[1], identities[4]}, [])(plan, root, CONFIG)
    identity = identities[2]
    initial = next(c for c in plan.initial.cards if c.card_id == identity)
    v = ReviewVerdict(
        card_id=identity,
        round=1,
        decision="escalate",
        issues=[],
        claim_checks=[],
        escalate_reason="node_error: ReviewAgentNode (ValidationError)",
    )
    failed = initial.model_copy(
        update={
            "round": 1,
            "final_status": "escalated",
            "review_status": "escalated",
            "review_history": [v],
        }
    )
    rows = recovery._card_rows((root / "native/cards.jsonl").read_bytes())
    (root / "native/cards.jsonl").write_bytes(
        b"".join(
            failed.model_dump_json().encode() + b"\n" if cid == identity else line
            for cid, (_, line) in rows.items()
        )
    )
    logs = [
        json.loads(line) for line in (root / "native/review_log.jsonl").read_bytes().splitlines()
    ]
    for index, row in enumerate(logs):
        if row["card_id"] == identity:
            logs[index] = {
                "card_id": identity,
                "round": 1,
                "verdict": v.model_dump(mode="json"),
                "before": initial.model_copy(update={"round": 1}).model_dump(mode="json"),
                "after": failed.model_dump(mode="json"),
                "added_evidence": [],
                "guard": "node_error",
                "usage": {"tokens": 0, "tool_calls": 2, "seconds": 0.015},
            }
    (root / "native/review_log.jsonl").write_bytes(
        b"".join(json.dumps(row).encode() + b"\n" for row in logs)
    )
    (root / "native/trace.jsonl").write_text(
        json.dumps(
            {
                "card_id": identity,
                "round": 1,
                "kind": "graph_node",
                "status": "escalated",
                "node": "ReviewAgentNode",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stem = identity.removeprefix("arxiv:").replace("@", "")
    (root / (stem + "-proposal.json")).unlink()
    (root / (stem + "-source.json")).unlink()
    write_json(
        root / "failure.json",
        {
            "schema_version": recovery.SCHEMA,
            "status": "failed_unapproved",
            "error_type": "SourceReviewError",
            "native_approval": False,
        },
    )
    return root, identities


def failed_reference(root):
    files = {
        path.relative_to(root).as_posix(): sha(path.read_bytes())
        for path in root.rglob("*")
        if path.is_file()
    }
    return {
        "mode": "failed_native",
        "path": str(root),
        "files_sha256": files,
        "sha256": sha(recovery._canonical(files)),
    }


def test_failed_native_recovery_reuses_three_passes_and_preserves_node_error_cost(
    archive, failed_native_archive, monkeypatch
):
    root, identities = failed_native_archive
    seed = copy.deepcopy(archive.seed)
    seed["previous_source_review"] = failed_reference(root)
    original = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    plan = validate(archive, seed)
    assert plan.active_targets == identities[2:4]
    assert set(plan.reused_rows) == {identities[0], identities[1], identities[4]}
    assert plan.previous_usage[identities[2]]["tokens"] == 200
    assert plan.previous_usage[identities[2]]["tool_calls"] == 4
    assert plan.previous_usage[identities[3]]["tokens"] == 212
    calls = []
    native = native_outcomes(set(identities), calls)

    def check_descriptor(plan, output, config):
        descriptor = json.loads((output / "previous-source-review.json").read_bytes())
        assert descriptor["new_approval_granted"] is False
        assert descriptor["pending_targets"] == list(identities[2:4])
        return native(plan, output, config)

    monkeypatch.setattr(recovery, "_run_native", check_descriptor)
    result = recovery.resume_source_review(
        archive.cards,
        archive.initial,
        archive.parent,
        archive.collection,
        seed,
        archive.tmp / "recovered-failed-native",
        CONFIG,
    )
    assert calls == [identities[2:4]]
    assert {path: path.read_bytes() for path in original} == original
    lineage = json.loads((result.parent / "source-review-lineage.json").read_bytes())
    assert lineage["cumulative_usage"][identities[2]]["tokens"] == 212
    assert lineage["cumulative_usage"][identities[2]]["tool_calls"] == 6
    assert lineage["cumulative_usage"][identities[3]]["tokens"] == 224
    # Existing sealed-checkpoint reuse must replay this explicit failed ancestor.
    assert not validate(archive, previous_seed(archive, result.parent.parent)).active_targets


@pytest.mark.parametrize(
    "change",
    [
        "fake_pass",
        "missing_map_file",
        "changed_pass",
        "bad_hash",
        "wrong_parent",
        "fake_node_error",
        "changed_initial",
        "used_tokens",
    ],
)
def test_failed_native_adoption_rejects_forgery_or_incomplete_archives(
    archive, failed_native_archive, change
):
    root, identities = failed_native_archive
    seed = copy.deepcopy(archive.seed)
    if change == "wrong_parent":
        old = json.loads((root / "seed.json").read_bytes())
        old["initial_checkpoint"]["sha256"] = "0" * 64
        write_json(root / "seed.json", old)
    elif change in {"fake_pass", "fake_node_error", "changed_initial", "used_tokens"}:
        rows = recovery._card_rows((root / "native/cards.jsonl").read_bytes())
        logs = [
            json.loads(line)
            for line in (root / "native/review_log.jsonl").read_bytes().splitlines()
        ]
        item = rows[identities[2]][0]
        log = next(row for row in logs if row["card_id"] == identities[2])
        if change == "fake_pass":
            v = verdict(item, "pass")
            item = item.model_copy(
                update={
                    "review_history": [v],
                    "final_status": "passed",
                    "review_status": "auto_passed",
                }
            )
            log["verdict"] = v.model_dump(mode="json")
        elif change == "fake_node_error":
            log["guard"] = "max_rounds"
        elif change == "changed_initial":
            item = item.model_copy(
                update={
                    "analysis": item.analysis.model_copy(
                        update={"relevance_reason": "Changed error input"}
                    )
                }
            )
            log["after"] = item.model_dump(mode="json")
        else:
            log["usage"]["tokens"] = 1
        (root / "native/cards.jsonl").write_bytes(
            b"".join(
                item.model_dump_json().encode() + b"\n" if cid == item.card_id else line
                for cid, (_, line) in rows.items()
            )
        )
        (root / "native/review_log.jsonl").write_bytes(
            b"".join(json.dumps(row).encode() + b"\n" for row in logs)
        )
    elif change == "changed_pass":
        seed["targets"][identities[0]]["source_refs"][0]["quote"] = "whole section."
    reference = failed_reference(root)
    if change == "missing_map_file":
        reference["files_sha256"].pop("native/trace.jsonl")
        reference["sha256"] = sha(recovery._canonical(reference["files_sha256"]))
    elif change == "bad_hash":
        reference["sha256"] = "0" * 64
    seed["previous_source_review"] = reference
    with pytest.raises(ValueError):
        validate(archive, seed)
