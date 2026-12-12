"""The stdlib gate rechecks every old alert instead of trusting ready labels."""

import ast
import copy
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from docx import Document
from test_coverage_arxiv_announcements import file_fixture, gate, put
from test_coverage_paper_relations import relation_fixture
from test_reader_publication import resolutions
from test_upstream_resolution_stage import generator, reply_for

from sage_vllm_daily.daily_report import publication
from sage_vllm_daily.daily_report.publication import (
    decide_publication,
    receipt_from_native,
    upstream_history_hash,
)
from sage_vllm_daily.daily_report.reader_delivery import (
    ReaderReviewProtocol,
    _validate_display_evidence,
    _validate_independent_display,
)
from sage_vllm_daily.review.profile import ReportProfile

ROOT = Path(__file__).resolve().parents[1]


def test_standalone_display_evidence_rules_cannot_drift_from_native():
    sync = runpy.run_path(str(ROOT / "scripts/sync_coverage_evidence.py"))
    deployed = (ROOT / "deploy/daily-report/coverage_gate.py").read_text("utf-8")
    mirror = deployed.split(sync["BEGIN"], 1)[1].split(sync["END"], 1)[0]
    assert ast.dump(ast.parse(mirror)) == ast.dump(ast.parse(sync["mirrored_evidence_source"]()))
    assert gate._EvidenceProfile.glossary == ReportProfile().glossary


@pytest.mark.parametrize(
    ("text", "source", "diagnostic"),
    [
        ("延迟为999999毫秒。", "Latency is 12 ms.", "number_mismatch"),
        ("延迟为12毫秒。", "Latency is 12 ms.", None),
        ("耗时约1.2毫秒。", "Latency is 1.234 ms.", None),
        ("耗时约1.2毫秒。", "Latency is 2.234 ms.", "number_mismatch"),
        ("延迟下降25%。", "Latency: baseline 40 ms -> 30 ms.", None),
        ("延迟提升2倍。", "Latency: baseline 20 ms -> 10 ms.", None),
        ("延迟下降12.5%。", "Latency change is -12.5%.", None),
        ("处理2.5万次。", "Processed 25 k times.", None),
        ("采用Qwen3和FP8。", "A model identifier is not a measurement.", None),
        ("在A100上测试。", "Measured on H100.", "fact_conflict"),
        ("在gfx942上测试。", "Measured on gfx942.", None),
        ("性能提升三倍。", "The speedup is not exactly threefold.", "number_mismatch"),
        ("性能提升三倍。", "The speedup is between two and threefold.", "number_mismatch"),
        ("延迟降低三倍，内存降低十倍。", "threefold and tenfold reductions", None),
        # The native validator permits inheritance within the cited archive.
        ("延迟为12毫秒。", "A result follows.\n\nLatency is 12 ms.", None),
    ],
)
def test_standalone_evidence_matches_native_quantities_devices_and_archive_scope(
    text, source, diagnostic
):
    # Another archive must never supply the invented measurement or device.
    sources = {"cited": source, "uncited": "999999 ms on A100."}
    quote = source.splitlines()[0]
    citations = [{"source_id": "cited", "quote": quote, "start": 0, "end": len(quote)}]
    if diagnostic:
        with pytest.raises(ReaderReviewProtocol, match="^" + diagnostic + "$"):
            _validate_display_evidence(text, citations, sources)
        with pytest.raises(gate._claim_ReaderReviewProtocol, match="^" + diagnostic + "$"):
            gate._claim_validate_display_evidence(text, citations, sources)
    else:
        _validate_display_evidence(text, citations, sources)
        gate._claim_validate_display_evidence(text, citations, sources)


@pytest.mark.parametrize("separate_archive", [False, True])
def test_independent_displays_keep_the_native_same_archive_boundary(separate_archive):
    fields = {field: "测试说明。" for field in gate.PAPER_FIELDS}
    fields["effects_and_limits"] = "延迟为12毫秒。内存为42GB。"
    sources = {"body": "Latency is 12 ms. Memory is 42 GB.", "other": "Memory is 42 GB."}
    citation = {
        "source_id": "body",
        "quote": sources["body"],
        "start": 0,
        "end": len(sources["body"]),
    }
    other = {
        "source_id": "other",
        "quote": sources["other"],
        "start": 0,
        "end": len(sources["other"]),
    }
    anchors = []
    for index, quote in enumerate(("延迟为12毫秒。", "内存为42GB。")):
        start = fields["effects_and_limits"].index(quote)
        anchors.append(
            dict(
                field="effects_and_limits",
                quote=quote,
                start=start,
                end=start + len(quote),
                citations=[other if index and separate_archive else citation],
            )
        )
    receipt = {
        "fields": {field: {"ok": True, "citations": [citation]} for field in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": fields["effects_and_limits"],
                "citations": [citation, other] if separate_archive else [citation],
                "display_anchors": anchors,
            }
        ],
    }
    if separate_archive:
        with pytest.raises(ReaderReviewProtocol, match="reader_review_source_mismatch"):
            _validate_independent_display(anchors, fields, sources)
        with pytest.raises(gate.CoverageError, match="display/source evidence differs"):
            gate._paper_upstream_checks(receipt, fields, sources)
    else:
        _validate_independent_display(anchors, fields, sources)
        checks = gate._paper_upstream_checks(receipt, fields, sources)
        assert checks["fact:1"] == {"effects_and_limits"}


def test_standalone_upstream_contract_cannot_drift_from_native_publication():
    assert gate._KNOWN_UPSTREAM_DIAGNOSTICS == publication._CATEGORIES.keys()
    assert gate._ALERT_FIELDS == publication._ALERT_FIELDS
    assert gate._PAPER_READER_VERSION == publication.READER_VALIDATOR_VERSION
    card = {
        "final_status": "escalated",
        "review_history": [
            {
                "escalate_reason": "node_error: details",
                "issues": [
                    {
                        "issue_type": "number_mismatch",
                        "field": "performance",
                        "claim": "wrong",
                        "severity": "major",
                    },
                    {
                        "issue_type": "format",
                        "field": "format",
                        "claim": "minor",
                        "severity": "minor",
                    },
                ],
                "claim_checks": [
                    {"field": "conditions", "claim": "unbound", "verdict": "unsupported"}
                ],
            },
            {"escalate_reason": "budget: old", "issues": [], "claim_checks": []},
        ],
    }
    expected = {
        a.alert_id: {"code": a.diagnostic.code, "field": a.field, "claim": a.claim}
        for a in publication.upstream_alerts(card)
    }
    assert gate._paper_upstream_alerts(card) == expected
    assert gate._sha(
        json.dumps(card, ensure_ascii=False, sort_keys=True).encode()
    ) == upstream_history_hash(card)


def resolved_fixture(tmp_path):
    values, fields, sources, _ = relation_fixture(tmp_path)
    _, collection, cards, report, deliveries = values
    identity = next(iter(deliveries))
    card = cards[0]
    card.update(final_status="escalated", review_status="escalated")
    card["review_history"] = [
        {
            "escalate_reason": "node_error: historical INITIAL node failed",
            "issues": [
                {
                    "issue_type": "number_mismatch",
                    "field": "performance",
                    "claim": "旧稿错误的数字",
                    "severity": "major",
                }
            ],
            "claim_checks": [],
        }
    ]
    receipt = deliveries[identity]["receipt"]
    receipt.update(
        upstream_history_hash=upstream_history_hash(card), upstream_resolutions=resolutions(card)
    )
    decision = decide_publication(
        identity,
        receipt_from_native(receipt, fields, sources, upstream_card=card),
        fields,
        sources,
        upstream_card=card,
    )
    assert decision.status == "ready"
    decisions = publication.aggregate_publication([decision]).model_dump(mode="json")
    return dict(
        collection=collection,
        cards=cards,
        report=report,
        deliveries=deliveries,
        manifest={"handoff_mode": "source_bound_reader"},
        publication_decisions=decisions,
    )


def test_resolved_escalated_paper_keeps_initial_frozen_and_passes_both_gates(tmp_path):
    data = resolved_fixture(tmp_path)
    before = copy.deepcopy(data)
    assert gate._paper_coverage(**data)["paper_counts"]["included"] == 1
    assert data == before


@pytest.mark.parametrize(
    ("stop", "field", "claim"),
    [
        pytest.param("unanchored_repair", "performance", "旧稿错误的数字", id="2612.07395-stop"),
        pytest.param("relevance_disputed", "relevance", "relevance", id="2612.06368-relevance"),
        pytest.param("node_error", "report_section", "report_section", id="vllm-69994-section"),
        pytest.param(
            "unanchored_repair",
            "format",
            "format: missing required 'performance' field",
            id="vllm-ascend-24855-performance",
        ),
    ],
)
def test_attempt7_legacy_alerts_pass_native_and_isolated_gate(tmp_path, stop, field, claim):
    data = resolved_fixture(tmp_path)
    card = data["cards"][0]
    history = card["review_history"][0]
    history["escalate_reason"] = stop
    history["issues"][0].update(
        issue_type="relevance_disputed" if field == "relevance" else "format",
        field=field,
        claim=claim,
    )
    identity, delivery = next(iter(data["deliveries"].items()))
    fields = delivery["final"]
    sources = gate._paper_sources(
        card, data["collection"]["records"][0], abstract_locator=card["event"]["url"]
    )
    reply = reply_for(card, fields, sources)
    # Stops have empty claims; only a nonempty, absent old schema claim may use this basis.
    if field != "performance":
        reply["upstream_resolutions"][1]["basis"] = "not_in_display"
    model, flash, deep = generator(reply)
    before = copy.deepcopy(data)
    receipt = model.resolve_upstream_alerts(
        identity, delivery["receipt"], fields, sources, upstream_card=card
    )
    assert data == before and len(flash.calls) == 1 and not deep.calls
    delivery["receipt"] = receipt
    decision = decide_publication(
        identity,
        receipt_from_native(receipt, fields, sources, upstream_card=card),
        fields,
        sources,
        upstream_card=card,
    )
    assert decision.status == "ready"
    data["publication_decisions"] = publication.aggregate_publication([decision]).model_dump(
        mode="json"
    )
    assert gate._paper_coverage(**data)["paper_counts"]["included"] == 1
    payload = tmp_path / "legacy.json"
    payload.write_text(json.dumps(data), encoding="utf-8")
    code = (
        "import json,runpy,sys; from pathlib import Path; "
        "gate=runpy.run_path(sys.argv[1]); "
        "assert gate['_paper_coverage'](**json.loads(Path(sys.argv[2]).read_bytes()))['paper_counts']['included']==1; "
        "assert 'pydantic' not in sys.modules and 'sage_vllm_daily' not in sys.modules"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            str(ROOT / "deploy/daily-report/coverage_gate.py"),
            str(payload),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "fault",
    [
        "condition_missing",
        "content_conflict",
        "missing_condition_support",
        "unsupported_current_number",
        "claim_still_displayed",
        "empty_claim",
        "empty_checks",
        "partial_stop",
    ],
)
def test_legacy_resolution_cannot_hide_current_content_or_missing_support(tmp_path, fault):
    data = resolved_fixture(tmp_path)
    card = data["cards"][0]
    identity, delivery = next(iter(data["deliveries"].items()))
    fields, receipt = delivery["final"], delivery["receipt"]
    issue = card["review_history"][0]["issues"][0]
    if fault in {
        "condition_missing",
        "content_conflict",
        "missing_condition_support",
        "unsupported_current_number",
    }:
        missing = fault in {"condition_missing", "missing_condition_support"}
        issue["issue_type"] = "condition_missing" if missing else "fact_conflict"
        issue["field"] = "conditions" if missing else "performance"
    else:
        issue.update(issue_type="format", field="report_section", claim="report_section")
    receipt["upstream_resolutions"] = resolutions(card)
    row = receipt["upstream_resolutions"][1]
    if fault in {"condition_missing", "content_conflict"}:
        row["status"] = "unresolved" if fault == "condition_missing" else "still_applicable"
    elif fault == "missing_condition_support":
        receipt["fields"]["optimization"].update(
            ok=False, diagnostic_code="condition_missing", note="当前方法仍缺少来源要求的实验条件。"
        )
    elif fault == "unsupported_current_number":
        fields["effects_and_limits"] += "延迟为999999毫秒。"
        receipt["fields_sha256"] = gate._reader_hash(fields)
        data["report"][identity]["content"].update(fields)
    elif fault == "partial_stop":
        receipt["upstream_resolutions"][0]["claim_check_ids"] = ["field:title_zh"]
    else:
        row["basis"] = "not_in_display"
        if fault == "claim_still_displayed":
            issue["claim"] = fields["problem"]
        elif fault == "empty_claim":
            issue["claim"] = ""
        else:
            row["claim_check_ids"] = []
    receipt["upstream_history_hash"] = upstream_history_hash(card)
    sources = gate._paper_sources(
        card, data["collection"]["records"][0], abstract_locator=card["event"]["url"]
    )
    decision = decide_publication(
        identity,
        receipt_from_native(receipt, fields, sources, upstream_card=card),
        fields,
        sources,
        upstream_card=card,
    )
    assert decision.status != "ready" and decision.unresolved_alert_ids
    # Keep the old forged-ready decision to ensure the gate checks the evidence itself.
    with pytest.raises(gate.CoverageError):
        gate._paper_coverage(**data)


def scheduler_bundle(tmp_path, data):
    """A complete offline bundle for the unmodified scheduler's actual gate."""
    report, day_root, archive = file_fixture(tmp_path / "files")
    manifest = json.loads((report / "manifest.json").read_bytes())
    manifest.update(data["manifest"])
    for name, value in (
        ("reader-delivery.json", data["deliveries"]),
        ("publication-decisions.json", data["publication_decisions"]),
    ):
        manifest["artifacts"][name] = put(report / name, value)
    raw = b"".join(json.dumps(card).encode() + b"\n" for card in data["cards"])
    (report / "cards.jsonl").write_bytes(raw)
    manifest["artifacts"]["cards.jsonl"] = gate._sha(raw)
    rendered = json.loads((report / "report.json").read_bytes())
    rendered.update(schema_version="daily-report/0.4", synthetic=False)
    entry = rendered["chapters"][0]["groups"][0]["entries"][0]
    entry.update(card=next(iter(data["report"].values())), number=1)
    manifest["artifacts"]["report.json"] = put(report / "report.json", rendered)
    # Supply a readable six-file export so this fixture reaches the evidence gate.
    text = entry["card"]["content"]["effects_and_limits"]
    document = Document()
    document.add_paragraph(text)
    document.save(report / "report.docx")
    (report / "report.md").write_text(text, encoding="utf-8")
    manifest["artifacts"]["numbers.json"] = put(report / "numbers.json", {"fixture": [1]})
    for name in ("flow.svg", "flow.png"):
        (report / name).write_bytes(b"offline gate regression sentinel")
    for name in ("report.docx", "report.md", "flow.svg", "flow.png"):
        manifest["artifacts"][name] = gate._sha((report / name).read_bytes())
    scheduler = runpy.run_path(str(ROOT / "deploy/daily-report/scheduler.py"))
    manifest.update(
        schema_version="daily-report-run/0.1",
        status="completed_program_checks",
        stage="export_checks",
        synthetic=False,
        analysis_failures=0,
        writing_failures=0,
        title_failures=0,
        provisional_locations=0,
        checks={key: "passed" for key in scheduler["REQUIRED_CHECKS"]},
        reader_entries_completed=1,
        reader_delivery={"verified": 1, "needs_revision": 0, "unverified": 0},
    )
    put(report / "manifest.json", manifest)
    day = rendered["day"]
    archived_copy = day_root / "collections" / day / "fixture"
    archived_copy.parent.mkdir(parents=True)
    shutil.copytree(archive, archived_copy)
    assembly = tmp_path / "assembly"
    scheduler_report = assembly / day / "live-regression" / "daily-report"
    scheduler_report.parent.mkdir(parents=True)
    shutil.copytree(report, scheduler_report)
    assert all(
        gate._sha((report / name).read_bytes()) == checksum
        for name, checksum in manifest["artifacts"].items()
    )
    return report, day_root, archive, scheduler, assembly, day


@pytest.mark.parametrize("tamper", [None, "fact", "display"])
def test_unanchored_claims_fail_native_memory_file_and_real_scheduler_gates(tmp_path, tamper):
    data = resolved_fixture(tmp_path / "bound")
    identity, delivery = next(iter(data["deliveries"].items()))
    receipt, fields = delivery["receipt"], delivery["final"]
    sources = gate._paper_sources(
        data["cards"][0],
        data["collection"]["records"][0],
        abstract_locator=data["cards"][0]["event"]["url"],
    )
    if tamper == "fact":
        receipt["key_facts"][0]["fact"] += " 延迟为999999毫秒。"
    elif tamper == "display":
        fields["effects_and_limits"] += " 延迟为999999毫秒。"
        data["report"][identity]["content"].update(fields)
        receipt["fields_sha256"] = gate._reader_hash(fields)
        receipt["key_facts"][0]["display_quote"] = fields["effects_and_limits"]
        relation = receipt["paper_relations"]
        relation["fields_sha256"] = gate._reader_hash(fields)
        for key, check in relation["checks"].items():
            check["display_quote"] = fields[gate.PAPER_RELATIONS[key]]
    decision = decide_publication(
        identity,
        receipt_from_native(receipt, fields, sources, upstream_card=data["cards"][0]),
        fields,
        sources,
        upstream_card=data["cards"][0],
    )
    bundle = scheduler_bundle(tmp_path, data)
    report, day_root, archive, scheduler, assembly, day = bundle
    if tamper is None:
        assert decision.status == "ready"
        assert gate._paper_coverage(**data)["paper_counts"]["included"] == 1
        assert (
            gate.validate_coverage_files(report, day_root, archive)["paper_counts"]["included"] == 1
        )
        result = scheduler["check_program_output"](assembly, day, day_root, require_arxiv=True)
        assert result["candidate_coverage_proof"]["paper_counts"]["included"] == 1
    else:
        assert decision.status == "expert_required"
        assert any(reason.startswith("number_mismatch:") for reason in decision.reasons)
        with pytest.raises(gate.CoverageError, match="unsupported (fact|field)"):
            gate._paper_coverage(**data)
        with pytest.raises(gate.CoverageError, match="unsupported (fact|field)"):
            gate.validate_coverage_files(report, day_root, archive)
        with pytest.raises(scheduler["GateError"], match="Candidate coverage.*unsupported"):
            scheduler["check_program_output"](assembly, day, day_root, require_arxiv=True)


@pytest.mark.parametrize(
    "fault",
    [
        "missing_decision",
        "wrong_schema",
        "wrong_bucket",
        "not_ready",
        "reasons",
        "duplicate_decision",
        "no_history_hash",
        "history_hash",
        "missing_alert",
        "extra_alert",
        "duplicate_alert",
        "unresolved",
        "claim_id",
        "claim_ids_object",
        "no_claim",
        "source_offset",
        "source_quote",
        "display_quote",
        "display_offset",
        "unknown_diagnostic",
        "body_fields_hash",
        "relations",
        "wrong_mode",
        "not_relevant",
    ],
)
def test_forged_ready_or_unresolved_history_still_raises_coverage_error(tmp_path, fault):
    data = resolved_fixture(tmp_path)
    receipt = next(iter(data["deliveries"].values()))["receipt"]
    decision = data["publication_decisions"]["ready_items"][0]
    if fault == "missing_decision":
        data["publication_decisions"] = None
    elif fault == "wrong_schema":
        data["publication_decisions"]["schema_version"] = "unknown"
    elif fault == "wrong_bucket":
        data["publication_decisions"]["ready_items"] = []
        data["publication_decisions"]["blocked_items"] = [decision]
    elif fault == "not_ready":
        decision["status"] = "blocked"
    elif fault == "reasons":
        decision["reasons"] = ["upstream_alert_unresolved:review:1:stop"]
    elif fault == "duplicate_decision":
        data["publication_decisions"]["blocked_items"] = [decision]
    elif fault == "no_history_hash":
        receipt.pop("upstream_history_hash")
    elif fault == "history_hash":
        receipt["upstream_history_hash"] = "0" * 64
    elif fault == "missing_alert":
        receipt["upstream_resolutions"].pop()
    elif fault in {"extra_alert", "duplicate_alert"}:
        receipt["upstream_resolutions"].append(copy.deepcopy(receipt["upstream_resolutions"][0]))
        if fault == "extra_alert":
            receipt["upstream_resolutions"][-1]["alert_id"] = "invented"
    elif fault == "unresolved":
        receipt["upstream_resolutions"][0]["status"] = "still_applicable"
    elif fault == "claim_id":
        receipt["upstream_resolutions"][0]["claim_check_ids"] = ["fact:999"]
    elif fault == "claim_ids_object":
        receipt["upstream_resolutions"][0]["claim_check_ids"] = {
            "field:" + field: True for field in gate.PAPER_FIELDS
        }
    elif fault == "no_claim":
        receipt["upstream_resolutions"][0]["claim_check_ids"] = []
    elif fault == "source_offset":
        receipt["fields"]["problem"]["citations"][0]["start"] += 1
    elif fault == "source_quote":
        receipt["fields"]["problem"]["citations"][0]["quote"] += "fake"
    elif fault == "display_quote":
        receipt["key_facts"][0]["display_quote"] = "fake"
    elif fault == "display_offset":
        fact = receipt["key_facts"][0]
        fact["display_anchors"] = [
            {
                "field": fact["display_field"],
                "quote": fact["display_quote"],
                "start": 1,
                "end": 1 + len(fact["display_quote"]),
                "citations": fact["citations"],
            }
        ]
    elif fault == "unknown_diagnostic":
        data["cards"][0]["review_history"][0]["escalate_reason"] = "unknown_rule"
        receipt["upstream_history_hash"] = upstream_history_hash(data["cards"][0])
    elif fault == "body_fields_hash":
        receipt["fields_sha256"] = "0" * 64
    elif fault == "relations":
        receipt.pop("paper_relations")
    elif fault == "wrong_mode":
        data["manifest"]["handoff_mode"] = "legacy_typed_input"
    elif fault == "not_relevant":
        data["cards"][0]["analysis"]["relevant"] = False
    with pytest.raises(gate.CoverageError):
        gate._paper_coverage(**data)


def test_resolved_paper_gate_executes_with_only_stdlib(tmp_path):
    payload = tmp_path / "input.json"
    payload.write_text(json.dumps(resolved_fixture(tmp_path)), encoding="utf-8")
    code = (
        "import json,runpy,sys; from pathlib import Path; "
        "gate=runpy.run_path(sys.argv[1]); "
        "print(json.dumps(gate['_paper_coverage'](**json.loads(Path(sys.argv[2]).read_bytes())))); "
        "assert 'pydantic' not in sys.modules and 'sage_vllm_daily' not in sys.modules"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            code,
            str(ROOT / "deploy/daily-report/coverage_gate.py"),
            str(payload),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["paper_counts"]["included"] == 1


@pytest.mark.parametrize("missing", [False, True])
def test_file_api_requires_sealed_colocated_publication_decisions(tmp_path, missing):
    report, day, archive = file_fixture(tmp_path / "files")
    data = resolved_fixture(tmp_path / "bound")
    manifest = json.loads((report / "manifest.json").read_bytes())
    manifest.update(data["manifest"])
    manifest["artifacts"]["reader-delivery.json"] = put(
        report / "reader-delivery.json", data["deliveries"]
    )
    raw = b"".join(json.dumps(card).encode() + b"\n" for card in data["cards"])
    (report / "cards.jsonl").write_bytes(raw)
    manifest["artifacts"]["cards.jsonl"] = gate._sha(raw)
    rendered = json.loads((report / "report.json").read_bytes())
    rendered["chapters"][0]["groups"][0]["entries"][0]["card"] = next(iter(data["report"].values()))
    manifest["artifacts"]["report.json"] = put(report / "report.json", rendered)
    if not missing:
        manifest["artifacts"]["publication-decisions.json"] = put(
            report / "publication-decisions.json", data["publication_decisions"]
        )
    put(report / "manifest.json", manifest)
    if missing:
        with pytest.raises(gate.CoverageError):
            gate.validate_coverage_files(report, day, archive)
    else:
        assert gate.validate_coverage_files(report, day, archive)["paper_counts"]["included"] == 1
