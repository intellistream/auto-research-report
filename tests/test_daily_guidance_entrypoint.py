"""Released guidance wiring with temporary fixtures and mock clients; no HTTP/model."""

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTROL = ROOT / "deploy/daily-report"
DAY = "2000-01-01"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


scheduler = load_module("guidance_entry_scheduler", CONTROL / "scheduler.py")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seal(release):
    files = {
        p.relative_to(release).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in release.rglob("*")
        if p.is_file() and p.name != "release-receipt.json"
    }
    write_json(
        release / "release-receipt.json", {"release_id": "mock-release", "files_sha256": files}
    )


@pytest.fixture
def release(tmp_path):
    release = tmp_path / "release"
    source = release / "generator/src/sage_vllm_daily"
    (source / "daily_report").mkdir(parents=True)
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "daily_report/__init__.py").write_text("", encoding="utf-8")
    (source / "daily_report/model_setup.py").write_text(
        "def report_generator(): pass\n", encoding="utf-8"
    )
    (source / "daily_report/cli.py").write_text(
        "from .model_setup import report_generator\n", encoding="utf-8"
    )
    (source / "cli.py").write_text(
        "import json, os, sys\n"
        "def main():\n"
        " print(json.dumps({'arguments':sys.argv[1:], 'release':os.environ['SAGE_DAILY_MODEL_RELEASE']}))\n"
        " return 0\n",
        encoding="utf-8",
    )
    shutil.copyfile(CONTROL / "entrypoint.py", release / "entrypoint.py")
    helpers = release / "generator/deploy/daily-report"
    helpers.mkdir(parents=True)
    for name in ("assemble_current_guidance.py", "reuse_kimi_overview.py"):
        shutil.copyfile(CONTROL / name, helpers / name)
    seal(release)
    return release


@pytest.fixture
def checkpoint(tmp_path):
    checkpoint = tmp_path / "reader"
    for name in ("reader-entries.json", "reader-delivery.json"):
        write_json(checkpoint / name, {})
    return checkpoint


def seed_for(release, path):
    value = {
        "entrypoint": str(release / "entrypoint.py"),
        "generator_src": str(release / "generator/src"),
        "placement_guidance": {"reader-placement:subject": "exact archived source note"},
    }
    write_json(path, value)
    return value


def arguments(checkpoint):
    return [
        "assemble-report",
        "--date",
        DAY,
        "--reader-checkpoint",
        str(checkpoint),
        "--direct-reader-writing",
        "--model",
        "--backend",
        "opencode-go",
    ]


def invoke(release, args):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(release / "entrypoint.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def test_no_seed_preserves_original_arguments_and_same_day_state_injection(release, checkpoint):
    args = arguments(checkpoint)
    result = invoke(release, args)
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    assert actual == {
        "arguments": [
            *args,
            "--model-state-dir",
            str(Path("/root/daily-report/data/production/days") / DAY / "model-routing"),
        ],
        "release": "mock-release",
    }
    explicit = [*args, "--model-state-dir", "unchanged-state-path"]
    assert json.loads(invoke(release, explicit).stdout)["arguments"] == explicit


def test_seed_is_removed_before_original_cli_and_bound_to_scheduled_bytes(
    release, checkpoint, tmp_path
):
    seed = tmp_path / "seed.json"
    seed_for(release, seed)
    result = invoke(
        release,
        [
            *arguments(checkpoint),
            "--guidance-seed",
            str(seed),
            "--guidance-seed-sha256",
            scheduler.digest(seed),
        ],
    )
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)["arguments"]
    assert not any("guidance-seed" in x for x in actual)
    assert actual[: len(arguments(checkpoint))] == arguments(checkpoint)


@pytest.mark.parametrize(
    "attack",
    ["other_release", "drift", "helper_drift", "python", "missing_checkpoint", "run", "duplicate"],
)
def test_invalid_seed_or_non_recovery_is_rejected_before_generator(
    release, checkpoint, tmp_path, attack
):
    seed = tmp_path / "seed.json"
    value = seed_for(release, seed)
    checksum = scheduler.digest(seed)
    args = arguments(checkpoint)
    if attack == "other_release":
        other = tmp_path / "other"
        shutil.copytree(release, other)
        value.update(
            entrypoint=str(other / "entrypoint.py"), generator_src=str(other / "generator/src")
        )
        write_json(seed, value)
        checksum = scheduler.digest(seed)
    elif attack == "drift":
        value["placement_guidance"]["reader-placement:subject"] = "changed note"
        write_json(seed, value)
    elif attack == "helper_drift":
        (release / "generator/deploy/daily-report/assemble_current_guidance.py").write_text(
            "raise AssertionError('unsealed')"
        )
    elif attack == "python":
        seed.write_text("raise AssertionError('never execute seed')", encoding="utf-8")
        checksum = scheduler.digest(seed)
    elif attack == "missing_checkpoint":
        (checkpoint / "reader-delivery.json").unlink()
    elif attack == "run":
        args[0] = "run"
    elif attack == "duplicate":
        args += ["--guidance-seed", str(seed)]
    result = invoke(
        release, [*args, "--guidance-seed", str(seed), "--guidance-seed-sha256", checksum]
    )
    assert result.returncode != 0 and not result.stdout
    expected = {
        "other_release": "this active release",
        "drift": "checksum differs",
        "helper_drift": "checksum differs",
        "python": "JSONDecodeError",
        "missing_checkpoint": "real reader checkpoint",
        "run": "assemble-report",
        "duplicate": "exactly one",
    }
    assert expected[attack] in result.stderr


def test_real_report_factory_is_wrapped_without_replacing_clients_budget_or_cache(
    release, checkpoint, tmp_path
):
    # Only LLMClient transport and the final CLI action are mocked. The released
    # report_generator, HybridModelGenerator and guidance adapter are real code.
    shutil.rmtree(release / "generator/src")
    shutil.copytree(
        ROOT / "src", release / "generator/src", ignore=shutil.ignore_patterns("__pycache__")
    )
    seal(release)
    seed = tmp_path / "seed.json"
    seed_for(release, seed)
    state = tmp_path / "model-routing"
    bootstrap = """
import json, runpy, socket, sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
release, checkpoint, seed, state = map(Path, sys.argv[1:])
def denied(*a, **k): raise AssertionError('HTTP/socket forbidden in CPU test')
sys.path.insert(0, str(release/'generator/src'))
from sage_vllm_daily import cli
from sage_vllm_daily.config import ModelConfig
from sage_vllm_daily.daily_report import cli as report_cli, model_setup
socket.socket = denied
calls, clients = [], []
class MockClient:
 def __init__(self, config, **kwargs): self.config=config; clients.append(self)
 def __enter__(self): return self
 def __exit__(self, *args): pass
 def complete(self, *args, **kwargs): calls.append((args, kwargs)); return 'mock'
model_setup.LLMClient = MockClient
original_factory = report_cli.report_generator
def inspect():
 assert report_cli.report_generator.__wrapped__ is original_factory
 with ExitStack() as stack:
  config=ModelConfig(base_url='https://models.invalid/v1',model='deepseek-v4.1-flash',provider='opencode-go')
  generator=report_cli.report_generator(stack, config, state_dir=state)
  assert generator.client.original is clients[0] and generator.deep_client is clients[1]
  assert [c.config.model for c in clients]==['deepseek-v4.1-flash','kimi-k3.1-pro']
  assert (generator.max_deep_calls,generator._reserved_summary,generator.priority_limit)==(12,2,3)
  assert generator._state.directory==state and generator._cache=={}
  messages=[{'role':'system','content':'original'}]
  generator.client.complete('research',messages,SimpleNamespace(card_id='reader-placement:subject'),require_json=True)
  assert 'exact archived source note' in calls[-1][0][1][0]['content']
  assert messages==[{'role':'system','content':'original'}]
  assert calls[-1][1]=={'require_json':True}
  generator.client.complete('research',messages,SimpleNamespace(card_id='other'))
  assert calls[-1][0][1] is messages
 print(json.dumps({'factory':'real','http_calls':0,'limits':[12,2,3]}))
 return 0
cli.main=inspect
sys.argv=[str(release/'entrypoint.py'),'assemble-report','--date','2000-01-01','--reader-checkpoint',str(checkpoint),'--model','--direct-reader-writing','--backend','opencode-go','--guidance-seed',str(seed),'--model-state-dir',str(state)]
runpy.run_path(str(release/'entrypoint.py'),run_name='__main__')
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-c",
            bootstrap,
            str(release),
            str(checkpoint),
            str(seed),
            str(state),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"factory": "real", "http_calls": 0, "limits": [12, 2, 3]}


@pytest.fixture
def controller(tmp_path):
    data = tmp_path / "production"
    source = tmp_path / "generator"
    source.mkdir()
    font = tmp_path / "font.ttf"
    font.write_bytes(b"mock font")
    config = scheduler.Config(
        data,
        source,
        font,
        tmp_path / "secrets.json",
        ("python", "entrypoint.py"),
        start_date=date.fromisoformat(DAY),
    )
    instance = scheduler.Scheduler(config)
    return instance


def retained(instance):
    day_root = instance.root / "days" / DAY
    write_json(
        day_root / "collections" / DAY / "collect-original/manifest.json", {"status": "complete"}
    )
    old = day_root / "old"
    for name in ("reader-entries.json", "reader-delivery.json"):
        write_json(old / name, {})
    cards = old / "cards.jsonl"
    cards.write_text("mock retained cards", encoding="utf-8")
    record = {
        "status": "review_blocked",
        "attempts": [],
        "automatic_attempts": 1,
        "resume": {"cards": str(cards), "reader_checkpoint": str(old)},
    }
    return record, old


def test_plan_passes_guidance_only_to_assemble_with_exact_sha(controller):
    record, old = retained(controller)
    seed = controller.root / "seed.json"
    write_json(seed, {})
    checksum = scheduler.digest(seed)
    command, _, phase = controller._plan(
        DAY, record, controller.root / "attempt", old, seed, checksum
    )
    assert phase == "assemble"
    assert command[-4:] == ["--guidance-seed", str(seed), "--guidance-seed-sha256", checksum]
    assert not {"--collect", "--shortlist-high-value", "--recheck-archived-evidence"}.intersection(
        command
    )
    with pytest.raises(ValueError, match="changed while planning"):
        controller._plan(DAY, record, controller.root / "attempt", old, seed, "0" * 64)


def test_cold_generation_cannot_use_guidance(controller):
    seed = controller.root / "seed.json"
    write_json(seed, {})
    with pytest.raises(ValueError, match="retained Cards"):
        controller._plan(
            DAY, {"resume": {}}, controller.root / "attempt", None, seed, scheduler.digest(seed)
        )


@pytest.mark.parametrize("override", [False, True])
def test_initial_checkpoint_recovery_forwards_existing_reader_checkpoint(controller, override):
    record, old = retained(controller)
    record["resume"].pop("cards")
    checkpoint = controller.root / "old.failed/analysis.json"
    write_json(checkpoint, {})
    record["resume"]["analysis_checkpoint"] = str(checkpoint)
    corrected = controller.root / "corrected-reader"
    for name in ("reader-entries.json", "reader-delivery.json"):
        write_json(corrected / name, {})
    command, _, phase = controller._plan(
        DAY, record, controller.root / "attempt", corrected if override else None
    )
    assert phase == "generate" and command[2] == "run"
    assert command[command.index("--analysis-checkpoint") + 1] == str(checkpoint)
    assert command[command.index("--reader-checkpoint") + 1] == str(corrected if override else old)
    assert "--collection" in command
    assert not {"--collect", "--shortlist-high-value", "--recheck-archived-evidence"}.intersection(
        command
    )


def test_initial_recovery_forwards_only_the_bound_overview_guidance(controller):
    record, old = retained(controller)
    record["resume"].pop("cards")
    record["resume"]["analysis_checkpoint"] = str(controller.root / "old.failed/analysis.json")
    seed = controller.root / "seed.json"
    write_json(seed, {"overview_checkpoint": {"day": DAY}})
    command, _, phase = controller._plan(
        DAY, record, controller.root / "attempt", old, seed, scheduler.digest(seed)
    )
    assert phase == "generate" and command[2] == "run"
    assert command[-4:] == [
        "--guidance-seed",
        str(seed),
        "--guidance-seed-sha256",
        scheduler.digest(seed),
    ]
    for invalid in ({}, {"overview_checkpoint": {"day": DAY, "current_report_dir": "guessed"}}):
        write_json(seed, invalid)
        with pytest.raises(ValueError, match="runtime-bound overview"):
            controller._plan(
                DAY, record, controller.root / "attempt", old, seed, scheduler.digest(seed)
            )


@pytest.mark.parametrize(
    "attack",
    [
        None,
        "no_initial",
        "no_sources",
        "partial_sources",
        "no_failures",
        "wrong_day",
        "guessed_output",
        "no_overview",
    ],
)
def test_released_initial_recovery_seed_is_strictly_scoped(release, checkpoint, tmp_path, attack):
    initial = tmp_path / "old.analysis/analysis.json"
    collection = tmp_path / "collection"
    write_json(initial, {"status": "failed", "failures": [{"event_id": "mock-missing"}]})
    write_json(collection / "manifest.json", {"status": "complete"})
    seed = tmp_path / "seed.json"
    value = seed_for(release, seed)
    value["overview_checkpoint"] = {"day": DAY}
    args = [
        "run",
        "--date",
        DAY,
        "--collection",
        str(collection),
        "--analysis-checkpoint",
        str(initial),
        "--reader-checkpoint",
        str(checkpoint),
        "--daily-report",
        "--direct-reader-writing",
        "--backend",
        "opencode-go",
        "--output",
        str(tmp_path / "generate"),
    ]
    if attack == "no_initial":
        args[args.index("--analysis-checkpoint") : args.index("--analysis-checkpoint") + 2] = []
    elif attack == "no_sources":
        (collection / "manifest.json").unlink()
    elif attack == "partial_sources":
        write_json(collection / "manifest.json", {"status": "partial"})
    elif attack == "no_failures":
        write_json(initial, {"status": "complete", "failures": []})
    elif attack == "wrong_day":
        value["overview_checkpoint"]["day"] = "2000-01-02"
    elif attack == "guessed_output":
        value["overview_checkpoint"]["current_report_dir"] = str(tmp_path / "guessed")
    elif attack == "no_overview":
        value.pop("overview_checkpoint")
    write_json(seed, value)
    result = invoke(
        release,
        [*args, "--guidance-seed", str(seed), "--guidance-seed-sha256", scheduler.digest(seed)],
    )
    if attack is None:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["arguments"][: len(args)] == args
    else:
        assert result.returncode != 0 and not result.stdout


@pytest.mark.parametrize("missing", ["analysis_checkpoint", "reader_checkpoint", "collection"])
def test_initial_reader_override_requires_both_checkpoints_and_complete_sources(
    controller, missing
):
    record, old = retained(controller)
    record["resume"].pop("cards")
    record["resume"]["analysis_checkpoint"] = str(controller.root / "old.failed/analysis.json")
    if missing == "collection":
        (
            controller.root / "days" / DAY / "collections" / DAY / "collect-original/manifest.json"
        ).unlink()
    else:
        record["resume"].pop(missing)
    with pytest.raises(ValueError, match="requires retained Cards"):
        controller._plan(DAY, record, controller.root / "attempt", old)


def test_cold_run_once_rejects_seed_before_starting_a_worker(controller, monkeypatch):
    seed = controller.root / "seed.json"
    write_json(seed, {})
    monkeypatch.setattr(scheduler, "private_environment", lambda p: {})

    def forbidden(*args, **kwargs):
        raise AssertionError("Cold source/model worker must not start")

    monkeypatch.setattr(scheduler.subprocess, "Popen", forbidden)
    with pytest.raises(ValueError, match="retained Cards"):
        controller.run_once(
            date.fromisoformat(DAY),
            retry=True,
            guidance_seed=seed,
            now=datetime(2000, 1, 2, tzinfo=timezone.utc),
        )
    assert not (controller.root / "days" / DAY / "attempts").exists()


@pytest.mark.parametrize("retry,outside", [(False, False), (True, True)])
def test_scheduler_requires_explicit_retry_and_seed_inside_data_root(
    controller, tmp_path, retry, outside
):
    seed = (tmp_path if outside else controller.root) / "seed.json"
    write_json(seed, {})
    with pytest.raises(ValueError, match="outside|explicit --retry"):
        controller.run_once(
            date.fromisoformat(DAY),
            retry=retry,
            guidance_seed=seed,
            now=datetime(2000, 1, 2, tzinfo=timezone.utc),
        )
    assert not controller.state_path.exists()


@pytest.mark.parametrize("guided", [False, True])
def test_run_once_records_hash_without_changing_retained_checkpoint_or_model_state(
    controller, monkeypatch, guided
):
    record, old = retained(controller)
    state = {
        "schema_version": 1,
        "generator_commit": scheduler.FROZEN_COMMIT,
        "days": {DAY: record},
    }
    controller.save(state)
    routing = controller.root / "days" / DAY / "model-routing/state.json"
    write_json(routing, {"deep_calls": 6, "summary_calls": 1, "pending": None})
    before = {p: p.read_bytes() for p in [routing, *old.iterdir()]}
    seed = controller.root / "seed.json"
    write_json(seed, {})
    calls = []
    monkeypatch.setattr(scheduler, "private_environment", lambda p: {})
    monkeypatch.setattr(controller, "reconcile", lambda *a, **k: None)
    monkeypatch.setattr(scheduler, "process_identity", lambda p: None)
    monkeypatch.setattr(
        scheduler.subprocess,
        "Popen",
        lambda *a, **k: calls.append(a) or SimpleNamespace(pid=12345, wait=lambda: 0),
    )
    result = controller.run_once(
        date.fromisoformat(DAY),
        retry=True,
        reader_checkpoint=old,
        guidance_seed=seed if guided else None,
        now=datetime(2000, 1, 2, tzinfo=timezone.utc),
    )
    job = scheduler.read_json(Path(result["job_file"]))
    assert len(calls) == 1 and result["phase"] == "assemble"
    assert {p: p.read_bytes() for p in before} == before
    if guided:
        for packet in (job, result, result["attempts"][-1]):
            assert packet["guidance_seed_sha256"] == scheduler.digest(seed)
            assert packet["guidance_seed"] == str(seed)
    else:
        assert "guidance_seed_sha256" not in job and "--guidance-seed" not in job["command"]


def test_scheduler_cli_preserves_same_run_once_api(monkeypatch, capsys, tmp_path):
    calls = []
    monkeypatch.setattr(scheduler.Config, "load", lambda p: None)
    monkeypatch.setattr(
        scheduler,
        "Scheduler",
        lambda config: SimpleNamespace(
            run_once=lambda *a, **k: calls.append((a, k)) or {"status": "review_ready"}
        ),
    )
    seed = tmp_path / "seed.json"
    assert (
        scheduler.main(
            [
                "--config",
                str(tmp_path / "config.json"),
                "run-once",
                "--date",
                DAY,
                "--retry",
                "--guidance-seed",
                str(seed),
            ]
        )
        == 0
    )
    assert calls == [
        (
            (date.fromisoformat(DAY),),
            {"retry": True, "reader_checkpoint": None, "guidance_seed": seed},
        )
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "review_ready"
