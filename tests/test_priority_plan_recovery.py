"""Offline authorization cannot spend selector calls or reset the daily ledger."""

import copy
import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
from test_daily_hybrid_routing import OTHER, PR, FakeClient, cards

from sage_vllm_daily.agents.harness import HarnessError, LLMResponse
from sage_vllm_daily.daily_report.model_routing import RECOVERY_SCHEMA, HybridModelGenerator

DAY = date(2026, 12, 7)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def restored(directory):
    flash, deep = FakeClient(), FakeClient(deep=True)
    return HybridModelGenerator(flash, deep, max_deep_calls=12, state_dir=directory), flash, deep


def failed_state(directory):
    generator, flash, _ = restored(directory)
    flash.selected = [{"subject_id": "unknown", "reason": "invalid model choice"}]
    with pytest.raises(HarnessError, match="hybrid_priority_selection_failed"):
        generator.prepare(cards())
    path = directory / "state.json"
    state = json.loads(path.read_bytes())
    state.update(
        deep_calls=4,
        summary_calls=1,
        drafted=[PR],
        repaired=[PR],
        completed_requests=["a" * 64],
        failed_subjects=[OTHER],
        summary_failed=True,
        failure_types={OTHER: "HarnessError"},
        failures=[
            {
                "request_hash": "b" * 64,
                "subject_id": OTHER,
                "stage": "priority_draft",
                "error_type": "HarnessError",
            }
        ],
    )
    # Noncanonical bytes prove the approval binds the original file, not a reserialization.
    path.write_bytes(json.dumps(state, indent=3).encode() + b"\n\n")
    return path, state


def recovery_file(path, state_path, state, **updates):
    value = {
        "schema_version": RECOVERY_SCHEMA,
        "day": str(DAY),
        "input_hash": state["priority_plan"]["input_hash"],
        "failed_state_sha256": sha(state_path.read_bytes()),
        "approver": "owner-authorized-operator",
        "reason": "Approved offline plan after contract failure",
        "selected": [{"subject_id": PR, "reason": "Source-backed execution change"}],
    }
    value.update(updates)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path, sha(path.read_bytes()), value


def prepare(generator, path, checksum, **updates):
    return generator.prepare(
        cards(),
        day=DAY,
        priority_plan_recovery=path,
        priority_plan_recovery_sha256=checksum,
        **updates,
    )


@pytest.mark.parametrize("selected", [[], [{"subject_id": PR, "reason": "Reviewed choice"}]])
def test_default_stays_locked_explicit_recovery_preserves_ledgers_and_is_idempotent(
    tmp_path, selected
):
    state_path, state = failed_state(tmp_path)
    before = state_path.read_bytes()
    generator, flash, deep = restored(tmp_path)
    with pytest.raises(HarnessError, match="hybrid_priority_selection_failed"):
        generator.prepare(cards())
    assert state_path.read_bytes() == before
    path, checksum, value = recovery_file(
        tmp_path / "approval.json", state_path, state, selected=selected
    )
    plan = prepare(generator, path, checksum)
    after = json.loads(state_path.read_bytes())
    assert after == {**state, "priority_plan": plan}
    assert plan["selected"] == value["selected"] and plan["status"] == "selected"
    assert plan["error_code"] == "unknown_subject_id"
    assert plan["recovery"] == {
        "schema_version": RECOVERY_SCHEMA,
        "recovery_sha256": checksum,
        "failed_state_sha256": sha(before),
        "approver": value["approver"],
        "reason": value["reason"],
    }
    applied = state_path.read_bytes()
    assert prepare(generator, path, checksum) == plan
    other, next_flash, next_deep = restored(tmp_path)
    assert prepare(other, path, checksum) == plan
    assert other.prepare(cards()) == plan
    assert state_path.read_bytes() == applied
    assert not any(client.calls for client in (flash, deep, next_flash, next_deep))


@pytest.mark.parametrize(
    "fault",
    [
        "day",
        "input_hash",
        "failed_state_sha256",
        "nonfailed",
        "disabled",
        "no_saved_plan",
        "no_state",
        "too_many",
        "unknown",
        "duplicate",
        "empty_reason",
        "long_reason",
        "row_extra",
        "row_missing",
        "selected_type",
        "subject_type",
        "extra",
        "missing",
        "schema",
        "empty_approver",
        "long_approver",
        "empty_approval_reason",
        "long_approval_reason",
        "sha",
        "symlink",
        "parent_symlink",
        "json",
        "duplicate_key",
    ],
)
def test_invalid_recovery_never_changes_state_or_calls_a_model(tmp_path, fault):
    state_path, state = failed_state(tmp_path)
    if fault in {"nonfailed", "disabled", "no_saved_plan"}:
        if fault == "no_saved_plan":
            state["priority_plan"] = None
        else:
            state["priority_plan"]["status"] = "selected" if fault == "nonfailed" else "disabled"
        state_path.write_text(json.dumps(state), encoding="utf-8")
    original = copy.deepcopy(state)
    if state["priority_plan"] is None:
        state = {**state, "priority_plan": {"input_hash": "c" * 64}}
    path, checksum, value = recovery_file(tmp_path / "approval.json", state_path, state)
    if fault in {"day", "input_hash", "failed_state_sha256"}:
        value[fault] = "2000-01-01" if fault == "day" else "0" * 64
    elif fault == "too_many":
        value["selected"] *= 4
    elif fault in {"unknown", "subject_type"}:
        value["selected"][0]["subject_id"] = "foreign" if fault == "unknown" else []
    elif fault == "duplicate":
        value["selected"] *= 2
    elif fault in {"empty_reason", "long_reason"}:
        value["selected"][0]["reason"] = " " if fault == "empty_reason" else "x" * 241
    elif fault == "row_extra":
        value["selected"][0]["approved"] = True
    elif fault == "row_missing":
        value["selected"][0].pop("reason")
    elif fault == "selected_type":
        value["selected"] = {}
    elif fault == "extra":
        value["retry_selector"] = True
    elif fault == "missing":
        value.pop("approver")
    elif fault == "schema":
        value["schema_version"] = "other/1"
    elif fault.endswith("approver"):
        value["approver"] = " " if fault.startswith("empty") else "x" * 121
    elif fault.endswith("approval_reason"):
        value["reason"] = " " if fault.startswith("empty") else "x" * 241
    path.write_text(json.dumps(value), encoding="utf-8")
    if fault == "json":
        path.write_text("not JSON", encoding="utf-8")
    elif fault == "duplicate_key":
        path.write_text(
            path.read_text(encoding="utf-8").replace('"day":', '"day": "bad", "day":'),
            encoding="utf-8",
        )
    checksum = sha(path.read_bytes()) if fault != "sha" else "0" * 64
    if fault == "symlink":
        link = tmp_path / "symlink.json"
        link.symlink_to(path)
        path = link
    elif fault == "parent_symlink":
        link = tmp_path / "linked-directory"
        link.symlink_to(tmp_path, target_is_directory=True)
        path = link / path.name
    before = state_path.read_bytes()
    generator, flash, deep = restored(tmp_path / "fresh" if fault == "no_state" else tmp_path)
    with pytest.raises((ValueError, OSError)):
        prepare(generator, path, checksum)
    assert state_path.read_bytes() == before
    assert json.loads(before) == original
    assert not flash.calls and not deep.calls


@pytest.mark.parametrize(
    "reply,code",
    [
        ("not json", "invalid_json"),
        ("[]", "invalid_top_level_keys"),
        ('{"selected": [], "extra": true}', "invalid_top_level_keys"),
        (json.dumps({"selected": [{}] * 4}), "too_many_subjects"),
        ('{"selected": {}}', "too_many_subjects"),
        (json.dumps({"selected": [{"subject_id": PR}]}), "invalid_row_keys"),
        (
            json.dumps({"selected": [{"subject_id": "unknown", "reason": "choice"}]}),
            "unknown_subject_id",
        ),
        (
            json.dumps({"selected": [{"subject_id": PR, "reason": "choice"}] * 2}),
            "duplicate_subject_id",
        ),
        (json.dumps({"selected": [{"subject_id": PR, "reason": " "}]}), "invalid_reason"),
        (json.dumps({"selected": [{"subject_id": PR, "reason": "x" * 241}]}), "invalid_reason"),
    ],
)
def test_model_errors_have_safe_closed_codes(tmp_path, reply, code):
    class ReplyClient(FakeClient):
        def complete(self, *args, **kwargs):
            self.calls.append("selector")
            return LLMResponse({"role": "assistant", "content": reply}, 0)

    flash = ReplyClient()
    generator = HybridModelGenerator(flash, FakeClient(deep=True), state_dir=tmp_path)
    with pytest.raises(HarnessError):
        generator.prepare(cards())
    plan = json.loads((tmp_path / "state.json").read_bytes())["priority_plan"]
    assert plan["error_code"] == code and len(plan["error_code"]) <= 32
    assert plan["error_type"] == "ValueError"
    assert "error_message" not in plan and "reply" not in plan
    with pytest.raises(HarnessError):
        generator.prepare(cards())
    assert flash.calls == ["selector"]


@pytest.mark.parametrize("candidates", [[{}], [{}] * 65, [cards()[0]] * 2])
def test_invalid_candidates_have_code_without_selector(tmp_path, candidates):
    generator, flash, _ = restored(tmp_path)
    with pytest.raises(HarnessError):
        generator.prepare(candidates)
    assert generator.priority_plan["error_code"] == "candidate_invalid"
    assert not flash.calls


def test_scheduler_queues_exact_recovery_hash_and_rejects_drift(tmp_path, monkeypatch):
    from test_daily_guidance_entrypoint import controller, retained, scheduler, write_json
    from test_paper_screen_scheduler import NOW, fake_worker, save_retained

    instance = controller.__wrapped__(tmp_path)
    record, _ = retained(instance)
    save_retained(instance, record)
    path = instance.root / "priority-recovery.json"
    write_json(path, {"schema_version": RECOVERY_SCHEMA, "day": "2000-01-01"})
    calls = fake_worker(instance, monkeypatch)
    result = instance.run_once(date(2000, 1, 1), retry=True, priority_plan_recovery=path, now=NOW)
    job = scheduler.read_json(Path(result["job_file"]))
    checksum = sha(path.read_bytes())
    for owner in (job, result, result["attempts"][-1]):
        assert owner["priority_plan_recovery"] == str(path)
        assert owner["priority_plan_recovery_sha256"] == checksum
    assert len(calls) == 1
    for flag, expected in (
        ("--priority-plan-recovery", str(path)),
        ("--priority-plan-recovery-sha256", checksum),
    ):
        assert job["command"][job["command"].index(flag) + 1] == expected
    scheduler.check_queued_priority_recovery(job, instance.root)
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed"):
        scheduler.check_queued_priority_recovery(job, instance.root)


def test_live_candidate_drift_is_rejected_without_rewriting_failed_state(tmp_path):
    state_path, state = failed_state(tmp_path)
    path, checksum, _ = recovery_file(tmp_path / "approval.json", state_path, state)
    changed = cards()
    changed[0]["event"]["title"] += " new live input"
    generator, flash, deep = restored(tmp_path)
    before = state_path.read_bytes()
    with pytest.raises(ValueError, match="input_mismatch"):
        generator.prepare(
            changed, day=DAY, priority_plan_recovery=path, priority_plan_recovery_sha256=checksum
        )
    assert state_path.read_bytes() == before and not flash.calls and not deep.calls


def test_recovery_is_reused_after_a_charged_downstream_summary(tmp_path):
    state_path, state = failed_state(tmp_path)
    path, checksum, _ = recovery_file(tmp_path / "approval.json", state_path, state)
    generator, flash, deep = restored(tmp_path)
    plan = prepare(generator, path, checksum)
    generator._generate(
        "summary_day", {"body": "new offline synthesis"}, "summary:recovered", require_json=True
    )
    after_writing = state_path.read_bytes()
    assert json.loads(after_writing)["deep_calls"] == state["deep_calls"] + 1
    assert json.loads(after_writing)["summary_calls"] == state["summary_calls"] + 1
    assert len(deep.calls) == 1 and not flash.calls
    next_generator, next_flash, next_deep = restored(tmp_path)
    assert prepare(next_generator, path, checksum) == plan
    assert next_generator.prepare(cards()) == plan
    assert state_path.read_bytes() == after_writing
    assert not next_flash.calls and not next_deep.calls


def test_scheduler_rechecks_recovery_hash_before_accepting_worker_result(tmp_path, monkeypatch):
    from test_daily_guidance_entrypoint import controller, retained, scheduler, write_json
    from test_paper_screen_scheduler import NOW

    instance = controller.__wrapped__(tmp_path)
    record, _ = retained(instance)
    path = instance.root / "recovery.json"
    write_json(path, {"offline": "synthetic authorization"})
    checksum = sha(path.read_bytes())
    attempt = instance.root / "attempt"
    record.update(
        status="running",
        job_id="synthetic-job",
        attempt_dir=str(attempt),
        output_root=str(instance.root / "output"),
        command=[
            "python",
            "assemble-report",
            "--priority-plan-recovery",
            str(path),
            "--priority-plan-recovery-sha256",
            checksum,
        ],
        priority_plan_recovery=str(path),
        priority_plan_recovery_sha256=checksum,
        attempts=[{}],
    )
    write_json(
        attempt / "result.json",
        {
            "job_id": record["job_id"],
            "day": "2000-01-01",
            "returncode": 0,
            "finished_at": scheduler.stamp(NOW),
        },
    )
    path.write_bytes(path.read_bytes() + b"\n")

    def forbidden(*args, **kwargs):
        pytest.fail("Changed recovery must never reach output acceptance")

    monkeypatch.setattr(scheduler, "check_program_output", forbidden)
    instance.reconcile(record, "2000-01-01", NOW)
    assert record["status"] == "review_blocked"


@pytest.mark.parametrize("change", ["missing_sha", "missing_path", "wrong_sha", "flash_policy"])
@pytest.mark.parametrize("command", ["run", "assemble-report"])
def test_cli_rejects_recovery_configuration_before_starting_pipeline(
    tmp_path, monkeypatch, command, change
):
    import sys

    from sage_vllm_daily import cli
    from sage_vllm_daily.daily_report import cli as report_cli

    state_path, state = failed_state(tmp_path)
    path, checksum, _ = recovery_file(tmp_path / "approval.json", state_path, state)
    arguments = [
        command,
        "--date",
        str(DAY),
        "--model-state-dir",
        str(tmp_path),
        "--backend",
        "opencode-go",
    ]
    if command == "run":
        arguments += ["--daily-report", "--input", str(tmp_path / "events.json")]
    else:
        arguments += [
            "--input",
            str(tmp_path / "cards.jsonl"),
            "--output",
            str(tmp_path / "out"),
            "--model",
        ]
    if change != "missing_path":
        arguments += ["--priority-plan-recovery", str(path)]
    if change != "missing_sha":
        arguments += [
            "--priority-plan-recovery-sha256",
            "0" * 64 if change == "wrong_sha" else checksum,
        ]
    if change == "flash_policy":
        arguments += ["--model-policy", "flash"]

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid authorization must fail before starting model work")

    monkeypatch.setattr(cli, "run_pipeline", forbidden)
    monkeypatch.setattr(report_cli, "report_generator", forbidden)
    monkeypatch.setattr(sys, "argv", ["sage-daily", *arguments])
    before = state_path.read_bytes()
    assert cli.main() == 2
    assert state_path.read_bytes() == before
