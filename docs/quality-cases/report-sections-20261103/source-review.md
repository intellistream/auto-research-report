# 栏目错分的独立原文复核

本复核只读取冻结 PR 正文、人工标签、分类规则及已保存的模型结果；没有访问在线模型，没有改动标签、生产结果或评分。判定是按项目 `inference-v1` 编辑分类规则的人工复核，不把 Word 标签等同于不可争议的技术真值。

原始生产运行的四个非空错分中，四个人工标签均有原文依据；其中视觉图缓冲区一例确有跨阶段歧义，但冻结规则明确规定了归属。恢复运行中发现两项需要单独报告的标签边界争议：#65178 的 `prefill` 判断有较强正文依据，Ascend #20567 的 `prefill` 也有依据但不能由历史 profiling 推断阶段专属性。两项均不能直接称为明确的语义错误。

## 原始生产运行：四个非空错分

| PR | 冻结标签 → 模型 | 原文锚点与判定 | 失败类型 |
|---|---|---|---|
| vllm #63971 | `pd_cache_handoff` → `decode` | Overview 说每轮从 P 拉取全部 prompt；Claims 改为只拉取 “uncached suffix plus the recurrent state”。Request flow 明确 P 预填充并推 KV、D 复用本地 attention 命中再取后缀。主要改变 P/D 交接量，人工标签有很强依据。 | 把受益方 D、标题 decodes 和缓存复用误当作常规生成职责；没有落实“仅 P/D 两端缓存交接”专门规则。模型理由本身称其为 Mooncake 解码阶段缓存复用，而不是识别两端传输边界。 |
| vllm #65013 | `prefill` → `decode` | Overview 明确 final KV-source layer prewrite 丢弃 Q，改为 WKV 与 KV-only norm；Validation 明确 “128K prompts in 8K chunks”。Details 说 full-row KV prewrite 包含 trailing window，后续 replay 再算所需 Q，普通 attention 保留原路径。目标是输入上下文预写计算，`prefill` 有较强依据。 | 将 replay/prewrite 内核泛化为 Decode 前的负载；未根据长输入、全行预写和 chunk 工作负载定位主阶段。其附带启动 autotuning 也不改变主归属。这里属于有依据的阶段判断，正文没有一句简单的“this is prefill”标签。 |
| vllm #65082 | `request_scheduling` → `decode` | Overview：`_fill_direct_ops` 生成 GPU↔CPU KV 复制描述符。Details 明确 “engine core thread right before the forward pass”；Claims 强调 CPU headroom、吞吐不变。主要改的是运行前主机描述符准备，冻结规则直接覆盖。 | 按 KV Offload/Decode 的使用场景归类，忽略改动对象是 NumPy 广播生成主机元数据；模型理由自己写了“数据搬运准备环节”，仍没有应用“运行前主机信息准备归调度”规则。不是 P/D 两端交接。 |
| vllm #65084 | `request_scheduling` → `startup_model_prep` | Purpose 为 encoder 图共享 I/O 缓冲区，允许更密 token budget、降低 padding；Capture cost 同时报告一次性捕获变慢 7 秒，Request latency 报告高 padding 视觉请求收益。实现发生于捕获期，因而 startup 不是无来由猜测；但冻结规则明确“视觉图共享缓冲区归接入准备”，人工标签在本 taxonomy 下成立。 | 跨阶段责任与实现时点混淆，且未执行显式优先规则。应称规则不一致/边界错分，不应称模型不理解 CUDA 图捕获。 |

四例最终都仍为 `proposed`、`escalated`，review log 的 guard 都是 `budget`。因此“没有纠正”应结合环路预算中断解释，不能由这些结果推出 Reviewer 经充分审核仍赞同原分类。正文是否安全是另一评估轴，本表不作正文质量结论。

## 恢复运行：已出现的额外不一致

本次扩展读取时，恢复运行已有 15/21 份 `result.json`，其中初轮有效非空栏目与冻结标签不一致的共 4 项，全部列在下表；manifest 仍为 `running`，不是完整恢复运行汇总。“有效非空”只指解析后保存了 section_id，并不表示已确认：四项最终仍为 `proposed`。

| PR | 冻结标签 → 模型 | 原文复核与处理建议 |
|---|---|---|
| vllm #65178 | `decode` → `prefill` | **标签存在实质歧义。** Claims 明确每次 DCP top-k merge 同时用于 prefill 和 decode；端到端唯一给出的收益是 “prefill throughput +5–6%”，Validation 还说明下游 decode 未变、上游 decode 未测。冻结规则要求跨阶段按主要负载与改动判断，所以模型 `prefill` 有合理依据；其理由把内核专属地称为预填充则略过了跨阶段事实。Word 的 decode 标签可由共用模型计算/DCP 理解，但不比 prefill 唯一正确。严格标签匹配统计仍原样保留，同时将此项单列“标签争议”，不事后改标签抬高成绩。 |
| vllm #65182 | `request_scheduling` → `speculative_decoding` | **按冻结 taxonomy 是错分。** Overview 是对齐 state indices、绑定持久图输入和共享 accepted-token buffer；Similar work 明确聚焦 “graph-input transport path”；Details 说明非推测 Mamba2 也绑定 aligned state indices。属于共用图输入元数据准备，规则明确“共用 Mamba 图输入索引归调度，不因帮助推测而归验证”。模型被 speculative steps、accepted-token 元数据和配置中的推测模型吸引，未区分草稿/专用验证与共用支撑操作。 |
| vllm-ascend #20567 | `decode` → `prefill` | **边界不确定，不能简单判模型错。** 主功能是 GLM-5.3-Flash 的可选 INT8 PoolKeyIndexer、量化 keys/queries 及 managed scales；正文没有限定只在 prefill 使用。唯一性能段标题明确是 “Historical prefill operator profiling”，给出 prefill 的 6.01–18.94%，但作者同时强调历史服务路径采样、不同调用混合，并非该 PR 的同输入内核加速或整模型收益。以已测主负载归 `prefill` 可以辩护；以共用模型量化计算归 `decode` 也可以辩护。模型理由称其为“Prefill 阶段的键值索引内核”把已测阶段扩大成了功能专属性。保留严格标签分数并列为边界争议；不要用量化关键词或历史收益强制重标。 |
| vllm-ascend #20668 | `decode` → `request_scheduling` | **模型的理由有直接证据缺口。** 主要变化是 fused Copy-SFA sparse KV offload 的 shared dummy hot-row ring，减少 “NPU HBM footprint”；每层 hot K/V arena 从约 2×capacity 改为 capacity+ring width，inactive/padded 请求映射到少量虚拟行。模型称“运行前主机元数据归集与调度准备”，但正文没有 host/CPU 元数据准备的证据，且核心结果是设备侧热 KV 缓冲区容量。`decode` 作为常规 attention/offload 执行支持合理，`request_scheduling` 则把请求槽位概念当作调度职责。不过正文未明确限定 decode-only，不能把该阶段专属性写成已证明事实。 |

## 针对本次输出的建议

- 对 #65178 和 #20567 同时报告“严格匹配失败”和“人工复核有歧义”，不事后替换冻结标签。下一版规则/标注明确：跨阶段算子按功能覆盖还是主要已测工作负载优先，尤其区分 #65178 的当前改动收益与 #20567 的历史 profiling。
- #65084 和 #65182 已有精确边界规则，问题并非定义缺失。优先检查模型引用的职责是否满足规则，并要求其在初轮理由中解释为何共用视觉/Mamba 输入准备不适用；不要为这两个 PR 再增加编号式例外。
- #65082 与 #20668 形成实际对照：前者原文明说 EngineCore 主机工作、forward 前描述符准备，后者明说 NPU HBM hot pool。审核理由中“主机”“调度准备”等角色词必须有原文锚点，避免看到请求槽位就套调度。
- #63971 可直接用 P→D 传输边界复核；#65013 应保留 long-input/chunked prewrite 的阶段证据。是否能纠正这些错误仍需环路真正进入有效复核/修订后验证，当前预算终止结果不能证明修订能力。

## 精确来源与复核入口

- 冻结正文：[PreparedInput 2026-11-02](<F:/博士工作/工作/vllm性能更新日报/research/2026-11-03-section-evaluation/prepared/inputs/2026-11-02.json>)。按 `events[event_id == "2026-11-02-vllm-<PR>"]` 定位 `title`、`body`；相同正文另见 `evidence` 中该事件的 attachment。文件 SHA-256：`65c672a52d0bbcc2726925bea3ce8456b7a980155e445b327d786388aa35aa52`。
- 冻结标签：[evaluator_labels.json](<F:/博士工作/工作/vllm性能更新日报/research/2026-11-03-section-evaluation/prepared/evaluator_labels.json>)，按 `cases[id]` 定位。四个原始错分对应 Word 段落序号分别为 113、86、59、76（来自提取器，零基）；该文件保留原 Word 文档路径与哈希。未把标签内容重新输入模型。
- 分类规则：[report_sections.py](<F:/博士工作/工作/vllm性能更新日报/auto-research-report/src/sage_vllm_daily/contracts/report_sections.py>)，`classification_rules()`：主要改动对象/流程职责单选、运行前主机信息准备、视觉图共享缓冲区、Mamba 图索引及跨阶段优先规则。
- 原始模型判定：[production/assessment.json](<F:/博士工作/工作/vllm性能更新日报/research/2026-11-03-section-evaluation/production/assessment.json>)；逐条原始理由和 guard 在 `production/cases/2026-11-02-vllm-<PR>/result.json` 的 `initial.report_section`、`review_log`。
- 恢复模型判定：本文件同级 `recovery/cases/<case_id>/result.json`；case_id 为 `2026-11-02-vllm-65178`、`2026-11-02-vllm-65182`、`2026-11-02-vllm-ascend-20567`、`2026-11-02-vllm-ascend-20668`。四条的正文仍由同一个 11-02 PreparedInput 的 events[event_id] 定位。
- 上游身份链接仅作身份定位，本次没有获取当前网页内容：[63971](https://github.com/vllm-project/vllm/pull/63971)、[65013](https://github.com/vllm-project/vllm/pull/65013)、[65082](https://github.com/vllm-project/vllm/pull/65082)、[65084](https://github.com/vllm-project/vllm/pull/65084)、[65178](https://github.com/vllm-project/vllm/pull/65178)、[65182](https://github.com/vllm-project/vllm/pull/65182)、[Ascend 20567](https://github.com/vllm-project/vllm-ascend/pull/20567)、[Ascend 20668](https://github.com/vllm-project/vllm-ascend/pull/20668)。判定以冻结正文而非当前页面为准。
