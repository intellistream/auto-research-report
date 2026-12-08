"""The stdlib gate rechecks every old alert instead of trusting ready labels."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_coverage_arxiv_announcements import file_fixture, gate, put
from test_coverage_paper_relations import relation_fixture
from test_reader_publication import resolutions

from sage_vllm_daily.daily_report import publication
from sage_vllm_daily.daily_report.publication import (
    decide_publication,
    receipt_from_native,
    upstream_history_hash,
)

ROOT = Path(__file__).resolve().parents[1]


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
