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


@pytest.mark.parametrize(
    "case",
    [
        "path_only",
        "hash_only",
        "collect",
        "snapshot",
        "daily",
        "direct",
        "screen",
        "analysis",
        "reader",
    ],
)
def test_run_checkpoint_options_fail_before_pipeline_or_collection(tmp_path, monkeypatch, case):
    import sys

    from sage_vllm_daily import cli as main_cli

    flags = ["--daily-report", "--direct-reader-writing", "--paper-high-value-screen"]
    source = ["--collection", str(tmp_path / "collection")]
    options = [
        "--paper-selection-checkpoint",
        str(tmp_path / "selection.json"),
        "--paper-selection-sha256",
        "0" * 64,
    ]
    if case == "path_only":
        options = options[:2]
    elif case == "hash_only":
        options = options[2:]
    elif case == "collect":
        source = ["--collect", "--repository", "vllm-project/vllm"]
    elif case == "snapshot":
        source = ["--input", str(tmp_path / "snapshot.json")]
    elif case in {"daily", "direct", "screen"}:
        flags.remove(
            {
                "daily": "--daily-report",
                "direct": "--direct-reader-writing",
                "screen": "--paper-high-value-screen",
            }[case]
        )
    else:
        options += [f"--{case}-checkpoint", str(tmp_path / "prior")]

    def forbidden(*args, **kwargs):
        raise AssertionError("Invalid checkpoint options must fail before pipeline entry")

    monkeypatch.setattr(main_cli, "run_pipeline", forbidden)
    monkeypatch.setattr(main_cli, "collection_request_for_run", forbidden)
    monkeypatch.setattr(
        sys, "argv", ["sage-vllm-daily", "run", "--date", "2026-12-07", *source, *flags, *options]
    )
    assert main_cli.main() == 2


@pytest.mark.parametrize(
    "day,count,prs,batches", [("2026-12-07", 42, 31, 1), ("2026-12-04", 18, 3, 2)]
)
def test_normal_pending_resolve_scheduler_run_first_analysis_and_reader_offline(
    tmp_path, monkeypatch, day, count, prs, batches
):
    import sys
    from pathlib import Path

    import httpx
    from sage.foundation import SinkFunction
    from test_daily_guidance_entrypoint import scheduler
    from test_paper_high_value_screen import normal_checkpoint

    from sage_vllm_daily import cli as main_cli
    from sage_vllm_daily.contracts.paper_screening import (
        load_items,
        paper_identity,
        sha,
        validate_selection,
    )
    from sage_vllm_daily.operators.search import _paper_screen_sources, paper_high_value
    from sage_vllm_daily.orchestration import daily, daily_report
    from sage_vllm_daily.orchestration.source_review import _fulltext_title, read_source_supplement
    from sage_vllm_daily.schemas import Analysis, EvidenceCard

    old, selection, archive, prepared, config = normal_checkpoint(
        tmp_path, monkeypatch, day=day, count=count, prs=prs, batches=batches
    )
    old_audit = json.loads(old.read_bytes())
    if count == 42:
        assert [
            len(old_audit[k])
            for k in ("selected_card_ids", "excluded_card_ids", "pending_card_ids")
        ] == [28, 7, 7]
    else:
        assert len(old_audit["pending_card_ids"]) == 18
    proof = {
        "path": str(old),
        "sha256": sha(old.read_bytes()),
        "mode": "normal",
        "status": "pending",
        "pending_card_ids": old_audit["pending_card_ids"],
    }
    instance = scheduler.Scheduler(
        scheduler.Config(
            tmp_path,
            Path(__file__).resolve().parents[1],
            tmp_path / "font.ttf",
            tmp_path / "secrets.json",
            ("python", "entrypoint.py"),
        )
    )
    record = {"resume": {}, "paper_selection": proof}
    command, output, phase = instance._plan(
        day,
        record,
        tmp_path / "attempt",
        None,
        paper_selection_checkpoint=selection,
        paper_selection_sha256=sha(selection.read_bytes()),
    )
    assert command[2] == "run" and phase == "generate" and "--collect" not in command
    assert command[command.index("--collection") + 1] == str(archive)
    initial_calls, reader_calls, downstream = [], [], []

    def forbidden(*args, **kwargs):
        raise AssertionError("Consuming a checkpoint must make zero screen HTTP/model calls")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(paper_high_value, "_screen", forbidden)
    monkeypatch.setattr(paper_high_value, "LLMClient", forbidden)
    monkeypatch.setattr(_paper_screen_sources, "_lookup", forbidden)
    monkeypatch.setattr(daily.ModelConfig, "for_report", lambda _: config)
    monkeypatch.setattr(daily, "personal_api_key", lambda _: "synthetic-offline-key")

    class Initial:
        def __init__(self, config, **kwargs):
            pass

        def analyze(self, event, evidence, **kwargs):
            initial_calls.append(event)
            return EvidenceCard(
                event=event,
                evidence_items=evidence,
                analysis_source="llm",
                model=config.model,
                analysis=Analysis(
                    relevant=False,
                    relevance_reason="合成首次分析回放。",
                    category="other",
                    problem="",
                    mechanism="",
                    evidence_level="none",
                    performance_summary=None,
                    evidence_quotes=[],
                    limitations=[],
                ),
            )

    analysis_stage = daily.build_analysis_stage
    monkeypatch.setattr(
        daily,
        "build_analysis_stage",
        lambda *args, **kwargs: analysis_stage(*args, **kwargs, agent_factory=Initial),
    )
    monkeypatch.setattr(
        daily, "build_card_review_graph", lambda env, analyzed, *args, **kwargs: analyzed
    )
    monkeypatch.setattr(daily, "build_report_stage", lambda reviewed, *args, **kwargs: reviewed)

    class SaveInitial(SinkFunction):
        def __init__(self, destination, metadata):
            super().__init__()
            self.destination = destination

        def execute(self, batch):
            self.destination.mkdir(parents=True)
            (self.destination / "cards.jsonl").write_text(
                "".join(c.model_dump_json() + "\n" for c in batch["cards"]), encoding="utf-8"
            )
            for name, value in (
                ("manifest.json", {}),
                ("analysis-failures.json", []),
                ("writing-audit.json", {}),
            ):
                (self.destination / name).write_text(json.dumps(value), encoding="utf-8")

    class FirstReader:
        def write(self, row):
            reader_calls.append(row)

    def assemble(cards, destination, generator, **kwargs):
        downstream.append(kwargs)
        assert kwargs["paper_selection_checkpoint"] == selection
        assert kwargs["paper_selection_sha256"] == sha(selection.read_bytes())
        assert kwargs["reader_checkpoint"] is None
        validate_selection(
            selection,
            cards,
            day=day,
            collection_path=archive,
            source_snapshot_replay=_paper_screen_sources.make_source_snapshot_replay(
                source_supplement_reader=read_source_supplement, title_normalizer=_fulltext_title
            ),
        )
        for row in load_items(cards):
            generator.write(row)
        destination.mkdir(parents=True)
        (destination / "manifest.json").write_text('{"status":"complete"}', encoding="utf-8")

    monkeypatch.setattr(daily, "SaveRun", SaveInitial)
    monkeypatch.setattr(daily_report, "run_daily_report", assemble)
    pipeline = daily.run_pipeline

    def run(*args, **kwargs):
        try:
            return pipeline(*args, **kwargs, daily_report_generator=FirstReader())
        except Exception as error:
            raise AssertionError("Offline pipeline failed") from error

    monkeypatch.setattr(main_cli, "run_pipeline", run)
    monkeypatch.setattr(sys, "argv", ["sage-vllm-daily", *command[2:]])
    assert main_cli.main() == 0
    assert len(downstream) == 1
    admitted = set(json.loads(selection.read_bytes())["selected_card_ids"])
    expected_prs = [
        s.model_dump(mode="json")
        for s in prepared.subjects
        if not paper_identity(s.model_dump(mode="json"))
    ]
    actual_prs = [
        s.model_dump(mode="json")
        for s in initial_calls
        if not paper_identity(s.model_dump(mode="json"))
    ]
    assert actual_prs == expected_prs and len(actual_prs) == prs
    assert len(initial_calls) == len(admitted) + prs == len(reader_calls)
    assert not list(output.rglob("*.paper-screen"))
