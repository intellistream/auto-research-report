# 有证据约束的单条写作入口

`write-entry` 是可单独运行的编辑路径，消费现有 `EvidenceItem`，输出实验记录、待审中文条目和全部调用记录。它不改变默认 `run`、ReviewAgent 的放行规则或报告组稿。结构检查通过也始终是 `needs_semantic_review`；不得据此自动发布。

## 调用与交接

```powershell
sage-daily write-entry --input card.json --output new-editorial-run --backend a100
```

输入为一张带 `evidence_items` 的 v1 `EvidenceCard`，或下列 `EditorialPacket`。若源产物是 `cards.jsonl`，先取出目标卡完整 JSON 对象，不要把整个 JSONL 文件传给此命令。空附件不回退到 `event.body`，避免把拼接分析当原始材料。

```json
{
  "case_id": "example-7",
  "title": "Original PR title",
  "evidence_items": [{
    "item_id": "body-7",
    "source_type": "pr_body",
    "locator": "https://example.invalid/pull/7",
    "text": "GPU Z9, TP3, FP8:\nLatency: 8 ms → 10 ms",
    "retrieved_at": "2026-11-02T00:00:00Z",
    "retrieved_round": 0
  }]
}
```

要求新输出目录，不覆盖旧实验。退出码 `0` 仅指结构约束通过；`2` 表示输入、执行或结构约束失败。输入或后端配置无效时不创建输出目录；执行开始后（包括模型客户端缺凭据）保留失败材料。默认总预算 36,000 token / 150 秒，最多 4 个候选实验组、3 个字段补丁，每个字段至多修一次；模型 JSON 重试为 0。可以用 `--max-tokens`、`--max-seconds`、`--max-groups`、`--max-patches` 调整。

输出包括：

| 文件 | 用途 |
| --- | --- |
| `input.json` | 标准化后的原始附件包 |
| `run.json` | 输入文件 SHA-256、模型参数、预算、编辑源码与 Prompt 指纹 |
| `result.json` | 来源目录、合法实验、代表实验、文案字段、覆盖要求、全部 issue 和补丁记录；每次调用保存 Prompt、schema、来源短 ID 映射、输入和响应 |
| `raw-responses.json` | 已完成的模型响应，包括后来因 schema 被拒的响应；网络请求未完成时没有响应可保存 |
| `usage.json`、`trace.json` | 实际预算消耗、调用与失败轨迹 |
| `draft.md` | 有文案时生成，始终标为待语义评阅，不是报告发布件 |
| `failure.json` | 顶层执行异常及已完成尝试 |

## 约束在什么地方生效

1. `catalog_from_items` 保留物理行、来源类型、原文、locator、标题上下文和组 ID。模型使用请求内的 `s1…` 短 ID，程序反解到稳定来源 ID；不存在的引用不能通过。
2. 实验按组抽取。明确的同单位 `名称: 前值 单位 → 后值 单位` 行由程序读取；部分明确的内存释放量按变化量读取。此时 Qwen 只绑定条件。其他受支持格式由模型提议，再逐项验证。围栏代码及截断材料不进入实验候选和写作材料。
3. `ExperimentRecord` 要求硬件、模型、并行、精度、负载和协议显式存在或为 `null`，不猜未知条件。指标分别用 `comparison`、`reported_delta`、`absolute`、`ratio`；变化量不能伪造前后值。引用必须是原文子串，条件和数值不得跨实验组。数值、单位、每卡/整机范围在自己的行和对应列内检查。
4. 程序选择对照指标最多的实验（平局取先出现者），确定性生成实验段及其覆盖要求。其他候选实验组不提供给写作调用，避免把 A5 条件套进 A3；这只是简单选取策略，不等于选到了最有价值或最可靠的实验。
5. Qwen 分三次写开头、边界、正确性与解释。开头和正确性只接收作者材料；评审材料只能进入边界任务。模型不得自拟“通过”结论。默认开关、配置范围和部分评审关键词由程序生成必要覆盖项，受支持中文译法由程序提供。
6. `ScopedPatch` 只有一个目标字段。程序填写旧文档摘要与 issue ID，模型只提议替换值。验收要求版本相符、目标相符、文本确实变化、所选结构 issue 消失且没有新结构 issue；其他字段由程序保持原样。失败不删除 issue、不重复无限修订。

核心定义在 `contracts/editorial.py`，执行路径在 `agents/editorial.py`，来源、校验、补丁、呈现和 CLI 在 `editorial/`。本入口的三份 Prompt 在 `agents/prompts/editorial_{extract,write,patch}.md`。它们与历史实验 Prompt 包分别维护，不能把改 Prompt 等同于默认 Agent 已改用此流程。

## 给算子维护者的接入边界

| 环节 | 需要交付/接收什么 |
| --- | --- |
| SearchEvents / SearchAgent | 交接原始 `EvidenceItem`、来源身份、截断状态及标题/表头上下文；不得只交分析散文。此入口不自行联网，不改变历史截止语义，也不会用重试搜索掩盖材料缺口 |
| AnalyzeEvents | 可以交已有卡片附件；实验写作不把 `analysis` 当事实源，不用已有描述填空缺 |
| Research / Review | 可以单独调用 `EditorialAgent.write` 做开发评测；结构 issue 与语义 issue 分开。补丁只能自动消除可重新计算的结构 issue，机制方向和归因仍需评阅 |
| 报告组稿 | 接收实验与文案字段时保留绑定关系；需要另做事实和整篇质量验收，不能直接用 CLI 退出码放行 |

## 当前不能保证什么

支持范围有意保守：简单前后值行和简单三列表格可校验，复杂多模型/多指标表、范围、重复测量及混合单位不自动转换。散文指标要求引用完整物理行，数值部分带括号限定时拒绝，避免裁掉限定后误放行。嵌套父标题条件尚未绑定时标记 `inherited_context_unbound`；同组确定性指标未覆盖其他疑似测量行时标记 `uncovered_measurements`。这些是待处理缺口，不是解析能力已完成。真实迁移样本见[本轮实测](agent-loop-editorial-contracts-20261102.md)。

覆盖检查是必要词语、数值和引用检查，不是句子蕴含判断。它不能排除否定翻转、资源方向颠倒、把性能测量协议错接到精度检查、指标名称语义错误或解释段额外造数；`accepted_forms` 也不是机器翻译正确性的证明。数字的强校验作用于 `ExperimentRecord` 和确定性实验段，不能泛化为所有自然语言均已验真。

当前还没有测量跨日报成功率、真实编辑耗时或修改坏内容的比例；本轮开发集和迁移例不能代替独立保留集与整篇日报验收。
