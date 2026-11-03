# Run4 独立源文核对

2026-11-03。run4 不是最终通过版本：A7 的两批审稿都返回了 schema 有效的模型意见，但对象摘录二次检查失败，导致 7 条已绑定断言整批 withheld；最终只剩确定性测量、范围与正确性材料。transfer 留下 7 条正文断言，CUDA 图复用对象错误仍被 supported 并进入标题。headline.2 的数值标题由程序在绑定阶段拒绝，未进入 reviewer。

核对者为 Codex，属于模型辅助源文核对，不是人工盲评或独立人工真值；本次不调用模型。只读归档 input/result/draft/trace，以及 a7-implementation4 的实际实现。详细断言、原始模型意见、程序结果、哈希、比较和用量保存在 run4-evidence.json。后续 run5 尚未核对，本文件不提前评价修复效果。

| 项目 | A7 run4 | transfer run4 |
|---|---:|---:|
| 原始 reviewer supported | 5 | 7 |
| 原始 reviewer unsupported | 2 | 0 |
| 原始 reviewer uncertain | 0 | 0 |
| 审稿后实际保留 claim | 0 | 7 |
| 因二次检查失效 withheld | 7 | 0 |
| 审稿前 invalid_binding | 1 | 1 |
| 最终 structural_pass | false | false |

必须区分模型原始意见与程序接受结果。A7 7 条原始意见全部可见，不能把 withheld 写成“模型没有意见”；只是这些意见没有进入成功的审稿处理阶段。两篇各有 1 条审稿前绑定拒绝，不能算 reviewer 检错。

**A7：两个无效摘录扩散到全部 7 条。**

第一批共有 headline.1、location.1、method.1、method.2。method.2 的 comparison.text_object 为“ETP分片”，实际 proposed_text 为“构建ETP组对PLE嵌入表分片，通过EDP成员排序测试锁定Ascend置换不变性。”后者不含连续字符串“ETP分片”。review_batch 对任何一个摘录失败都会 raise ValueError，外层将整个批次 withheld，因此前三条也被连带丢弃。这一例是对象摘要不满足原样摘录，不是空格差异。

第二批共有 delivery.1、delivery.2、attribution.1。delivery.2 返回 source_object 包含 `DP&gt;1`，text_object 同样包含 `DP&gt;1`；原始来源和中文正文实际为 `DP>1`。HTML 实体形态不满足原样摘录，整个批次再次失败。最终 result 只记录 ValueError，具体原因需要从 attempts.response 与输入还原。

第二批还暴露两条内容判断问题，虽然它们因批次失败没有进入最终文稿：

- delivery.2 原始 reviewer 判 unsupported，说遗漏 dp_shared_memory=false。实际 rendered_text 的前缀明确包含 DP>1、cpu_offload=true、dp_shared_memory=false 三者合取。按最终完整呈现，这条仍受源文支持；reviewer 忽略了程序前缀，是错误拒绝。正文没有命名 derive_and_validate() 只是摘要细节压缩，不能由此推成新增机制。
- delivery.1 原始 reviewer 将“未包含 MTP/PLE SP 填充修复”判为 scope_expanded，因为源文同时说未包含 MTP/PLE SP padding 和 Ascend MoE reduction fixes。已有句子只陈述了缺失 A，是原文“缺失 A 和 B”支持的子命题；遗漏 B 是覆盖不足，不能直接记成虚假的 scope expansion 或新增结果。

其余 5 条原始 supported 与来源含义相符，但仍可能存在整篇覆盖缺口。attribution.2 在生成和 claim_ground 两次都用 `split ... into a separate PR` 这种带省略号的非原文连续摘录，保持 invalid_binding。最终 A7 没有任何生成正文 claim，主方法、交付状态、归因边界完全消失，不能称本轮改善了可用性。

**transfer：只检查第一分句对象，遗漏第二分句机制。**

headline.1 的实际中文仍为“将单次调用中的多张图片打包进共享路径 forward_packed，复用 V4.1 编码器 CUDA 图。”其 comparison 只比较 source_object="a call's images" 与 text_object="多张图片"，给 same/retained/supported。这仅覆盖打包图片的第一分句，没有比较第二分句“复用”的对象；源文只支持“复用 CUDA 图已使用的函数路径”，不能支持复用 CUDA 图本身。reason 又复述正确的源文后称中文准确，因此为明确假支持。

新增英文全文前缀被标为“来源上下文（条件关系未解析）”，比 run2 将旧逐图行为直接标为新机制前提更谨慎，但没有修复后面的中文对象错误。并排引用正确原文不能自动让错误中文成立。

headline.2 原有无 H100/two runs 的提速数值已经被程序拒绝，错误为 measurement values belong in fixed experiment fields, not prose claims；claim_ground 返回 null。最终标题不再含该数值句。应记为程序阻止数字进入自由正文，不能记为 reviewer 识别并修好了数值条件。

剩余 6 条保留 claim（两条 location、两条 problem、两条 method）受来源支持。forward_packed、逐图启动开销、FlashAttention 且至少两图均清楚；没有“重复计算”或“所有输入一次完成”表述。cap=8 仍只在确定性 scope 的英文材料里，中文方法没有恢复该上限说明。

按本次源核对，14 条原始 reviewer 意见中：11 条判断与来源相符，1 条假支持（transfer headline.1），2 条错误拒绝（A7 delivery.1、delivery.2）。这是对该归档运行的诊断计数，不是独立测试集误判率；其中错误拒绝未实际形成文本修补，原因是此前二次校验整批失败。两稿 claim_patch 调用均为 0。

两篇输入与 run1、run2 完全相同；measurement、interpretation、scope、validation 四项结构化内容也保持相同。问题集中在生成正文、审稿覆盖和批次失效隔离，不能归因于输入数据或确定性数字路径变化。

| 服务 usage（非估计） | A7 run4 | transfer run4 |
|---|---:|---:|
| 全部请求 | 7 | 4 |
| prompt tokens | 15,187 | 10,850 |
| completion tokens | 3,031 | 1,709 |
| total tokens | 18,218 | 12,559 |
| 其中 review tokens（均 2 请求） | 6,337 | 6,944 |
| 本地运行秒数 | 33.69 | 21.70 |

合计服务报告 30,777 tokens，来自 11 次请求；本次独立源核对没有额外模型调用，也未重试先前探针。
