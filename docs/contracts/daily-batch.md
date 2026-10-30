# 日报批次

当前节点仍兼容Python dict，由[强类型阶段契约](stages.md)在生产边界校验业务字段；PreparedInput、AnalyzedBatch、ReviewedBatch、ReportBatch 分别描述四段交接。from_batch/apply_to 显式适配旧字典，运行时对象仍留在进程内。下表记录每步读取/增加的键；原字典大多原地修改。

| 阶段 | 使用/增加字段 | 数据粒度 |
| --- | --- | --- |
| SnapshotSource | snapshot: Snapshot | 一个快照批次 |
| SelectDailyEvents | 增加events: list[RawEvent] | 同一批次，筛日去重后 |
| AnalyzeEvents | 增加cards、trace: GraphTrace、budgets: dict[id,Budget] | 每批包含所有初版卡 |
| ExplodeCards | 建CardBatch和expected_ids，初始化review_log，生成CardMessage/EmptyBatch | 每卡一条，或零卡标记 |
| CollectCards | 收齐后恢复batch.cards与review_log | 一个完整批次 |
| RenderDraft | report_structured、report | 结构报告和Markdown |
| ReportReviewLoopOperator | 更新report及report_structured；增加report_review、report_review_issues、report_review_reason、report_review_log | 审查后的报告批次 |
| SaveRun | 读取上述业务字段，落盘8个文件 | 返回None |

snapshot/events/cards是Pydantic对象，不是原始JSON dict；trace和Budget含进程内状态。不要对整个batch直接json.dumps或声称它能持久化恢复。外部数据先校验为Snapshot，落盘时对具体模型使用model_dump(mode="json")或model_dump_json()。

run_pipeline在构图前检查采集完整性、来源provenance、max_events正数、fixture使用模式和模型配置；这些不是SnapshotSource内部行为。筛日是北京时间半开区间，occurred_at为事件时间、observed_at为抓取时间。

### RawEvent

定义：[RawEvent(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L167)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
schema_version: Literal["1.0"] = "1.0"
event_id: str = Field(min_length=1)
repository: Repository
pr_number: int = Field(gt=0)
title: str = Field(min_length=1)
url: HttpUrl
event_type: Literal["opened", "updated", "merged", "closed"]
occurred_at: AwareDatetime
observed_at: AwareDatetime
status: Literal["open", "merged", "closed"]
body: str = Field(min_length=1)
provenance: Literal["github", "synthetic"]
```

### Snapshot

定义：[Snapshot(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L192)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
schema_version: Literal["1.0"] = "1.0"
collection_complete: bool
collection_notes: list[str] = Field(default_factory=list)
events: list[RawEvent]
```
