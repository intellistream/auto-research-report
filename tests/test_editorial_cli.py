"""Executable entry path must consume actual card evidence and preserve failures."""

import importlib
import importlib.util

import pytest


@pytest.fixture
def card(snapshot, annotation):
    from sage_vllm_daily.schemas import Analysis, EvidenceCard

    return EvidenceCard(
        event=snapshot.events[0],
        analysis=Analysis.model_validate(annotation),
        analysis_source="fixture",
    )


def module():
    name = "sage_vllm_daily.editorial.cli"
    assert importlib.util.find_spec(name), "No executable editorial entrypoint"
    return importlib.import_module(name)


def test_cli_adapter_uses_attached_card_evidence_not_flattened_body(card):
    cli = module()
    from sage_vllm_daily.schemas import EvidenceItem

    source = EvidenceItem(
        item_id="exact",
        source_type="pr_body",
        locator="https://example.invalid/pr",
        text="Exact captured source",
        retrieved_at=card.event.observed_at,
        retrieved_round=0,
    )
    card.evidence_items = [source]
    packet = cli.read_packet(card.model_dump(mode="json"))
    assert packet.evidence_items == [source]
    assert packet.case_id == card.card_id


def test_input_without_evidence_is_not_silently_replaced_by_event_body(card):
    cli = module()
    card.evidence_items = []
    with pytest.raises(ValueError):
        cli.read_packet(card.model_dump(mode="json"))


def test_cli_reports_invalid_input_without_creating_output(tmp_path, monkeypatch, capsys):
    module()
    from sage_vllm_daily.cli import main

    source = tmp_path / "bad.json"
    source.write_text("{}", encoding="utf-8")
    dest = tmp_path / "out"
    monkeypatch.setattr(
        "sys.argv", ["sage-daily", "write-entry", "--input", str(source), "--output", str(dest)]
    )
    assert main() == 2
    assert not dest.exists()
    assert "Traceback" not in capsys.readouterr().err


def test_scope_and_delivery_share_evidence_without_losing_scope_requirement():
    from sage_vllm_daily.editorial.requirements import prose_requirements
    from sage_vllm_daily.editorial.sources import catalog_from_items
    from sage_vllm_daily.schemas import EvidenceItem

    source = EvidenceItem(
        item_id="r",
        source_type="review_comment",
        locator="https://example.invalid/review",
        text="[P1] DP and PP are not checked although documented contract requires DP=PP=PCP=DCP=1.",
        retrieved_at="2026-11-02T00:00:00Z",
        retrieved_round=0,
    )
    requirements = prose_requirements(catalog_from_items([source]))
    assert any(
        r.target_field == "scope" and "DP=PP=PCP=DCP=1" in r.required_text for r in requirements
    )
    assert any(r.target_field == "delivery" for r in requirements)
