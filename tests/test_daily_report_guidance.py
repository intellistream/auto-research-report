"""Exact-ID guidance tests with a mock model connection; no HTTP or live client."""

import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_kimi_overview_checkpoint as overview_cases

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "formal_guidance", ROOT / "deploy/daily-report/assemble_current_guidance.py"
)
guidance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guidance)


@pytest.fixture
def packet(tmp_path):
    return overview_cases.packet.__wrapped__(tmp_path)


def test_guidance_binds_exact_task_and_preserves_client_options():
    calls = []
    original = SimpleNamespace(complete=lambda *a, **k: calls.append((a, k)), config="same")
    wrapped = guidance.GuidedClient(original, {"reader-placement:subject": "source-bound note"}, "")
    messages = [{"role": "system", "content": "original"}, {"role": "user", "content": "evidence"}]
    before = copy.deepcopy(messages)
    budget = SimpleNamespace(card_id="reader-placement:subject")
    wrapped.complete("review", messages, budget, require_json=True)
    assert messages == before
    assert "source-bound note" in calls[-1][0][1][0]["content"]
    assert calls[-1][1] == {"require_json": True}
    wrapped.complete("review", messages, SimpleNamespace(card_id="reader-placement:subject:extra"))
    assert calls[-1][0][1] is messages
    assert wrapped.config == "same"


def test_seed_requires_direct_string_mapping_and_excludes_one_off_adapter(tmp_path):
    release = tmp_path / "release"
    (release / "generator/src").mkdir(parents=True)
    (release / "entrypoint.py").write_text("# fixture", encoding="utf-8")
    seed = {
        "entrypoint": str(release / "entrypoint.py"),
        "generator_src": str(release / "generator/src"),
        "placement_guidance": {"exact-id": "original evidence"},
    }
    p = tmp_path / "seed.json"
    p.write_text(json.dumps(seed), encoding="utf-8")
    assert guidance.load_seed(p)[0] == seed
    seed["placement_guidance"] = {"placement_guidance": {"exact-id": "nested wrong"}}
    p.write_text(json.dumps(seed), encoding="utf-8")
    with pytest.raises(ValueError, match="exact task IDs"):
        guidance.load_seed(p)
    seed["placement_guidance"] = {}
    seed["source_evidence_63002"] = True
    p.write_text(json.dumps(seed), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown"):
        guidance.load_seed(p)


def test_checkpoint_seed_forbids_new_summary_text(tmp_path):
    (tmp_path / "generator/src").mkdir(parents=True)
    (tmp_path / "entrypoint.py").write_text("# fixture", encoding="utf-8")
    p = tmp_path / "seed.json"
    p.write_text(
        json.dumps(
            {
                "entrypoint": str(tmp_path / "entrypoint.py"),
                "generator_src": str(tmp_path / "generator/src"),
                "overview_checkpoint": {},
                "summary_context": "new prose",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot add"):
        guidance.load_seed(p)


def runtime_generator(packet, monkeypatch, root):
    from sage_vllm_daily.daily_report import model_setup

    calls = []
    client = SimpleNamespace(config=SimpleNamespace(model="synthetic-flash"))

    def factory():
        return SimpleNamespace(
            client=client,
            _request_client=lambda *a, **k: client,
            _validated=lambda *a, **k: calls.append((a, k)),
            summarize_reader=lambda entries: "synthetic original summary",
        )

    monkeypatch.setattr(model_setup, "report_generator", factory)
    report_cli = SimpleNamespace(report_generator=factory)
    config = {k: v for k, v in packet.config.items() if k != "current_report_dir"}
    guidance.install_guidance(report_cli, {}, overview_checkpoint=config, run_output_root=root)
    assert report_cli.report_generator is model_setup.report_generator
    assert report_cli.report_generator.__wrapped__ is factory
    return model_setup.report_generator(), calls


def test_runtime_overview_cannot_call_a_writer_before_binding_actual_output(
    packet, monkeypatch, tmp_path
):
    root = tmp_path / "generate"
    generator, calls = runtime_generator(packet, monkeypatch, root)
    with pytest.raises(ValueError, match="not been bound"):
        generator._validated("summary_day", {}, "daily-summary:bound")
    output = root / packet.config["day"] / "live-0123456789ab" / "daily-report"
    generator._bind_overview_output(output)
    # The original overview mechanism rejects unexpected writers instead of
    # creating a new Kimi request, even after output binding succeeds.
    with pytest.raises(RuntimeError, match="no new Kimi request"):
        generator._validated("summary", {}, "other", None, None, require_json=True)
    with pytest.raises(ValueError, match="outside its planned run"):
        generator._bind_overview_output(output)
    assert not calls and not output.exists()


@pytest.mark.parametrize("target", ["outside", "wrong_day", "missing_live", "wrong_report"])
def test_runtime_overview_rejects_an_unplanned_report_before_output_creation(
    packet, monkeypatch, tmp_path, target
):
    from sage_vllm_daily.orchestration.daily_report import run_daily_report

    root = tmp_path / "generate"
    generator, calls = runtime_generator(packet, monkeypatch, root)
    targets = {
        "outside": tmp_path
        / "outside"
        / packet.config["day"]
        / "live-0123456789ab"
        / "daily-report",
        "wrong_day": root / "2000-01-02" / "live-0123456789ab" / "daily-report",
        "missing_live": root / packet.config["day"] / "other" / "daily-report",
        "wrong_report": root / packet.config["day"] / "live-0123456789ab" / "other",
    }
    output = targets[target]
    with pytest.raises(ValueError, match="recovery output"):
        run_daily_report(tmp_path / "never-read.jsonl", output, generator)
    assert not calls and not output.exists()


def test_runtime_factory_mismatch_is_rejected_without_replacing_either_factory(
    packet, monkeypatch, tmp_path
):
    from sage_vllm_daily.daily_report import model_setup

    original, other = lambda: None, lambda: None
    monkeypatch.setattr(model_setup, "report_generator", original)
    report_cli = SimpleNamespace(report_generator=other)
    config = {k: v for k, v in packet.config.items() if k != "current_report_dir"}
    with pytest.raises(ValueError, match="factory differs"):
        guidance.install_guidance(
            report_cli, {}, overview_checkpoint=config, run_output_root=tmp_path
        )
    assert model_setup.report_generator is original and report_cli.report_generator is other


def test_runtime_binding_rejects_output_under_the_archived_parent(packet, monkeypatch):
    generator, calls = runtime_generator(packet, monkeypatch, packet.old)
    output = packet.old / packet.config["day"] / "live-0123456789ab" / "daily-report"
    with pytest.raises(RuntimeError, match="new output"):
        generator._bind_overview_output(output)
    with pytest.raises(ValueError, match="not been bound"):
        generator._validated("summary_day", {}, "daily-summary:bound")
    assert not calls and not output.exists()


def test_runtime_binding_keeps_old_provenance_checks_before_any_writer(
    packet, monkeypatch, tmp_path
):
    root = tmp_path / "generate"
    packet.config["manifest_sha256"] = "0" * 64
    generator, calls = runtime_generator(packet, monkeypatch, root)
    output = root / packet.config["day"] / "live-0123456789ab" / "daily-report"
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        generator._bind_overview_output(output)
    assert not calls and not output.exists()
