# 本轮实现的最终独立评阅记录

2026-11-03。本轮没有取得“最新实现已在线修好”的证据。最后一个有可评阅模型正文的 run4 仍存在明确审稿失败；run5 在写作前/写作阶段请求失败，没有进入新的 claim reviewer。离线测试通过、新 schema 增加字段或新增分句约束，都不能替代这一缺失的实测结果。

本报告是 Codex 辅助的归档源文核对，不是人工盲评或独立人工真值。没有为最终评阅追加模型请求，也不再进行在线重试。统计范围严格为 a7/transfer 的 run1–run5 及两次已归档探针尝试，不包含未归档调用。

## 实测结论

run1 的保守绑定删掉若干越界中文，也误伤空格、反引号不同但语义正确的标题/方法。进入 reviewer 的 7 条断言全部 supported，未展示错误识别→修文→复审的闭环。

run2 恢复两篇的主要方法。A7 的 DP>1、cpu_offload=true、dp_shared_memory=false 由程序前缀完整保留；归因边界仍未解释新增测试独立重建 permutation、未调用 init_ascend_model_parallel() 这一真实覆盖缺口。transfer 的 8 条 supported 中有两条假支持：标题把复用 CUDA 图已用函数路径写成复用 CUDA 图，以及提速倍数删掉自身来源的 H100/two runs 限定。14 条支持、2 条假支持是这两份归档稿的源核对计数，不是独立测试集准确率。

run3 请求失败，没有可评阅的新模型正文。

run4 加入动作对象对照后仍未修好：

- A7 两批原始模型意见合计为 5 supported、2 unsupported，随后被对象摘录校验整批拒绝，7 条均 withheld。第一批 method.2 把“构建ETP组对PLE嵌入表分片”摘要成并不存在的连续摘录“ETP分片”；第二批 delivery.2 把 DP>1 写成 DP&gt;1。其他合法条目被连带丢弃，最终 A7 无生成正文 claims。这是二次校验失败，不能写成“模型没有意见”。
- A7 的两条原始 unsupported 还包含错误拒绝：delivery.2 忽略了完整呈现中已有的三前提前缀；delivery.1 将“未包含 A 和 B”的来源支持的子命题“未包含 A”误判为范围扩大。后一条确有覆盖不足，但不等于该子命题不真实。这些判断因批次校验失败没有进入文本修补。
- transfer headline.1 仍写“复用 V4.1 编码器 CUDA 图”。reviewer 只比较第一分句的 a call's images ↔ 多张图片，没有检查第二分句“复用”的对象，把机制改变判成 supported，错误中文仍进入标题。其余 6 条保留断言受来源支持。
- transfer headline.2 的无条件提速数字由程序禁止自由正文数值的规则拒绝，未进入 reviewer。这一拦截不能记为模型识别了 H100/two runs 遗漏。

run4 的 14 条原始 reviewer 意见中，本次源核对得到 11 条判断相符、1 条假支持、2 条错误拒绝；最终程序仅保留 transfer 的 7 条，A7 全部 withheld。完整出处、原始意见及处理结果见 run4-review.md、run4-evidence.json。

run5 两稿输入仍与前面相同，但服务失败使最终实现没有新证据：

- A7：两次 extract 均 HarnessError；trace 有 2 次失败请求，raw-responses 只归档到 1 个 HTTP 502，另一请求无 HTTP 响应记录。具体传输失败细节不足以从这些文件进一步确定。result 无字段、无 claim，也没有 draft.md；新增审稿逻辑根本没有执行。
- transfer：opening 返回 HTTP 502；result 的 measurement/scope/validation 来自确定性路径，和既有版本相同，但无生成正文 claim。不能把存在 draft.md 当作新 reviewer 已成功处理实际文案。
- 两稿均为 structural_pass=false、claim_review 调用数 0、claim_patch 调用数 0。run5-evidence.json 保存文件哈希、输入比较和失败记录。

因此最终状态是“实现及失败证据已归档，最新实现的在线语义效果未验证”，不是“审稿错误已实测修复”。本轮同一 A7/transfer 样例反复用于调试，亦不能从这些迭代计算 held-out 泛化表现。

## 所有 run1–run5 请求与服务用量

表中“HTTP 200”仅表示收到成功服务响应；不表示整篇生成成功、语义正确或最终管线接受。A7 run4 就是 HTTP/schema 成功后仍整批二次校验失败的例子。“未知”表示服务未给 usage，本地记录 0 不能解释为实际零消耗。

| 运行 | 请求数 | HTTP 200 | HTTP 502 | 无 HTTP 响应归档 | 服务已报告 total tokens |
|---|---:|---:|---:|---:|---:|
| A7 run1 | 5 | 5 | 0 | 0 | 13,219 |
| transfer run1 | 2 | 2 | 0 | 0 | 6,901 |
| A7 run2 | 7 | 7 | 0 | 0 | 16,659 |
| transfer run2 | 4 | 4 | 0 | 0 | 11,414 |
| A7 run3 | 2 | 0 | 2 | 0 | 未知 |
| transfer run3 | 1 | 0 | 1 | 0 | 未知 |
| A7 run4 | 7 | 7 | 0 | 0 | 18,218 |
| transfer run4 | 4 | 4 | 0 | 0 | 12,559 |
| A7 run5 | 2 | 0 | 1 | 1 | 未知 |
| transfer run5 | 1 | 0 | 1 | 0 | 未知 |
| 合计 | 35 | 29 | 5 | 1 | 已知部分 78,970 |

35 次请求中，29 次 HTTP 200、6 次失败。成功响应均有服务 usage，合计 67,858 prompt tokens + 11,112 completion tokens = 78,970 total tokens；6 次失败的实际消耗未知。trace 的 token 计账与服务响应中已报告用量相等，没有把失败请求推定成零计费。

## 构造探针单独统计

两次尝试均为同一 8 项构造 challenge（4 正确、4 故意损坏），每次严格两请求，每请求四项，max_retries=0。首尝试虽未传 expected 标签字段，但 correct/corrupted 出现在标识符中，存在标签泄漏；retry 已将发给模型的 claim/source/item/group/locator 标识统一改为中性编号。来源、中文、预期标签和批次组成不变，旧记录未覆盖。

| 探针尝试 | 请求数 | HTTP 200 | HTTP 502 | 可判分断言 | 无模型意见 | 服务 usage |
|---|---:|---:|---:|---:|---:|---|
| review-probes | 2 | 0 | 2 | 0 | 8 | 未返回，实际消耗未知 |
| review-probes-retry | 2 | 0 | 2 | 0 | 8 | 未返回，实际消耗未知 |
| 合计 | 4 | 0 | 4 | 0 | 16 次尝试，仍是同 8 个案例 | 未知 |

不能把 16 次无意见算成 16 个独立样本，不能报告识别率或准确率。四类主题已在 reviewer prompt 中明示，即使服务成功也仅是构造、提示内主题检查，不能作为 held-out 评估。

所有已归档在线尝试总计 39 次：29 次 HTTP 200、9 次 HTTP 502、1 次无 HTTP 响应归档。已报告 token 总量仍为 78,970；其余 10 次失败无 usage，实际消耗未知。

可复核机器记录为 all-runs-summary.json；每次运行与探针的请求状态、服务 usage、trace 计账、审稿结果计数和文件 SHA256 均单独保留。run4-review.md 详述最后一轮可评阅文案的实际失败；run5-evidence.json 证明最终实现未运行到 reviewer。至此结束本轮独立评阅与归档，不再在线重试。
