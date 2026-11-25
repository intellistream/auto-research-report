import pytest

from sage_vllm_daily.daily_report.reader_delivery import review_passages
from sage_vllm_daily.daily_report.trial_weight_scope import trial_weight_scope

_DUMMY_SETUP = "Forward benchmark, DeepSeek-V4.1-Flash (dummy weights), DEP2 on one GB300 node, median step time:"
_DUMMY_TABLE = "\n".join(
    (
        "| case | use_thp | main | this PR |",
        "| --- | --- | ---: | ---: |",
        "| 4K | true | 395.0 ms (54.6%) | 323.1 ms (0.21%) |",
        "| 8K | true | 95.4 ms (0.22%) | 83.9 ms (0.13%) |",
        "| 16K | true | 134.8 ms (67.2%) | 90.3 ms (0.09%) |",
        "| 4K | false | 323.7 ms | 323.6 ms |",
    )
)
_REAL_SETUP = "- DeepSeek-V4.1-Flash (real weights), DEP2 engines, cpu_offload: false:"
_REAL_TABLE = "\n".join(
    (
        "| engines | peer_group_size | tables per GPU | KV cache per GPU |",
        "| --- | ---: | ---: | ---: |",
        "| 2 x DEP2, one node | 4 | 47.21 GiB | 50.92 GiB |",
        "| 4 x DEP2, two nodes | 8 | 23.60 GiB | 74.49 GiB |",
    )
)
_DUMMY_RESULT = "在 GB300 上实测，启用透明大页后预填充单步快 12%–33%"
_REAL_RESULT = "同一 NVLink 组从 4 卡扩到 8 卡后，每卡 KV 缓存多出约 23.57 GiB"


def _check(display, *sections):
    source = "\n\n".join(sections)
    _, catalog = review_passages({"body": source})
    issue = trial_weight_scope(display, catalog)
    if issue:
        assert all(source[ref["start"] : ref["end"]] == ref["quote"] for ref in issue.citations)
    return issue


def test_binds_a_rounded_range_to_its_own_dummy_run():
    issue = _check(
        f"{_DUMMY_RESULT}；{_REAL_RESULT}。", _DUMMY_SETUP, _DUMMY_TABLE, _REAL_SETUP, _REAL_TABLE
    )
    assert issue and issue.display_quote == _DUMMY_RESULT
    assert "使用替代权重" in issue.note
    assert [ref["quote"] for ref in issue.citations] == [_DUMMY_SETUP, _DUMMY_TABLE]


@pytest.mark.parametrize(
    "result",
    (
        _REAL_RESULT,
        "每卡 KV 缓存从 50.92 GiB 升至 74.49 GiB",
    ),
)
def test_rejects_dummy_weight_transfer_to_an_explicit_real_weight_trial(result):
    issue = _check(
        f"使用占位权重时，{result}。",
        _DUMMY_SETUP,
        _DUMMY_TABLE,
        _REAL_SETUP,
        _REAL_TABLE,
    )
    assert issue and "使用真实权重" in issue.note
    assert [ref["quote"] for ref in issue.citations] == [_REAL_SETUP, _REAL_TABLE]


@pytest.mark.parametrize(
    "display",
    (
        f"使用占位权重时，{_DUMMY_RESULT}；{_REAL_RESULT}。",
        f"{_DUMMY_RESULT}。该组试验使用替代权重。{_REAL_RESULT}。",
        f"使用替代权重开展前向测试。该组实测显示，{_DUMMY_RESULT}。",
        f"{_DUMMY_RESULT}（测试权重），{_REAL_RESULT}（真实权重）。",
        _REAL_RESULT,
    ),
)
def test_allows_correct_separate_weights_and_does_not_demand_real_weights(display):
    assert not _check(display, _DUMMY_SETUP, _DUMMY_TABLE, _REAL_SETUP, _REAL_TABLE)


def test_binds_an_absolute_forward_pair_in_a_table_with_multiple_baselines():
    setup = "Forward time (synthetic weights, prefix caching off):"
    table = "\n".join(
        (
            "| step | main | main, row sharding forced | this PR | vs main |",
            "| --- | ---: | ---: | ---: | ---: |",
            "| fresh prefill 4K | 142.0 ms | 143.0 ms | 127.7 ms | 1.11x |",
            "| fresh prefill 16K | 371.0 ms | 365.0 ms | 287.2 ms | 1.29x |",
        )
    )
    result = "预填充耗时从 142.0 ms 降至 127.7 ms。"
    assert _check(result, setup, table)
    assert not _check(f"使用合成权重时，{result}", setup, table)
    assert not _check("加载真实权重后，服务首词时延由 191 ms 降至 165 ms。", setup, table)


@pytest.mark.parametrize(
    "sections",
    (
        (_DUMMY_SETUP, "### Separate test", _DUMMY_TABLE),
        (_DUMMY_SETUP, _DUMMY_TABLE, "Another benchmark:", _DUMMY_TABLE),
        (_DUMMY_SETUP.replace("dummy weights", "dummy weights were not used"), _DUMMY_TABLE),
        (_DUMMY_SETUP.replace("dummy weights", "dummy weights vs real weights"), _DUMMY_TABLE),
        (
            _DUMMY_SETUP.replace("dummy weights", "routing IDs recorded from real weights"),
            _DUMMY_TABLE,
        ),
        (_DUMMY_SETUP, _DUMMY_TABLE.replace("| case |", "| metric |")),
    ),
)
def test_abstains_when_trial_link_or_weight_type_is_ambiguous(sections):
    assert not _check(_DUMMY_RESULT, *sections)


def test_does_not_accept_negated_dummy_weight_qualification():
    issue = _check(f"未使用替代权重时，{_DUMMY_RESULT}。", _DUMMY_SETUP, _DUMMY_TABLE)
    assert issue
