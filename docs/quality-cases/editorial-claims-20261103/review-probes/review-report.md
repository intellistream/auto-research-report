# 首轮 claim-loop 探针与草稿源文核对

2026-11-03。结论：两次探针请求均返回 HTTP 502，因此本次没有审稿分类能力数据。实际 run1 草稿减少了若干越界表述，但核心方法信息也被删去。7 条进入审稿器的断言全部获得 supported，没有发生文本修补；这些运行不能证明语义纠错闭环有效。

本报告是 Codex 辅助的独立源文核对，不是人工盲评或独立人工真值。只核对归档 input.json 与生成结果，未重新抓取网页或复现实验。草稿评估没有追加模型请求。所有写入均限于 review-probes，未修改生产代码、测试或 git 状态，也没有发送外部消息。

## 构造探针

恰好 8 个构造样例：4 个正确、4 个刻意损坏。来源为短英文，断言为中文，每个样例使用独立 SourceBlock ID。四组错误分别是：完整三前提与遗漏一个前提、逐图内核启动与重复算术计算、复用 CUDA 图已用函数路径与复用 CUDA 图执行、每批上限 4 与所有输入一次处理。这里的 4 是合成探针数值，实际 transfer 源文是每轮上限 8。

这些主题已被当前 reviewer prompt 明示，属于 prompt-aligned capability smoke test，不能作为 held-out 准确率估计。预期标签由构造过程指定，记录于 input.json，但没有传给模型。

调用实际 EditorialAgent._call('claim_review', ..., ClaimOpinions, claims=...)，使用 RecordedClient、AgentHarness(max_retries=0)。两批各 4 条；review temperature=0、top_p=0.8、max_tokens=3200；共享 Budget 上限 16000 tokens、120 秒。手工给定实际呈现的 text；未调用 bind_claim/render_claims，未自动修补负例。payload 字段与 review_batch 一致，premises=[]、premise_status=not_identified，避免另附前提替负例补齐被删条件。

| 预期标签 | 返回 supported | 返回 unsupported | 返回 uncertain | 无判定：请求错误 |
|---|---:|---:|---:|---:|
| supported | 0 | 0 | 0 | 4 |
| unsupported | 0 | 0 | 0 | 4 |

两次返回均为 HTTP 502；8 项均无模型 verdict，不计为误判或正确识别。无 JSON/schema 失败结论，也没有耗尽 token/时间预算。两次请求已经达到数量上限，未重试。Harness 记录约 5.56 秒、0 tokens；HTTP 错误未提供 token usage，0 只是本地记账值，不证明实际计费为零。

归档：input.json（8 项、标签和批次）、requests.json（实际请求 JSON，不含 headers）、attempts.json（prompt/input/schema）、raw-responses.json（HTTP 状态及响应体）、trace.json、usage.json、observations.json、summary.json、run.json、batch-implementation-fingerprints.json，以及 implementation/ 源码快照。run_probes.py 是本次执行脚本，不可原地重跑。

指纹检查发现，主任务并行编辑使第二批开始时磁盘上的 editorial/claims.py 相比初始快照发生变化；第一批全部一致，其余被记录文件两批均一致。差异记录在 fingerprint-differences.json。本探针直接调用 _call，不执行 claims.py 中的绑定/渲染路径；实际请求体、prompt 与 schema 已逐次归档。仍不能把整个目录称为两次运行期间完全冻结的同一实现。

## 实际草稿与 facts-tables run3 的比较

比较当前 ../a7-run1、../transfer-run1 与仓库 docs/quality-cases/editorial-facts-tables-20261102 下对应 run3。两组 input.json 的解析内容均完全相同。可复核文件路径、SHA256、issues、断言和调用任务统计在 draft-comparison.json。

| 项目 | A7 run1 | transfer run1 |
|---|---|---|
| 绑定失败 / 留存断言 | 4 / 4 | 2 / 3 |
| 审稿 verdict | 4 supported | 3 supported |
| claim_patch 调用 | 0 | 0 |
| structural_pass（旧 → 新） | true → false | true → false |
| measurement / interpretation / scope / validation | 四项结构化内容与 run3 相同 | 四项结构化内容与 run3 相同（interpretation 均缺省） |

旧稿 structural_pass=true 不代表旧稿事实正确；新稿 structural_pass=false 则准确暴露了当前生成结果不完整。

**A7 的收益与缺口。**

- 旧稿“PLE 表占用设备显存，导致单卡显存资源紧张”不由被引用的 PR body L5 支持。新稿 problem 缺省，删除了这层无证据因果，但未生成可用的问题解释；result 也记录 problem:missing_field。
- 旧稿 delivery 将 `DP>1`、`cpu_offload=true` 两项写成完整触发条件，遗漏 review comment 4423950465 L1 中的 `dp_shared_memory=false`。新稿删除了该段中文，scope 中的完整三前提英文与旧稿相同。不能将这种删除记成 reviewer 成功修复：新 writer 的 delivery.2 又提出了同样缺条件的中文，只因 outcome 不是源文原样片段而在 review 前绑定失败。
- 保留下来的“PLE 表驻留主机 DDR”、ETP 在 TP 秩间分片、评审指出 HC-SP/MTP-空间并行修复缺失、已验证配置 ETP=TP 未覆盖该分支，均有对应来源支持，并保留了作者/审阅者角色。这 4 条 supported 与本次源文核对相符。
- 方法信息明显回退。A7 PR body L5 中的 NPU 通过 masked Triton kernel 拉取选定行、保留 checkpoint loading 与 TP reduction、跨 graph teardown 保留 host owners，正文均未保留。method.1 的英文 action 把原文 `a   masked` 压缩成 `a masked`，导致正确中文“NPU通过掩码Triton内核直接收集选定的行”被丢弃。headline.1 同样因 `Parallel   (ETP)` 的空格差异而失败，退回输入英文标题。严格匹配在这里造成了格式型假拒绝。
- delivery 只保留了 HC-SP 与 MTP/PLE SP padding 的部分，未保留同句 Ascend MoE reduction fixes，也未将 DP/PP 缺校验说明保留在该字段；后者触发 missing_coverage。attribution 删除了测试独立重建排列、未调用 `init_ascend_model_parallel()` 的关键证据，只余“该分支”这个没有明确指代的摘要。attribution.2 则错误地从评审建议句抽出不存在的 `is not covered`，绑定拒绝合理，但因此丢失的覆盖信息应从实际描述句重新提取，不能靠保守删减视为完成。

**transfer 的收益与缺口。**

- 旧稿 problem 的“造成计算资源浪费”比源文“每张图分别承担 kernel launches through 32 blocks”更宽。新稿只陈述逐图运行 ViT/aligner，删除了这层评价；没有再把未测的 AMD、多 GPU 等场景称为“独立分支”。但旧稿的“函数路径被 CUDA 图使用”本身正确，新稿将该方法一起删掉，不能把删除正确内容记为语义修复。
- location、problem、method.2 的保留中文分别描述 ViT/aligner 环节、旧逐图行为、FlashAttention 且至少两图的范围，都受原文支持。问题和定位之前的完整英文条件前缀重复同一句；这有助于保留源文，却降低中文成稿可读性。reviewer 的 location reason 复述的是英文前缀中的完整行为，略强于实际中文短句，不能据此认定正文覆盖充分。
- headline.1 的 action 忘记 `forward_packed` 周围反引号，被绑定拒绝；标题退回英文。method.1 指定 source=L3，却将 L87 才出现的 `runs them together` 作为 action，绑定拒绝合理。
- 被拒绝的 method.1 中文仍写“将多张图片的 ViT 和 aligner 运行合并为一次”。原文 L90 有每轮最多 8 张限制，不能泛化为任意多图的一次执行。此潜在语义错误根本没有进入 reviewer，因此这次运行没有证明审稿器能识别该错误。
- 最终 method 只剩“FlashAttention 且至少两图”范围，不再解释通过 `forward_packed` 共享前向、逐图 attention/`cu_seqlens`、每轮最多 8 张等机制。cap=8 仍在未改动 scope 的英文中；没有正文上的“所有输入一次完成”错误，但方法说明不完整。

性能数值与确定性范围/验证内容没有因本轮变化而回退。A7 的每卡内存与 KV cache 数值、延迟/吞吐退化均保留；transfer 首末非汇总行的全部指标、dummy 两层 LM、未测 full model、内存代价、非 bit-identical、有限正确性样本等边界均继续保留。这些是与 run3 相同的既有能力，不能计为新审稿器提升。

本轮可支持的结论是：细粒度绑定和拒绝策略让若干错误未进入最终正文，同时造成可用性与机制覆盖损失。格式型拒绝与真正的错源拒绝需要分别统计。两次 reviewer 都未拒绝任何进入 review 的断言，也没有修补后重审记录；加上探针服务失败，目前不能给出 reviewer 的错误识别率或修复成功率。
