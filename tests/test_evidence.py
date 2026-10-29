"""Contract failures that would otherwise produce misleading daily reports."""

import hashlib
import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage_vllm_daily.evidence import (
    EvidenceCardV2,
    Measurement,
    TemporalValue,
    date_membership,
)
from sage_vllm_daily.evidence_io import read_evidence_cards

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "evidence"


def sample():
    return json.loads((EXAMPLES / "ascend-19409.json").read_text(encoding="utf-8"))


def test_all_real_seeds_validate_and_remain_unapproved():
    manifest = json.loads((EXAMPLES / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["cases"]) == 7
    cards = [
        EvidenceCardV2.model_validate_json((EXAMPLES / case["file"]).read_text(encoding="utf-8"))
        for case in manifest["cases"]
    ]
    assert sum(card.origin.kind == "github_pr" for card in cards) == 5
    assert {card.origin.kind for card in cards} == {"github_pr", "paper", "article"}
    assert all(card.review_status == "needs_review" for card in cards)
    assert all(card.annotation_origin == "assistant_source_checked" for card in cards)


def test_fabricated_quote_fails_even_when_evidence_id_exists():
    data = sample()
    data["evidence"][0]["quote"] = "An invented end-to-end speedup."
    with pytest.raises(ValidationError, match="verbatim"):
        EvidenceCardV2.model_validate(data)


def test_changed_snapshot_requires_new_content_hash():
    data = sample()
    data["sources"][0]["content"] += "tampered"
    with pytest.raises(ValidationError, match="sha256"):
        EvidenceCardV2.model_validate(data)


@pytest.mark.parametrize("target", ["claim", "measurement", "event"])
def test_dangling_evidence_reference_is_rejected(target):
    data = sample()
    entry = {
        "claim": data["problem"],
        "measurement": data["measurements"][0],
        "event": data["event"],
    }[target]
    entry["evidence_ids"] = ["not-an-evidence-id"]
    with pytest.raises(ValidationError, match="Unknown evidence"):
        EvidenceCardV2.model_validate(data)


def test_duplicate_source_or_evidence_id_is_rejected():
    for key in ("sources", "evidence"):
        data = sample()
        data[key].append(deepcopy(data[key][0]))
        with pytest.raises(ValidationError, match="Duplicate"):
            EvidenceCardV2.model_validate(data)


def test_pr_cannot_claim_another_prs_identity():
    data = sample()
    data["origin"]["url"] = "https://github.com/vllm-project/vllm-ascend/pull/1"
    with pytest.raises(ValidationError, match="PR URL"):
        EvidenceCardV2.model_validate(data)


def test_date_only_article_does_not_invent_midnight_or_timezone():
    value = TemporalValue(precision="date", day="2026-10-23", timezone=None)
    assert date_membership(value, date(2026, 10, 23)) == "uncertain"
    with pytest.raises(ValidationError, match="date-only"):
        TemporalValue(precision="date", day="2026-10-23", timestamp="2026-10-23T00:00:00Z")


def test_beijing_date_and_exclusive_midnight_boundary():
    assert (
        date_membership(
            TemporalValue(precision="exact", timestamp="2026-10-22T16:00:00Z"), date(2026, 10, 23)
        )
        == "in_window"
    )
    assert (
        date_membership(
            TemporalValue(precision="exact", timestamp="2026-10-23T16:00:00Z"), date(2026, 10, 23)
        )
        == "outside_window"
    )
    assert (
        date_membership(
            TemporalValue(precision="date", day="2026-10-23", timezone="Asia/Shanghai"),
            date(2026, 10, 23),
        )
        == "in_window"
    )


def test_cake_submission_does_not_become_next_days_publication():
    card = EvidenceCardV2.model_validate_json(
        (EXAMPLES / "paper-cake.json").read_text(encoding="utf-8")
    )
    assert card.event.kind == "first_submission"
    assert date_membership(card.event.time, date(2026, 10, 23)) == "outside_window"
    assert any("公开" in item for item in card.unknowns)


def test_missing_measurement_is_explicit_not_zero():
    card = EvidenceCardV2.model_validate_json(
        (EXAMPLES / "ascend-19550.json").read_text(encoding="utf-8")
    )
    assert card.measurements == []
    assert card.no_measurement_reason
    data = card.model_dump(mode="json")
    data["no_measurement_reason"] = None
    with pytest.raises(ValidationError, match="no_measurement_reason"):
        EvidenceCardV2.model_validate(data)


def test_percentage_uses_metric_direction_and_rejects_unsupported_comparison():
    data = sample()["measurements"][0]
    data.update(
        baseline="100",
        optimized="80",
        direction="lower",
        comparison="matched_pair",
        attribution="isolated",
    )
    measurement = Measurement.model_validate(data)
    assert measurement.improvement_percent() == Decimal("20")
    data["direction"] = "higher"
    assert Measurement.model_validate(data).improvement_percent() == Decimal("-20")
    for change in ({"comparison": "unmatched"}, {"attribution": "combined"}, {"baseline": "0"}):
        assert Measurement.model_validate({**data, **change}).improvement_percent() is None


def test_ratio_only_result_does_not_fabricate_baseline():
    card = EvidenceCardV2.model_validate_json(
        (EXAMPLES / "blog-glm53.json").read_text(encoding="utf-8")
    )
    measurement = card.measurements[0]
    assert measurement.baseline is None and measurement.optimized is None
    assert measurement.ratio_min == Decimal("1.7")
    assert measurement.ratio_max == Decimal("3.2")
    assert measurement.improvement_percent() is None


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1"])
def test_invalid_performance_number_is_rejected(value):
    data = sample()["measurements"][0]
    data["optimized"] = value
    with pytest.raises(ValidationError):
        Measurement.model_validate(data)


def test_measurements_keep_two_runs_and_both_directions():
    card = EvidenceCardV2.model_validate_json(
        (EXAMPLES / "vllm-63444.json").read_text(encoding="utf-8")
    )
    values = [measurement.improvement_percent() for measurement in card.measurements]
    assert values[0] < 0 < values[1]
    assert any("未测得" in claim.text for claim in card.effects)


def test_seed_source_hashes_are_over_utf8_content():
    card = EvidenceCardV2.model_validate(sample())
    for source in card.sources:
        assert source.sha256 == hashlib.sha256(source.content.encode("utf-8")).hexdigest()
    # Excerpts carry the cited spans; the full capture is context, never a span source.
    cited = {span.source_id for span in card.evidence}
    full = [s for s in card.sources if s.scope == "full_text"]
    assert all(s.scope == "selected_excerpt" for s in card.sources if s.source_id in cited)
    assert all(s.source_id not in cited for s in full)
    excerpts = {s.source_id: s.content for s in card.sources if s.scope == "selected_excerpt"}
    for source in full:
        body = next(s for s in card.sources if s.source_id == "body")
        assert source.kind == body.kind and source.captured_at == body.captured_at
        assert all(
            span.quote in source.content for span in card.evidence if span.source_id == "body"
        )
    assert excerpts


def test_exported_json_schema_matches_code():
    path = EXAMPLES.parents[1] / "schemas" / "evidence-card-v2.schema.json"
    assert json.loads(path.read_text(encoding="utf-8")) == EvidenceCardV2.model_json_schema()


def test_bundle_reader_and_cli_do_not_call_model(monkeypatch, capsys):
    from sage_vllm_daily.cli import main

    monkeypatch.delenv("SAGE_CODEX_API_KEY", raising=False)
    monkeypatch.setattr("sys.argv", ["sage-daily", "validate-evidence", "--input", str(EXAMPLES)])
    assert main() == 0
    assert "human review required" in capsys.readouterr().out
    assert len(read_evidence_cards(EXAMPLES)) == 7


@pytest.mark.parametrize("filename", ["../outside.json", "missing.json"])
def test_manifest_cannot_read_outside_bundle_or_hide_missing_card(tmp_path, filename):
    manifest = {"purpose": "development_seed_only", "cases": [{"file": filename, "card_id": "x"}]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises((ValueError, OSError)):
        read_evidence_cards(tmp_path)


def test_invalid_bundle_has_nonzero_cli_result_and_no_source_dump(monkeypatch, tmp_path, capsys):
    from sage_vllm_daily.cli import main

    bad = tmp_path / "bad.json"
    bad.write_text('{"source": "private source must not be logged"}', encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["sage-daily", "validate-evidence", "--input", str(bad)])
    assert main() == 2
    assert "private source" not in capsys.readouterr().err
