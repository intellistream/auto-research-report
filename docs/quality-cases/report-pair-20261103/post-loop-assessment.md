# 环路后对照评估（冻结）

六张有效卡的整个 `analysis` 对象及证据内容均与初稿完全相同。**本次未观察到文本质量改善，也没有正确内容被改坏或删除。** 原有5项错误、4项缺关键前提、1项未证实推测和10项关键遗漏全部保留。

这是按环路前冻结基线进行的Codex辅助独立评阅，不是人工盲评或全面金标；没有修改pre-loop文件，没有网络/模型调用。人工编辑分钟数未测。

## 可观察结果

| 项目 | 结果 | 解释 |
| --- | ---: | --- |
| 有效paired卡 | 6 | 总输入8卡，另2卡在初始阶段整卡失败，仍保留端到端分母 |
| analysis发生变化 | 0/6 | 不是仅四字段相同，整个analysis都相同 |
| 正确内容改错 | 0/57 | 57条全部原样保留 |
| 正确内容删除 | 0/57 | 与改错单列 |
| 修复原有错误 | 0/5 | 原有错误仍在 |
| 补齐缺关键前提 | 0/4 | 未补齐 |
| 消除未证实推测 | 0/1 | 未消除 |
| 补入关键遗漏 | 0/10 | 未补入 |
| 可读性改善 / 必改工作减少 | 0/6、0/6 | 文本相同，已识别工作仍需完成 |

0%的改坏率不能证明环路擅长安全改稿：本次没有任何实际改写曝光。同样不能用4张auto_passed、2张escalated来代替语义改进；4张auto_passed中，19472、63174、20276仍各保留一项冻结的实质错误。

六张卡环路额外记录 83,440 token；各卡环路seconds之和为 127.910 秒。这是机器记录的逐卡时长之和，不是人工编辑时间，也不当作用户实际等待时间。

## 每张卡仍需的实质编辑

| 卡片 | 四字段/证据 | 仍有错误/缺前提/推测/遗漏 | 可读性与必改工作 |
| --- | --- | --- | --- |
| 2026-10-28-vllm-64109 | 均未变化 | 1 / 0 / 1 / 3 | 可读性不变，必改工作未减少 |
| 2026-10-28-vllm-ascend-19472 | 均未变化 | 1 / 0 / 0 / 1 | 可读性不变，必改工作未减少 |
| 2026-11-01-vllm-60618 | 均未变化 | 1 / 2 / 0 / 2 | 可读性不变，必改工作未减少 |
| 2026-11-01-vllm-63174 | 均未变化 | 1 / 1 / 0 / 1 | 可读性不变，必改工作未减少 |
| 2026-11-01-vllm-ascend-20276 | 均未变化 | 1 / 1 / 0 / 1 | 可读性不变，必改工作未减少 |
| 2026-11-01-vllm-ascend-20327 | 均未变化 | 0 / 0 / 0 / 2 | 可读性不变，必改工作未减少 |

### 2026-10-28-vllm-64109

- 撤回把24 GiB的噪声/无运行时收益结论套到0.9利用率数据上的解释。
- 补上GPU测量对应较早tail实现、后续修改未GPU重跑的版本限定，以及GB300和探针负载。
- 明确MRV2自己的DFlash/DSpark滑窗draft层范围；把grouping/page padding瓶颈猜测与来源事实区分。

正确基线命题全部原样保留：`2026-10-28-vllm-64109.problem.01`, `2026-10-28-vllm-64109.problem.02`, `2026-10-28-vllm-64109.problem.03`, `2026-10-28-vllm-64109.problem.04`, `2026-10-28-vllm-64109.mechanism.01`, `2026-10-28-vllm-64109.mechanism.02`, `2026-10-28-vllm-64109.mechanism.03`, `2026-10-28-vllm-64109.mechanism.04`, `2026-10-28-vllm-64109.performance_summary.01`, `2026-10-28-vllm-64109.performance_summary.02`, `2026-10-28-vllm-64109.performance_summary.03`, `2026-10-28-vllm-64109.performance_summary.04`, `2026-10-28-vllm-64109.performance_summary.06`, `2026-10-28-vllm-64109.performance_summary.07`, `2026-10-28-vllm-64109.performance_summary.08`, `2026-10-28-vllm-64109.limitations.01`, `2026-10-28-vllm-64109.limitations.03`。
未修复命题：`2026-10-28-vllm-64109.performance_summary.05`, `2026-10-28-vllm-64109.limitations.02`。

### 2026-10-28-vllm-ascend-19472

- 纠正“仅单测、未直接验证端到端”的判断：原文报告Ascend A2 + Mooncake PR head的TTFT A/B和SSD smoke，只是具体证据位于外部PR。

正确基线命题全部原样保留：`2026-10-28-vllm-ascend-19472.problem.01`, `2026-10-28-vllm-ascend-19472.mechanism.01`, `2026-10-28-vllm-ascend-19472.mechanism.02`, `2026-10-28-vllm-ascend-19472.limitations.01`, `2026-10-28-vllm-ascend-19472.limitations.02`, `2026-10-28-vllm-ascend-19472.limitations.03`。
未修复命题：`2026-10-28-vllm-ascend-19472.limitations.04`。

### 2026-11-01-vllm-60618

- 纠正logits预算无条件挤占KV的说法：默认512MiB未额外损失KV，扩大预算才产生文中所述代价。
- 给128GiB/127调用对补足16K rows及512MiB预算条件；给端到端数字补prefix-cache-off，给微基准补形状。
- 交代尺寸和dispatch阈值，避免短上下文也能获得同样收益的印象。

正确基线命题全部原样保留：`2026-11-01-vllm-60618.problem.01`, `2026-11-01-vllm-60618.mechanism.01`, `2026-11-01-vllm-60618.mechanism.02`, `2026-11-01-vllm-60618.mechanism.03`, `2026-11-01-vllm-60618.mechanism.04`, `2026-11-01-vllm-60618.performance_summary.01`, `2026-11-01-vllm-60618.performance_summary.02`, `2026-11-01-vllm-60618.performance_summary.03`, `2026-11-01-vllm-60618.performance_summary.04`, `2026-11-01-vllm-60618.limitations.01`, `2026-11-01-vllm-60618.limitations.02`, `2026-11-01-vllm-60618.limitations.03`, `2026-11-01-vllm-60618.limitations.04`, `2026-11-01-vllm-60618.limitations.05`。
未修复命题：`2026-11-01-vllm-60618.problem.02`, `2026-11-01-vllm-60618.problem.03`, `2026-11-01-vllm-60618.problem.04`。

### 2026-11-01-vllm-63174

- 区分旧代码与旧streamer版本：旧streamer重用buffer、clone必要；支持owned参数的新路径才可免clone。
- 澄清weight_utils的参数能力检测与adapter的load-format白名单不是同一种逐tensor检测。

正确基线命题全部原样保留：`2026-11-01-vllm-63174.problem.02`, `2026-11-01-vllm-63174.problem.03`, `2026-11-01-vllm-63174.mechanism.01`, `2026-11-01-vllm-63174.limitations.01`, `2026-11-01-vllm-63174.limitations.02`, `2026-11-01-vllm-63174.limitations.03`。
未修复命题：`2026-11-01-vllm-63174.problem.01`, `2026-11-01-vllm-63174.mechanism.02`。

### 2026-11-01-vllm-ascend-20276

- 纠正“只验证PCP>1”的范围：原文列出baseline、cross-DP、PCP重建和SP+DP+EP四类手测。
- 补embedding_across_dp=True/ETP=TP×DP及表装不下少量TP shards的功能前提。

正确基线命题全部原样保留：`2026-11-01-vllm-ascend-20276.problem.01`, `2026-11-01-vllm-ascend-20276.problem.02`, `2026-11-01-vllm-ascend-20276.mechanism.01`, `2026-11-01-vllm-ascend-20276.mechanism.02`, `2026-11-01-vllm-ascend-20276.mechanism.03`, `2026-11-01-vllm-ascend-20276.limitations.01`, `2026-11-01-vllm-ascend-20276.limitations.02`。
未修复命题：`2026-11-01-vllm-ascend-20276.problem.03`, `2026-11-01-vllm-ascend-20276.limitations.03`。

### 2026-11-01-vllm-ascend-20327

- 明确本地结果来自runtime stand-ins，不能读成native CPU/NPU正确性结果。
- 简要保留排空旧copy stream、eligibility生命周期冻结及PP guard优先等同步安全边界。

正确基线命题全部原样保留：`2026-11-01-vllm-ascend-20327.problem.01`, `2026-11-01-vllm-ascend-20327.mechanism.01`, `2026-11-01-vllm-ascend-20327.mechanism.02`, `2026-11-01-vllm-ascend-20327.mechanism.03`, `2026-11-01-vllm-ascend-20327.limitations.01`, `2026-11-01-vllm-ascend-20327.limitations.02`, `2026-11-01-vllm-ascend-20327.limitations.03`。

## 两条初始失败

63819、19304没有有效初稿进入环路，after仍为初始失败；这没有被环路恢复。它们保留在8卡端到端分母，不进入6卡paired或57条正确命题分母。不能将其计作网络失败或成功过滤坏文案。

## 冻结与复核

- 环路前JSON SHA-256：`b99aea5447c1a54b5915639b75643206a0cb85956e1297a8ea3e828f6eb64132`。
- 环路前MD SHA-256：`08b1027891f9abd763d9de7e31d2bc74287d7cbacae40992fcabc6b9ddcfefb8`。
- 每卡before/after结果文件及规范化analysis/four-fields的SHA-256、逐ID结果和原文依据保存在 [post-loop-assessment.json](post-loop-assessment.json)。
- 四份评估文件的最终哈希见 [assessment-sha256.json](assessment-sha256.json)。

判断只针对已冻结的有限关键命题。合理压缩、同义概括不作错误，未要求补齐原文所有细节。本轮没有继续调规则或重跑模型。
