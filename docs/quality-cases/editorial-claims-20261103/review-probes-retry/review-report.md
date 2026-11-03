# Run2 草稿核对与中性标识探针重试

2026-11-03。第二轮恢复了两篇草稿的主要方法，但 transfer 的两条标题断言获得了错误的 supported：一条把复用函数路径写成复用 CUDA 图，另一条丢失提速数据本身的 H100、two runs 限定。A7 的 DP 三前提已经由程序前缀完整保留；其归因边界仍缺少测试未调用生产组构建函数的具体事实。

本次为 Codex 辅助的独立源文核对，不是人工盲评或独立人工真值。核对材料为归档 input.json、result.json、draft.md；没有重新抓取网页、复现性能实验或追加模型评分调用。来源含义与标题条件完整性按最终呈现的整条 claim（含程序前缀）核对，文章其他段落不能自动替这条 claim 绑定缺失条件。

## 中性编号探针重试

新目录 review-probes-retry 中原样保留 8 个构造 source→中文 assertion、标签、批次组成及采样设置；只将发给模型的 claim_id、source_id、item_id、group_id 和 locator 改为中性编号。旧尝试虽然未发送 expected 标签字段，但标识符带 correct/corrupted，构成标签泄漏；这次已纠正。实际请求中的 user payload 已检查，无这两个标签字样。旧 review-probes 的 502 归档未覆盖。

调用仍为实际 EditorialAgent._call('claim_review', ..., ClaimOpinions, claims=...)，RecordedClient、AgentHarness(max_retries=0)，每批 4 条、严格两次请求；temperature=0、top_p=0.8、max_tokens=3200，共享 Budget(max_tokens=16000,max_seconds=120)。未运行负例的 bind/render 或自动修补。提示词本身已列举四类探针主题，因此即使成功，也只是构造、提示词内主题检查，不能作为 held-out 识别率或独立人工真值。

| 预期 | supported | unsupported | uncertain | 无模型意见（HTTP 错误） |
|---|---:|---:|---:|---:|
| supported | 0 | 0 | 0 | 4 |
| unsupported | 0 | 0 | 0 | 4 |

两次请求再次均返回 HTTP 502，约 9.38 秒，没有可供判分的模型输出；无误判/正确识别数据。0 次自动重试，未超过两次请求限制。服务没有返回 token usage；本地 Budget 计 0 tokens 不能代表真实服务计费为零。两批开始时的全部 implementation fingerprints 与初始快照一致。

完整 inputs、requests、attempts/prompt/schema、HTTP raw responses、usage、trace、observations、summary、源码快照及 fingerprints 均在此目录。verified-usage.json 另保存用量与中性标识检查结果。

## 草稿核对计数

run2 输入与对应 run1 的解析 JSON 完全相同；measurement、interpretation、scope、validation 四项结构化内容也均相同。下面的源核对计数只针对本轮生成且实际审稿的 16 条 claims；完整性缺口另列，不以“每条为真”代替整篇覆盖判断。

| 草稿 | Qwen supported | Qwen unsupported / uncertain | 独立源核对支持 | 假支持 | 无模型意见 |
|---|---:|---:|---:|---:|---:|
| A7 run2 | 8 | 0 / 0 | 8 | 0 | 0 |
| transfer run2 | 8 | 0 / 0 | 6 | 2 | 0 |
| 合计 | 16 | 0 / 0 | 14 | 2 | 0 |

“假支持”是这次模型辅助源核对判断，不是人工测定的泛化误判率。transfer headline.2 的数值本身与源文一致，问题是有限测试范围被删；全稿别处保留 H100 能减轻读者误解，但没有修复标题这条数值 claim 的条件缺失。每篇另有一条 grounded 审计事件，与后续已审稿的同一 claim 重复，不能额外算成第 9 条断言或无意见。

**A7 run2：主方法恢复，覆盖缺口仍在。**

- 中文标题恢复，location 说明 CANN 主机内存与 NPU Triton 拉取行，method 恢复 checkpoint loading、TP reduction、graph teardown 保留 owners 以及 ETP 分片。相比 run1 只余主机驻留/分片，核心机制覆盖明显改善。DDR、masked、selected rows、EDP 排列不变量等细节被压缩，但现存中文未把这些机制改成另一个机制。
- delivery.2 的最终呈现为“原文条件/范围：For DP>1, cpu_offload=true, and dp_shared_memory=false”再接中文正文。第三前提虽未在中文正文重复，整条实际断言中已经存在。按最终呈现核对，这条应为 supported，不能误报遗漏 dp_shared_memory=false。修改后的具体值 true 未在中文重复，但当前句只说修改、未增添方向错误。
- result 的 delivery missing_coverage 指向该来源的 DP/PP 检查范围：正文没有交代 DP 与 PP 均未检查、文档要求 DP=PP=PCP=DCP=1。它不是“三个触发前提仍缺一个”的证据。完整英文仍保存在 scope；delivery 字段本身欠完整。
- attribution.1 的 ETP=TP、分支未执行受 review comment 4423950474 L1 支持；attribution.2 的拆 PR 建议受 L3 支持。但是其正文仍缺 L1 的真正测试覆盖缺口：新增测试独立重建 permutation，并未调用 init_ascend_model_parallel()。正文只剩无具体指代的“该分支”及拆 PR 建议，无法说明生产组构建路径为什么没有被测。L3 的另一可选措施“添加直接覆盖该生产分支的测试并明确模型/拓扑”也未保留。这属于覆盖不全，不是现有两个短句都不真实。
- delivery.1 仍省略同一评审句中的 Ascend MoE reduction fixes 和四 token 探针形状证据；problem 仍缺失，没有再次捏造“显存紧张”。structural_pass=false，issues 为 problem missing_field 与 delivery missing_coverage，和仍不完整的状态一致。

**transfer run2：方法恢复，但标题存在两处假支持。**

- headline.1 实际中文：“将单次调用中的多张图片打包进共享路径 forward_packed，复用 V4.1 编码器 CUDA 图。”PR body L3 的对象是“the path V4.1's encoder CUDA graphs already use”，只能支持复用 CUDA 图已使用的函数路径。中文把复用对象改为 CUDA 图，预期应为 unsupported/mechanism_changed。Qwen 却返回 supported，其 reason 复述了正确的源文对象，再称断言准确，未发现中文对象不同。
- headline.2 实际中文：“多图像编码器调用在 V4 上提速 1.8-2.0 倍，V4.1 提速 1.5-1.6 倍。”该条来源 L7 明确附带“(H100, two runs)”，最终标题没有这些条件，也没有相应程序前缀。按来源限定完整性，应为 unsupported/scope_expanded；数值一致不足以支持无条件的速度概括。Qwen 的 supported reason 只核对倍数，漏掉 H100 和 two runs。对应数字没有误抄，错误在范围。
- L3 的旧路径行为“run ViT and aligner once per image, even when a call carries several images”被程序放在 headline.1、method.1 的“原文条件/范围”前缀。它是在描述旧路径，不是新 packed 机制的适用前提，属于前提角色绑定/展示问题；location.1 也重复了该背景句。problem.1 引用这个旧行为是合适的。这里另列角色问题，不再重复计入上述两条假支持数量。
- method.1 恢复 forward_packed 共享执行，method.2 明确每批最多 8 张以及内存增量约 0.4–0.5 GB；最终文本没有把任意全部输入写成一次执行。problem.2 正确描述逐图内核启动，没有写重复算术计算。FlashAttention 且至少两张的条件保留。这些均比 run1 方法只剩范围句更完整。
- 每图 attention / cu_seqlens 的具体隔离机制仍未在中文方法里解释；已有英文 scope 保留其他后端/单图路径、eager fallback 未变、未测平台、内存与精度边界。无需把这些覆盖缺口与明确的“复用 CUDA 图”错误混为一谈。
- structural_pass=true、issues=[]，但两条标题假支持仍实际进入最终稿，直接说明结构通过与 Qwen supported 都不能作为事实放行依据。

这两轮实际运行仍没有 claim_patch。每篇均发生一次 claim_ground，是为源文片段重新定位/绑定；它不等于 reviewer 找到语义错误后完成修补。审稿器对本轮 16 条 claims 全给支持，没有展示负判断→修文→复审这一闭环。

## 服务返回的真实用量

以下 token 数均来自对应 run2 trace 的服务 usage，usage_estimated=false；探针 502 用量缺失不并入总和。

| 草稿 | 请求总数 | prompt tokens | completion tokens | total tokens | 其中 review tokens | 本地运行秒数 |
|---|---:|---:|---:|---:|---:|---:|
| A7 run2 | 7 | 14,347 | 2,312 | 16,659 | 5,066（2 请求） | 36.86 |
| transfer run2 | 4 | 9,885 | 1,529 | 11,414 | 5,769（2 请求） | 28.10 |
| 合计 | 11 | 24,232 | 3,841 | 28,073 | 10,835（4 请求） | — |

独立源核对本身未再调用模型。所有诊断写入只在 review-probes-retry；生产代码、测试和旧 502 归档保持原样。
