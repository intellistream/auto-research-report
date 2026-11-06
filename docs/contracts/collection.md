# 采集请求、采集包与检查点

CollectionCheckpoint 当前定义在 [contracts/research.py](../../src/sage_vllm_daily/contracts/research.py)；旧 `workflow.contracts` 保留兼容导出。下方固定提交链接保留原字段核对依据。

当前collect入口为run_collection：SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt。RequireComplete类存在，但该入口不调用它。采集包保存snapshot-v1.json作为日报run --input的兼容输入；当前仍需分别启动采集和日报命令。

| 模型 | 作用 |
| --- | --- |
| RetrievalRequest | 时间窗、来源配置、采集预算与HTTP重试策略 |
| CollectionBundle | 原始计划、记录、事件、材料、发现/查询/响应账本、失败范围和统计 |
| CollectionCheckpoint | collection对象、实际保存目录及manifest的SHA-256 |

窗口使用[start,end_exclusive)，有时区；事件发生、材料修订和采集时间分别保留。complete表示声明采集计划没有已检测到的缺口，不证明历史绝对全量；partial/failed也会保存审计包。CLI根据业务状态决定退出码，路径存在不等于采集完整。

保存目录包含collection.json、request.json、records/events/materials/discoveries/queries/failures.jsonl、snapshot-v1.json、manifest.json及采集器产生的raw响应账本和blob。CollectionReceipt只校验manifest；完整离线回放另用replay-collection。

examples/workflow/CollectionBundle.example.json是status=failed的合成空包。CollectionCheckpoint.example中的路径与哈希是占位值，不能不落盘就传给Receipt声称可用。本手册示例先实际保存，再取得真实manifest哈希；RequireComplete示例的手工complete对象只演示门控，不代表真实采集成功。

### RetrievalRequest

定义：[RetrievalRequest(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/contracts.py#L91)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
schema_version: Literal["1.0"] = "1.0"
window: Window
sources: list[Annotated[GitHubSource | ArxivSource, Field(discriminator="source_type")]] = (
        Field(default_factory=lambda: [GitHubSource()], min_length=1)
    )
budget: Budget = Field(default_factory=Budget)
retry: RetryPolicy = Field(default_factory=RetryPolicy)
```

### CollectionBundle

定义：[CollectionBundle(Contract)](../../src/sage_vllm_daily/retrieval/contracts.py)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
schema_version: Literal["1.0", "1.1"] = "1.0"
run_id: Text
request: RetrievalRequest
started_at: AwareDatetime
finished_at: AwareDatetime
status: Literal["complete", "partial", "failed"] = "failed"
records: list[SourceRecord] = Field(default_factory=list)
events: list[SourceEvent] = Field(default_factory=list)
materials: list[Material] = Field(default_factory=list)
discoveries: list[Discovery] = Field(default_factory=list)
queries: list[SourceQueryTrace] = Field(default_factory=list)
source_outcomes: list[SourceOutcome] = Field(default_factory=list)
raw_responses: list[RawResponse] = Field(default_factory=list)
failures: list[Failure] = Field(default_factory=list)
coverage_limitations: list[str] = Field(default_factory=list)
statistics: dict[str, int] = Field(default_factory=dict)
authentication_mode: Literal["anonymous", "token", "not_applicable"] = "not_applicable"
collector_version: Literal["1.0"] = "1.0"
```
1.1 对每个请求来源要求一份 SourceOutcome，记录状态、计划/完成范围、记录数及请求/页/字节使用量；全部 complete 才是 complete，全部 failed 为 failed，其余为 partial。1.0 仍可读取，旧 GitHub 查询会补来源判别字段。失败范围、覆盖限制与 raw 响应索引保留在包中。完整 Schema 和 1.0、1.1 合成示例见 `examples/workflow/`；回放从归档重新构建，不以保存的 outcome 代替校验。arXiv 查询的 `response_ids` 必须与回放实际消费的成功响应按顺序完全一致；无 attempt 的终止型失败关闭该来源，其后只能保留无响应的 `pending` 查询。

### CollectionCheckpoint

定义：[CollectionCheckpoint(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/workflow/contracts.py#L253)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
collection: CollectionBundle
artifact_directory: Text
manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
```

完整来源/事件/材料及预算约束见[src/sage_vllm_daily/retrieval/contracts.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/contracts.py)；已有[采集协议说明](../operator-contracts.md)可查阅细节。

GitHub 1.1 离线回放支持历史仓库优先和当前限定符优先两种完整根计划；均从请求重建，并校验窗口、拆分树、预算及归档 URL。顺序无法单独证明采集器版本或归档真实性。

`GitHubSource.archive_pull_files`（默认 `false`）会请求并归档每个 PR 的 `/files` 响应。`run --collect` 和独立的 `collect --archive-pull-files` 同时启用 `versioned_patch_evidence`，将 GitHub 返回的 patch/hunk 与文件路径、状态、增删统计、观察到的 base/head 写入 `Material(kind="code_diff")`。配置文件启用版本化 patch 时必须同时开启这两个字段。`patch_scope=github_files_api_fragments_may_be_truncated` 表示 API 片段，缺少 patch 时记为 `binary_or_unavailable`，空字符串记为 `empty_patch`。旧请求无 `versioned_patch_evidence` 时继续重建原来的文件摘要和材料 ID。

`object_id` 以 head 提交为版本键，换 head 后生成新材料。diff 本身没有创建时间，也不产生生命周期事件。版本化模式保留窗口前的归档 commit。只有同一 PR 归档中能找到日期不晚于截止点的 head commit 时，才使用对应 patch；窗口内的 commit 另生成 `code_revision` 事件。该日期是提交者时间，不能证明该提交何时推到 PR，也不能排除详情和 `/files` 请求之间的更新。每个 PR 至少多一次请求，分页计入预算。旧归档继续可用，只声明观察版本及实际交付的材料。
