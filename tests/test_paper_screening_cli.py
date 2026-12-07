"""The formal assembly CLI seals selection before it starts any reader or writer."""

import argparse
import hashlib
import json

import pytest

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report import cli


def arguments(tmp_path, *extra):
    parser = argparse.ArgumentParser()
    cli.add_command(parser.add_subparsers(dest="command"))
    return parser.parse_args(
        [
            "assemble-report",
            "--input",
            str(tmp_path / "cards.jsonl"),
            "--date",
            "2026-12-03",
            "--source-collection",
            str(tmp_path / "collection"),
            "--reader-checkpoint",
            str(tmp_path / "original-reader"),
            "--direct-reader-writing",
            "--model",
            "--backend",
            "opencode-go",
            "--output",
            str(tmp_path / "daily-report"),
            *extra,
        ]
    )


@pytest.mark.parametrize("status,expected", [("complete", 0), ("pending", 2)])
@pytest.mark.parametrize("with_evidence", [False, True])
def test_selection_only_stops_before_report_clients_and_preserves_parent(
    tmp_path, monkeypatch, capsys, status, expected, with_evidence
):
    from sage_vllm_daily.orchestration import paper_screening

    parent = tmp_path / "original-reader"
    parent.mkdir()
    original = b"original archived drafts and receipts\n"
    for name in ("reader-entries.json", "reader-delivery.json"):
        (parent / name).write_bytes(original)
    calls = []

    def screen(cards, **kwargs):
        calls.append((cards, kwargs))
        output = kwargs["output_dir"]
        output.mkdir()
        result = output / "selection.json"
        result.write_text(
            json.dumps(
                {
                    "status": status,
                    "eligible_card_ids": ["paper"],
                    "selected_card_ids": ["paper"] if status == "complete" else [],
                    "excluded_card_ids": [],
                    "pending_card_ids": [] if status == "complete" else ["paper"],
                }
            ),
            encoding="utf8",
        )
        return result

    def forbidden(*args, **kwargs):
        raise AssertionError("Selection-only must not start report clients or reader assembly")

    monkeypatch.setattr(paper_screening, "screen_cards", screen)
    monkeypatch.setattr(cli, "report_generator", forbidden)
    monkeypatch.setattr(cli, "run_daily_report", forbidden)
    monkeypatch.setattr(cli, "personal_api_key", lambda _: "offline-test-only")
    monkeypatch.setattr(
        cli.ModelConfig, "for_report", lambda _: ModelConfig("https://offline.invalid/v1", "fake")
    )
    extra = ["--paper-screen-only"]
    evidence = tmp_path / "paper-evidence.json"
    if with_evidence:
        evidence.write_bytes(b'{"schema_version":"paper-screen-evidence/1"}')
        extra += [
            "--paper-screen-evidence",
            str(evidence),
            "--paper-screen-evidence-sha256",
            hashlib.sha256(evidence.read_bytes()).hexdigest(),
        ]
    args = arguments(tmp_path, *extra)
    assert cli.run_command(args) == expected
    assert len(calls) == 1
    assert calls[0][1]["reader_checkpoint"] == parent
    assert calls[0][1]["config"].max_tokens == 1536
    assert calls[0][1]["output_dir"] == tmp_path / "daily-report.paper-screen"
    if with_evidence:
        assert calls[0][1]["evidence_packet"] == evidence
    else:
        assert "evidence_packet" not in calls[0][1]
    result = json.loads(capsys.readouterr().out)
    assert result["phase"] == "paper_high_value_screen"
    assert result["status"] == status and result["reader_assembly_started"] is False
    assert not (tmp_path / "daily-report").exists()
    for path in parent.iterdir():
        assert path.read_bytes() == original


def test_queued_selection_checksum_rejected_before_models(tmp_path, monkeypatch, capsys):
    selection = tmp_path / "selection.json"
    selection.write_bytes(b"{}")
    called = []
    monkeypatch.setattr(cli, "personal_api_key", lambda _: called.append(True))
    args = arguments(
        tmp_path,
        "--paper-selection-checkpoint",
        str(selection),
        "--paper-selection-sha256",
        "0" * 64,
    )
    assert hashlib.sha256(selection.read_bytes()).hexdigest() != args.paper_selection_sha256
    assert cli.run_command(args) == 2 and called == []
    assert "no completed run" in capsys.readouterr().err


def test_selection_only_requires_retained_reader_and_never_starts_models(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(cli, "personal_api_key", lambda _: called.append(True))
    args = arguments(tmp_path, "--paper-screen-only")
    args.reader_checkpoint = None
    assert cli.run_command(args) == 2 and called == []


@pytest.mark.parametrize("case", ["path_only", "hash_only", "drift", "not_only", "source_review"])
def test_paper_evidence_rejected_before_models(tmp_path, monkeypatch, case):
    evidence = tmp_path / "paper-evidence.json"
    evidence.write_bytes(b"{}")
    checksum = hashlib.sha256(evidence.read_bytes()).hexdigest()
    extra = [] if case == "not_only" else ["--paper-screen-only"]
    if case != "hash_only":
        extra += ["--paper-screen-evidence", str(evidence)]
    if case != "path_only":
        extra += ["--paper-screen-evidence-sha256", "0" * 64 if case == "drift" else checksum]
    if case == "source_review":
        extra += ["--source-review", str(tmp_path / "source-review.json")]
    called = []
    monkeypatch.setattr(cli, "personal_api_key", lambda _: called.append(True))
    assert cli.run_command(arguments(tmp_path, *extra)) == 2
    assert called == []


def test_paper_evidence_checked_again_before_screening(tmp_path, monkeypatch):
    from sage_vllm_daily.orchestration import paper_screening

    evidence = tmp_path / "paper-evidence.json"
    evidence.write_bytes(b"{}")
    args = arguments(
        tmp_path,
        "--paper-screen-only",
        "--paper-screen-evidence",
        str(evidence),
        "--paper-screen-evidence-sha256",
        hashlib.sha256(evidence.read_bytes()).hexdigest(),
    )
    monkeypatch.setattr(cli, "personal_api_key", lambda _: "offline-test-only")

    def configuration(_):
        evidence.write_bytes(b'{"changed":true}')
        return ModelConfig("https://offline.invalid/v1", "fake")

    monkeypatch.setattr(cli.ModelConfig, "for_report", configuration)
    called = []
    monkeypatch.setattr(paper_screening, "screen_cards", lambda *a, **kw: called.append(True))
    assert cli.run_command(args) == 2
    assert called == []
