from sage_vllm_daily.daily_report.reader_delivery import (
    bind_reader_review,
    checkpoint_reader_evidence,
    replay_reader_review,
    review_passages,
    unreported_comparison_context,
)


def issue(display, *sources):
    catalog = review_passages({f"body:{i}": source for i, source in enumerate(sources)})[1]
    return unreported_comparison_context(display, catalog)


def test_cold_request_and_split_accuracy_remain_distinct():
    result = (
        "Raw GSM8K is unchanged (91.1% before; 91.1% BF16 and 90.2% FP8 after). "
        "Warmup cuts the first cold 8K-token prompt from 3.51 s to 1.32 s."
    )
    display = "首次 8K 词元请求冷启动由 3.51 秒降到 1.32 秒，GSM8K 分数不变。"
    found = issue(display, result)
    assert "首个冷请求" in found.note
    assert "分别给分" in found.note
    assert len(found.citations) == 1
    assert not issue(
        "首个冷请求耗时由 3.51 秒降到 1.32 秒，GSM8K 的 BF16 设置持平，FP8 降至 90.2%。", result
    )
    assert not issue("引擎启动耗时从 4.51 秒降到 2.32 秒。", result)
    assert not issue(
        "服务启动耗时从 3.51 秒降到 1.32 秒。",
        result,
        "Startup improved from 3.51 s to 1.32 s in a different configuration.",
    )


def test_exact_output_count_requires_its_own_control_arm():
    result = (
        "- Hardware, sleep run vs awake control: 208/208 outputs are token-for-token identical.\n"
        "- A separate shorter final commit rerun gave 102/102 outputs identical to its control."
    )
    found = issue("休眠前后 208/208 个输出一致，最终提交复测 102/102 项一致。", result)
    assert "208/208" in found.note
    assert "102/102" not in found.note
    assert not issue("与保持清醒的对照相比，休眠组 208/208 个输出一致。", result)
    assert not issue(
        "休眠前后 208/208 个输出一致。",
        result,
        "A separate test compared outputs before and after sleep: 208/208 outputs matched.",
    )


def test_an_unreported_alternate_build_does_not_become_a_required_boundary():
    sources = {
        "body": (
            "In a kernel-only microbenchmark, a long write took 25 us before and 10 us after.\n\n"
            "Serving context, measured on our internal branch: the last worker trails by 62 us on "
            "admission and 54 us without admission."
        )
    }
    catalog = review_passages(sources)[1]
    fields = {
        "title_zh": "并行写入长提示的暂存张量",
        "problem": "串行复制长提示使暂存写入时间变长。",
        "optimization": "把长写入拆成多个可并行执行的片段。",
        "effects_and_limits": "长提示写入内核耗时从 25 微秒降至 10 微秒。",
    }
    optional = "在内部服务分支，有接纳时末位落后 62 微秒，无接纳时 54 微秒。"
    reply = {
        "fields": {key: {"ok": True, "citations": ["p1"]} for key in fields},
        "key_facts": [
            {
                "kind": "result",
                "present": True,
                "fact": fields["effects_and_limits"],
                "display_refs": ["d4"],
                "citations": ["p1"],
            },
            {"kind": "boundary", "present": False, "fact": optional, "citations": ["p2"]},
        ],
    }
    receipt = bind_reader_review(reply, fields, sources, catalog=catalog)
    assert receipt["status"] == "verified"
    assert [fact["fact"] for fact in receipt["reference_only_facts"]] == [optional]
    replay_reader_review(receipt, fields, sources, current_provenance_check=True)

    protected = bind_reader_review(
        reply, fields, sources, catalog=catalog, required_facts=[("boundary", optional)]
    )
    assert protected["status"] == "needs_revision"
    assert checkpoint_reader_evidence({"final": fields, "receipt": protected}, sources) == (
        None,
        False,
    )
    protected["review_scope"] = "source_plan"
    evidence, _ = checkpoint_reader_evidence({"final": fields, "receipt": protected}, sources)
    assert evidence["key_facts"][-1]["fact"] == optional

    for comparison in (
        "服务延迟也降低",
        "首词元时延也下降",
        "词元间隔也缩短",
        "单次请求耗时也下降",
    ):
        broad = {**fields, "effects_and_limits": fields["effects_and_limits"] + comparison + "。"}
        assert (
            bind_reader_review(reply, broad, sources, catalog=catalog)["status"] == "needs_revision"
        )
