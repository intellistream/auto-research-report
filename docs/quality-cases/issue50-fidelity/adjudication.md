# 逐条保真核对与问题清单

按原始 PR 正文核对首次审查输入 `before.analysis`、每轮 `after.analysis` 和最终展示字段。正文允许自然中文改写；对象、动作、条件、数字、单位、比较方向、基线及证据强度均须保留。判定为「保留」「含混」「遗漏」「错误」或「无产物」。其中「无产物」计入该环节分母。状态另记，待核查的文字也接受语义核对。

源材料为冻结的作者正文，完整性按这份正文和归档哈希核验。样本裁定由本轮逐条对照完成，尚待项目组复核。历史审查的 `supported` 和导出检查通过各自保留，作为待核对的系统输出。

## 同日四卡

### vLLM #65423 · 启动导入

来源定位为正文 Overview、Claims、Validation 表及 Details 的 API server 和 CI 说明。对应归档 Card 的第 1 轮为 `pass`，分析字段与首轮输入相同。后续写作报 `translation_identifier_changed`，重放展示 V1 待核查草稿。[PR 原文](https://github.com/vllm-project/vllm/pull/65423)

| 必须保留的事实 | 初稿 → 审查后 | 待核查日报 |
| --- | --- | --- |
| 共享配置经推理解析器引入 ToolServer，继而加载 OpenAI 依赖。ToolServer 只用于类型注解。 | 保留 → 保留 | 保留，用「工具服务」概括。 |
| 把 ToolServer 导入放到 `TYPE_CHECKING`，运行时避开共享路径上的 OpenAI 依赖。API server 仍从自己的入口导入。 | 保留 → 保留 | 保留。 |
| 扩展的是 `lazy_imports.py` 回归检查，用来发现重新引入 OpenAI；历史 CI 对应 job 被禁用。 | 保留 → 保留 | 方法段将检查写成「扩展延迟导入机制」，错误。边界段保留 CI 限制。 |
| CPU 本地导入微基准，每组 3 次。reasoning 累计 439/408/310 → 5.6/6.5/9.2 ms；config 总耗时 4987/4705/4395 → 4364/4071/3864 ms；CPU 相关模块 524 → 0。 | 读数和方向保留 → 保留 | 保留。 |
| macOS CPU 提供计时；1×B300 验证的是模块有无加载。作者未给端到端推理结果。 | 末句把 CPU 读数与 B300 验证合称「上述数据来自……及……上的验证」，归属含混 → 含混 | 继承该末句，归属含混。端到端边界保留。 |

### vLLM #62647 · 空消息内容迭代器

来源定位为正文 Overview、Claims、Validation、Details。第 1 轮为 `pass`，写作报 `untranslated_narrative`。旧 V2 问题段为兜底句，本轮恢复具体描述。[PR 原文](https://github.com/vllm-project/vllm/pull/62647)

| 必须保留的事实 | 初稿 → 审查后 | 待核查日报 |
| --- | --- | --- |
| DeepSeek V4.1 聊天请求 `content=[]` 校验后可能为迭代器；归一化深拷贝报错。两种请求都可能在生成前失败，非流式 HTTP 400，流式错误 SSE。 | 保留 → 保留 | 保留。「只能读取一次的迭代器」足以描述故障。 |
| 深拷贝前只把迭代器物化成列表，写回支持重复渲染；原字符串、列表及通用校验、`tool_calls` 保持原路径。 | 保留 → 保留 | 保留。 |
| 作者报告 48 项测试通过。作者验证受影响请求可渲染，正文无推理吞吐、时延或端到端生成成功测量。 | 方法、测试和性能边界保留；`relevance_reason` 扩大成「完成生成的能力」→ 错误仍在 | 保留渲染与测试结论，未传递该扩大表述。 |

### vLLM Ascend #20857 · 310P 导入修复

来源定位为正文变更说明与 CI 段。两轮分别为 `revise` 和 `escalate`，均针对 `report_section`，没有补查调用。写作因 `ineligible` 跳过。旧 A1 问题段为兜底句，本轮恢复故障描述。[PR 原文](https://github.com/vllm-project/vllm-ascend/pull/20857)

| 必须保留的事实或状态 | 初稿 → 审查后 | 待核查日报 |
| --- | --- | --- |
| Ascend 310P 的 worker v2 采样路径导入了不存在的带 NPU 后缀函数。实际导出不带后缀。 | 保留 → 保留 | 保留硬件、位置、故障和后缀差别。 |
| 两处导入都改为实际导出名。旧名 `apply_top_k_top_p_npu`，新名 `apply_top_k_top_p`，位置分别为 `sample/__init__.py`、`sampler.py`。 | 保留 → 保留 | 保留动作方向；函数名和两处精确位置遗漏。「采样模块及其初始化文件」弱化了定位。 |
| 仅称现有 CI 测试通过；无专项回归结果、性能收益或真实端到端验证可确认。 | 保留 → 保留 | 保留。 |
| 分类是 `decode` 提议。第二轮理由变化但分类未获确认。 | `proposed` → `proposed`，终态 `escalated` | 仍为待核查，在 Decode 章展示；位置仅是提议的展示。栏目正确性需单独裁定。 |

### vLLM #59383 · GPU 空闲块队列

来源定位为正文 Purpose、Test Plan 与末尾 L4 对照。第 1 轮对问题和相关性均判 `supported`，最终 `pass`。写作报 `source_coverage_rejected`。旧 V3 问题段为兜底句，本轮恢复原文方向。[PR 原文](https://github.com/vllm-project/vllm/pull/59383)

| 必须保留的事实 | 初稿 → 审查后 | 待核查日报 |
| --- | --- | --- |
| 原行为把已转存的 GPU 块追加到最近使用端，导致 CPU **已有**副本对应的 GPU 块活得更久，分配器先淘汰 CPU **没有**副本的较新 GPU 块。 | `analysis.problem` 写成 CPU 持有的块「更早被驱逐」，`relevance_reason` 也写反 → 两处仍在放行 Card | 保留正确方向。修正发生在展示层，原 Card 仍有错误。 |
| `BlockPool.free_blocks` 新增默认关闭的 `evict_first`，只在 lazy store 完成时提前归还。eager 与 abandoned store 行为保持。 | 保留 → 保留 | 保留默认值、方向和适用路径，用中文描述接口。 |
| 作者给出吞吐影响的两个条件。CPU lazy 层小于 GPU KV cache，且 GPU 空闲队列远长于一次扫描。正文无吞吐对比读数。 | 保留 → 保留 | 保留。 |
| 小缓存对照是 1×L4、GPU cache 1,024 blocks，main 与 PR 的 CPU 命中相同。 | 保留同命中；遗漏硬件和容量 → 仍遗漏 | 仍只有泛称「小 GPU 缓存」与同命中，缺硬件和容量。 |

## 异日规则样本

vLLM #63927 归档日报为 2026-11-02。作者使用 Qwen3-0.6B、8 GiB CPU 主层、65,536 槽次层、64 并发、8K 输入和 128 输出，模型前向与传输为 mock，无真实 GPU。初稿保留 `msgspec.Struct(gc=False)` 和位掩码变更、测量条件、三组值及不同窗口长度。其后无新增证据，修订未产生可放行输出，完整环路第 2 轮因预算升级；该实验没有为本卡组稿。[PR 原文](https://github.com/vllm-project/vllm/pull/63927)

| 来源位置 | 已核对的 Card 输出 | 规则结果 |
| --- | --- | --- |
| Validation 表 ITL p50 / p99 | main 14.5 / 119 ms，PR 14.3 / 55 ms，GC 关闭 13.9 / 49 ms。初稿报告 main 与 PR 的 p50、p99，以及 GC 关闭的 p99。 | 首轮历史规则及当前规则均对同一 p50 读数对报两个 `number_mismatch`，落在 14.5 和 14.3 ms。 |
| Validation 表 req/s | main 13.5、PR 14.5、GC 关闭 14.7；初稿把最后一列标成对照组。 | 首轮历史规则及当前规则均把有表格支持的 14.7 req/s 标作无证据。 |
| Validation 表和 Setup | GC 平均／最大暂停 106/121 → 31/38 ms；主对照各 90 s，禁 GC 参考 30 s；运行无真实 GPU。 | 初稿保留。当前探针只执行规则层，历史终态单独保留。 |

## 问题清单

| ID | 证据和最早偏差 | 结果与关联 |
| --- | --- | --- |
| F50-01 | #59383 Purpose 给出两类 GPU 块的存活和驱逐顺序。首轮输入的 `problem` 与 `relevance_reason` 把对象写反；第 1 轮 verdict 两项均 `supported`。 | 明确误放行。日报草稿恢复方向，不能替代上游修复。优先按对象、原行为及受影响对象拆分审查。[#11](https://github.com/intellistream/auto-research-report/issues/11) |
| F50-02 | #63927 Validation 表。首轮 `verdict.issues` 与当前探针均报三个错误，表里有相应读数。 | 明确误打回，历史环路最终预算升级。优先使规则能绑定表格的指标、单位及 main／PR／对照列。[#11](https://github.com/intellistream/auto-research-report/issues/11) |
| F50-03 | #62647 Claims 只证明受影响请求可渲染。首轮相关性说明扩大到「完成生成」，第 1 轮把该字段判为 `supported`。 | 明确误放行；日报未传递。纳入相关性说明的断言审查。[#11](https://github.com/intellistream/auto-research-report/issues/11) |
| F50-04 | #65423 Details 的测试保护在初稿仍正确，重放报告 V1 方法段误称「扩展延迟导入机制」。Validation 区分 CPU 计时与 B300 导入验证，初稿及展示末句归属含混。 | 两处分别发生在组稿改写和初析，写作回执已失败。以回归测试与运行时机制的角色区分、计时与跨设备验证分开复测。[#13](https://github.com/intellistream/auto-research-report/issues/13) · [#11](https://github.com/intellistream/auto-research-report/issues/11) |
| F50-05 | #59383 Test Plan 给出 L4 和 1,024 blocks，首稿遗漏；#20857 正文给出两处文件和函数名，Card 保留，展示省略。 | 条件和定位损失，分别发生在初析和展示。后续以具体对照范围和可定位技术对象验收压缩。[#11](https://github.com/intellistream/auto-research-report/issues/11) · [#13](https://github.com/intellistream/auto-research-report/issues/13) |
| F50-06 | #20857 第一轮到第二轮只改分类理由，提议仍未确认，最终达到轮数上限。 | 真实样本记录未修成和正确保留待核查。单靠本例无法裁定正确栏目及分类误打回，需用固定分类判据复核。[#9](https://github.com/intellistream/auto-research-report/issues/9) · [#29](https://github.com/intellistream/auto-research-report/issues/29) |

先聚焦 #11 的两类可核实偏差：对象方向被写反后仍放行，以及可定位的表格数字被打回。#13 用同一组冻结输入单独验收展示层。#10 本轮只有离线补证路径覆盖，同日真实样本的工具调用为 0，暂无可归因的真实补查缺陷。后续需对新日期样本重复真实模型运行，补齐矛盾证据、真实已核实正文及网站投影，最后由项目组签收语义和成本阈值。
