"""Offline injected I/O: ordering, cancellation, accounting, approvals and resume."""

from dataclasses import replace

import pytest

import research_agent_core as core


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Cancel:
    value = False

    def is_cancelled(self):
        return self.value


def run_envelope(**changes):
    values = dict(
        contract_version="1.0",
        run_id="public-run",
        track="personal_agent",
        scope_ref="public",
        workflow_version="workflow-v1",
        backend="python_direct",
        source_commit="8c5556e7",
        input_hash="sha256:public",
        deadline_epoch_s=200,
        max_steps=8,
        max_sends=8,
    )
    return core.RunEnvelope(**(values | changes))


def initial_budget(**changes):
    return core.BudgetState(
        **(
            dict(max_sends=8, max_steps=8, max_tools=8, deadline_epoch_s=200, max_cost_units=100)
            | changes
        )
    )


def spec(name="read", effect=core.ToolEffect.READ, scope="public"):
    return core.ToolSpec(
        name=name,
        input_schema={"type": "object"},
        effect=effect,
        permission_scope=scope,
        cancellable=True,
    )


def tool(name="read", call_id="tool-1", scope="public", **arguments):
    return core.ToolCall(call_id=call_id, name=name, arguments=arguments, permission_scope=scope)


def tool_result(call, **changes):
    return core.ToolResult(
        **(
            dict(
                call_id=call.call_id,
                name=call.name,
                status="ok",
                preview="PUBLIC_FIXTURE",
                content_hash="sha256:source-v1",
            )
            | changes
        )
    )


def settled(
    request,
    *,
    tools=(),
    output="artifact:answer",
    output_hash="sha256:answer-v1",
    follow=False,
    admit=True,
):
    if admit:
        request.begin_send()
    own = request.route.provider == "gennova-9470"
    bill = core.BillingCall(
        call_id=request.call_id,
        state="settled",
        receipt_id="receipt-" + request.call_id,
        actual_units=None if own else 1,
        input_tokens=7,
        output_tokens=3,
        cost_nusd=0 if own else 10,
        **request.route.to_dict(),
    )
    return core.ModelReply(
        billing=bill,
        tool_calls=tuple(tools),
        output_ref=output,
        output_hash=output_hash,
        needs_follow_up=follow,
    )


def not_sent(request):
    return core.ModelReply(
        billing=core.BillingCall(
            call_id=request.call_id,
            state="not_sent",
            actual_units=0,
            trusted_not_sent=True,
            **request.route.to_dict(),
        )
    )


class Scripted:
    def __init__(self, *actions):
        self.actions = iter(actions)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return next(self.actions)(request)


def loop(model, **changes):
    values = dict(
        call_model=model,
        execute_tool=lambda spec, call: tool_result(call),
        is_cancelled=lambda: False,
        emit_event=lambda event: None,
        clock=Clock(),
    )
    envelope = changes.pop("envelope", run_envelope())
    budget = changes.pop("budget", initial_budget())
    specs = changes.pop("tool_specs", {"read": spec()})
    return core.run_tool_loop(envelope, budget, specs, **(values | changes))


def test_multi_turn_tool_feedback_then_verifier_repair_and_finish():
    def second(request):
        assert request.history[0].tool_results[0].preview == "PUBLIC_FIXTURE"
        return settled(request, output="artifact:draft", output_hash="sha256:draft")

    def third(request):
        assert request.history[-1].verification.issues == ("missing_condition",)
        return settled(request, output="artifact:final", output_hash="sha256:final")

    model = Scripted(
        lambda request: settled(request, tools=[tool()], output=None, output_hash=None),
        second,
        third,
    )
    checks = iter(
        [
            core.Verification(passed=False, issues=("missing_condition",)),
            core.Verification(passed=True),
        ]
    )
    result = loop(model, run_verifier=lambda reply: next(checks))
    assert result.execution_status is core.ExecutionStatus.COMPLETED
    assert result.budget.attempts == result.budget.steps == 3
    assert result.budget.tools == 1 and result.budget.known_cost_units == 3
    assert result.output_ref == "artifact:final"
    assert len(result.turns) == 3
    core.validate_sequence(result.events)
    assert [event.seq for event in result.events] == list(range(1, len(result.events) + 1))
    assert core.LoopResult.from_dict(result.to_dict()) == result


@pytest.mark.parametrize(
    "when",
    ["before", "intent", "admission", "during_model", "tool_before", "during_tool", "tool_result"],
)
def test_cancellation_at_every_boundary_prevents_new_sends_and_tools(when):
    cancel, sends, tools = Cancel(), [], []
    cancel.value = when == "before"

    def model(request):
        request.begin_send()
        sends.append(request.call_id)
        if when == "during_model":
            cancel.value = True
        return settled(request, tools=[tool(), tool(call_id="tool-2")], admit=False)

    def execute(spec, call):
        tools.append(call.call_id)
        if when == "during_tool":
            cancel.value = True
        return tool_result(call)

    def emit(event):
        trigger = {
            "intent": "model_send_intent",
            "admission": "model_send_authorized",
            "tool_before": "tool_started",
            "tool_result": "tool_result",
        }.get(when)
        if event.event_type == trigger:
            cancel.value = True

    result = loop(model, is_cancelled=cancel.is_cancelled, emit_event=emit, execute_tool=execute)
    assert result.execution_status is core.ExecutionStatus.CANCELLED
    assert len(sends) <= 1 and len(tools) <= 1
    if when in {"before", "intent", "admission"}:
        assert sends == [] and tools == []
    if when == "admission":
        assert result.settlement_status is core.SettlementStatus.PENDING
    if when in {"during_model", "tool_before"}:
        assert tools == []


@pytest.mark.parametrize("when", ["before", "intent", "admission", "model", "tool"])
def test_deadline_at_each_boundary(when):
    clock, sends, tools = Clock(), [], []
    if when == "before":
        clock.now = 200

    def emit(event):
        if event.event_type == {
            "intent": "model_send_intent",
            "admission": "model_send_authorized",
        }.get(when):
            clock.now = 200

    def model(request):
        request.begin_send()
        sends.append(request.call_id)
        if when == "model":
            clock.now = 200
        return settled(request, tools=[tool()], admit=False)

    def execute(spec, call):
        tools.append(call.call_id)
        clock.now = 200
        return tool_result(call)

    result = loop(model, clock=clock, emit_event=emit, execute_tool=execute)
    assert result.error_code == "deadline_exceeded"
    assert len(sends) <= 1 and len(tools) <= 1
    if when in {"before", "intent", "admission"}:
        assert sends == [] and tools == []
    if when == "model":
        assert result.budget.known_cost_units == 1


@pytest.mark.parametrize("field,code", [("max_steps", "max_steps"), ("max_sends", "max_sends")])
def test_run_envelope_limits_override_larger_budget(field, code):
    model = Scripted(
        lambda request: settled(request, follow=True), lambda request: pytest.fail("second send")
    )
    result = loop(model, envelope=run_envelope(**{field: 1}))
    assert result.error_code == code and len(model.requests) == 1


def test_repeated_state_hash_ignores_call_ids_and_artifact_names():
    model = Scripted(
        lambda request: settled(request, follow=True, output="artifact:first"),
        lambda request: settled(request, follow=True, output="artifact:duplicate"),
        lambda request: pytest.fail("third send"),
    )
    result = loop(model)
    assert result.error_code == "no_progress" and len(model.requests) == 2


def test_tool_batch_and_total_tool_budgets_stop_before_excess_execution():
    executed = []

    def model(request):
        return settled(request, tools=[tool(), tool(call_id="tool-2")])

    result = loop(
        model,
        execute_tool=lambda spec, call: executed.append(call.call_id) or tool_result(call),
        policy=core.LoopPolicy(max_tools_per_turn=1),
    )
    assert result.error_code == "max_tools_per_turn" and executed == []
    result = loop(
        model,
        execute_tool=lambda spec, call: executed.append(call.call_id) or tool_result(call),
        budget=initial_budget(max_tools=1),
    )
    assert result.error_code == "max_tools" and executed == ["tool-1"]


@pytest.mark.parametrize(
    "kind",
    [
        "return_unknown",
        "raise_after_send",
        "not_sent_after_send",
        "bad_receipt",
        "raise_without_admission",
    ],
)
def test_unknown_liability_never_refunded_or_retried(kind):
    def model(request):
        if kind != "raise_without_admission":
            request.begin_send()
        if kind in {"raise_after_send", "raise_without_admission"}:
            raise TimeoutError("PRIVATE_CANARY_BODY")
        if kind == "not_sent_after_send":
            return not_sent(request)
        if kind == "bad_receipt":
            reply = settled(request, admit=False)
            return replace(reply, billing=replace(reply.billing, receipt_id="reused-receipt"))
        return core.ModelReply(
            billing=core.BillingCall(
                call_id=request.call_id, state="sent_unknown", **request.route.to_dict()
            )
        )

    budget = initial_budget()
    if kind == "bad_receipt":
        old = core.BillingCall(
            call_id="old",
            state="settled",
            reserved_units=1,
            actual_units=1,
            receipt_id="reused-receipt",
        )
        budget = initial_budget(calls=(old,), attempts=1)
    result = loop(
        model,
        budget=budget,
        fallback_route=core.ModelRoute(provider="opencode_fallback", failover_reason="http_429"),
    )
    assert result.execution_status is core.ExecutionStatus.FAILED
    assert result.settlement_status is core.SettlementStatus.PENDING
    assert result.budget.unknown_liability_units == 1
    assert "PRIVATE_CANARY" not in str([event.to_dict() for event in result.events])
    assert sum(event.event_type == "model_send_intent" for event in result.events) == 1


def test_existing_unknown_blocks_model_callback():
    pending = core.BillingCall(call_id="old", state="sent_unknown", reserved_units=1)
    result = loop(
        lambda request: pytest.fail("must not send"),
        budget=initial_budget(calls=(pending,), attempts=1),
    )
    assert result.error_code == "unsettled_call" and result.budget.unknown_liability_units == 1


def test_owned_zero_cash_receipt_and_explicit_trusted_failover():
    primary = core.ModelRoute(provider="gennova-9470", reserved_units=10)
    fallback = core.ModelRoute(
        provider="opencode_fallback", failover_reason="http_429", reserved_units=20
    )
    owned = loop(settled, route=primary)
    assert owned.execution_status is core.ExecutionStatus.COMPLETED
    assert owned.budget.known_cost_units == 0 and owned.budget.calls[0].input_tokens == 7
    model = Scripted(not_sent, settled)
    result = loop(model, route=primary, fallback_route=fallback)
    assert result.execution_status is core.ExecutionStatus.COMPLETED
    assert [call.state for call in result.budget.calls] == [
        core.BillingState.NOT_SENT,
        core.BillingState.SETTLED,
    ]
    assert result.budget.provider == "opencode_fallback"
    assert result.budget.calls[-1].failover_reason is core.FailoverReason.HTTP_429
    assert model.requests[-1].route == fallback


def test_trusted_not_sent_without_fallback_terminates_safely():
    result = loop(not_sent)
    assert result.error_code == "trusted_not_sent"
    assert result.budget.unknown_liability_units == result.budget.known_cost_units == 0


@pytest.mark.parametrize("effect", [core.ToolEffect.PAID, core.ToolEffect.SIDE_EFFECT])
@pytest.mark.parametrize("approved", [False, True])
def test_paid_and_side_effect_require_explicit_host_approval(effect, approved):
    executed = []

    def next_turn(request):
        result = request.history[-1].tool_results[0]
        assert result.error_code == (None if approved else "approval_required")
        return settled(request)

    result = loop(
        Scripted(lambda request: settled(request, tools=[tool()]), next_turn),
        tool_specs={"read": spec(effect=effect)},
        execute_tool=lambda spec, call: executed.append(call.call_id) or tool_result(call),
        policy=core.LoopPolicy(approved_effects=(effect,) if approved else ()),
    )
    assert result.execution_status is core.ExecutionStatus.COMPLETED
    assert len(executed) == int(approved)


@pytest.mark.parametrize(
    "problem,code",
    [
        ("unknown", "tool_not_allowlisted"),
        ("scope", "permission_denied"),
        ("copy_scope", "copy_scope_denied"),
        ("cas", "cas_mismatch"),
        ("copy_ok", None),
    ],
)
def test_tool_allowlist_permission_and_copy_cas_guards(problem, code):
    calls = []
    effect = (
        core.ToolEffect.PATCH_COPY
        if problem.startswith("copy") or problem == "cas"
        else core.ToolEffect.READ
    )
    call = tool(
        name="missing" if problem == "unknown" else "read",
        scope="other" if problem == "scope" else "public",
        target_ref="artifact:original" if problem == "copy_scope" else "artifact:copy",
        expected_hash="sha256:base",
    )

    def second(request):
        assert request.history[0].tool_results[0].error_code == code
        return settled(request)

    result = loop(
        Scripted(lambda request: settled(request, tools=[call]), second),
        tool_specs={"read": spec(effect=effect)},
        policy=core.LoopPolicy(copy_targets=("artifact:copy",)),
        get_copy_hash=lambda target: "sha256:changed" if problem == "cas" else "sha256:base",
        execute_tool=lambda spec, call: calls.append(call) or tool_result(call),
    )
    assert result.execution_status is core.ExecutionStatus.COMPLETED
    assert len(calls) == int(code is None)


@pytest.mark.parametrize("at", ["model_send_intent", "model_send_authorized"])
def test_journal_failure_before_network_prevents_send(at):
    sends = []

    def emit(event):
        if event.event_type == at:
            raise OSError("PRIVATE_CANARY_LOG")

    def model(request):
        request.begin_send()
        sends.append(request.call_id)
        return settled(request, admit=False)

    result = loop(model, emit_event=emit)
    assert result.error_code == "event_emit_failed" and sends == []
    assert result.budget.unknown_liability_units == int(at == "model_send_authorized")


def test_unfenced_transport_stops_and_keeps_real_receipt():
    result = loop(lambda request: settled(request, admit=False))
    assert result.error_code == "model_send_unfenced"
    assert result.budget.known_cost_units == 1


def stage(stage_id="first", **changes):
    return core.StageEnvelope(
        **(
            dict(
                run=run_envelope(),
                stage_id=stage_id,
                attempt=1,
                fence=1,
                input_ref="artifact:input",
                capability_names=(),
            )
            | changes
        )
    )


def runner(model=settled, **changes):
    return core.PythonStageRunner(
        **(
            dict(
                budget=initial_budget(),
                tool_specs={},
                call_model=model,
                clock=Clock(),
                read_only_stages=("first", "second"),
            )
            | changes
        )
    )


def test_linear_stages_and_readonly_resume_preserve_receipts_counters_and_sequences():
    first_runner = runner()
    first = first_runner.run_linear([stage()], {}, lambda event: None, Cancel())
    assert first.checkpoint.completed_steps == ("first",)
    resumed_model = Scripted(settled)
    resumed_runner = runner(resumed_model, budget=first.budget)
    result = resumed_runner.run_linear(
        [stage(fence=2), stage("second", fence=2)],
        {},
        lambda event: None,
        Cancel(),
        checkpoint=first.checkpoint,
    )
    assert len(resumed_model.requests) == 1 and resumed_model.requests[0].stage_id == "second"
    assert result.checkpoint.completed_steps == ("first", "second")
    assert result.checkpoint.owner_epoch == 2 and result.budget.attempts == 2
    assert result.checkpoint.artifact_revision == 2
    assert result.events[0].seq > first.checkpoint.last_durable_seq
    core.validate_sequence(first.events + result.events)
    core.validate_resume(result.checkpoint, run_envelope())
    assert core.LinearStageResult.from_dict(result.to_dict()) == result


@pytest.mark.parametrize(
    "problem",
    ["backend", "unknown_fee", "lost_budget", "stale_fence", "non_readonly", "wrong_prefix"],
)
def test_resume_rejects_unsafe_backend_unknown_fees_or_missing_authority(problem):
    previous = runner().run_linear([stage()], {}, lambda event: None, Cancel())
    saved, budget = previous.checkpoint, previous.budget
    stages = [stage(), stage("second")]
    readonly = ("first", "second")
    if problem == "backend":
        saved = replace(saved, backend=core.RunnerBackend.SAGE_ISOLATED)
    elif problem == "unknown_fee":
        unknown = core.BillingCall(call_id="unknown", state="sent_unknown", reserved_units=1)
        saved = replace(saved, billing_call_ids=(unknown.call_id,), billing_calls=(unknown,))
        budget = replace(budget, calls=(unknown,))
    elif problem == "lost_budget":
        budget = initial_budget()
    elif problem == "stale_fence":
        saved = replace(saved, owner_epoch=2)
    elif problem == "non_readonly":
        readonly = ()
    else:
        saved = replace(saved, completed_steps=("other",))
    with pytest.raises(ValueError):
        runner(
            lambda request: pytest.fail("unsafe replay"), budget=budget, read_only_stages=readonly
        ).run_linear(stages, {}, lambda event: None, Cancel(), checkpoint=saved)


def test_stage_protocol_tool_capability_and_failed_checkpoint_preserve_unknown():
    class Reader:
        def call(self, call):
            return tool_result(call)

    model = Scripted(lambda request: settled(request, tools=[tool()]), settled)
    outcome = runner(model, tool_specs={"read": spec()}).run(
        stage(capability_names=("read",)), {"read": Reader()}, lambda event: None, Cancel()
    )
    assert outcome.execution_status is core.ExecutionStatus.COMPLETED

    def unknown(request):
        request.begin_send()
        raise TimeoutError("PRIVATE_CANARY")

    result = runner(unknown).run_linear(
        [stage(), stage("second")], {}, lambda event: None, Cancel()
    )
    assert len(result.outcomes) == 1
    assert result.outcomes[0].settlement_status is core.SettlementStatus.PENDING
    assert result.checkpoint.completed_steps == ()
    with pytest.raises(ValueError):
        core.validate_resume(result.checkpoint, run_envelope())
    assert "PRIVATE_CANARY" not in str(result.checkpoint.to_dict())


def test_stage_limits_duplicate_ids_and_fences_are_checked_before_execution():
    for stages, limit in (
        ([stage(), stage()], 4),
        ([stage(fence=2), stage("second", fence=1)], 4),
        ([stage(run=run_envelope(backend="sage_isolated"))], 4),
        ([stage(), stage("second")], 1),
    ):
        with pytest.raises(ValueError):
            runner(lambda request: pytest.fail("invalid workflow"), max_stages=limit).run_linear(
                stages, {}, lambda event: None, Cancel()
            )


def test_runner_cannot_reuse_wallet_for_another_run():
    instance = runner()
    instance.run(stage(), {}, lambda event: None, Cancel())
    with pytest.raises(ValueError):
        instance.run(stage(run=run_envelope(run_id="other-run")), {}, lambda event: None, Cancel())


def test_wallet_reservation_rejects_before_calling_transport():
    result = loop(
        lambda request: pytest.fail("unfunded send"),
        budget=initial_budget(max_cost_units=1),
        route=core.ModelRoute(reserved_units=2),
    )
    assert result.error_code == "wallet_exceeded" and result.budget.attempts == 0


def test_benchmark_helper_reports_dispatch_total_memory_cancel_and_semantic_parity():
    measured = []
    for _ in range(2):
        ticks = iter([1.0, 1.01, 1.1])
        rss = iter([100, 125])
        measurement, outcome = core.measure_stage(
            runner(),
            stage(),
            {},
            Cancel(),
            case_id="public-case",
            sample_id="trial",
            ttft_ms=20,
            read_peak_rss_mib=lambda: next(rss),
            semantic_projection=lambda outcome: {"answer": "public fixture"},
            cancelled_at_epoch_s=lambda: 90,
            timer=lambda: next(ticks),
        )
        assert outcome.execution_status is core.ExecutionStatus.COMPLETED
        assert measurement.dispatch_overhead_ms == pytest.approx(10)
        assert measurement.total_ms == pytest.approx(100)
        assert measurement.rss_mib == 125 and measurement.delta_rss_mib == 25
        assert (
            measurement.cancel_post_2s_sends == 1
        )  # observer counts an admitted send after supplied epoch
        measured.append(measurement)
    assert measured[0].parity_hash == measured[1].parity_hash


def test_benchmark_cancellation_before_work_has_zero_sends():
    cancel = Cancel()
    cancel.value = True
    ticks = iter([1.0, 1.1])
    measured, outcome = core.measure_stage(
        runner(lambda request: pytest.fail("cancelled send")),
        stage(),
        {},
        cancel,
        case_id="public-case",
        sample_id="trial",
        ttft_ms=0,
        read_peak_rss_mib=lambda: 100,
        semantic_projection=lambda outcome: {"cancelled": True},
        cancelled_at_epoch_s=lambda: 90,
        timer=lambda: next(ticks),
    )
    assert outcome.execution_status is core.ExecutionStatus.CANCELLED
    assert measured.cancel_post_2s_sends == 0


def test_send_permit_cannot_be_reused_in_a_later_turn():
    previous = []

    def first(request):
        previous.append(request)
        return settled(request, follow=True, output_hash="sha256:first")

    def second(request):
        with pytest.raises(Exception):
            previous[0].begin_send()
        return settled(request)

    result = loop(Scripted(first, second))
    assert result.execution_status is core.ExecutionStatus.COMPLETED
    assert result.budget.attempts == 2
    with pytest.raises(Exception):
        previous[0].begin_send()


def test_observed_cancellation_is_latched_even_if_transport_catches_it():
    cancel = Cancel()

    def model(request):
        cancel.value = True
        with pytest.raises(Exception):
            request.begin_send()
        cancel.value = False
        return not_sent(request)

    result = loop(
        model,
        is_cancelled=cancel.is_cancelled,
        fallback_route=core.ModelRoute(provider="opencode_fallback", failover_reason="http_429"),
    )
    assert result.execution_status is core.ExecutionStatus.CANCELLED
    assert result.budget.attempts == 1 and result.budget.unknown_liability_units == 0


def test_ambiguous_timeout_past_deadline_keeps_debt():
    clock = Clock()

    def model(request):
        clock.now = 300
        raise TimeoutError("PRIVATE_CANARY")

    result = loop(model, clock=clock)
    assert result.settlement_status is core.SettlementStatus.PENDING
    assert result.budget.unknown_liability_units == 1


def test_private_tool_results_only_feed_private_history_not_diagnostics():
    model = Scripted(lambda request: settled(request, tools=[tool()]), settled)
    result = loop(
        model,
        execute_tool=lambda spec, call: tool_result(
            call, preview="PRIVATE_CANARY_BODY\nsecond line", error_code="PRIVATE_CANARY_ERROR"
        ),
    )
    assert "PRIVATE_CANARY" in result.turns[0].tool_results[0].preview
    assert "PRIVATE_CANARY" not in str([event.to_dict() for event in result.events])


def invoke_stage(instance, api, envelope, emit, cancellation=None):
    cancellation = cancellation or Cancel()
    if api == "run":
        return instance.run(envelope, {}, emit, cancellation)
    return instance.run_linear([envelope], {}, emit, cancellation).outcomes[-1]


@pytest.mark.parametrize(
    "apis",
    [("run", "run"), ("run", "run_linear"), ("run_linear", "run"), ("run_linear", "run_linear")],
)
@pytest.mark.parametrize("next_fence", [2, 3])
def test_cross_call_sequences_continue_with_same_or_higher_fence(apis, next_fence):
    instance, events = runner(), []
    first = invoke_stage(instance, apis[0], stage(fence=2), events.append)
    durable_before = instance.last_durable_seq
    assert durable_before == first.checkpoint.last_durable_seq == events[-1].seq
    second = invoke_stage(instance, apis[1], stage("second", fence=next_fence), events.append)
    assert second.execution_status is core.ExecutionStatus.COMPLETED
    assert second.checkpoint.last_durable_seq == instance.last_durable_seq == events[-1].seq
    assert second.checkpoint.owner_epoch == instance.highest_fence == next_fence
    assert instance.last_durable_seq > durable_before
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    core.validate_sequence(events)


@pytest.mark.parametrize("api", ["run", "run_linear"])
def test_cross_call_regressed_fence_rejected_before_any_external_callback(api):
    model, events = Scripted(settled, settled), []
    instance = runner(model)
    instance.run(stage(fence=2), {}, events.append, Cancel())
    before = (len(events), len(model.requests), instance.last_durable_seq, instance.highest_fence)
    with pytest.raises(ValueError, match="fence regressed"):
        invoke_stage(
            instance, api, stage("second", fence=1), lambda event: pytest.fail("stale fence event")
        )
    assert (
        len(events),
        len(model.requests),
        instance.last_durable_seq,
        instance.highest_fence,
    ) == before
    core.validate_sequence(events)


@pytest.mark.parametrize(
    "failure", ["cancelled", "not_sent", "emit_before_model", "emit_after_model"]
)
def test_cross_call_failure_cancellation_and_partial_emit_retain_every_ack(failure):
    model = Scripted(not_sent, settled) if failure == "not_sent" else Scripted(settled, settled)
    instance, events, cancel = runner(model), [], Cancel()
    cancel.value = failure == "cancelled"

    def emit(event):
        # A prior ACK must already be reflected while still inside run_tool_loop.
        assert instance.last_durable_seq == event.seq - 1
        assert instance.highest_fence == 2
        failing_type = {
            "emit_before_model": "model_send_intent",
            "emit_after_model": "model_settled",
        }.get(failure)
        if event.event_type == failing_type:
            raise OSError("SYNTHETIC_EMIT_FAILURE")
        events.append(event)

    first = instance.run(stage(fence=2), {}, emit, cancel)
    assert first.execution_status in (core.ExecutionStatus.FAILED, core.ExecutionStatus.CANCELLED)
    assert instance.last_durable_seq == first.checkpoint.last_durable_seq == events[-1].seq
    previous_seq = instance.last_durable_seq
    previous_attempts = instance.budget.attempts
    second = instance.run(stage("second", fence=3), {}, events.append, Cancel())
    assert second.execution_status is core.ExecutionStatus.COMPLETED
    assert instance.budget.attempts == previous_attempts + 1
    assert instance.highest_fence == second.checkpoint.owner_epoch == 3
    assert instance.last_durable_seq > previous_seq
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    core.validate_sequence(events)


def test_cross_call_pending_debt_still_blocks_send_while_events_continue():
    def uncertain(request):
        request.begin_send()
        raise TimeoutError("SYNTHETIC_UNKNOWN")

    model, events = Scripted(uncertain, settled), []
    instance = runner(model)
    first = instance.run(stage(fence=2), {}, events.append, Cancel())
    before = instance.last_durable_seq
    assert first.settlement_status is core.SettlementStatus.PENDING
    second = instance.run(stage("second", fence=3), {}, events.append, Cancel())
    assert second.execution_status is core.ExecutionStatus.FAILED
    assert second.settlement_status is core.SettlementStatus.PENDING
    assert len(model.requests) == 1 and instance.budget.unknown_liability_units == 1
    assert instance.last_durable_seq > before
    assert instance.highest_fence == 3
    core.validate_sequence(events)


@pytest.mark.parametrize("field", ["last_durable_seq", "owner_epoch"])
def test_checkpoint_older_than_runner_progress_is_rejected_before_callbacks(field):
    model, events = Scripted(settled, settled), []
    instance = runner(model)
    first = instance.run(stage(fence=2), {}, events.append, Cancel())
    stale = replace(first.checkpoint, **{field: getattr(first.checkpoint, field) - 1})
    before = (len(model.requests), instance.last_durable_seq, instance.highest_fence)
    with pytest.raises(ValueError, match="checkpoint .* regressed"):
        instance.run_linear(
            [stage(fence=5), stage("second", fence=5)],
            {},
            lambda event: pytest.fail("stale checkpoint event"),
            Cancel(),
            checkpoint=stale,
        )
    assert (len(model.requests), instance.last_durable_seq, instance.highest_fence) == before


def test_checkpoint_can_advance_runner_sequence_and_fence_without_resetting_them():
    instance, events = runner(), []
    first = instance.run(stage(fence=2), {}, events.append, Cancel())
    advanced = replace(
        first.checkpoint, last_durable_seq=instance.last_durable_seq + 10, owner_epoch=5
    )
    prior_count = len(events)
    result = instance.run_linear(
        [stage(fence=5), stage("second", fence=5)],
        {},
        events.append,
        Cancel(),
        checkpoint=advanced,
    )
    assert events[prior_count].seq == advanced.last_durable_seq + 1
    assert result.checkpoint.last_durable_seq == instance.last_durable_seq
    assert result.checkpoint.owner_epoch == instance.highest_fence == 5
    assert result.checkpoint.completed_steps == ("first", "second")
    core.validate_sequence(events)
    with pytest.raises(ValueError, match="fence regressed"):
        instance.run(
            stage("third", fence=4), {}, lambda event: pytest.fail("stale fence"), Cancel()
        )


def test_all_skipped_readonly_stages_retain_advanced_owner_fence():
    instance, events = runner(), []
    first = instance.run(stage(fence=2), {}, events.append, Cancel())
    result = instance.run_linear(
        [stage(fence=6)],
        {},
        lambda event: pytest.fail("skipped event"),
        Cancel(),
        checkpoint=first.checkpoint,
    )
    assert result.events == ()
    assert result.checkpoint.owner_epoch == instance.highest_fence == 6
    assert result.checkpoint.last_durable_seq == instance.last_durable_seq == events[-1].seq
    with pytest.raises(ValueError, match="fence regressed"):
        instance.run(
            stage("second", fence=5), {}, lambda event: pytest.fail("stale fence"), Cancel()
        )


def test_failed_first_emit_keeps_accepted_fence_without_inventing_durable_seq():
    model, events = Scripted(settled), []
    instance = runner(model)

    def fail_emit(event):
        raise OSError("SYNTHETIC_NO_ACK")

    failed = instance.run(stage(fence=2), {}, fail_emit, Cancel())
    assert failed.execution_status is core.ExecutionStatus.FAILED
    assert instance.last_durable_seq == failed.checkpoint.last_durable_seq == 0
    assert instance.highest_fence == failed.checkpoint.owner_epoch == 2
    assert len(model.requests) == 0
    with pytest.raises(ValueError, match="fence regressed"):
        instance.run(stage("second", fence=1), {}, events.append, Cancel())
    resumed = instance.run(stage("second", fence=2), {}, events.append, Cancel())
    assert resumed.execution_status is core.ExecutionStatus.COMPLETED
    assert events[0].seq == 1 and len(model.requests) == 1
    core.validate_sequence(events)
