"""Synthetic INITIAL guards preserve ranges and mathematical term semantics."""

import pytest

from sage_vllm_daily.agents.research import _analysis_numbers, _numbers


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("The share is 84--94%.", {"84", "94"}),
        ("Latency drops 5.5--12.3%.", {"5.5", "12.3"}),
        ("TTFT drops 8.5--20%.", {"8.5", "2E+1"}),
        ("Counts span 1,024--2,048.", {"1024", "2048"}),
        ("The range is 1e-3--2e-3.", {"0.001", "0.002"}),
        ("The range is 5.5 -- 12.3%.", {"5.5", "12.3"}),
        ("The range is 5.5–12.3%.", {"5.5", "12.3"}),
    ],
)
def test_unsigned_tex_ranges_keep_both_positive_endpoints(source, expected):
    assert _numbers(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("The measured change is -12.3%.", {"-12.3"}),
        ("The measured change is −12.3%.", {"-12.3"}),
        ("The interval is -20--8.5%.", {"-2E+1", "-8.5"}),
        ("The interval is -20–-8.5%.", {"-2E+1", "-8.5"}),
        ("The interval is 5.5---12.3%.", {"5.5", "-12.3"}),
        ("The interval is 5.5--−12.3%.", {"5.5", "-12.3"}),
        ("The measured changes are +5.5% and -12.3%.", {"5.5", "-12.3"}),
    ],
)
def test_signed_readings_and_ambiguous_intervals_do_not_lose_their_signs(source, expected):
    assert _numbers(source) == expected


def test_positive_range_translation_is_supported_without_accepting_a_changed_endpoint():
    source = "Prefill matrix multiplication accounts for 84--94% of runtime."
    assert _analysis_numbers("problem", "矩阵乘占预填充耗时84%至94%。", paper=True) <= _numbers(
        source
    )
    assert not _analysis_numbers("problem", "矩阵乘占预填充耗时84%至95%。", paper=True) <= _numbers(
        source
    )


def test_positive_range_endpoint_cannot_supply_a_negative_measurement():
    assert not _numbers("耗时变化为-12.3%。") <= _numbers("Latency drops 5.5--12.3%.")


def test_quadratic_program_is_not_a_repeated_execution_count():
    mechanism = "Key idea：联合选择和补偿。\nDesign：\n1. 求解带下界约束的二次规划。"
    assert not _analysis_numbers("mechanism", mechanism, paper=True)
    assert _analysis_numbers("mechanism", mechanism, paper=True) <= _numbers(
        "Compensation solves a bound-constrained quadratic program."
    )


@pytest.mark.parametrize(
    "claim",
    [
        "执行二次。",
        "二次执行。",
        "调用两次。",
        "进行了二次测量。",
        "二次规划求解器调用两次。",
        "二次规划运行2次。",
    ],
)
def test_actual_execution_counts_remain_checked_even_next_to_quadratic_programming(claim):
    assert "2" in _numbers(claim)
    assert not _numbers(claim) <= _numbers("A bound-constrained quadratic program.")


@pytest.mark.parametrize(
    ("source", "claim"),
    [
        ("A block handles tens to hundreds of items.", "块处理数百个元素。"),
        ("A step requires several hundred kernel launches.", "步骤需要数百次内核启动。"),
        ("A batch contains hundreds of requests.", "批次包含几百个请求。"),
        ("A batch contains a few hundred requests.", "批次包含上百个请求。"),
        ("The change is -several hundred launches.", "变化为负数百次。"),
        ("The change is - a few hundred launches.", "变化为负数百次。"),
        ("The change is negative a few hundred launches.", "变化为负数百次。"),
        ("The change is minus a few hundred launches.", "变化为负数百次。"),
        ("The change is -several hundred launches.", "变化为负" + " " * 64 + "数百次。"),
    ],
)
def test_approximate_hundreds_translation_keeps_the_same_quantity(source, claim):
    assert _numbers(claim) <= _numbers(source)


@pytest.mark.parametrize(
    ("source", "claim"),
    [
        ("A step requires repeated kernel launches.", "步骤需要数百次内核启动。"),
        ("A step requires one hundred kernel launches.", "步骤需要数百次内核启动。"),
        ("A step requires two hundred kernel launches.", "步骤需要数百次内核启动。"),
        ("The count is two hundreds.", "计数为数百个。"),
        ("The count is 200 hundreds.", "计数为数百个。"),
        ("A step requires hundreds of launches.", "步骤需要100次启动。"),
        ("A step requires hundreds of launches.", "步骤需要1000次启动。"),
        ("A step requires hundreds of launches.", "步骤需要百次启动。"),
        ("A step requires hundreds of launches.", "步骤需要一百次启动。"),
        ("A step requires hundreds of launches.", "步骤需要数千次启动。"),
        ("A step requires hundreds of launches.", "变化为负数百次。"),
        ("A step requires hundreds of launches.", "变化为负几百次。"),
        ("A step requires hundreds of launches.", "变化为-数百次。"),
        ("A step requires hundreds of launches.", "变化为- several hundred launches."),
        ("The change is -several hundred launches.", "变化为数百次。"),
        ("A step requires hundreds of thousands of launches.", "步骤需要数百次启动。"),
        ("A step requires several hundred thousand launches.", "步骤需要数百次启动。"),
        ("A step requires hundreds-of-thousands of launches.", "步骤需要数百次启动。"),
        ("A step requires hundreds of launches.", "步骤需要数百万次启动。"),
        ("The change is - a few hundred launches.", "变化为数百次。"),
        ("The change is negative a few hundred launches.", "变化为数百次。"),
        ("The change is minus a few hundred launches.", "变化为数百次。"),
        ("The change is a few hundred launches.", "变化为负数百次。"),
        ("The change is negative" + " " * 64 + "several hundred.", "变化为数百次。"),
        ("The change is -" + " " * 64 + "a few hundred.", "变化为数百次。"),
        ("The change is hundreds of launches.", "变化为负" + " " * 64 + "数百次。"),
    ],
)
def test_approximate_hundreds_do_not_supply_missing_exact_signed_or_other_counts(source, claim):
    assert not _numbers(claim) <= _numbers(source)


@pytest.mark.parametrize("supported", [True, False])
def test_initial_analysis_uses_the_same_hundreds_guard_and_bounded_repair(
    snapshot, annotation, supported
):
    from test_research_agent import agent_for

    from sage_vllm_daily.agents.research import InitialNumericError

    source = (
        "A step needs several hundred kernel launches. The change fuses operations."
        if supported
        else "A step needs repeated kernel launches. The change fuses operations."
    )
    event = snapshot.events[0].model_copy(update={"body": source})
    annotation.update(
        problem="步骤需要数百次内核启动。",
        mechanism="融合计算操作。",
        evidence_level="none",
        performance_summary=None,
        limitations=[],
        evidence_quotes=[source],
    )
    repair = {"problem": annotation["problem"]}
    agent, requests = agent_for(None, sequence=[annotation, repair, repair])
    if supported:
        assert agent.analyze(event).analysis.problem == annotation["problem"]
        assert len(requests) == 1
    else:
        with pytest.raises(InitialNumericError):
            agent.analyze(event)
        assert len(requests) == 3
        assert agent.trace.records[-1]["status"] == "rejected"
