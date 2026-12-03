"""Source-review routing only: native source/model work is explicitly mocked."""

import argparse
import copy
import hashlib
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daily_guidance_entrypoint import DAY, retained, scheduler, write_json

from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report import cli
from sage_vllm_daily.orchestration.source_review import SourceReviewPending


def mock_core(resume):
    return SimpleNamespace(resume_source_review=resume, SourceReviewPending=SourceReviewPending)


def parse(arguments):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    cli.add_command(commands)
    return parser.parse_args(arguments)


def scoped_scheduler_seed(controller):
    return {
        "schema_version": "source-review-recovery/1",
        "source_root": str(controller.root / "source-proof"),
        "initial_checkpoint": {"path": str(controller.root / "initial/analysis.json")},
        "parent_report": {"path": str(controller.root / "original-live")},
    }


@pytest.fixture
def controller(tmp_path):
    source = tmp_path / "generator"
    source.mkdir()
    font = tmp_path / "font.ttf"
    font.write_bytes(b"mock font")
    config = scheduler.Config(
        tmp_path / "production",
        source,
        font,
        tmp_path / "secrets.json",
        ("python", "entrypoint.py"),
        start_date=date.fromisoformat(DAY),
    )
    return scheduler.Scheduler(config)


@pytest.fixture
def packet(tmp_path):
    checkpoint = tmp_path / "corrected-reader"
    for name in ("reader-entries.json", "reader-delivery.json"):
        write_json(checkpoint / name, {"original": "mock verified receipt preserved"})
    source = tmp_path / "complete-source"
    write_json(source / "manifest.json", {"status": "complete"})
    cards = tmp_path / "parent/cards.jsonl"
    cards.parent.mkdir()
    cards.write_text("mock unchanged parent cards", encoding="utf-8")
    initial = tmp_path / "original-initial.json"
    initial.write_text("{}", encoding="utf-8")
    parent_report = tmp_path / "original-live"
    parent_report.mkdir()
    seed = {
        "schema_version": "source-review-recovery/1",
        "day": DAY,
        "parent_cards_sha256": hashlib.sha256(cards.read_bytes()).hexdigest(),
        "initial_checkpoint": {
            "path": str(initial),
            "sha256": hashlib.sha256(initial.read_bytes()).hexdigest(),
        },
        "parent_report": {"path": str(parent_report), "files_sha256": {"manifest.json": "a" * 64}},
        "source_collection_manifest_sha256": "b" * 64,
        "targets": {
            "mock-pending-subject": {
                "parent_line_sha256": "c" * 64,
                "last_issue_ids": ["actual-issue"],
                "analysis_fields": {},
                "source_refs": [],
            }
        },
        "source_root": str(tmp_path / "source-proof"),
        "source_files": {"items.json": "d" * 64},
    }
    seed_file = tmp_path / "source-review.json"
    write_json(seed_file, seed)
    output = tmp_path / "assemble/daily-report"
    args = parse(
        [
            "assemble-report",
            "--date",
            DAY,
            "--input",
            str(cards),
            "--source-collection",
            str(source),
            "--reader-checkpoint",
            str(checkpoint),
            "--direct-reader-writing",
            "--model",
            "--backend",
            "opencode-go",
            "--output",
            str(output),
            "--source-review",
            str(seed_file),
            "--source-review-sha256",
            scheduler.digest(seed_file),
            "--model-state-dir",
            str(tmp_path / "same-day-model-state"),
        ]
    )
    return SimpleNamespace(
        args=args,
        seed=seed,
        seed_file=seed_file,
        initial=initial,
        parent_report=parent_report,
        checkpoint=checkpoint,
    )


@pytest.fixture
def mocked_native(monkeypatch, packet):
    events = []
    config = ModelConfig(
        base_url="https://model.invalid/v1", model="deepseek-v4.1-flash", provider="opencode-go"
    )
    monkeypatch.setattr(
        cli.ModelConfig, "for_report", lambda backend: events.append(("config", backend)) or config
    )
    monkeypatch.setattr(cli, "personal_api_key", lambda value: "mock-no-live-credential")

    def resume(**kwargs):
        events.append(("source_review", kwargs))
        assert not packet.args.output.exists()
        merged = kwargs["output_root"] / "merged/cards.jsonl"
        merged.parent.mkdir(parents=True)
        merged.write_text("mock result of targeted native review", encoding="utf-8")
        return merged

    monkeypatch.setitem(
        sys.modules,
        "sage_vllm_daily.orchestration.source_review",
        mock_core(resume),
    )

    def factory(stack, config, **kwargs):
        assert config.max_tokens == 8192  # Reader keeps its original cap.
        events.append(("factory", kwargs))
        return "mock-original-reader-generator"

    def assemble(input_path, output, generator, **kwargs):
        events.append(("assemble", (input_path, output, generator, kwargs)))
        write_json(output / "manifest.json", {"status": "complete"})
        return output

    monkeypatch.setattr(cli, "report_generator", factory)
    monkeypatch.setattr(cli, "run_daily_report", assemble)
    return events


def test_source_review_uses_exact_bound_parent_and_new_sibling_before_original_assembly(
    packet, mocked_native
):
    before = {p: p.read_bytes() for p in packet.checkpoint.iterdir()}
    assert cli.run_command(packet.args) == 0
    assert [row[0] for row in mocked_native] == ["config", "source_review", "factory", "assemble"]
    call = mocked_native[1][1]
    assert call["parent_cards"] == packet.args.input
    assert call["initial_checkpoint"] == packet.initial
    assert call["parent_report"] == packet.parent_report != packet.checkpoint
    assert call["source_collection"] == packet.args.source_collection
    assert call["review_seed"] == packet.seed
    assert call["config"].model == "deepseek-v4.1-flash" and call["config"].max_tokens == 1536
    assert call["output_root"] == packet.args.output.with_name("daily-report.source-review")
    reader = mocked_native[2][1]
    assert reader == {
        "policy": "flash-kimi",
        "api_key": "mock-no-live-credential",
        "state_dir": packet.args.model_state_dir,
    }
    assembled = mocked_native[3][1]
    assert assembled[:3] == (
        call["output_root"] / "merged/cards.jsonl",
        packet.args.output,
        "mock-original-reader-generator",
    )
    assert assembled[3]["reader_checkpoint"] == packet.checkpoint
    assert assembled[3]["source_collection_path"] == packet.args.source_collection
    assert {p: p.read_bytes() for p in before} == before


def test_no_source_review_keeps_old_input_and_factory(packet, mocked_native):
    packet.args.source_review = None
    packet.args.source_review_sha256 = None
    assert cli.run_command(packet.args) == 0
    assert [row[0] for row in mocked_native] == ["config", "factory", "assemble"]
    assert mocked_native[-1][1][0] == packet.args.input


@pytest.mark.parametrize(
    "change",
    [
        "no_model",
        "responses",
        "no_date",
        "no_source",
        "no_reader",
        "no_direct",
        "synthetic",
        "legacy",
        "bad_reader",
        "existing_output",
        "bad_hash",
        "wrong_day",
        "not_json",
        "hash_without_seed",
    ],
)
def test_invalid_source_recovery_never_constructs_clients_or_calls_native(
    packet, mocked_native, change
):
    args = packet.args
    if change == "no_model":
        args.model = False
    elif change == "responses":
        args.responses = Path("unused-responses.json")
    elif change == "no_date":
        args.date = None
    elif change == "no_source":
        args.source_collection = None
    elif change == "no_reader":
        args.reader_checkpoint = None
    elif change == "no_direct":
        args.direct_reader_writing = False
    elif change == "synthetic":
        args.synthetic = True
    elif change == "legacy":
        args.allow_legacy_analysis = True
    elif change == "bad_reader":
        (packet.checkpoint / "reader-delivery.json").unlink()
    elif change == "existing_output":
        args.output.mkdir(parents=True)
    elif change == "bad_hash":
        args.source_review_sha256 = "0" * 64
    elif change == "wrong_day":
        packet.seed["day"] = "2000-01-02"
        write_json(packet.seed_file, packet.seed)
        args.source_review_sha256 = scheduler.digest(packet.seed_file)
    elif change == "not_json":
        packet.seed_file.write_text("raise RuntimeError('never execute')", encoding="utf-8")
        args.source_review_sha256 = scheduler.digest(packet.seed_file)
    elif change == "hash_without_seed":
        args.source_review = None
    assert cli.run_command(args) == 2
    assert mocked_native == []


def test_core_rejection_stops_before_reader_and_keeps_original_checkpoint(
    packet, mocked_native, monkeypatch
):
    original = copy.deepcopy(packet.seed)

    def reject(**kwargs):
        assert kwargs["review_seed"] == original
        raise ValueError("source_review_parent_binding_invalid")

    monkeypatch.setitem(
        sys.modules,
        "sage_vllm_daily.orchestration.source_review",
        mock_core(reject),
    )
    assert cli.run_command(packet.args) == 2
    assert [row[0] for row in mocked_native] == ["config"]
    assert not packet.args.output.exists()


def test_cli_passes_once_read_seed_not_a_mutable_path_to_core(packet, mocked_native, monkeypatch):
    original = copy.deepcopy(packet.seed)

    def captured(**kwargs):
        packet.seed_file.write_text("changed after verified read", encoding="utf-8")
        assert kwargs["review_seed"] == original
        raise ValueError("mock_stop_after_snapshot_check")

    monkeypatch.setitem(
        sys.modules,
        "sage_vllm_daily.orchestration.source_review",
        mock_core(captured),
    )
    assert cli.run_command(packet.args) == 2
    assert [row[0] for row in mocked_native] == ["config"]


def test_sealed_pending_outputs_only_checkpoint_and_ids_without_reader_or_summary(
    packet, mocked_native, monkeypatch, capsys, tmp_path
):
    checkpoint = tmp_path / "sealed-source-review"
    result_path = checkpoint / "merged/cards.jsonl"
    pending_ids = ["arxiv:mock-pending@v1"]

    def pending(**kwargs):
        mocked_native.append(("source_pending", kwargs))
        # This is a mock sealed core result, not a model verdict.
        write_json(checkpoint / "lineage.json", {"pending_ids": pending_ids})
        result_path.parent.mkdir()
        result_path.write_text("mock preserved pending native card", encoding="utf-8")
        raise SourceReviewPending(result_path, pending_ids)

    monkeypatch.setitem(
        sys.modules, "sage_vllm_daily.orchestration.source_review", mock_core(pending)
    )
    original = {p: p.read_bytes() for p in packet.checkpoint.iterdir()}
    assert cli.run_command(packet.args) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {
        "phase": "source_review",
        "status": "pending",
        "result_path": str(result_path),
        "pending_ids": pending_ids,
    }
    assert "Source review remains pending:" not in output.err
    assert [row[0] for row in mocked_native] == ["config", "source_pending"]
    assert (checkpoint / "lineage.json").is_file()
    assert not packet.args.output.exists()
    assert {p: p.read_bytes() for p in original} == original


def test_no_source_value_error_retains_original_safe_handler(
    packet, mocked_native, monkeypatch, capsys
):
    packet.args.source_review = None
    packet.args.source_review_sha256 = None

    def rejected_factory(*args, **kwargs):
        raise ValueError("private transport detail must not appear")

    monkeypatch.setattr(cli, "report_generator", rejected_factory)
    assert cli.run_command(packet.args) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Daily report configuration/input failed (ValueError); no completed run.\n"
    assert [row[0] for row in mocked_native] == ["config"]


def test_scheduler_only_pins_source_review_to_retained_assemble(controller):
    record, checkpoint = retained(controller)
    seed = controller.root / "source-review.json"
    write_json(seed, scoped_scheduler_seed(controller))
    checksum = scheduler.digest(seed)
    command, _, phase = controller._plan(
        DAY,
        record,
        controller.root / "attempt",
        checkpoint,
        source_review=seed,
        source_review_sha256=checksum,
    )
    assert phase == "assemble"
    assert command[-4:] == ["--source-review", str(seed), "--source-review-sha256", checksum]
    assert "--collect" not in command and "--shortlist-high-value" not in command
    with pytest.raises(ValueError, match="changed while planning"):
        controller._plan(
            DAY,
            record,
            controller.root / "attempt",
            checkpoint,
            source_review=seed,
            source_review_sha256="0" * 64,
        )
    with pytest.raises(ValueError, match="retained Cards"):
        controller._plan(
            DAY,
            {},
            controller.root / "attempt",
            None,
            source_review=seed,
            source_review_sha256=checksum,
        )


@pytest.mark.parametrize("retry,outside", [(False, False), (True, True)])
def test_scheduler_source_review_requires_retry_and_data_root(controller, tmp_path, retry, outside):
    seed = (tmp_path if outside else controller.root) / "source-review.json"
    write_json(seed, {})
    with pytest.raises(ValueError, match="outside|explicit --retry"):
        controller.run_once(
            date.fromisoformat(DAY),
            retry=retry,
            source_review=seed,
            now=datetime(2000, 1, 2, tzinfo=timezone.utc),
        )
    assert not controller.state_path.exists()


@pytest.mark.parametrize(
    "field",
    [
        "source_root",
        "initial_checkpoint",
        "parent_report",
        "previous_source_review",
        "ancestor_source_root",
    ],
)
def test_scheduler_rejects_nested_source_paths_outside_data_dir_before_state_or_job(
    controller,
    tmp_path,
    field,
):
    seed = scoped_scheduler_seed(controller)
    outside = str(tmp_path / "outside-production")
    if field == "source_root":
        seed[field] = outside
    elif field in {"initial_checkpoint", "parent_report"}:
        seed[field]["path"] = outside
    elif field == "previous_source_review":
        seed[field] = {"path": outside, "sha256": "a" * 64}
    else:
        checkpoint = controller.root / "old-stage"
        ancestor = scoped_scheduler_seed(controller)
        ancestor["source_root"] = outside
        write_json(checkpoint / "seed.json", ancestor)
        seed["previous_source_review"] = {"path": str(checkpoint), "sha256": "a" * 64}
    path = controller.root / "source-review.json"
    write_json(path, seed)
    with pytest.raises(ValueError, match="outside"):
        controller.run_once(
            date.fromisoformat(DAY),
            retry=True,
            source_review=path,
            now=datetime(2000, 1, 2, tzinfo=timezone.utc),
        )
    assert not controller.state_path.exists()


def test_scheduler_accepts_only_inside_recursive_paths_and_rechecks_at_planning(controller):
    checkpoint = controller.root / "old-stage"
    prior = scoped_scheduler_seed(controller)
    write_json(checkpoint / "seed.json", prior)
    seed = scoped_scheduler_seed(controller)
    seed["previous_source_review"] = {"path": str(checkpoint), "sha256": "a" * 64}
    path = controller.root / "source-review.json"
    write_json(path, seed)
    scheduler.source_review_paths(path, controller.root)
    record, reader_checkpoint = retained(controller)
    prior["initial_checkpoint"]["path"] = str(controller.root.parent / "outside.json")
    write_json(checkpoint / "seed.json", prior)
    with pytest.raises(ValueError, match="outside"):
        controller._plan(
            DAY,
            record,
            controller.root / "attempt",
            reader_checkpoint,
            source_review=path,
            source_review_sha256=scheduler.digest(path),
        )


def test_scheduler_rejects_cyclic_previous_seed_paths(controller):
    checkpoint = controller.root / "old-stage"
    prior = scoped_scheduler_seed(controller)
    prior["previous_source_review"] = {"path": str(checkpoint), "sha256": "a" * 64}
    write_json(checkpoint / "seed.json", prior)
    with pytest.raises(ValueError, match="Cyclic"):
        scheduler.source_review_paths(checkpoint / "seed.json", controller.root)


def test_scheduler_records_source_seed_hash_without_touching_model_state(controller, monkeypatch):
    record, checkpoint = retained(controller)
    controller.save(
        {"schema_version": 1, "generator_commit": scheduler.FROZEN_COMMIT, "days": {DAY: record}}
    )
    seed = controller.root / "source-review.json"
    write_json(seed, scoped_scheduler_seed(controller))
    guidance = controller.root / "guidance.json"
    write_json(guidance, {"placement_guidance": {"exact-task": "source note"}})
    routing = controller.root / "days" / DAY / "model-routing/state.json"
    write_json(routing, {"deep_calls": 6, "summary_calls": 1, "pending": None})
    before = routing.read_bytes()
    monkeypatch.setattr(scheduler, "private_environment", lambda path: {})
    monkeypatch.setattr(controller, "reconcile", lambda *a, **k: None)
    monkeypatch.setattr(scheduler, "process_identity", lambda pid: None)
    monkeypatch.setattr(
        scheduler.subprocess, "Popen", lambda *a, **k: SimpleNamespace(pid=12345, wait=lambda: 0)
    )
    result = controller.run_once(
        date.fromisoformat(DAY),
        retry=True,
        reader_checkpoint=checkpoint,
        guidance_seed=guidance,
        source_review=seed,
        now=datetime(2000, 1, 2, tzinfo=timezone.utc),
    )
    for item in (result, result["attempts"][-1], scheduler.read_json(Path(result["job_file"]))):
        assert item["source_review"] == str(seed)
        assert item["source_review_sha256"] == scheduler.digest(seed)
        assert item["guidance_seed"] == str(guidance)
        assert item["guidance_seed_sha256"] == scheduler.digest(guidance)
    assert routing.read_bytes() == before


def test_scheduler_cli_forwards_source_review_on_same_run_once(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(scheduler.Config, "load", lambda path: None)
    monkeypatch.setattr(
        scheduler,
        "Scheduler",
        lambda config: SimpleNamespace(
            run_once=lambda *a, **k: calls.append((a, k)) or {"status": "review_ready"}
        ),
    )
    seed = tmp_path / "source-review.json"
    assert (
        scheduler.main(
            [
                "--config",
                str(tmp_path / "config.json"),
                "run-once",
                "--date",
                DAY,
                "--retry",
                "--source-review",
                str(seed),
            ]
        )
        == 0
    )
    assert calls[0] == (
        (date.fromisoformat(DAY),),
        {"retry": True, "reader_checkpoint": None, "guidance_seed": None, "source_review": seed},
    )
    assert json.loads(capsys.readouterr().out)["status"] == "review_ready"
