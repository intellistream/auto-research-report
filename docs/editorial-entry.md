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
| `result.json` | 来源目录、源事实盘点、表格及观测值、合法实验、选中单元格、文案字段、覆盖要求、全部 issue 和补丁记录；每次调用保存 Prompt、schema、来源短 ID 映射、输入和响应 |
| `raw-responses.json` | 已完成的模型响应，包括后来因 schema 被拒的响应；网络请求未完成时没有响应可保存 |
| `usage.json`、`trace.json` | 实际预算消耗、调用与失败轨迹 |
| `draft.md` | 有文案时生成，始终标为待语义评阅，不是报告发布件 |
| `failure.json` | 顶层执行异常及已完成尝试 |

## 约束在什么地方生效

1. `catalog_from_items` 保留物理行、来源类型、原文、locator、标题上下文和组 ID。模型使用请求内的 `s1…` 短 ID，程序反解到稳定来源 ID；不存在的引用不能通过。
2. 先独立盘点配置、限制、性能协议和正确性检查，保留作者/评审身份以及实验分组。盘点未识别不等于原文未报告。已识别协议由源文完整补齐；UT/E2E 不得充当性能负载。选择测量组不再删除其他小节中的正确性限制。
3. Markdown 和受支持的 HTML 表统一编译为 `TableDocument`、`TableObservation`，保存表头路径、行维度、单元格坐标、版本及原文。数值分别表示单值、区间、序列、前后对照、倍率和空值；不对序列自动求平均或猜配对。所有来源的原始表格均不进入模型写作输入，只有作者表可作为作者测量。
4. 非表格实验仍按组抽取。明确同单位前后行和部分内存释放量由程序读取；Qwen 只绑定上下文，其他提议逐项验证。指标名称、数值、单位、范围必须绑定来源；变化量不能伪造前后值。没有定义的 KV cache 数值不判为容量、占用或代价。
5. 对非表格实验仍按对照指标数量选取；表格选首个可用性能表，展示首末非汇总负载行的所有指标，全部其他单元格仍保留在结果中。选取不等于质量排名，也不意味着已覆盖全部实验。实验、配置、有限检查和保守解释由程序呈现；当前部分字段保留英文源文，是待编辑稿。
6. Qwen 分两次写开头和交付/归因边界。模型不能重写固定的测量、scope、validation、interpretation。来源地址在 `source_origins` 共享，逐片段元数据只保留类型和引用键。配置等式支持明确的等价链，拒绝已识别的否定、冲突和析取；这不是通用自然语言蕴含判断。
7. `ScopedPatch` 只有一个目标字段，且不能修改上述固定字段。程序填写旧文档摘要与 issue ID，模型只提议替换值。验收要求版本相符、目标相符、文本确实变化、所选结构 issue 消失且没有新结构 issue；其他字段保持原样。失败不删除 issue、不重复无限修订。

核心定义在 `contracts/editorial.py`、`contracts/editorial_facts.py`、`contracts/tables.py`；执行路径在 `agents/editorial.py`，编译、事实盘点、组装、校验、补丁和 CLI 在 `editorial/`。本入口的三份 Prompt 在 `agents/prompts/editorial_{extract,write,patch}.md`。它们与历史实验 Prompt 包分别维护，不能把改 Prompt 等同于默认 Agent 已改用此流程。

## 给算子维护者的接入边界

| 环节 | 需要交付/接收什么 |
| --- | --- |
| SearchEvents / SearchAgent | 交接原始 `EvidenceItem`、来源身份、截断状态及标题/表头上下文；不得只交分析散文。此入口不自行联网，不改变历史截止语义，也不会用重试搜索掩盖材料缺口 |
| AnalyzeEvents | 可以交已有卡片附件；实验写作不把 `analysis` 当事实源，不用已有描述填空缺 |
| Research / Review | 可以单独调用 `EditorialAgent.write` 做开发评测；结构 issue 与语义 issue 分开。补丁只能自动消除可重新计算的结构 issue，机制方向和归因仍需评阅 |
| 报告组稿 | 接收实验与文案字段时保留绑定关系；需要另做事实和整篇质量验收，不能直接用 CLI 退出码放行 |

## 当前不能保证什么

支持范围有意保守：多模型多指标的规则 Markdown 表及受支持的 HTML rowspan/colspan 可编译；未知布局、畸形行、截断、无法绑定来源、冲突单位或不可解析值留下明确 issue，不能推断缺失数据。行内图片/复杂 HTML 不伪装成普通数值，PDF/OCR 尚未接入。散文数值带括号限定时拒绝，避免裁掉限定后误放行。未绑定祖先条件、未覆盖疑似测量行仍分别留下 `inherited_context_unbound`、`uncovered_measurements`。

覆盖检查不是句子蕴含判断。闭集配置关系与指标名称绑定能拦截部分具体错误，不能排除所有否定翻转、资源方向颠倒、跨机制归因或解释段额外造数；`accepted_forms` 也不是机器翻译正确性的证明。表格语法保真不等于指标含义、实验可靠性和因果关系已确认。所有条目仍需语义评阅。

当前还没有测量跨日报成功率、真实编辑耗时或修改坏内容的比例；本轮开发集和迁移例不能代替独立保留集与整篇日报验收。

新表格字段使用 `column_paths`（每列的表头路径）以避免与安全脱敏中的 HTTP `headers` 冲突。所有表的解析诊断保留在 `result.tables.issues`；未作为测量证据的评审/评论表诊断不阻断作者测量的结构检查，作者表错误仍会阻断。两者都不等于语义可发布。完整实测与边界见[本轮报告](agent-loop-facts-tables-20261102.md)。
