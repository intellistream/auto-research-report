# 报告对象与运行产物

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

十一章交付新增可选问题总结：第三至第十一章使用 `chapters[i].chapter_summary`，前两章使用顶层 `overview_chapter_summary` / `flow_chapter_summary`。同句写入报告 JSON 与 Word/Markdown 的章首“问题总结：”段落；新生成缺项为 `partial_draft`，旧报告缺失仍可读。该字段不写入旧 `StructuredReport`，也不替换已有首章归纳或章首导语，详见[契约](daily-report.md#每章一句问题总结)。
