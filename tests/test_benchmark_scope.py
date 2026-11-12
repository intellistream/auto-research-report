import json

import pytest

from sage_vllm_daily.daily_report.benchmark_scope import (
    configured_concurrency_conflict,
    unbound_table_scope,
)
from sage_vllm_daily.daily_report.reader import measurement_passages
from sage_vllm_daily.daily_report.reader_delivery import (
    earlier_table_scope,
    remove_optional_profile_comparison,
    review_passages,
    unreported_comparison_context,
)

_SERVING_SETUP = (
    "| Parameter | Value |\n| --- | --- |\n| Max Concurrency | 16 |\n| Output Length | 1 token |"
)
_SERVING_RESULT = "| Metric | Baseline | Candidate |\n| --- | --- | --- |\n| Request Throughput (req/s) | 1.51 | 1.57 |"
_FIXED_DISPLAY = "请求吞吐由每秒一点五一升至一点五七。该结果来自固定并发十六的短输出场景。"

_PROFILE_SETUP = "vllm bench forward with dummy weights, rank 0 kernel profile, GPU us per forward:"
_PROFILE_TABLE = "\n".join(
    (
        "| kernel | Large batch, main | This PR | Cached batch, main | This PR |",
        "| --- | --- | --- | --- | --- |",
        "| `prepare_inputs` (x40) | 1517 | 948 | 761 | 492 |",
    )
)
_PROFILE_DISPLAY = "使用替代权重时，服务端每次前向少 0.27–0.57 毫秒。"


def test_profiled_kernel_delta_cannot_be_reported_as_whole_forward():
    sources = {"body": f"{_PROFILE_SETUP}\n\n{_PROFILE_TABLE}"}
    _, catalog = review_passages(sources)
    issue = unreported_comparison_context(_PROFILE_DISPLAY, catalog)
    assert issue is not None
    assert "prepare_inputs" in issue.note
    for citation in issue.citations:
        assert (
            sources[citation["source_id"]][citation["start"] : citation["end"]] == citation["quote"]
        )
    scoped = "使用替代权重时，每次前向的输入准备内核耗时少 0.27–0.57 毫秒。"
    assert unreported_comparison_context(scoped, catalog) is None
    scoped = "使用替代权重时，输入准备内核在每次前向中的耗时少 0.27–0.57 毫秒。"
    assert unreported_comparison_context(scoped, catalog) is None
    incomplete = "使用替代权重时，每次前向省 0.27–0.57 毫秒，但只剖析了 0 号设备的内核。"
    assert unreported_comparison_context(incomplete, catalog) is not None
    assert unreported_comparison_context(_PROFILE_DISPLAY.replace("0.27", "0.33"), catalog) is None


def test_profiled_kernel_delta_does_not_borrow_another_source_or_total_row():
    ambiguous = _PROFILE_TABLE + "\n| Total | 5517 | 4948 | 1761 | 1492 |"
    for sources in (
        {"setup": _PROFILE_SETUP, "other_test": _PROFILE_TABLE},
        {"body": f"{_PROFILE_SETUP}\n\n{ambiguous}"},
        {"body": f"Whole forward wall time, GPU us per forward:\n\n{_PROFILE_TABLE}"},
    ):
        assert unreported_comparison_context(_PROFILE_DISPLAY, review_passages(sources)[1]) is None


def test_profile_comparison_can_be_omitted_only_with_a_separate_checked_result():
    body = f"Kernel microbenchmark: 1.4x faster.\n\n{_PROFILE_SETUP}\n\n{_PROFILE_TABLE}"
    _, catalog = review_passages({"body": body})
    main = "单卡微基准中输入准备内核快 1.4 倍。"
    fields = {
        "title_zh": "加快输入准备",
        "problem": "准备耗时长。",
        "optimization": "改变分块。",
        "effects_and_limits": main + _PROFILE_DISPLAY,
    }
    primary = {
        "kind": "result",
        "present": True,
        "display_field": "effects_and_limits",
        "display_quote": main,
        "citations": [catalog["p1"]],
    }
    boundary = {
        "kind": "boundary",
        "present": True,
        "display_field": "effects_and_limits",
        "display_quote": _PROFILE_DISPLAY,
        "fact": _PROFILE_DISPLAY,
        "citations": [catalog["p2"]],
    }
    receipt = {
        "fields": {key: {"ok": key != "effects_and_limits"} for key in fields},
        "key_facts": [primary, boundary],
    }
    assert (
        remove_optional_profile_comparison(fields, receipt, catalog)["effects_and_limits"] == main
    )
    same_trial = {**receipt, "key_facts": [{**primary, "citations": [catalog["p3"]]}, boundary]}
    assert remove_optional_profile_comparison(fields, same_trial, catalog) is None
    needed_boundary = {**boundary, "fact": "替代权重的输入准备内核在每次前向中计时。"}
    assert (
        remove_optional_profile_comparison(
            fields, {**receipt, "key_facts": [primary, needed_boundary]}, catalog
        )
        is None
    )


def test_serving_setup_qualifies_only_its_own_reported_comparison():
    from sage_vllm_daily.daily_report.reader_delivery import review_passages

    source = {"body": f"{_SERVING_SETUP}\n\n{_SERVING_RESULT}"}
    _, catalog = review_passages(source)
    issue = configured_concurrency_conflict(_FIXED_DISPLAY, catalog)
    assert issue.qualified_display == _FIXED_DISPLAY.replace("固定并发十六", "并发上限为十六")
    assert [ref["quote"] for ref in issue.citations] == [_SERVING_SETUP, _SERVING_RESULT]
    assert (
        configured_concurrency_conflict(_FIXED_DISPLAY.replace("固定并发十六", "并发16"), catalog)
        is None
    )
    assert (
        configured_concurrency_conflict(_FIXED_DISPLAY.replace("一点五七", "一点六七"), catalog)
        is None
    )


@pytest.mark.parametrize(
    "body",
    (
        f"{_SERVING_RESULT}\n\n{_SERVING_SETUP}",
        f"{_SERVING_SETUP}\n\n## Separate benchmark\n\n{_SERVING_RESULT}",
        f"{_SERVING_SETUP}\n\n{_SERVING_RESULT}\n\nThe concurrency was maintained at 16.",
        f"{_SERVING_SETUP}\n\n{_SERVING_RESULT}\n\nConcurrency fixed at 16 throughout the comparison.",
        f"{_SERVING_SETUP.replace('Max Concurrency', 'Concurrency')}\n\n{_SERVING_RESULT}",
    ),
)
def test_concurrency_cap_does_not_take_conditions_from_another_trial(body):
    from sage_vllm_daily.daily_report.reader_delivery import review_passages

    _, catalog = review_passages({"body": body})
    assert configured_concurrency_conflict(_FIXED_DISPLAY, catalog) is None


def test_reader_replaces_fixed_concurrency_before_independent_review():
    from sage_vllm_daily.daily_report.generation import ModelGenerator
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    sources = {"body": f"{_SERVING_SETUP}\n\n{_SERVING_RESULT}"}
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "减少多余的重放计算",
        "problem": "旧路径每次都重新处理已写好的数据。",
        "optimization": "改为只处理本轮需要的行。",
        "effects_and_limits": _FIXED_DISPLAY,
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p2"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p2"],
                "display_refs": ["d4"],
                "fact": "请求吞吐由每秒1.51升至1.57。",
            }
        ],
    }
    initial = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert initial["status"] == "needs_revision"
    initial["status"] = "verified"
    initial["fields"]["effects_and_limits"]["ok"] = True
    with pytest.raises(ValueError, match="comparison condition"):
        replay_reader_review(initial, fields, sources, current_provenance_check=True)
    fixed = {
        **fields,
        "effects_and_limits": _FIXED_DISPLAY.replace("固定并发十六", "并发上限为十六"),
    }

    class Reviewer(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            assert identity.endswith(":concurrency-cap")
            assert payload["fields"] == fixed
            return json.dumps(reply)

    final, audit = Reviewer(None).audit_reader_entry("case", fields, sources)
    assert final == fixed and audit["status"] == "verified"
    assert any(
        row["quote"] == _SERVING_SETUP for row in audit["fields"]["effects_and_limits"]["citations"]
    )


def citation(axis, *, repeated=False, second_axis=False):
    extra_header = " TP |" if second_axis else ""
    extra_divider = " --- |" if second_axis else ""
    extra_cell = " 2 |" if second_axis else ""
    first, second = ("+2.1%", "+3.4%") if repeated else ("+0.6%", "+1.9%")
    table = "\n".join(
        (
            f"| Method | {axis} |{extra_header} main | this PR | Delta |",
            f"| --- | --- |{extra_divider} --- | --- | --- |",
            f"| A | 16 |{extra_cell} 100 | 102.1 | **+2.1%** |",
            f"| B | 16 |{extra_cell} 100 | 103.4 | **+3.4%** |",
            f"| A | 32 |{extra_cell} 100 | 100.6 | {first} |",
            f"| B | 32 |{extra_cell} 100 | 101.9 | {second} |",
        )
    )
    prefix = "Setup\r\n\r\n"
    quote = prefix + table + "\r\n\r\nSeparate validation."
    return (
        {"source_id": "versioned-body", "start": 40, "end": 40 + len(quote), "quote": quote},
        table,
        prefix,
    )


@pytest.mark.parametrize(
    ("header", "display_name", "condition"),
    (
        ("P `max_num_batched_tokens`", "批处理上限", "批处理词元上限"),
        ("Concurrency", "并发数", "并发数"),
        ("Context length", "上下文长度", "上下文长度"),
        ("Batch size", "批大小", "批大小"),
    ),
)
def test_result_pair_keeps_the_shared_setting_from_its_table(header, display_name, condition):
    source, table, prefix = citation(header)
    fact = f"{display_name}16时分别快2.1%和3.4%。"
    display = f"{display_name}16用于本地测试，{display_name}32时另测其他配置；分离部署中分别快2.1%和3.4%。"
    issue = unbound_table_scope(fact, display, [source])
    assert issue.condition == condition
    assert issue.value == "16"
    assert issue.display_clause == "分离部署中分别快2.1%和3.4%"
    assert issue.citation == {
        "source_id": source["source_id"],
        "start": source["start"] + len(prefix),
        "end": source["start"] + len(prefix) + len(table),
        "quote": table,
    }


@pytest.mark.parametrize(
    "display",
    (
        "并发数为16时，A和B的吞吐分别提高2.1%和3.4%。",
        "在并发数16时；A和B的吞吐分别提高2.1%和3.4%。",
        "并发16的另一指标持平；相同并发下，A和B的吞吐分别提高2.1%和3.4%。",
        "A和B的吞吐分别提高2.1%和3.4%。这组结果在并发16下测得。",
        "并发16和32时分别验证了两组配置，结果为2.1%、3.4%、0.6%、1.9%。",
    ),
)
def test_explicit_conditions_and_safe_context_do_not_trigger(display):
    source, _, _ = citation("Concurrency")
    assert unbound_table_scope("并发16时分别快2.1%和3.4%。", display, [source]) is None


def test_bare_scope_must_attach_to_the_same_pair_in_the_fact():
    source, _, _ = citation("P max_num_batched_tokens")
    display = "批处理上限32时单卡提高0.6%和1.9%；一预填一解码实例上分别为2.1%和3.4%。"
    fact = "批处理上限32时单卡提高0.6%和1.9%；一预填一解码实例上16时分别为2.1%和3.4%。"
    issue = unbound_table_scope(fact, display, [source])
    assert issue.display_clause == "一预填一解码实例上分别为2.1%和3.4%"
    assert (
        unbound_table_scope(fact.replace("实例上16时", "实例上并发16时"), display, [source]) is None
    )
    assert unbound_table_scope(fact.replace("实例上16时", "实例上"), display, [source]) is None


def test_explicit_shorthand_can_carry_the_axis_into_the_next_clause():
    source, _, _ = citation("max_num_batched_tokens")
    fact = "批处理上限16时分别快2.1%和3.4%；上限32时分别快0.6%和1.9%。"
    assert unbound_table_scope(fact, fact, [source]) is None
    issue = unbound_table_scope(fact, fact.replace("上限32时", "分离部署中"), [source])
    assert issue.display_clause == "分离部署中分别快0.6%和1.9%"


def test_named_groups_bind_a_table_pair_even_if_the_model_review_ignores_it():
    from sage_vllm_daily.daily_report.generation import ModelGenerator
    from sage_vllm_daily.daily_report.reader_delivery import (
        bind_reader_review,
        replay_reader_review,
        review_passages,
    )

    source, _, _ = citation("Concurrency")
    sources = {"body": source["quote"]}
    _, catalog = review_passages(sources)
    fields = {
        "title_zh": "缩短计算等待",
        "problem": "旧路径重复准备输入。",
        "optimization": "提前复用本轮输入。",
        "effects_and_limits": "并发32时，A和B分别快0.6%和1.9%；另一组中分别快2.1%和3.4%。",
    }
    reply = {
        "fields": {key: {"ok": True, "citations": ["p2"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "citations": ["p2"],
                "display_refs": ["d4"],
                "fact": "并发32时，A和B分别快0.6%和1.9%。",
            }
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "needs_revision"
    assert {key for key, row in receipt["fields"].items() if not row["ok"]} == {
        "effects_and_limits"
    }
    assert "并发数为 16" in receipt["fields"]["effects_and_limits"]["note"]
    fixed = {
        **fields,
        "effects_and_limits": fields["effects_and_limits"].replace("另一组中", "并发16时"),
    }
    accepted = bind_reader_review(reply, fixed, sources, catalog=catalog)
    assert accepted["status"] == "verified"
    replay_reader_review(accepted, fixed, sources, current_provenance_check=True)
    assert (
        unbound_table_scope("", fields["effects_and_limits"].replace("A和B", "其他实现"), [source])
        is None
    )
    expected = fields["effects_and_limits"].replace("另一组中", "并发数为 16 时，另一组中")

    class Reviewer(ModelGenerator):
        def _generate(self, prompt, payload, identity, **kwargs):
            assert prompt == "reader_delivery_review"
            assert identity.endswith(":table-scope")
            assert payload["fields"]["effects_and_limits"] == expected
            return json.dumps(reply)

    final, audit = Reviewer(None).audit_reader_entry("case", fields, sources)
    assert final == {**fields, "effects_and_limits": expected}
    assert audit["status"] == "verified"


def test_wrong_explicit_setting_is_reviewed_without_inserting_a_second_setting():
    source, _, _ = citation("Concurrency")
    issue = unbound_table_scope("", "并发32时，A和B分别快2.1%和3.4%。", [source])
    assert issue.value == "16"
    assert issue.qualified_display is None


@pytest.mark.parametrize("options", ({"repeated": True}, {"second_axis": True}))
def test_ambiguous_tables_do_not_assign_a_setting(options):
    source, _, _ = citation("Concurrency", **options)
    assert unbound_table_scope("并发16时分别快2.1%和3.4%。", "分别快2.1%和3.4%。", [source]) is None


def test_explicit_older_table_owns_rounded_readings_until_the_display_names_its_version():
    note = (
        "Follow-up checks passed on CPU. The GPU results below cover `abcdef1`; "
        "serving and performance validation for these follow-ups remain **TODO**."
    )
    setup = "- Candidate: this PR at `abcdef12345`."
    table = (
        "| Batch | Input throughput delta | TTFT change |\n"
        "|---|---:|---:|\n"
        "| 8 | +57.86% | -36.66% |\n"
        "| 32 | +60.64% | -37.77% |"
    )
    body = "\n\n".join((note, setup, table))
    catalog = review_passages({"body": body})[1]
    claim = "输入吞吐提升约 58% 至 61%，首词等待下降约 37%。"

    conflict = unreported_comparison_context(claim, catalog)
    assert [row["quote"] for row in conflict.citations] == [note, table]
    displayed = claim + "该结果来自单机基准，后续改动只跑了 CPU 检查。"
    qualified = earlier_table_scope(displayed, catalog).qualified_display
    assert qualified == claim + "该结果来自后续修改前的单机基准，后续改动只跑了 CPU 检查。"
    assert earlier_table_scope(qualified, catalog) is None
    assert earlier_table_scope("在本次提交上，" + claim, catalog).qualified_display is None
    assert earlier_table_scope("本次提交实测，" + claim, catalog).qualified_display is None
    assert not unreported_comparison_context("后续修改前的对照中，" + claim, catalog)
    assert not unreported_comparison_context("在提交 abcdef1 的对照中，" + claim, catalog)
    assert unreported_comparison_context("和旧版本相比，" + claim, catalog)
    assert not unreported_comparison_context(
        claim, review_passages({"body": body + "\n\n" + table})[1]
    )
    assert not unreported_comparison_context(
        claim,
        review_passages({"body": body.replace("abcdef12345", "fffdeea987")})[1],
    )
    assert not unreported_comparison_context(
        claim, review_passages({"note": note, "other": setup + "\n\n" + table})[1]
    )


def test_not_rerun_notice_does_not_qualify_a_separate_comparison():
    note = "This table is the first run. It was not rerun for this commit."
    header = "| Case | Throughput delta | TTFT change |\n|---|---:|---:|\n"
    old_table = header + "| 4 | +26.7% | -11.8% |"
    new_table = header + "| 4 | +12.6% | -4.5% |"
    catalog = review_passages({"body": "\n\n".join((note, old_table, "## Follow-up", new_table))})[
        1
    ]

    assert unreported_comparison_context("吞吐提高 26.7%，首词等待缩短 11.8%。", catalog)
    assert not unreported_comparison_context("吞吐提高 12.6%，首词等待缩短 4.5%。", catalog)


def test_pre_refactor_benchmark_binds_rounded_latencies_across_its_setup():
    note = "Long-context serving benchmark, measured before the final cache entry-point refactor:"
    setup = "- 100 requests, mostly cached input. Both builds use the same cache hit rate."
    table = (
        "| Metric | Baseline | This PR | Change |\n|---|---:|---:|---:|\n"
        "| Mean TTFT | 51.284 s | 49.362 s | -3.75% |\n"
        "| Input throughput | 192,193 tok/s | 199,340 tok/s | +3.72% |"
    )
    catalog = review_passages({"body": "\n\n".join((note, setup, table))})[1]
    claim = "首词等待由约 51.28 秒降至 49.36 秒，输入吞吐提高 3.72%。"
    issue = earlier_table_scope(claim, catalog)
    assert [row["quote"] for row in issue.citations] == [note, table]
    assert "来自重构前的版本" in issue.qualified_display
    assert not earlier_table_scope(issue.qualified_display, catalog)
    assert not earlier_table_scope(
        claim,
        review_passages({"body": "\n\n".join((note, setup, "### Current rerun", table))})[1],
    )
    assert not earlier_table_scope(claim.replace("秒", "毫秒"), catalog)


def test_exact_earlier_revision_with_an_unversioned_copy_requires_review():
    note = "These rows were measured at `abcdef1`; re-measure these results at the current head."
    table = "| Batch | Throughput delta | TTFT change |\n|---|---:|---:|\n| 8 | +31.6% | -17.8% |"
    body = "\n\n".join((note, table, "## Another section", table))
    offset = body.rindex(table)
    sources = {"archive:body": body, f"archive:body:chars:{offset}-{len(body)}": table}
    catalog = review_passages(sources)[1]
    display = "吞吐提升 31.6%，首词等待下降 17.8%。"
    hints = measurement_passages(sources)
    assert sum(hint.get("tested_revision") == "abcdef1" for hint in hints) == 1
    issue = earlier_table_scope(display, catalog)
    assert issue.qualified_display is None
    assert "abcdef1" in issue.note
    assert len(issue.citations) == 3  # The exported projection is the same original offset.
    assert not earlier_table_scope("在较早版本 abcdef1 的实测中，" + display, catalog)
    assert not earlier_table_scope(display + "这些读数来自 8 行上限的早期提交 abcdef1。", catalog)
    partial = "吞吐提升 31.6%；首词等待下降 17.8%，该读数来自较早版本 abcdef1。"
    limited = earlier_table_scope(partial, catalog)
    assert "最后一项读数" in limited.note
    assert limited.qualified_display is None
    assert (
        earlier_table_scope(
            "吞吐提升 31.6%；首词等待下降的 17.8% 读数来自较早版本 abcdef1。", catalog
        )
        == limited
    )
    assert (
        earlier_table_scope("吞吐提升 31.6%；首词等待下降 17.8% 来自较早版本 abcdef1。", catalog)
        == limited
    )
    assert (
        earlier_table_scope("吞吐提升 31.6%；较早版本 abcdef1 中首词等待下降 17.8%。", catalog)
        == limited
    )
    assert not earlier_table_scope(partial.replace("该读数", "这组读数"), catalog)
    assert not earlier_table_scope("在较早版本 abcdef1 的实测中，" + partial, catalog)
    assert not earlier_table_scope(partial.replace("31.6%", "70.5%"), catalog)
    assert earlier_table_scope(display + "另外测了并发 16。这些读数来自早期提交 abcdef1。", catalog)
    assert earlier_table_scope(
        "当前提交实测，" + display + "这些读数来自早期提交 abcdef1。", catalog
    )
    assert earlier_table_scope("本次提交实测，" + display, catalog).qualified_display is None
    first_end = len(note) + 2 + len(table)
    alias = {f"archive:body:chars:0-{first_end}": body[:first_end]}
    for with_alias in (sources | alias, alias | sources):
        scoped = earlier_table_scope(display, review_passages(with_alias)[1])
        assert scoped == issue


def test_only_same_explicit_build_can_share_a_duplicated_tables_version():
    note = "This table was recorded on `abcdef1`; rerun it on the latest revision."
    table = "| Batch | Throughput delta | TTFT change |\n|---|---:|---:|\n| 8 | +31.6% | -17.8% |"
    first = "\n\n".join(("## Earlier trial", note, table))
    display = "吞吐提升 31.6%，首词等待下降 17.8%。"

    def catalog_for(version):
        body = "\n\n".join(
            (
                first,
                "## Validation",
                "All benchmark runs used this build with:",
                f"- Feature commit: `{version}`",
                "### Serving",
                table,
            )
        )
        return review_passages({"body": body})[1]

    consistent = earlier_table_scope(display, catalog_for("abcdef1234"))
    assert "较早版本（abcdef1）" in consistent.qualified_display
    assert not earlier_table_scope(consistent.qualified_display, catalog_for("abcdef1234"))
    assert not earlier_table_scope(display, catalog_for("1234567abc"))
    assert not earlier_table_scope(
        display,
        review_passages(
            {
                "body": note + "\n\n## Separate current trial\n\n" + table,
            }
        )[1],
    )
