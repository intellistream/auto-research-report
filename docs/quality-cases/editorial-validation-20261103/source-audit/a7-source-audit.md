# A7 源文、遗漏与真实证据缺口审计

审计日期：2026-11-03。只读仓库 `auto-research-report`，HEAD `51a8924833c5e78e300246024b3116cae19131b0`。未调用 Qwen、SearchAgent、联网或远端 API；未修改生产代码、历史证据包或运行结果；只新增本目录研究笔记。下文的“支持”指材料足以支持带来源归因的陈述，不等于独立复现来源结论。

## 结论

1. **ETP 测试缺口是生成遗漏，不是缺材料。** A7 当前输入完整含有“新增测试独立重建排列，而未调用 `init_ascend_model_parallel()`”。run2 只写了 `ETP == TP` 导致分支未触发，并用一个拆 PR 建议占据另一条 attribution；run4 还发生锚点与整批审稿校验失败。搜索不能修复这三类问题。
2. **旧路径问题须分层判断。** 当前输入能支持作者报告的 NPU 内存占用、前后值和向 host 转移；不能支持“显存紧张”“部署受限”“更大模型可部署”等因果。当前输入没有明确讲述变更前 PLE 分配/查表路径的作者原文或代码，所以严格 `problem` 规则返回 null 有依据。
3. **S06 已足够支持保守的旧问题/基线资源说明，不必为此搜索。** 旧证据包 S06 已有“驻留表/CPU offload”对照和关闭 offload 的命令，可以写“作者文档中的驻留表对照占用 NPU 内存”，并把数字放在 measurement；不能升格成显存紧张或部署受限。若要用它，先解决材料接入、来源类型和历史版本关系；不能为重复获取已有材料而调用 SearchAgent。只有额外要求查清指定旧版本的具体分配/查表代码时，才有剩余补查问题。
4. **coverage 只检查了技术词，没有覆盖第二个事实。** attribution 要求仅为 `ETP`、`TP`，来源引用覆盖整行并不等于整行事实已写入正文；事实盘点也未识别这条测试限制。

## 精确源文定位

`a7-input.json` 指 `docs/quality-cases/editorial-facts-tables-20261102/a7-input.json`。JSON 文件行号与 SourceBlock 的原文物理行号是两套坐标；以下同时列出。

| 用途 | source_id / 原文行 | 输入文件行 | 原文逐字摘录 |
|---|---|---:|---|
| ETP 分支前提与测试行为 | `6872c784c93b91123f0f:L1` / L1 | 45 | `[P2] For the validated Qwen PLE configuration, `ETP == TP`, so this branch is never exercised. The added tests reconstruct the permutation independently rather than invoking `init_ascend_model_parallel()`.` |
| 评审建议，不能替代观察 | `6872c784c93b91123f0f:L3` / L3 | 45 | `Please either split the generic Engram ETP/EDP fix into a separate PR, or add a direct test that covers this production group-construction branch and identify the model/topology that uses it.` |
| DP 校验的三个合取前提 | `525cc1b4f03b73b98642:L1` / L1 | 36 | `[P1] `DP` and `PP` are not checked here, although the documented contract requires `DP=PP=PCP=DCP=1`. For `DP>1`, `cpu_offload=true`, and `dp_shared_memory=false`, this validation passes; later `AscendConfig.derive_and_validate()` changes `dp_shared_memory` to `true` without revalidating the Engram invariants.` |
| 新功能对象 | `9d7d075d40f094a7a3f0:L3` / L3 | 72 | `  Add opt-in BF16 PLE/ngram embedding host offload for Qwen3.8-Next (Qwen4Exp) on Ascend, plus Engram Tensor Parallel   (ETP) sharding.` |
| 新路径 | `9d7d075d40f094a7a3f0:L5` / L5 | 72 | `  PLE host offload: PLE tables stay in CANN-registered host memory (DDR); the NPU gathers selected rows directly via a   masked Triton kernel. Preserves checkpoint loading and TP reduction. Retains host owners across graph teardown.` |
| A3 权重占用 | `9d7d075d40f094a7a3f0:L24` / L24 | 72 | `    - Weight NPU memory/card: 43.37 GiB → 31.45 GiB, -11.92 GiB` |
| A5 转移量 | `9d7d075d40f094a7a3f0:L30` / L30 | 72 | `  23.84 GiB/card released from NPU to host` |

ETP 原条目：

- item_id：`github:pull:vllm-project/vllm-ascend:20370:review_comment:4423950474:d38718e4d8ffec9632946189b398f8da82d1710ffbadf606a0126e88873eb13a`
- locator：<https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950474>
- source_type：`review_comment`；`truncated=false`。
- 当前输入 `retrieved_at=2026-11-02T06:59:21.536190Z`。
- 本地 `docs/quality-cases/a7-20370/evidence-packet.json` 的 S04 另记评审时间 `2026-10-30T13:09:39Z`、作者 `QwertyJack`、路径 `vllm_ascend/distributed/parallel_state.py`。不把采集时间当事件时间。

DP 原条目 locator：<https://github.com/vllm-project/vllm-ascend/pull/20370#discussion_r4423950465>。其 S03 同样记评审时间 `2026-10-30T13:09:39Z`、路径 `vllm_ascend/platform.py`。

完整机器可读摘录、行号、运行差异和输入哈希见同目录 `audit-evidence.json`。

## 旧路径问题，支持到哪里

### 当前 A7 输入直接支持

- 作者报告新方案把 PLE 表保存在 CANN 注册的 host DDR，并由 NPU 通过 masked Triton kernel 获取选定行；这是新机制，不能反向推导旧实现从未支持某功能。
- A3/TP8/BF16 组报告每卡总权重 NPU 占用从 43.37 到 31.45 GiB、KV cache 指标从 9.88 到 21.81 GiB。来源没有在这一行把总权重占用全归因于 PLE 表。
- A5/TP4 组报告每卡 23.84 GiB 从 NPU 转移至 host。这支持该次报告中的资源迁移，不支持旧系统发生 OOM、部署失败或延迟瓶颈。
- 因而可保守说明“作者报告卸载前后权重 NPU 占用存在上述差异”，但这是 measurement，不足以自动填充一个描述旧代码动作及问题的 `problem`。

### 不支持

- “旧路径显存紧张、阻碍部署、限制模型大小/并发/batch”。没有失败日志、容量上限或同条件部署对照。
- “旧路径把完整 PLE 表复制到每一张卡”。L7 明确涉及分片，不能从总量/迁移量推导复制拓扑。
- “旧路径没有 host offload，因而所有模型无法在 Ascend 部署”。新功能声明不证明历史实现全集，更不支持部署后果。
- “卸载加速推理”。A3 报告 latency 上升、throughput 下降；新资源布局也不自动推出端到端加速。
- 用评审中的 DP/PP 校验、HC-SP 或 ETP 覆盖问题充当被新方案解决的旧路径问题。它们是这份 PR 的评审观察，时间与因果角色不同。

### 已有本地补充材料，不应重复搜索

`docs/quality-cases/a7-20370/evidence-packet.json:60` 开始的 S06，来源为 immutable commit `b5a8a181c68da6ad7e6eb910a1dc0560f3d4b166` 的 `docs/source/tutorials/models/qwen38_ple_offload.md` 补丁，URL 已保存在包内。它不在当前 `a7-input.json`。

S06 补丁文本按其自己的物理行号（带 diff `+`）记载：

- L14、L17：`+关闭并建立对照：`，及 `+--engram-config '{"cpu_offload":false}'`。
- L20：`+当前限定DP=PP=PCP=DCP=1，不支持共享表、THP、elastic EP和ubatching。需要支持host注册映射的CANN运行时及充足CPU内存。TP4每rank表约23.84 GiB，具体以启动日志为准。`
- L37：`+显存收益应比较model loading和KV可用预算；服务通常会把释放空间重新分给KV，因此npu-smi总占用不一定下降。固定相同实际batch比较延迟，再扩大并发比较容量收益。随机host读取可能增加延迟，不能按连续H2D带宽预测TPOT。`
- L43–L47：表格列名 `驻留表` / `CPU offload`，模型加载 NPU 占用 58.07 / 34.22 GiB，可用 KV 预算 20.36 / 44.20 GiB，CPU 表 0 / 23.842 GiB。

以上足以支持保守 problem：“作者文档中的驻留表对照占用 NPU 内存。”如果还要说明新方案，可在 method 写其表驻留于 CANN 注册的 CPU 内存。无需为这一级事实另搜。它不能证明指定 PR base 的代码路径，也不能将其 A5 结果替代 PR 正文 A3 数值或声明为同一实测 revision。S06 明确声明测试包括 prefill 与排队，不能当 PD 纯 D 稳态。不要把“关闭 offload 的驻留对照”偷换成“已经核实的 PR 前一版旧实现”。

S07 是新增 `AscendPLEHostEmbedding(Qwen4ExpPLEEmbedding)`，可作为寻找旧基类的路径线索；它仍是新文件，不是旧路径分配代码。

接入障碍还包括 `facts.py:13` 的 AUTHOR_TYPES 仅有 `pr_body/arxiv_section/arxiv_abstract`，`facts.py:137` 起排除其它类型，`claims.py:203` 起要求 opening 来源为 AUTHOR_TYPES。把 `commit_patch` 假标成 `pr_body` 并不能修好来源角色；也不能让 SearchAgent 返回相同内容来掩盖这一障碍。

## 各字段应保留的最小事实

| 字段 | 最小内容及来源边界 |
|---|---|
| `problem` | 若坚持“旧动作/旧路径问题”，需直接证明指定旧版本/驻留配置中 PLE 表的资源驻留或访问动作。现输入不足以讲清这一路径时，明确缺口/null；不能把显存占用提升为资源紧张。若采用本地 S06，只能给出有版本与作者归因的驻留对照，不宣称旧 base 已独立查证。 |
| `attribution` | 必须保留两项不同观察：①已验证 Qwen PLE 配置为 `ETP == TP`，故评审所指分支未被执行；②新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。两项都在 L1，不能只出现 ETP/TP。 |
| `delivery` 的 DP 条目 | 区分文档约束 `DP=PP=PCP=DCP=1` 与反例触发条件；代码未检查 DP/PP。反例必须同时保留 `DP>1`、`cpu_offload=true`、`dp_shared_memory=false`，随后 `AscendConfig.derive_and_validate()` 将后者变为 `true`，未重新验证 Engram 不变量。来源仅是评审观察，不能说已修复。 |
| `scope` | 现材料的默认关闭、MRV2、BF16、PCP=DCP=1、ETP=TP，以及 reviewers 指出的 DP/PP 文档约束，保留来源角色；不把反例条件写成受支持配置。 |
| `validation` | 保留作者测试对象、数量与硬件配置；126 UT/3 prompts 不证明生产 group-construction 分支覆盖。评审所述独立重建 permutation 必须仍在 attribution 可见。 |

推荐 attribution 中文（两个事实，均归因评审）：

> 审阅者指出：已验证的 Qwen PLE 配置满足 `ETP == TP`，因此未覆盖所述组构建分支。新增测试独立重建排列，未调用 `init_ascend_model_parallel()`。

如必须保留建议，可另列：“评审建议拆出通用 Engram ETP/EDP 修复，或增加直接覆盖该生产组构建分支的测试并说明使用它的模型/拓扑。”不能以建议替代测试事实，也不能只呈现“拆 PR”而隐去原建议中的另一条路径。该建议不是已完成动作。

## 为什么遗漏，coverage 为什么未发现

### 当前代码中的结构性原因

1. `agents/editorial.py:398–405` 排除测量行后组织 prose；`404` 建 requirements；`412–420` 把作者与评审来源传给 claim loop。ETP L1 未被截断或排除；在 run2/run4 的 inventory.scanned_source_ids 和 boundaries 输入都存在。
2. `editorial/facts.py:175–188` 的 `_test_kind()` 只识别 UT/E2E 或 tests 后带 compare/check/passed/can't run 等有限模式；`tests reconstruct ... rather than invoking ...` 不匹配。`LIMITATION`（L19–24）也不识别 `never exercised` / `rather than invoking`。因此两个运行的 `inventory.facts/tests` 都没有 ETP L1，尽管 scanned 中有它。扫描到不代表事实盘点完成。
3. `editorial/requirements.py:133–154` 特判 `[P1]/[P2]` 的 review；遇 branch/tests reconstruct 分配至 attribution（L136–139），最后在 L150–151 仅提取 ETP/TP/DP/PP/EP。A7 L1 实际得到 `required_text=["ETP","TP"]`，没有“测试”“独立重建”“未调用”“函数名”或关系对象。
4. `editorial/validation.py:384–394` 只核验 required token/别名或闭集等式是否出现，加上引用 source_id；不会检测同一行有两个事实而只写一个。run2 引用了 L1 且出现 ETP、TP，因此没有 attribution 的 missing_coverage。整个 run2 仍 `structural_pass=false`，并非全篇合格：它还有 problem missing_field 和 DP delivery 缺 PP 的 coverage 问题。
5. `agents/prompts/editorial_write.md:2–4` 限制每字段 1–2 条、单 source、通常不超过60字；L15 指定 attribution 只说明未覆盖机制/分支，但没有明确要求源文每一个必要观察进入 claim。`agents/editorial_claims.py:129–156` 只将稀疏 requirements 交给写作端。这个上限可以容纳两个核心事实，但没有规定它们优先于建议，导致槽位被“分支不触发 + 拆PR建议”占用。
6. claim review 检查已生成断言是否受支持，不会从全材料补出未生成断言。当前 `agents/editorial_claims.py:209–240` 及 review prompt 的逐 segment 检查强化了忠实度，但 segments 来自 `proposal.text`，第二个事实未被生成时不会产生 segment。不能把 supported verdict 当完整性证明。
7. `agents/editorial.py:424–428` 的缺字段告警没有区分“来源真缺”“来源有但未选”“绑定失败”“审稿格式失败”；如果后续把所有 `missing_field` 一概送搜索，会把内部错误伪装为证据不足。应根据输入可用事实与故障码决定路由。

### run2 的实际链条

- `result.json` opening response 的 `problem=null`。
- boundaries `attribution.1` 使用 ETP L1，只取 subject=`branch` / action=`is never exercised`，舍弃同一行测试行为。
- `attribution.2` 错选 L3 的建议，action=`is not covered` 不是原文。grounding 被限制留在原 source，修成 action=`split`、outcome=`into a separate PR`，最终中文只剩拆 PR 建议。它修好了锚点，未恢复遗漏观察，也偏离 attribution“实际未覆盖机制”的任务。
- 两条分别获 model_supported；coverage 仅需 ETP、TP。详细位置：`a7-run2/result.json:1547` 为最终 attribution，`:1729` 为 attribution requirement；机器摘录另存。
- DP 中文正文只有两个前提，但 program-owned 英文前缀已经保留三个，因此完整 rendered_text 没有丢前提。不能为了美观删前缀而不先补齐正文。

### run4 的实际链条（必须按历史实现解释）

- opening/boundaries 仍遗漏 ETP 测试动作，problem 仍为 null。
- `attribution.2` 的 action=`is not covered` 绑定失败；grounding 返回 `split ... into a separate PR`，省略号也不是连续原文，故再次失败。这是格式/锚点错误，不是材料缺失。
- 当时 `implementation-run4/agents/editorial_claims.py:209–218` 把所有 opinion 的 source_object/text_object 做严格子串检查，任意一条失败抛 ValueError，L221–243 丢弃整批。
- 第一批的 `method.2` 审稿 text_object=`ETP分片`，不在实际中文“构建ETP组对PLE嵌入表分片……”中，导致该批全部 withheld。
- 第二批 DP 的 source_object/text_object 将 `>` 写成 `&gt;`，均不是原文/正文子串，导致 delivery.1、delivery.2、attribution.1 一起 withheld。已离线按存档原值重做包含性检查确认。
- DP 审稿还在 reason 中误称丢失 `dp_shared_memory=false`，但其输入 rendered_text/premises 实际已有该条件。这是未综合阅读程序前缀的审稿错误，不是缺事实。
- run4 的 attribution missing_coverage 是整字段因上述失败消失后的告警；它没有展示能发现 run2 那种“字段存在但遗漏第二个事实”的能力。
- 当前 HEAD 使用分 segment、逐 claim 校验，不能把当前实现的行为倒写成 run4 已做到的行为；存档 run2 无 comparisons，run4 是单 comparison，HEAD 是 comparisons 列表。

## 中文呈现与安全的程序化范围

DP 推荐完整中文：

> 审阅者指出：代码未检查 DP 和 PP；当 `DP>1`、`cpu_offload=true` 且 `dp_shared_memory=false` 时，该校验通过，随后 `AscendConfig.derive_and_validate()` 将 `dp_shared_memory` 改为 `true`，却未重新验证 Engram 不变量。

这比“原文条件/范围：For …”更顺，但它不能靠删除前缀自动得到。

可程序化的部分：

- 对已经成功解析为 `explicit_conjunction` 的闭集前提，输出 `条件：DP>1 且 cpu_offload=true 且 dp_shared_memory=false`；只翻译 For/If/When/Under 的句式和 and/逗号连接，不改标识符、比较符、布尔值、顺序和合取关系。保留原始 quote/source_id 作为审计证据。
- 用结构化原子列表验证输出包含全部三个条件及 AND 关系。当前 equalities-only `conditions_cover` 不足以验证 `DP>1` 与布尔字面量合取；不能用它宣称已经验证了新模板。
- 作者/评审归因前缀可按 source_type 用固定中文模板；不用将每句标成“原文条件/范围”。
- 若采用单独“条件：…”行，正文只写受该条件限定的结果，避免正文再写一个不完整“当A且B时”。删除正文的重复条件也只能在闭集语法完全解析且重叠关系明确时做。

不能安全自动删除/改译的部分：

- `literal_scope` 和 `unresolved` 的英文整句。ETP 前缀除了等式，还包含“已验证 Qwen PLE 配置”及“分支未触发”的陈述；仅保留 ETP=TP 会丢对象范围。应由有来源绑定的中文重述并复核，或保留原文折叠证据。
- 不可把所有 `For` 都翻译成触发条件；它可能表示适用对象。`only if/unless/without/or/except` 等不是本闭集 AND，不能改成“当……且……”或删去。
- 不能因为正文出现变量名就判定前提重复；必须比较完整原子、值、方向、极性和关系。run2 的 DP 正文正好缺第三前提，是直接删除英文前缀会扩大范围的反例。
- 不可删除 `未调用 init_ascend_model_parallel()` 以减英语。这是机制边界核心对象，函数名应保留；可把 tests/reconstruct/permutation 翻译成“测试/独立重建/排列”。

## 仅真实缺事实时的最小 SearchAgent 请求设计

不立即执行。先恢复 ETP 两项观察、修复绑定/审稿问题，并判断本地 S06 是否足以满足产品所需的资源占用说明。若仍要求“旧路径具体怎么做”且本地没有相应文件，才提交下面的一项限定检索。

**问题：** 对 `vllm-project/vllm-ascend#20370`，请在可验证的变更前 revision（PR 的 merge-base/父提交，明确说明选取依据）以及匹配的上游 vLLM revision 中，定位 Qwen4Exp/Qwen3.8-Next 的 BF16 PLE/ngram 表在 `cpu_offload=false` 或旧实现路径下如何分配、驻留和查表。只收集能直接说明原路径对象、存放设备、调用动作及 TP/ETP 分片的代码/作者文档片段。若没有“紧张、OOM、部署受限”的直接证据，明确未发现并停在资源占用，不能补写这种动机。不得搜索来补 ETP 测试摘要或纠正已有 JSON/审稿结果。

**最小交付：** 每项一个 immutable URL + repository + commit SHA + path + 原始行号 + 完整上下文原文 + 来源角色；说明其是旧 base 行为、同 revision 的 offload=false 驻留对照，还是较新状态；提供 source authored/edited time、commit time、retrieved_at 和 cutoff relation，无法确定填 unknown。优先尝试本地已有 S06/S07 所给基类路径线索，最多补最小分配/查表链条及必要配置判定，不扩展检索“性能收益”。

**版本与时间语义必须分开：**

- 日报窗口为 `2026-10-29T16:00:00Z ≤ event < 2026-10-30T16:00:00Z`（北京时间 10月30日）；旧包 cutoff 为 `2026-10-30T15:59:59Z`。
- 当前本地采集记录 `observed_at=2026-11-02T06:59:20.698890Z`，当时观察 head=`b5a8a181c68da6ad7e6eb910a1dc0560f3d4b166`、base=`0023a0247ef0bda52de0a3e0b94e7e549e085bc1`。这些是采集态指针，不能直接宣称截止日 head/base。
- b5a8 的 commit_created_at=`2026-10-30T10:15:42Z` 早于 cutoff，但提交时间早不能单独证明它在截止日就是 PR head；也不证明它是性能实测 head。
- PR 正文历史 lastEditedAt=`2026-10-30T10:19:01Z`（本地 body-history 保存），评审时间=`2026-10-30T13:09:39Z`；这有助于正文/评审的时间归属，不给测试代码版本背书。
- PR 正文 L33/L34/L36 分别给 `vLLM version: 0.32.0`、`vLLM main: 82fa35709`、另一个上游链接 `544f182d9f0c9bfe8bd7645525951d5e3692a542`。必须解释各自指向的环境/基准/依赖关系，不能随意选一个写 `tested_revision`；不能把上游 vLLM commit 当 Ascend PR head。
- 旧包 known_unknowns 已明确 A3 exact tested PR head 和完整 workload 未提供、无原始 benchmark logs、commit timestamp 不能证明历史 head。补查也可能无结果，应保留 unknown，不在日志缺失时反推基准。
- “PR 变更前基线代码”“同一提交 offload=false 的驻留对照”“作者实际 benchmark revision”“截止日 PR head”“采集时 head”是五种不同身份；必须分别记录。

机器可读请求草案见 `search-agent-request.json`，其 `execute=false`。本审计没有实际搜索。
