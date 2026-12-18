"""Offline routing, bounded shared-loop repair and real SAGE integration."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import threading
import time
from dataclasses import FrozenInstanceError, replace

import pytest
from research_agent_core.contracts import (
    CONTRACT_VERSION,
    BillingCall,
    BillingState,
    ItemStatus,
    RunEnvelope,
    RunnerBackend,
    SettlementStatus,
    StageEnvelope,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
    TrackKind,
    validate_sequence,
)
from research_agent_core.loop import ModelReply, ModelRoute

from sage_vllm_daily.operators.review import repair
from sage_vllm_daily.operators.review.repair import (
    FrozenTurn,
    RepairAction,
    RepairEntry,
    RepairLimits,
    RepairMode,
    RepairSource,
    RepairStageCapability,
    ReviewRepairExecutor,
    ReviewRepairOperator,
    route_entry,
)
from sage_vllm_daily.runtime.stage_runner import SageStageRunner, StageItem, StagePlan


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def make_run(**changes):
    run = RunEnvelope(
        contract_version=CONTRACT_VERSION,
        run_id="daily-repair",
        track=TrackKind.DAILY_REPORT,
        scope_ref="daily-public",
        workflow_version="repair-v1",
        backend=RunnerBackend.SAGE_ISOLATED,
        source_commit="369f1f51",
        input_hash="public-fixture",
        deadline_epoch_s=time.time() + 60,
        max_steps=2,
        max_sends=2,
    )
    return replace(run, **changes)


ORIGINAL = {"body": "draft", "conditions": ["public baseline condition"]}
SOURCE = RepairSource(source_id="public-source", content_hash=digest("public evidence"))


def entry(name="repair-a", **changes):
    value = RepairEntry(
        entry_id=name,
        original_ref="original-" + name,
        original_hash=digest(ORIGINAL),
        working_ref="working-" + name,
        native_verified=False,
        native_issues=("body_invalid",),
        failed_fields=("/body",),
        sources=(SOURCE,),
    )
    return replace(value, **changes)


def clear(name="clear-a", **changes):
    return entry(name, **{"native_verified": True, "native_issues": (), "score": 0.99, **changes})


class Backend:
    isolated_copy = True
    offline = True

    def __init__(self, item, path=None, reject_verification=False):
        self.item, self.path = item, path
        self.original = json.dumps(ORIGINAL, sort_keys=True).encode()
        self.copy = json.loads(self.original)
        self.history, self.calls = [], []
        self.reject_verification = reject_verification
        if path:
            self.original_path, self.copy_path = (
                path / (item.entry_id + ".original"),
                path / (item.entry_id + ".copy"),
            )
            self.original_path.write_bytes(self.original)
            self.copy_path.write_bytes(self.original)

    def copy_hash(self, target):
        assert target == self.item.working_ref
        return digest(self.copy)

    def bundle_hash(self):
        return digest(self.copy)

    def execute_tool(self, spec, call):
        self.calls.append(call.name)
        if call.name == "patch_entry_json":
            assert call.arguments["expected_hash"] == self.copy_hash(self.item.working_ref)
            assert all(op["path"] == "/body" for op in call.arguments["ops"])
            previous = self.copy.copy()
            for op in call.arguments["ops"]:
                self.copy["body"] = op["value"]
            assert self.copy["conditions"] == ORIGINAL["conditions"]
            self.history.append(previous)
            if self.path:
                self.copy_path.write_text(json.dumps(self.copy), encoding="utf-8", newline="\n")
        passed = call.name != "run_verify_exports_and_inspect" or (
            self.copy["body"] == "verified-good" and not self.reject_verification
        )
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            status=ItemStatus.OK if passed else ItemStatus.FAILED,
            preview="",
            error_code=None if passed else "native_rejected",
            content_hash=self.bundle_hash(),
            source_ref=self.item.working_ref,
            exit_code=0 if passed else 1,
        )


def scripts(item):
    first = {**ORIGINAL, "body": "first-fix"}
    final = {**ORIGINAL, "body": "verified-good"}

    def call(name, index, args):
        return ToolCall(
            call_id=f"{item.entry_id}-{index}",
            name=name,
            arguments=args,
            permission_scope="daily-public",
        )

    def patch(index, before, body):
        return call(
            "patch_entry_json",
            index,
            {
                "entry_id": item.entry_id,
                "target_ref": item.working_ref,
                "expected_hash": digest(before),
                "ops": [{"op": "replace", "path": "/body", "value": body}],
                "issue_ids": ["body_invalid"],
            },
        )

    def verify(index, body):
        return call("run_verify_exports_and_inspect", index, {"working_bundle_hash": digest(body)})

    return (
        FrozenTurn(
            tool_calls=(
                call(
                    "read_entry_draft",
                    1,
                    {"entry_id": item.entry_id, "expected_hash": item.original_hash},
                ),
                call(
                    "read_source_evidence",
                    2,
                    {
                        "source_id": SOURCE.source_id,
                        "content_hash": SOURCE.content_hash,
                        "line_range": [1, 8],
                    },
                ),
                patch(3, ORIGINAL, "first-fix"),
                verify(4, first),
            )
        ),
        FrozenTurn(tool_calls=(patch(5, first, "verified-good"), verify(6, final))),
    )


class Model:
    def __init__(self, entries, unknown=(), mutate=None):
        self.entries = {item.working_ref: item for item in entries}
        self.sent, self.requests = [], []
        self.unknown, self.mutate = set(unknown), mutate

    def __call__(self, request):
        item = self.entries[request.input_ref]
        self.requests.append(request)
        request.begin_send()
        self.sent.append(item.entry_id)
        bill = BillingCall(
            call_id=request.call_id,
            state=BillingState.SENT_UNKNOWN
            if item.entry_id in self.unknown
            else BillingState.SETTLED,
            reserved_units=request.route.reserved_units,
            actual_units=None if item.entry_id in self.unknown else 1,
            receipt_id=None if item.entry_id in self.unknown else "receipt-" + request.call_id,
            provider=request.route.provider,
        )
        if item.entry_id in self.unknown:
            return ModelReply(billing=bill)
        turn = scripts(item)[min(request.step, 2) - 1]
        if self.mutate:
            turn = self.mutate(turn, request)
        return ModelReply(billing=bill, **turn.to_dict())


def executor(
    items, *, mode=RepairMode.CANDIDATE, model=None, limits=RepairLimits(), backends=None, **kwargs
):
    backends = (
        backends if backends is not None else {item.entry_id: Backend(item) for item in items}
    )
    model = model or Model(items)
    result = ReviewRepairExecutor(
        make_run(),
        mode=mode,
        limits=limits,
        backend_for=lambda item, mode: backends[item.entry_id],
        call_model=model,
        route=ModelRoute(reserved_units=1, provider="offline_test"),
        frozen_turns={item.entry_id: scripts(item) for item in items},
        emit_event=lambda event: None,  # offline test journal ACK, never a live gateway
        **kwargs,
    )
    return result, model, backends


@pytest.mark.parametrize(
    "changes",
    [
        {"missing": True},
        {"validation_error": True},
        {"borderline": True},
        {"native_issues": ("citation_missing",), "score": 0.99},
        {"original_ref": None},
    ],
)
def test_precise_routing(changes):
    item = replace(clear(), **changes)
    assert route_entry(item) is RepairAction.REPAIR_NEEDED
    assert route_entry(clear(score=0.01)) is RepairAction.PASS_THROUGH


def test_no_item_quota_no_reinstating_excluded_and_clear_zero_sends():
    items = [clear(f"clear-{i}") for i in range(250)]
    items += [
        entry("ordinary-bug", selected=False, missing=True),
        entry("edge-paper", selected=False, borderline=True),
    ]
    runner, model, _ = executor(items)
    result = runner.execute(items)
    assert len(result.items) == 252
    assert all(i.outcome.status is ItemStatus.OK for i in result.items)
    assert all(i.audit.action is RepairAction.PASS_THROUGH for i in result.items)
    assert result.items[-2].audit.reason_code == "excluded_unchanged"
    assert not result.items[-2].audit.selected and not result.items[-1].audit.selected
    assert result.items[-2].outcome.artifact_ref is None
    assert result.items[-1].outcome.artifact_ref is None
    assert model.sent == []


def test_default_off_and_exhausted_run_budget_preserve_clear_items():
    default = ReviewRepairExecutor(make_run())
    assert default.mode is RepairMode.OFF
    result = default.execute([clear(), entry()])
    assert result.items[0].outcome.status is ItemStatus.OK
    assert result.items[1].outcome.artifact_ref == entry().original_ref
    assert all(i.audit.tools == 0 and not i.audit.call_ids for i in result.items)
    runner, model, _ = executor([entry()])
    runner._spent_units = runner.limits.run_units
    result = runner.execute([entry(), clear("after-budget")])
    assert result.items[0].audit.reason_code == "reservation_exceeds_cap"
    assert result.items[1].outcome.status is ItemStatus.OK
    assert not model.sent


@pytest.mark.parametrize("mode", [RepairMode.OFF, RepairMode.SHADOW, RepairMode.CANDIDATE])
def test_modes(mode):
    item = entry()
    runner, model, backends = executor([item], mode=mode)
    result = runner.execute([item]).items[0]
    if mode is RepairMode.OFF:
        assert result.audit.action is RepairAction.PASS_THROUGH
        assert backends[item.entry_id].calls == []
        assert result.outcome.artifact_ref == item.original_ref
    else:
        assert result.outcome.status is ItemStatus.OK
        assert result.audit.rounds == 2
        assert result.audit.tools == 6
        assert result.audit.new_hash != item.original_hash
        assert result.audit.loop_error_code == "max_steps"
        assert result.audit.providers == (
            ("offline_replay",) if mode is RepairMode.SHADOW else ("offline_test",)
        )
    assert len(model.sent) == (2 if mode is RepairMode.CANDIDATE else 0)


def test_shared_loop_feedback_and_immutable_audit(monkeypatch, tmp_path):
    item = entry()
    backends = {item.entry_id: Backend(item, tmp_path)}
    runner, model, _ = executor([item], backends=backends)
    original = repair.run_tool_loop
    invocations = []

    def observed(*args, **kwargs):
        invocations.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(repair, "run_tool_loop", observed)
    events = []
    output = runner.execute([item], emit=events.append).items[0]
    assert invocations == [True]
    assert model.requests[1].history[0].tool_results[-1].error_code == "native_rejected"
    assert output.outcome.status is ItemStatus.OK
    assert backends[item.entry_id].original_path.read_bytes() == backends[item.entry_id].original
    assert output.audit.original_hash == item.original_hash
    assert len(output.audit.call_ids) == 2
    with pytest.raises(FrozenInstanceError):
        output.audit.rounds = 99
    validate_sequence(events)


def test_unknown_stops_one_item_preserves_debt_and_batch_continues():
    a, b = entry("unknown"), entry("good")
    model = Model([a, b], unknown={a.entry_id})
    runner, _, _ = executor([a, b], model=model)
    output = runner.execute([a, b])
    assert [item.outcome.status for item in output.items] == [ItemStatus.PENDING, ItemStatus.OK]
    assert model.sent == ["unknown", "good", "good"]
    assert output.items[0].budget.settlement_status is SettlementStatus.PENDING
    assert output.items[0].budget.unknown_liability_units == 1
    assert runner.committed_units == 3
    runner.execute([a])
    assert model.sent.count("unknown") == 1


def test_limits_caps_budget_and_two_failed_rounds():
    limits = RepairLimits(
        max_rounds=200,
        max_sends=200,
        max_tools=200,
        max_seconds=999,
        repair_entry_cap_usd=10,
        repair_run_cap_usd=100,
    )
    assert (limits.max_rounds, limits.max_sends, limits.max_tools, limits.max_seconds) == (
        2,
        2,
        8,
        90,
    )
    assert (limits.entry_units, limits.run_units) == (100000, 2000000)
    item = entry()
    runner, model, _ = executor([item])
    runner.route = ModelRoute(reserved_units=100001)
    assert runner.execute([item]).items[0].audit.reason_code == "reservation_exceeds_cap"
    assert not model.sent
    runner, model, _ = executor([item], limits=RepairLimits(repair_run_cap_usd=0.0000005))
    assert runner.execute([item]).items[0].outcome.status is ItemStatus.PENDING
    assert not model.sent
    backends = {item.entry_id: Backend(item, reject_verification=True)}
    runner, model, _ = executor([item], backends=backends)
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.audit.rounds == 2 and len(model.sent) == 2
    assert result.audit.new_hash == digest(backends[item.entry_id].copy)


def test_no_progress_stops_without_extra_paid_send():
    item = entry()

    def unchanged(turn, request):
        call = turn.tool_calls[2]
        args = call.to_dict()["arguments"]
        args["ops"][0]["value"] = "draft"
        return FrozenTurn(tool_calls=(replace(call, arguments=args),))

    model = Model([item], mutate=unchanged)
    runner, _, _ = executor([item], model=model)
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.audit.reason_code == "no_progress"
    assert len(model.sent) == 1


@pytest.mark.parametrize(
    "kind",
    [
        "unknown_tool",
        "wrong_entry",
        "original_target",
        "protected_field",
        "extra_shell",
        "unfrozen_source",
        "bad_range",
    ],
)
def test_tool_argument_boundaries(kind):
    item = entry()

    def mutated(turn, request):
        original = turn.tool_calls[1 if kind in {"unfrozen_source", "bad_range"} else 2]
        args = original.to_dict()["arguments"]
        if kind == "unknown_tool":
            return FrozenTurn(tool_calls=(replace(original, name="delete_file"),))
        if kind == "wrong_entry":
            args["entry_id"] = "someone-else"
        elif kind == "original_target":
            args["target_ref"] = item.original_ref
        elif kind == "protected_field":
            args["ops"][0]["path"] = "/entry_id"
        elif kind == "extra_shell":
            args["shell"] = "private body canary"
        elif kind == "unfrozen_source":
            args["source_id"] = "another-source"
        elif kind == "bad_range":
            args["line_range"] = [-1, 8]
        return FrozenTurn(tool_calls=(replace(original, arguments=args),))

    model = Model([item], mutate=mutated)
    runner, _, backends = executor([item], model=model)
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert backends[item.entry_id].copy == ORIGINAL
    assert len(model.sent) == 1
    assert "private body canary" not in json.dumps(result.audit.to_dict())


def test_shadow_never_uses_live_gateway_or_live_backend():
    item = entry()
    runner, model, backends = executor([item], mode=RepairMode.SHADOW)
    runner.frozen_turns = {}
    assert runner.execute([item]).items[0].audit.reason_code == "frozen_response_missing"
    assert not model.sent
    runner, model, backends = executor([item], mode=RepairMode.SHADOW)
    backends[item.entry_id].offline = False
    assert runner.execute([item]).items[0].outcome.status is ItemStatus.PENDING
    assert not model.sent and not backends[item.entry_id].calls


def test_tool_budget_deadline_and_native_receipt_fail_closed():
    item = entry()

    def too_many(turn, request):
        if request.step == 1:
            return turn
        extra = tuple(
            ToolCall(
                call_id=f"extra-{n}",
                name="read_entry_draft",
                permission_scope="daily-public",
                arguments={
                    "entry_id": item.entry_id,
                    "expected_hash": digest({**ORIGINAL, "body": "verified-good"}),
                },
            )
            for n in range(3)
        )
        return replace(turn, tool_calls=turn.tool_calls + extra)

    model = Model([item], mutate=too_many)
    runner, _, _ = executor([item], model=model)
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.audit.tools == 8 and len(model.sent) == 2
    assert result.audit.loop_error_code == "max_tools"
    now = [time.time()]

    def past_deadline(turn, request):
        now[0] += 91
        return turn

    model = Model([item], mutate=past_deadline)
    runner, _, _ = executor([item], model=model, clock=lambda: now[0])
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.audit.loop_error_code == "deadline_exceeded"
    assert len(model.sent) == 1 and result.audit.tools == 0

    class StaleReceipt(Backend):
        def execute_tool(self, spec, call):
            result = super().execute_tool(spec, call)
            if call.name == "run_verify_exports_and_inspect":
                return replace(
                    result, status=ItemStatus.OK, exit_code=0, content_hash=digest("stale")
                )
            return result

    runner, model, _ = executor([item], backends={item.entry_id: StaleReceipt(item)})
    assert runner.execute([item]).items[0].outcome.status is ItemStatus.PENDING
    assert len(model.sent) == 1


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ((ItemStatus.OK, ItemStatus.FAILED), ItemStatus.PENDING),
        ((ItemStatus.OK, ItemStatus.PENDING), ItemStatus.PENDING),
        ((ItemStatus.OK, ItemStatus.FAILED, ItemStatus.OK), ItemStatus.OK),
    ],
)
@pytest.mark.parametrize("mode", [RepairMode.CANDIDATE, RepairMode.SHADOW])
def test_only_latest_native_verification_qualifies_same_copy(statuses, expected, mode):
    item = entry()

    class LatestVerification(Backend):
        def __init__(self):
            super().__init__(item)
            self.statuses = iter(statuses)

        def execute_tool(self, spec, call):
            result = super().execute_tool(spec, call)
            status = next(self.statuses)
            return replace(
                result,
                status=status,
                exit_code=0 if status is ItemStatus.OK else 1,
                error_code=None if status is ItemStatus.OK else "native_rejected",
            )

    turn = FrozenTurn(
        tool_calls=tuple(
            ToolCall(
                call_id=f"verify-{index}",
                name="run_verify_exports_and_inspect",
                arguments={"working_bundle_hash": digest(ORIGINAL)},
                permission_scope="daily-public",
            )
            for index in range(len(statuses))
        )
    )
    model = Model([item], mutate=lambda reply, request: turn)
    runner, _, backends = executor(
        [item],
        mode=mode,
        model=model,
        backends={item.entry_id: LatestVerification()},
        limits=RepairLimits(max_sends=1),
    )
    runner.frozen_turns = {item.entry_id: (turn,)}
    result = runner.execute([item]).items[0]
    assert result.outcome.status is expected
    assert result.audit.tools == len(statuses)
    assert result.audit.rounds == 0
    assert result.audit.new_hash == item.original_hash
    assert len(model.sent) == (1 if mode is RepairMode.CANDIDATE else 0)
    assert len(backends[item.entry_id].calls) == len(statuses)


def test_mutating_copy_during_native_verification_cannot_qualify_old_hash():
    item = entry()

    class ChangedDuringVerification(Backend):
        def execute_tool(self, spec, call):
            result = super().execute_tool(spec, call)
            self.copy["body"] = "changed-after-validation-started"
            return replace(result, status=ItemStatus.OK, exit_code=0, error_code=None)

    turn = FrozenTurn(
        tool_calls=(
            ToolCall(
                call_id="verify-changing-copy",
                name="run_verify_exports_and_inspect",
                arguments={"working_bundle_hash": digest(ORIGINAL)},
                permission_scope="daily-public",
            ),
        )
    )
    model = Model([item], mutate=lambda reply, request: turn)
    runner, _, _ = executor(
        [item],
        model=model,
        backends={item.entry_id: ChangedDuringVerification(item)},
        limits=RepairLimits(max_sends=1),
    )
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert len(model.sent) == 1


def test_new_patch_revokes_previous_verification_before_failed_recheck():
    item = entry()

    class FirstVerificationPasses(Backend):
        def execute_tool(self, spec, call):
            result = super().execute_tool(spec, call)
            if call.call_id == "verify-before-patch":
                return replace(result, status=ItemStatus.OK, exit_code=0, error_code=None)
            return result

    first_patch = scripts(item)[0].tool_calls[2:]
    turn = FrozenTurn(
        tool_calls=(
            ToolCall(
                call_id="verify-before-patch",
                name="run_verify_exports_and_inspect",
                arguments={"working_bundle_hash": digest(ORIGINAL)},
                permission_scope="daily-public",
            ),
            *first_patch,
        )
    )
    model = Model([item], mutate=lambda reply, request: turn)
    runner, _, backends = executor(
        [item],
        model=model,
        backends={item.entry_id: FirstVerificationPasses(item)},
        limits=RepairLimits(max_sends=1),
    )
    result = runner.execute([item]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.audit.rounds == 1
    assert result.audit.new_hash == digest(backends[item.entry_id].copy) != item.original_hash
    assert len(model.sent) == 1


def test_tool_failure_isolated_journal_required_and_replay_exhaustion():
    broken, healthy = entry("broken-tool"), entry("healthy")

    class Broken(Backend):
        def execute_tool(self, spec, call):
            raise RuntimeError("PRIVATE_CANARY bearer credentials")

    runner, model, _ = executor(
        [broken, healthy],
        backends={broken.entry_id: Broken(broken), healthy.entry_id: Backend(healthy)},
    )
    result = runner.execute([broken, healthy])
    assert [i.outcome.status for i in result.items] == [ItemStatus.PENDING, ItemStatus.OK]
    assert model.sent == ["broken-tool", "healthy", "healthy"]
    assert "PRIVATE_CANARY" not in json.dumps(result.items[0].audit.to_dict())
    runner, model, _ = executor([healthy])
    runner._emit = None
    assert runner.execute([healthy]).items[0].audit.reason_code == "journal_required"
    assert not model.sent
    runner, model, backends = executor([healthy])
    backends[healthy.entry_id].copy["body"] = "unrelated-copy"
    assert runner.execute([healthy]).items[0].audit.reason_code == "copy_unavailable"
    assert not model.sent
    runner, model, _ = executor([healthy], mode=RepairMode.SHADOW)
    runner.frozen_turns = {healthy.entry_id: scripts(healthy)[:1]}
    result = runner.execute([healthy]).items[0]
    assert result.outcome.status is ItemStatus.PENDING
    assert result.budget.unknown_liability_units == 0
    assert not model.sent


def test_real_sage_candidate_map_mixed_batch_and_stage_runner_shadow(tmp_path):
    from sage.foundation import SinkFunction
    from sage.runtime.environments import LocalEnvironment
    from sage.runtime.local_backend import get_local_runtime_backend

    assert importlib.metadata.version("isage") == "0.3.2.4"
    get_local_runtime_backend().stop()  # drain a preceding CI file's idle actors
    good = [clear("clear-a"), clear("clear-b")]
    repairs = [entry("fix-a"), entry("fix-b")]
    malformed = {"entry_id": "bad", "original_hash": False}
    entries = [malformed, *good, *repairs]
    backends = {item.entry_id: Backend(item, tmp_path) for item in repairs}
    runner, model, _ = executor(repairs, backends=backends)
    baseline = threading.active_count()
    outputs = []

    class Sink(SinkFunction):
        def execute(self, result):
            outputs.append(result)

    env = LocalEnvironment("repair_mixed_candidate")
    manager = env.jobmanager
    before_jobs = set(manager.jobs)
    try:
        env.from_batch([entries]).map(ReviewRepairOperator, runner, parallelism=1).sink(Sink)
        env.submit(autostop=True)
    finally:
        owned = set(manager.jobs) - before_jobs
        env.close()
        for job_id in owned:
            manager.delete_job(job_id, force=True)
            manager.deleted_jobs.pop(job_id, None)
        get_local_runtime_backend().stop()
    result = outputs[0]
    assert len(result.items) == 5
    assert [i.outcome.status for i in result.items] == [
        ItemStatus.PENDING,
        ItemStatus.OK,
        ItemStatus.OK,
        ItemStatus.OK,
        ItemStatus.OK,
    ]
    assert len(result.pending_items) == 1
    assert len(model.sent) == 4
    assert len({i.audit.entry_id for i in result.items}) == 5
    assert set(manager.jobs) == before_jobs
    assert threading.active_count() == baseline
    assert all(
        backend.original_path.read_bytes() == backend.original for backend in backends.values()
    )
    with pytest.raises(ValueError, match="candidate_requires_write"):
        RepairStageCapability(runner, {})

    shadow, paid_trap, _ = executor(repairs, mode=RepairMode.SHADOW)
    capability = RepairStageCapability(
        shadow, {"bad": malformed, **{i.entry_id: i for i in [*good, *repairs]}}
    )
    spec = ToolSpec(
        name="review_repair_replay",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        permission_scope="daily-public",
        cancellable=True,
    )
    ids = tuple(capability.entries)
    plan = StagePlan(
        "repair-fixture",
        ids,
        ("public",),
        tuple(
            StageItem(
                i,
                "public",
                (
                    ToolCall(
                        call_id="dispatch-" + i,
                        name=spec.name,
                        arguments={"entry_id": i},
                        permission_scope="daily-public",
                    ),
                ),
            )
            for i in ids
        ),
    )
    isolated = SageStageRunner(plan, {spec.name: spec})
    envelope = StageEnvelope(
        run=replace(make_run(), max_steps=5),
        stage_id="review_replay",
        attempt=1,
        fence=1,
        input_ref=plan.input_ref,
        capability_names=(spec.name,),
    )

    class Token:
        def is_cancelled(self):
            return False

    outcome = isolated.run(envelope, {spec.name: capability}, lambda event: None, Token())
    assert len(outcome.items) == 5
    assert [i.status for i in outcome.items].count(ItemStatus.OK) == 4
    assert len(capability.results) == 5
    assert not paid_trap.sent
    assert isolated.last_metrics.reaped and isolated.last_metrics.jobs_remaining == 0
    assert isolated.last_metrics.threads_after == isolated.last_metrics.threads_before
    assert threading.active_count() == baseline
    print(
        "REPAIR_INTEGRATION",
        json.dumps(
            {
                "candidate_items": len(result.items),
                "candidate_ok": sum(i.outcome.status is ItemStatus.OK for i in result.items),
                "candidate_pending": len(result.pending_items),
                "candidate_simulated_sends": len(model.sent),
                "candidate_audits": len({i.audit.entry_id for i in result.items}),
                "originals_unchanged": all(
                    backend.original_path.read_bytes() == backend.original
                    for backend in backends.values()
                ),
                "isolated_shadow_items": len(outcome.items),
                "isolated_shadow_ok": sum(i.status is ItemStatus.OK for i in outcome.items),
                "shadow_live_sends": len(paid_trap.sent),
                "child_reaped": isolated.last_metrics.reaped,
                "child_jobs_remaining": isolated.last_metrics.jobs_remaining,
                "host_threads_before": baseline,
                "host_threads_after": threading.active_count(),
            }
        ),
    )
