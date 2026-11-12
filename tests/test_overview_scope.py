import pytest

from sage_vllm_daily.daily_report.overview_scope import overview_scope_issues


def test_storage_and_unbound_latency_are_independent_objections():
    fields = [
        {
            "optimization": "旧做法把打分矩阵整块写入存储，并单独调用一次选择。",
            "effects_and_limits": "分块按内核上限切分，其他配置仍走原路径，未给出端到端时延实测。",
        },
        {
            "optimization": "各块直接写入预留输出，避免保留两份结果。",
            "effects_and_limits": "全词表提示对数概率的峰值由约七吉字节降至约二点三吉字节输出加单块工作集。",
        },
        {
            "effects_and_limits": "开启掩码使单步由约 10.86 毫秒降至约 9.82 毫秒，该计时来自插桩计算图。"
        },
    ]
    claim = "减少中间数据落盘与重复计算，压低显存和延迟。"
    disk, timing = overview_scope_issues(claim, fields)
    assert "存储介质" in disk
    assert "请求延迟" in timing
    assert overview_scope_issues("减少中间数据写入和重复计算，压低显存峰值。", fields) == ()
    assert overview_scope_issues("按批把打分与筛选合在一起，省去单独调用。", fields) == ()


@pytest.mark.parametrize(
    "claim, fields",
    [
        (
            "后端不匹配时，默认回退到从磁盘加载权重。",
            {
                "optimization": "后端不匹配会在映射张量前报键不匹配；默认回退开启时，引擎改为从磁盘加载。"
            },
        ),
        (
            "高并发时缓存已溢出到固态盘，所测检索仍全部命中。",
            {
                "effects_and_limits": "高并发运行 15 分钟后 32 次检索仍全部命中，此时已有 2.61 TB 数据溢出到固态盘。"
            },
        ),
        (
            "三轮磁盘重载中，专家张量仍与冷启动一致。",
            {"effects_and_limits": "磁盘重载三轮后，160 个专家张量与冷启动一致。"},
        ),
    ],
)
def test_retains_real_storage_uses(claim, fields):
    assert overview_scope_issues(claim, [fields]) == ()


@pytest.mark.parametrize(
    "claim, fields",
    [
        (
            "跳过重复的剖析采样，缩短引擎初始化耗时。",
            {
                "effects_and_limits": "显存剖析捕获由 18 秒降至 12 至 14 秒，引擎初始化由 57.7 秒降至约 54 至 56 秒。"
            },
        ),
        (
            "用图像元数据代替原图传输，在实测设置下降低端到端延迟。",
            {
                "effects_and_limits": "在 GB200 的 512 题测试中，平均端到端延迟从 10.40 秒降到 9.30 秒，准确率基本持平。"
            },
        ),
        (
            "调整预填充分块后，并发32时首词元等待缩短。",
            {"effects_and_limits": "服务实测并发32时首字延迟由1981毫秒降至829毫秒，吞吐提升约6%。"},
        ),
        (
            "少走串行依赖等待，让后续矩阵乘提前启动。",
            {"effects_and_limits": "只有一部分矩阵形状会用新路径。"},
        ),
    ],
)
def test_retains_named_measured_latency_and_mechanism_only_waits(claim, fields):
    assert overview_scope_issues(claim, [fields]) == ()


def test_old_unmeasured_and_local_effects_do_not_support_request_latency():
    for effects in (
        "未给出端到端时延实测。",
        "端到端时延没有下降，隔离内核耗时有改善。",
        "服务启动显存降低，首字延迟基本持平。",
        "局部内核在单步微基准中降低延迟。",
        "服务实测首字延迟下降。",
    ):
        fields = [
            {"problem": "原做法提高了请求延迟，亟须降低端到端延迟。", "effects_and_limits": effects}
        ]
        assert overview_scope_issues("采用该改动以降低端到端延迟。", fields)
    assert overview_scope_issues(
        "关闭重复采样后，缩短引擎初始化耗时。",
        [{"effects_and_limits": "服务启动显存降低，推理吞吐基本持平。"}],
    )


def test_switch_axis_keeps_visible_prefix_distinct_from_current_chunk_size():
    fields = [
        {
            "optimization": "按请求当前分块起点的逻辑可见 KV 长度分流：不足 24K 的整块走 FIA，"
            "达到 24K 的整块改走 GBSA。"
        }
    ]
    wrong = "按分块起点的逻辑可见 KV 长度分流，短块与长块分别走不同算子。"
    assert "当前块长度" in overview_scope_issues(wrong, fields)[0]
    assert not overview_scope_issues("每段输入开始时按可见历史词元数选算子。", fields)
    assert not overview_scope_issues("短块与长块都在本次验证中覆盖。", fields)


@pytest.mark.parametrize(
    "method, before, after",
    [
        (
            "一次融合打分与选择，减少额外调用。该收益只在满足形状与模式条件的调用中成立，其他配置仍走原路径。",
            "稀疏索引器把打分与选择合进一个内核，预填充不再写完整打分矩阵。",
            "符合形状和模式要求的预填充块合并打分与筛选，省去完整分数表。",
        ),
        (
            "把实际草稿数取回主机，按真实数量重算各卡分片。仅当开启准入数回传且预算收紧时才走这条路径，"
            "否则主机计数本身已准确。",
            "预算收紧后把实际草稿数取回主机，重新划分各卡分片。",
            "开启准入数回传且预算收紧时，把实际草稿数取回主机，重新划分各卡分片。",
        ),
        (
            "专家输出直接写入合并区，省去复制。仅当专家自行归约、数据类型合适且形状与设备匹配时启用，"
            "否则回退到原有拷贝路径。",
            "专家输出直接写入本卡合并区视图，合并时跳过复制。",
            "形状和设备匹配等条件满足时，专家输出直接写入本卡合并区，省去复制。",
        ),
    ],
)
def test_same_action_keeps_explicit_gate_and_alternative(method, before, after):
    fields = [{"optimization": method}]
    assert overview_scope_issues(before, fields)
    assert not overview_scope_issues(after, fields)
    assert not overview_scope_issues("不同工作分别减少准备开销和临时显存。", fields)


def test_explicit_service_gain_cannot_borrow_a_component_measurement():
    fields = [
        {
            "effects_and_limits": "单 NPU 的元数据专项测量中，准备耗时明显下降。"
            "服务实测中元数据阶段缩短约 58%，但自然步间隔和解码吞吐变化很小。"
        }
    ]
    assert overview_scope_issues("合并元数据准备操作，提高端到端吞吐。", fields)
    assert not overview_scope_issues("合并元数据准备操作，减少这一阶段的耗时。", fields)
    assert not overview_scope_issues("元数据准备耗时下降，不能认为整机提速。", fields)
    fields[0]["effects_and_limits"] += "另有服务实测在相同配置下提高端到端吞吐。"
    assert not overview_scope_issues("合并元数据准备操作，提高端到端吞吐。", fields)


def test_parallel_expansion_retains_hardware_boundary_from_checked_method():
    fields = [
        {
            "problem": "八路张量并行下各层 K1 仍走通用编译路径，而四路并行已启用调优路径。",
            "optimization": "把调优前端的启用条件从四路并行放宽到四路和八路并行，使八路下各层 K1 编译为调优路径。"
            "K2、通用参考构建及 gfx942 的四路限制保持不变。",
            "method_excerpts": [
                "With #64101 on main admitting TP8, the same K1 paths compile at TP8. Everything else stays as it is:\r\n"
                "- gfx950 only;\r\n- K2 stays generic;\r\n- gfx942 still builds TP4 only;",
            ],
        }
    ]
    old = "调优前端启用条件从四路张量并行放宽到四路和八路，八路下各层 K1 改走调优路径。"
    assert overview_scope_issues(old, fields) == (
        "这项并行扩展仅适用 gfx950。原方法中 gfx942 仍限 4 路。",
    )
    assert overview_scope_issues("在 gfx942 上，八路张量并行也采用调优路径。", fields)
    assert overview_scope_issues("gfx950 实测通过，八路张量并行也采用调优路径。", fields)
    for claim in (
        "在 gfx950 上，八路张量并行也采用调优路径。",
        "符合硬件条件的八路部署也能采用已有调优内核。",
        "把调优内核扩展到八路并行，gfx942 仍限四路。",
        "扩大已有调优与内核路径的适用范围。",
    ):
        assert not overview_scope_issues(claim, fields)
    assert not overview_scope_issues(old, [*fields, {"optimization": "复用工作区。"}])


def test_parallel_expansion_compares_width_against_unchanged_hardware():
    fields = [
        {
            "optimization": "将每卡注意力头按 16 头一组向上取整。八卡入口放开，gfx942 仍限 4 路。",
            "method_excerpts": ["At TP8 eight heads take one padded tile; gfx942 stays TP4 only."],
        }
    ]
    assert overview_scope_issues("八卡入口放开，注意力头补齐后计算。", fields)
    assert not overview_scope_issues("八卡入口放开，gfx942 仍限四路。", fields)
    assert not overview_scope_issues("四路路径按头分片，八卡时用一个补齐的瓦片。", fields)


@pytest.mark.parametrize(
    "claim, fields",
    [
        (
            "四卡张量并行下，少于三个请求的解码步改用单头打分器，各卡在完整上下文上算自己的头，免去跨卡通信。",
            {
                "optimization": "对少于三个请求的解码步改用单头打分器。三个及以上请求仍走上下文并行。",
                "method_excerpts": [
                    "With indexer_decode_cp at TP4, scores steps of fewer than three requests with the single-head scorer."
                ],
            },
        ),
        (
            "已启用自定义全归约时，gfx950 和 gfx942 上的小规模全收集改走共享路径，覆盖两路、四路和八路。",
            {
                "optimization": "小规模全收集改走进程间通信路径，覆盖 2、4、8 路。gfx1250 暂留 RCCL，原有 RCCL 路径保留为回退。",
                "method_excerpts": [
                    "On ROCm gfx950 and gfx942, TP all-gathers use IPC when TP already uses custom all-reduce. gfx1250 stays on RCCL."
                ],
            },
        ),
        (
            "将调优内核扩展到八路张量并行。",
            {
                "optimization": "将内核从四路扩展到八路张量并行。",
                "effects_and_limits": "该服务对照仅在 MI355X 上运行，其他设置未测。",
            },
        ),
    ],
)
def test_measured_hardware_and_nonexpansion_do_not_create_deployment_caps(claim, fields):
    assert not overview_scope_issues(claim, [fields])
