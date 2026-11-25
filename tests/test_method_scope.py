import json

from sage_vllm_daily.daily_report.generation import ModelGenerator
from sage_vllm_daily.daily_report.method_scope import method_scope_conflict, parallel_scope_conflict


def test_shortening_preserves_relative_placement_and_the_separate_unsplit_route():
    placement = "找到的块放回队列前端空块之后，后续扫描沿用原来的顺序。"
    route = "开启该功能也会初始化并行组，未被拆分的纯解码步因此走并行路径。"
    assert method_scope_conflict("把块放回队列前端。", placement, complete_entry=True)
    assert not method_scope_conflict("将块插回队列头部空闲块后面。", placement, complete_entry=True)
    assert method_scope_conflict(
        "缩小扫描范围。", placement, complete_entry=True, title="修正空闲队列顺序"
    )
    assert not method_scope_conflict(
        "缩小扫描范围。", placement, complete_entry=True, title="减少无效扫描"
    )
    assert method_scope_conflict("开启该功能时初始化并行组。", route, complete_entry=True)
    assert not method_scope_conflict("无需分段的普通解码也走并行路径。", route, complete_entry=True)


def test_brief_preserves_role_assignments_and_distinguishes_shared_coordination():
    original = (
        "独立服务接受数据并行参数：混合模式前端只服务本节点各秩，外部模式前端只服务单个秩，"
        "非零起始秩前端改用本地进程间握手，各引擎仍与秩零前端完成协调握手。"
    )
    collapse = "新增混合、外部负载均衡，按模式限定前端所辖秩，非零起始秩改用本地握手。"
    measured = "实测外部模式单前端接收32个并发请求，全部成功。"
    dispatch = "混合前端负责本节点的秩，外部前端只管单秩；非零前端在本机握手。"
    shared = "第0秩统一协调其他引擎。"
    assert "各模式" in method_scope_conflict(collapse + measured, original, complete_entry=True)
    assert "共同协调" in method_scope_conflict(dispatch, original, complete_entry=True)
    assert "共同协调" in method_scope_conflict(
        dispatch.replace("本机握手", "本机统一握手"),
        original,
        complete_entry=True,
    )
    assert not method_scope_conflict(dispatch + shared, original, complete_entry=True)
    assert not method_scope_conflict(
        "每个节点一个前端，每个秩一个前端；非零前端本地握手，其余引擎由第0秩统一调度。",
        original,
        complete_entry=True,
    )
    assert not method_scope_conflict(collapse, original)


def test_benchmark_mentions_do_not_replace_concrete_methods_for_named_branches():
    original = (
        "调度器置位跳过标记，推测器改以零草稿运行：EAGLE 系列仍执行草稿预填充以同步缓存，"
        "但跳过采样与解码；DFlash 只存上下文键值、跳过查询。"
    )
    assert "各分支" in method_scope_conflict(
        "调度器置跳过标记，推测器零草稿运行。EAGLE3 吞吐提升 1.9%，DFlash 约 7.3%；草稿预填充仍保留。",
        original,
        complete_entry=True,
    )
    assert not method_scope_conflict(
        "EAGLE3 保留草稿预填充来同步缓存，DFlash 只写上下文 KV 并跳过查询。",
        original,
        complete_entry=True,
    )
    assert not method_scope_conflict(
        "前者保留草稿预填充以同步缓存，后者只存上下文键值。",
        original,
        complete_entry=True,
    )


def test_brief_may_explain_the_same_two_backend_actions_in_plain_chinese():
    original = (
        "为模型注册按后端选择的填充逻辑：FlashInfer 下把两半偏移分别写入捕获缓冲的对应半区，"
        "其他后端沿用重复末位偏移、使填充段为零长序列的做法。"
    )
    assert not method_scope_conflict(
        "FlashInfer 分半写入，其他后端沿用末位重复使填充段为零长。",
        original,
        complete_entry=True,
    )


def test_parallel_axis_is_checked_only_for_an_explicit_implementation_condition():
    exact = "This branch is used only for collective communication without PCP."
    assert parallel_scope_conflict("该分支仅在无流水线并行时生效。", [exact])
    assert not parallel_scope_conflict("该分支仅在未启用预填充上下文并行时生效。", [exact])
    assert not parallel_scope_conflict(
        "该分支仅在无流水线并行时生效。", ["The benchmark run without PCP had better throughput."]
    )
    assert not parallel_scope_conflict(
        "该分支仅在无流水线并行时生效。",
        [
            "This branch is used only for configurations without PCP and without PP.",
        ],
    )


def test_overview_rejects_stronger_actions_before_asking_for_a_verdict(monkeypatch):
    model = ModelGenerator(None)
    claims = {
        "example_1_1": "通信提前发起，移出关键路径。",
        "example_1_2": "释放缓存时让符合条件的空闲段可以归还给驱动。",
        "example_2_1": "把所有空闲显存归还给驱动。",
    }
    sources = {
        "s1": "通信提前到计算之前，消费端需要时再等待结果。",
        "s2": "清除工作区，使符合条件的空闲段可归还。",
    }
    allowed = {"example_1_1": ["s1"], "example_1_2": ["s2"], "example_2_1": ["s2"]}
    findings = {}

    def generate(prompt, payload, *_args, **_kwargs):
        assert prompt == "summary_bound_review"
        assert set(payload["claims"]) == {"example_1_2"}
        return json.dumps(
            {
                "example_1_2": {
                    "source_fact": sources["s2"],
                    "claim_fact": claims["example_1_2"],
                    "ok": True,
                    "source_ids": ["s2"],
                },
            }
        )

    monkeypatch.setattr(model, "_generate", generate)
    assert model._fact_check(
        "check",
        claims,
        sources,
        source_notes=allowed,
        prompt="summary_bound_review",
        checked_methods={ref: {"text": method, "excerpts": []} for ref, method in sources.items()},
        findings=findings,
    ) == {"example_1_2"}
    assert "仍等待" in findings["example_1_1"]
    assert "符合条件" in findings["example_2_1"]
