"""Frozen cross-track wire vectors plus fail-closed transition/restore/gate tests."""

import ast
import json
import subprocess
import sys
import tomllib
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

import research_agent_core as core

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "tests/golden_vectors.json").read_text(encoding="utf-8"))
WIRE_TYPES = {
    "run": core.RunEnvelope,
    "tool_spec": core.ToolSpec,
    "tool_call": core.ToolCall,
    "tool_result": core.ToolResult,
    "context": core.ContextPlan,
    "budget": core.BudgetState,
    "checkpoint": core.Checkpoint,
    "stage": core.StageEnvelope,
    "outcome": core.StageOutcome,
    "benchmark_case": core.ChatBenchmarkCase,
    "measurement": core.ChatBenchmarkMeasurement,
}


def envelope():
    return core.RunEnvelope.from_dict(VECTORS[0]["run"])


def event(**changes):
    return core.RunEvent.from_dict(VECTORS[0]["events"][0] | changes)


def checkpoint(**changes):
    return core.Checkpoint.from_dict(VECTORS[0]["checkpoint"] | changes)


def budget(**changes):
    return core.BudgetState(
        max_sends=3, max_steps=4, max_tools=8, deadline_epoch_s=200, max_cost_units=100, **changes
    )


def unknown(state=None, **changes):
    return core.record_call_outcome(
        state or budget(),
        call_id="paid-1",
        state=core.BillingState.SENT_UNKNOWN,
        reserved_units=20,
        now_epoch_s=100,
        **changes,
    )


def receipt(current, **changes):
    values = {
        "call_id": "paid-1",
        "state": core.BillingState.SETTLED,
        "reserved_units": 20,
        "actual_units": 12,
        "receipt_id": "provider-receipt-1",
        "now_epoch_s": 201,
    }
    return core.record_call_outcome(current, **(values | changes))


def measurements(**sage_changes):
    common = {
        "case_id": "public-question",
        "sample_id": "1",
        "ttft_ms": 1000,
        "dispatch_overhead_ms": 10,
        "total_ms": 5000,
        "rss_mib": 768,
        "delta_rss_mib": 0,
        "cancel_post_2s_sends": 0,
        "parity_hash": "same-answer",
    }
    return [
        core.ChatBenchmarkMeasurement(backend=core.RunnerBackend.PYTHON_DIRECT, **common),
        core.ChatBenchmarkMeasurement(
            backend=core.RunnerBackend.SAGE_ISOLATED,
            **(
                common
                | {"dispatch_overhead_ms": 510, "rss_mib": 1024, "delta_rss_mib": 256}
                | sage_changes
            ),
        ),
    ]


@pytest.mark.parametrize("vector", VECTORS, ids=lambda vector: vector["name"])
def test_golden_vectors_round_trip_all_contracts(vector):
    for key, cls in WIRE_TYPES.items():
        if key in vector:
            wire = vector[key]
            parsed = cls.from_dict(wire)
            assert parsed.to_dict() == wire
            assert cls.from_dict(json.loads(json.dumps(parsed.to_dict()))) == parsed
    events = [core.RunEvent.from_dict(wire) for wire in vector["events"]]
    assert [item.to_dict() for item in events] == vector["events"]
    core.validate_sequence(events)
    core.validate_resume(
        core.Checkpoint.from_dict(vector["checkpoint"]), core.RunEnvelope.from_dict(vector["run"])
    )


def test_vectors_cover_five_tracks_two_chat_backends_and_four_skills():
    assert {vector["run"]["track"] for vector in VECTORS} == set(core.TrackKind)
    assert {
        vector["run"]["backend"] for vector in VECTORS if vector["run"]["track"] == "personal_agent"
    } == set(core.RunnerBackend)
    assert {vector["name"] for vector in VECTORS if vector["run"]["track"] == "research_skill"} == {
        "paper_reading",
        "problem_definition",
        "method_design",
        "review_diagnosis",
    }


@pytest.mark.parametrize("key", ["max_steps", "max_sends"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "2"])
def test_invalid_run_budget_rejected(key, value):
    with pytest.raises(ValueError):
        replace(envelope(), **{key: value})


def test_backend_cannot_mutate_or_change_on_continuation():
    run = envelope()
    with pytest.raises(FrozenInstanceError):
        run.backend = core.RunnerBackend.PYTHON_DIRECT
    core.validate_run_continuation(run, run)
    with pytest.raises(ValueError):
        core.validate_run_continuation(run, replace(run, backend=core.RunnerBackend.PYTHON_DIRECT))


def test_nested_json_is_copied_frozen_and_export_is_detached():
    wire = json.loads(json.dumps(VECTORS[0]["tool_spec"]))
    spec = core.ToolSpec.from_dict(wire)
    wire["input_schema"]["required"].append("private_extra")
    assert spec.input_schema["required"] == ("entry_id",)
    with pytest.raises(TypeError):
        spec.input_schema["properties"]["entry_id"]["type"] = "number"
    exported = spec.to_dict()
    exported["input_schema"]["required"].append("other")
    assert "other" not in spec.input_schema["required"]


@pytest.mark.parametrize("field", ["seq", "attempt", "fence"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_illegal_event_identity_rejected(field, value):
    with pytest.raises(ValueError):
        event(**{field: value})


@pytest.mark.parametrize(
    "changes", [{"seq": 1}, {"seq": 0}, {"seq": 2, "fence": 1}, {"seq": 2, "run_id": "another-run"}]
)
def test_event_sequence_rejects_duplicates_reorder_stale_owner_and_mixed_run(changes):
    with pytest.raises(ValueError):
        core.validate_sequence([event(fence=2), event(**changes)])


def test_event_fence_and_seq_can_advance_and_have_gaps():
    core.validate_sequence([event(), event(seq=3, fence=2)])
    core.validate_sequence([])


@pytest.mark.parametrize("at", ["yesterday", "2026-12-18T12:00:00"])
def test_event_requires_timezone_timestamp(at):
    with pytest.raises(ValueError):
        event(at=at)


@pytest.mark.parametrize(
    "key",
    [
        "authorization",
        "API_KEY",
        "access-token",
        "clientSecret",
        "cookie",
        "raw_body",
        "private_text",
        "password",
        "credentials",
    ],
)
def test_sensitive_diagnostic_and_checkpoint_keys_rejected(key):
    for factory in (event, checkpoint):
        with pytest.raises(ValueError):
            factory(diagnostic={key: "canary-do-not-log"})
    with pytest.raises(ValueError):
        core.Checkpoint.from_dict(VECTORS[0]["checkpoint"] | {key: "canary"})


@pytest.mark.parametrize(
    "diagnostic",
    [
        {"message": "body"},
        {"error_code": "private body with spaces"},
        {"count": True},
        {"retryable": "yes"},
        {"error_code": {"api_key": "canary"}},
        {"elapsed_ms": float("nan")},
    ],
)
def test_diagnostic_rejects_non_allowlist_free_text_wrong_types_and_nonfinite(diagnostic):
    with pytest.raises(ValueError):
        event(diagnostic=diagnostic)


def test_unknown_debt_preserved_until_receipt_and_execution_separate():
    state = unknown()
    assert state.attempts == 1
    assert state.unknown_liability_units == 20 and state.known_cost_units == 0
    assert state.settlement_status is core.SettlementStatus.PENDING
    assert core.BudgetState.from_dict(state.to_dict()) == state
    settled = receipt(state)
    assert settled.unknown_liability_units == 0 and settled.known_cost_units == 12
    assert settled.attempts == 1 and settled.settlement_status is core.SettlementStatus.SETTLED
    assert receipt(settled) == settled
    assert unknown(state) == state


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "not_sent", "actual_units": 0, "receipt_id": None, "trusted_not_sent": True},
        {"actual_units": 0, "receipt_id": None},
        {"actual_units": 0, "receipt_id": ""},
        {"reserved_units": 1},
        {"state": "sent_unknown", "actual_units": 0, "receipt_id": None},
    ],
)
def test_unknown_cannot_become_zero_refund_without_real_receipt(changes):
    with pytest.raises(ValueError):
        receipt(unknown(), **changes)


def test_zero_actual_cost_allowed_only_with_settled_receipt():
    assert receipt(unknown(), actual_units=0).known_cost_units == 0


def test_not_sent_requires_explicit_trusted_proof():
    values = {
        "call_id": "rejected-before-send",
        "state": core.BillingState.NOT_SENT,
        "reserved_units": 20,
        "actual_units": 0,
        "now_epoch_s": 100,
    }
    with pytest.raises(ValueError):
        core.record_call_outcome(budget(), **values)
    state = core.record_call_outcome(budget(), trusted_not_sent=True, **values)
    assert state.unknown_liability_units == state.known_cost_units == 0
    assert state.attempts == 1


def test_unknown_blocks_new_paid_attempts_and_terminal_rewrites():
    with pytest.raises(ValueError):
        core.record_call_outcome(
            unknown(), call_id="paid-2", state="sent_unknown", reserved_units=20, now_epoch_s=100
        )
    with pytest.raises(ValueError):
        receipt(receipt(unknown()), actual_units=0)
    with pytest.raises(ValueError):
        receipt(budget(), now_epoch_s=100)


def test_actual_overrun_is_preserved_and_blocks_new_sends():
    state = receipt(unknown(), actual_units=101)
    assert state.known_cost_units == 101
    with pytest.raises(ValueError):
        core.record_call_outcome(
            state, call_id="another", state="sent_unknown", reserved_units=1, now_epoch_s=100
        )


@pytest.mark.parametrize("change", [{"reserved_units": 101}, {"now_epoch_s": 200}])
def test_send_checks_wallet_and_deadline(change):
    values = {
        "call_id": "paid-1",
        "state": "sent_unknown",
        "reserved_units": 20,
        "now_epoch_s": 100,
    }
    with pytest.raises(ValueError):
        core.record_call_outcome(budget(), **(values | change))


def test_attempt_step_and_tool_limits():
    state = budget()
    for number in range(3):
        state = core.record_call_outcome(
            state,
            call_id=f"rejected-{number}",
            state="not_sent",
            reserved_units=1,
            actual_units=0,
            trusted_not_sent=True,
            now_epoch_s=100,
        )
    with pytest.raises(ValueError):
        core.record_call_outcome(
            state, call_id="fourth", state="sent_unknown", reserved_units=1, now_epoch_s=100
        )
    state = core.advance_budget(state, steps=4, tools=8, now_epoch_s=100)
    assert (state.steps, state.tools) == (4, 8)
    for kwargs in (
        {"steps": 1},
        {"tools": 1},
        {"steps": -1},
        {"steps": True},
        {"now_epoch_s": 200},
    ):
        with pytest.raises(ValueError):
            core.advance_budget(state, **({"now_epoch_s": 100} | kwargs))


@pytest.mark.parametrize(
    "changes",
    [
        {"backend": "python_direct"},
        {"workflow_version": "2"},
        {"input_hash": "changed"},
        {"run_id": "another"},
        {"contract_version": "2.0"},
    ],
)
def test_resume_rejects_frozen_identity_changes(changes):
    with pytest.raises(ValueError):
        core.validate_resume(checkpoint(**changes), envelope())


def test_checkpoint_cannot_hide_or_replay_unknown_paid_steps():
    call = unknown().calls[0]
    saved = checkpoint(billing_call_ids=[call.call_id], billing_calls=[call.to_dict()])
    with pytest.raises(ValueError, match="cannot be replayed"):
        core.validate_resume(saved, envelope())
    with pytest.raises(ValueError, match="every billing record"):
        checkpoint(billing_call_ids=[call.call_id], billing_calls=[])
    settled_call = receipt(unknown()).calls[0]
    core.validate_resume(replace(saved, billing_calls=(settled_call,)), envelope())
    for status in (core.ExecutionStatus.CANCELLED, core.ExecutionStatus.FAILED):
        outcome = core.StageOutcome(
            run_id=saved.run_id,
            stage_id="repair",
            execution_status=status,
            settlement_status=core.SettlementStatus.PENDING,
            items=(),
            checkpoint=saved,
        )
        assert outcome.settlement_status is core.SettlementStatus.PENDING
        with pytest.raises(ValueError):
            replace(outcome, settlement_status=core.SettlementStatus.SETTLED)


def test_context_budgets_are_independent_and_invalid_capacity_rejected():
    original = core.ContextPlan.from_dict(VECTORS[0]["context"])
    larger_http = replace(original, request_bytes_limit=1024 * 1024)
    assert larger_http.context_window_tokens == original.context_window_tokens
    for changes in (
        {"output_reserve_tokens": original.context_window_tokens},
        {"safety_margin_tokens": -1},
        {"request_bytes_limit": 0},
        {"coverage": {"covered": 1.1}},
        {"coverage": {"sent": True}},
    ):
        with pytest.raises(ValueError):
            replace(original, **changes)


def test_tool_preview_bound_uses_utf8_and_retains_real_exit_status():
    result = core.ToolResult.from_dict(VECTORS[0]["tool_result"])
    assert replace(result, preview="中" * 4000, exit_code=7).exit_code == 7
    for changes in (
        {"preview": "中" * 4001},
        {"data_only": False},
        {"exit_code": True},
        {"name": "arbitrary.shell"},
    ):
        with pytest.raises(ValueError):
            replace(result, **changes)


def test_gate_inclusive_all_boundaries_pass_and_round_trip():
    gate = core.evaluate_sage_chat_gate(measurements())
    assert gate.passed and gate.violations == ()
    assert gate.p95_extra_dispatch_ms == 500
    assert gate.p95_extra_dispatch_ratio == 0.1
    assert gate.max_extra_rss_mib == 256 and gate.max_rss_mib == 1024
    assert core.ChatBenchmarkGateResult.from_dict(gate.to_dict()) == gate


@pytest.mark.parametrize(
    "changes,violation",
    [
        ({"dispatch_overhead_ms": 510.001}, "dispatch_p95_ms"),
        ({"delta_rss_mib": 256.001}, "extra_rss_mib"),
        ({"rss_mib": 1024.001}, "run_rss_mib"),
        ({"cancel_post_2s_sends": 1}, "cancel_post_2s_sends"),
        ({"parity_hash": "different"}, "semantic_parity"),
    ],
)
def test_gate_failing_boundaries(changes, violation):
    gate = core.evaluate_sage_chat_gate(measurements(**changes))
    assert not gate.passed and violation in gate.violations


def test_gate_ratio_independent_of_absolute_dispatch_and_measures_p95():
    pair = measurements(dispatch_overhead_ms=410)
    pair[0] = replace(pair[0], total_ms=3000)
    gate = core.evaluate_sage_chat_gate(pair)
    assert gate.violations == ("dispatch_p95_ratio",)
    samples = []
    for number in range(20):
        for sample in measurements(dispatch_overhead_ms=611 if number == 19 else 510):
            samples.append(replace(sample, sample_id=str(number)))
    assert core.evaluate_sage_chat_gate(
        samples
    ).passed  # nearest-rank P95 excludes one worst sample
    samples[-3] = replace(samples[-3], dispatch_overhead_ms=611)
    assert not core.evaluate_sage_chat_gate(samples).passed


def test_gate_requires_nonempty_unique_complete_pairs():
    direct, sage = measurements()
    for samples in ([], [direct], [sage], [direct, direct, sage]):
        with pytest.raises(ValueError):
            core.evaluate_sage_chat_gate(samples)
    with pytest.raises(ValueError):
        replace(direct, rss_mib=float("nan"))
    with pytest.raises(ValueError):
        replace(direct, total_ms=0)
    with pytest.raises(ValueError):
        core.ChatBenchmarkCase(
            case_id="private",
            input_ref="ref",
            input_hash="hash",
            workflow_version="1",
            public_materials_only=False,
        )


def test_unknown_fields_and_non_json_runtime_objects_rejected():
    with pytest.raises(ValueError):
        core.RunEnvelope.from_dict(VECTORS[0]["run"] | {"backend_override": "python_direct"})
    with pytest.raises(ValueError):
        core.ToolCall(
            call_id="id", name="read", permission_scope="public", arguments={"object": object()}
        )


def test_package_has_no_runtime_dependencies_and_only_stdlib_imports():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["project"]["dependencies"] == []
    assert config["project"]["requires-python"] == ">=3.11"
    assert config["tool"]["ruff"] == {
        "target-version": "py311",
        "line-length": 100,
        "lint": {"select": ["E", "F", "I"], "ignore": ["E501"]},
    }
    for path in (ROOT / "src/research_agent_core").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert all(
                    alias.name.split(".")[0] in sys.stdlib_module_names for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert node.module.split(".")[0] in sys.stdlib_module_names
    script = f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); import research_agent_core; assert research_agent_core.CONTRACT_VERSION == '1.0'"
    subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True)


@pytest.mark.parametrize("cash_cost", [None, 0])
def test_self_hosted_token_only_settled_receipt_without_opencode_cash_field(cash_cost):
    state = core.record_call_outcome(
        budget(),
        call_id="own-1",
        state="sent_unknown",
        reserved_units=20,
        now_epoch_s=100,
        provider="gennova-9470",
    )
    assert state.unknown_liability_units == 20
    settled = core.record_call_outcome(
        state,
        call_id="own-1",
        state="settled",
        reserved_units=20,
        now_epoch_s=101,
        receipt_id="real-9470-receipt",
        input_tokens=125,
        output_tokens=31,
        cost_nusd=cash_cost,
    )
    assert settled.calls[0].actual_units is None
    assert settled.calls[0].input_tokens == 125 and settled.calls[0].output_tokens == 31
    assert settled.calls[0].cost_nusd == cash_cost
    assert settled.settlement_status is core.SettlementStatus.SETTLED
    assert settled.unknown_liability_units == 0
    saved = checkpoint(billing_call_ids=["own-1"], billing_calls=[settled.calls[0].to_dict()])
    core.validate_resume(saved, envelope())
    assert core.Checkpoint.from_dict(saved.to_dict()) == saved


def test_self_hosted_unknown_never_assumes_zero_and_blocks_fallback():
    state = core.record_call_outcome(
        budget(),
        call_id="own-1",
        state="sent_unknown",
        reserved_units=20,
        now_epoch_s=100,
        provider="gennova-9470",
    )
    for kwargs in (
        {
            "call_id": "own-1",
            "state": "settled",
            "input_tokens": 100,
            "output_tokens": 5,
            "cost_nusd": 0,
        },
        {"call_id": "own-1", "state": "sent_unknown", "cost_nusd": 0},
        {"call_id": "own-1", "state": "not_sent", "actual_units": 0, "trusted_not_sent": True},
        {
            "call_id": "fallback-1",
            "state": "sent_unknown",
            "provider": "opencode_fallback",
            "failover_reason": "http_429",
        },
    ):
        with pytest.raises(ValueError):
            core.record_call_outcome(state, reserved_units=20, now_epoch_s=101, **kwargs)


def test_explicit_trusted_not_sent_allows_metered_fallback_and_event_metadata():
    state = core.record_call_outcome(
        budget(),
        call_id="own-1",
        provider="gennova-9470",
        state="not_sent",
        actual_units=0,
        trusted_not_sent=True,
        reserved_units=20,
        now_epoch_s=100,
    )
    state = core.record_call_outcome(
        state,
        call_id="fallback-1",
        provider="opencode_fallback",
        failover_reason="http_429",
        state="sent_unknown",
        reserved_units=20,
        now_epoch_s=101,
    )
    assert state.provider == "opencode_fallback"
    assert state.failover_reason is core.FailoverReason.HTTP_429
    state = core.record_call_outcome(
        state,
        call_id="fallback-1",
        state="settled",
        reserved_units=20,
        actual_units=12,
        receipt_id="opencode-receipt",
        input_tokens=140,
        output_tokens=50,
        cost_nusd=1200,
        now_epoch_s=102,
    )
    assert state.known_cost_units == 12 and state.calls[-1].cost_nusd == 1200
    assert core.BudgetState.from_dict(state.to_dict()) == state
    record = event(provider="opencode_fallback", failover_reason="http_429")
    assert core.RunEvent.from_dict(record.to_dict()) == record


@pytest.mark.parametrize(
    "values",
    [
        {"provider": "opencode_fallback"},
        {"provider": "opencode_fallback", "failover_reason": "read_timeout"},
        {"provider": "gennova-9470", "failover_reason": "http_429"},
        {"provider": "private text with spaces"},
    ],
)
def test_provider_and_failover_reason_are_explicit_safe_and_allowlisted(values):
    with pytest.raises(ValueError):
        event(**values)


def test_self_hosted_settlement_needs_true_usage_and_same_provider_identity():
    state = core.record_call_outcome(
        budget(),
        call_id="own-1",
        state="sent_unknown",
        reserved_units=20,
        now_epoch_s=100,
        provider="gennova-9470",
    )
    for changes in (
        {"input_tokens": None},
        {"output_tokens": -1},
        {"cost_nusd": 1},
        {"input_tokens": True},
        {"provider": "opencode_fallback", "failover_reason": "http_429", "actual_units": 0},
    ):
        values = {
            "call_id": "own-1",
            "state": "settled",
            "reserved_units": 20,
            "now_epoch_s": 101,
            "receipt_id": "real-receipt",
            "input_tokens": 120,
            "output_tokens": 20,
            "cost_nusd": 0,
        }
        with pytest.raises(ValueError):
            core.record_call_outcome(state, **(values | changes))


PRIVATE_METADATA_CANARIES = [
    "PRIVATE_CANARY_LINE_1\nPRIVATE_CANARY_LINE_2",
    "PRIVATE CANARY BODY",
    "PRIVATE\tCANARY",
    "PRIVATE\r\nCANARY",
    "PRIVATE\u2028CANARY",
    "私密正文样例",
    "PRIVATE\x00CANARY",
    "x" * 97,
    "",
    "_leading_marker",
    "private/body",
]


@pytest.mark.parametrize("value", PRIVATE_METADATA_CANARIES)
@pytest.mark.parametrize(
    "name", ["run_id", "workflow_version", "input_hash", "completed_steps", "billing_call_ids"]
)
def test_checkpoint_rejects_body_canaries_on_construction_decode_and_resume(name, value):
    value = (value,) if name in {"completed_steps", "billing_call_ids"} else value
    wire = VECTORS[0]["checkpoint"] | {name: value}
    with pytest.raises(ValueError, match="ASCII machine ID") as error:
        core.Checkpoint(**wire)
    assert "PRIVATE_CANARY" not in str(error.value)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.Checkpoint.from_dict(wire)
    # Simulate a legacy object restored without current constructor validation.
    legacy = checkpoint()
    object.__setattr__(legacy, name, value)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.validate_resume(legacy, envelope())


@pytest.mark.parametrize("value", PRIVATE_METADATA_CANARIES)
@pytest.mark.parametrize("name", ["call_id", "receipt_id", "provider"])
def test_nested_billing_canaries_rejected_on_every_checkpoint_path(name, value):
    call_wire = VECTORS[0]["checkpoint"]["billing_calls"][0] | {name: value}
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.BillingCall(**call_wire)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.BillingCall.from_dict(call_wire)
    wire = VECTORS[0]["checkpoint"] | {"billing_calls": [call_wire]}
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.Checkpoint(**wire)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.Checkpoint.from_dict(wire)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.BudgetState.from_dict(VECTORS[0]["budget"] | {"calls": [call_wire]})
    legacy = checkpoint()
    object.__setattr__(legacy.billing_calls[0], name, value)
    with pytest.raises(ValueError, match="ASCII machine ID"):
        core.validate_resume(legacy, envelope())


@pytest.mark.parametrize("value", ["PRIVATE_CANARY\nBODY", "1", True, 1.5, -1])
@pytest.mark.parametrize("name", ["artifact_revision", "last_durable_seq", "owner_epoch"])
def test_checkpoint_integer_metadata_cannot_store_text_or_wrong_types(name, value):
    wire = VECTORS[0]["checkpoint"] | {name: value}
    with pytest.raises(ValueError):
        core.Checkpoint(**wire)
    with pytest.raises(ValueError):
        core.Checkpoint.from_dict(wire)
    legacy = checkpoint()
    object.__setattr__(legacy, name, value)
    with pytest.raises(ValueError):
        core.validate_resume(legacy, envelope())


@pytest.mark.parametrize("value", ["A", "a" * 96, "step_1.stage-2:v3", "sha256:" + "a" * 64])
def test_checkpoint_and_billing_accept_machine_id_boundary(value):
    call = replace(
        checkpoint().billing_calls[0],
        call_id=value,
        receipt_id=value,
        provider=value,
        actual_units=0,
    )
    saved = checkpoint(
        run_id=value,
        workflow_version=value,
        input_hash=value,
        completed_steps=[value],
        billing_call_ids=[value],
        billing_calls=[call.to_dict()],
    )
    matching_run = replace(envelope(), run_id=value, workflow_version=value, input_hash=value)
    core.validate_resume(saved, matching_run)
    assert core.Checkpoint.from_dict(saved.to_dict()) == saved


@pytest.mark.parametrize("name", ["call_id", "receipt_id"])
def test_record_call_outcome_does_not_accept_private_body_as_identity(name):
    with pytest.raises(ValueError, match="ASCII machine ID"):
        receipt(unknown(), **{name: "PRIVATE_CANARY_LINE_1\nPRIVATE_CANARY_LINE_2"})
