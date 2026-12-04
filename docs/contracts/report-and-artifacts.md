# 报告对象与运行产物

首次分析恢复的概览复用仍使用原 `KimiOverviewCheckpoint`：随机运行目录由原日报组稿函数在报告模型调用前晚绑定一次，必须处于原计划输出根的同日报告目录。源哈希、标题、问题、做法和方法引文不匹配就拒绝复用；不以另一份概览或人工文字替代，模型角色、每日计数及 fresh Flash 复核保持。

原 reader 检查点准备工具可接受仅含 `retry_placement_sha256` 的明确位置复核请求。它绑定当前合法同源 placement 的 canonical JSON SHA，仅在新检查点移除匹配位置；正文、正文审核及其余位置不变。新位置仍须原生确认，原缓存与回执留在父档。参数与拒绝条件见[正式部署入口](../../deploy/daily-report/README.md)。

RenderDraft生成StructuredReport与Markdown；ReportReviewLoopOperator更新报告和审查字段。默认栏目为highlights、ascend、upstream、publications、pending。报告重组只投影证据卡，不能把待核实内容升级成确定结论。

SaveRun落盘：

| 文件 | 内容 |
| --- | --- |
| events.jsonl | 目标日筛选后的RawEvent |
| cards.jsonl | 包含审查状态和证据的处理结果卡 |
| report.md | Markdown草稿 |
| report.json | StructuredReport的JSON表达 |
| review_log.jsonl | 卡片各轮记录，按卡顺序汇总 |
| report_review_log.jsonl | 报告各轮审查与修订记录 |
| trace.jsonl | 脱敏调用/节点追踪 |
| manifest.json | 身份、来源摘要、配置、统计、审查与审核状态 |
| initial-terminal-reuse.json（条件生成） | schema=`initial-terminal-reuse/1`；父文件 SHA、复用行 SHA、本次 cards/log/receipts SHA、历史失败及 prior/attempt/cumulative 用量 |
| analysis-checkpoint-parent/（条件生成） | 联合恢复时复制的原父档与 `initial/analysis.json` 原字节；递归父链也保留，不改原目录 |

2026-12-04 核对：后两项只在验证过的 INITIAL/终态联合恢复中生成。manifest.initial_terminal_reuse 记录 proof_file/proof_sha256/reused_cards；复用卡及 review_log 行保留原字节，不重新写成新审核。新 `reused` 回执只表示本轮零新增分析消耗，历史成功/失败用量仍由 proof 累计，旧 escalated 仍未通过。完整约束及重验 API 见[阶段恢复契约](stages.md#已封存终态与首次分析检查点的联合恢复)，实际合成示例见 `InitialTerminalReuse`。

先写destination.pending，成功后rename为destination。pending可能是失败残留，不能消费为完成结果。manifest.status=draft_ready、review_status=needs_review；report_review单独表示auto_passed/escalated。自动放行不等于人工批准，也不触发发布。

首次分析异常在正常报告目录之外保存 `.failed/analysis.json`、`analysis.trace.jsonl` 和失败清单，保留成功卡片与安全错误类型，不生成正常草稿。失败状态不是 draft_ready。保存节点当前实现位于 [operators/report/save.py](../../src/sage_vllm_daily/operators/report/save.py)，落盘前校验 ReportBatch；详见[阶段契约](stages.md)。

report_review_issues是ReviewIssue的JSON列表，report_review_reason是升级原因或None，report_review_log是逐轮记录。来源文件和证据的身份可追溯，不应在文档复制真实运行日志、密钥或认证头。

### ReportEntry

定义：[ReportEntry(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L73)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
card_id: str
title: str
source_url: str
status: str
facts: dict[str, str] = Field(default_factory=dict)
quotes: list[str] = Field(default_factory=list)
unresolved: list[str] = Field(default_factory=list)
ranking_reason: str | None = None
```

### ReportSection

定义：[ReportSection(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L84)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
key: SectionKey
title: str
entries: list[ReportEntry] = Field(default_factory=list)
```

### StructuredReport

定义：[StructuredReport(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/reporting.py#L90)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
day: date
synthetic: bool
collection_complete: bool | None
collection_notes: list[str] = Field(default_factory=list)
notice: str
total_cards: int
relevant_cards: int
sections: list[ReportSection]
```

## 独立十一章日报产物

当前交付使用输入0.2、报告0.4及冻结响应0.3，具体见[日报展示契约](daily-report.md)和[运行清单](../daily-report-assembly.md)，不复用旧报告审查状态表示语义放行。原ReportBatch/StructuredReport契约不变。
