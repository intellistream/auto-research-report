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

`GitHubSource.performance_profile`（默认 `off`）在**深度抓取之前**按候选自身的搜索元数据做一次判定，取值 `performance` 时启用。判定只读 `title`、`body`、`labels` 与时间戳这些发现阶段已有的字段，不额外请求；启用后每个被跳过的候选零请求、零 `max_records` 占用。判定结果为 `relevant` / `uncertain` / `irrelevant`，只有 `irrelevant` 会被跳过，`uncertain` 默认保留——漏掉一次真实优化比多抓一个无关 PR 代价高。规则与词表见 [retrieval/relevance.py](../../src/sage_vllm_daily/retrieval/relevance.py)：标题里作者声明的 scope（`docs:`、`[CI]`、`[Test]`、`[Docker]`、`chore:` 等）是决定性的；label 只用于把候选**升级**为性能相关，从不用于判定无关，因为本仓库把 `documentation` 当兜底标签贴在 kernel 改动上。

被跳过的候选在 `discoveries` 里记为 `resolution="skipped_by_profile"`，与 `fetch_failed` 区分：前者是决策，后者是故障，二者都允许没有对应 `records` 条目。同时 `coverage_limitations` 会追加一条带计数的说明。因此启用该 profile 时，`status="complete"` 只表示**声明的（已筛选）范围**完成，不能读成"该仓库当天没有其他更新"，也不能读成"被跳过的 PR 都不重要"——逐条理由在 `discoveries.jsonl` 与 `[retrieval/relevance.py]` 的规则里可查。回放从同一份归档重算同一判定，因此 `reserved` 记录数、`requests`/`pages` 统计与原始运行一致；`off` 时归档与旧版本完全相同。

`GitHubSource.archive_pull_files`（默认 `false`）会在每个 PR 上额外请求一次 `/files`，并归档该响应。归档结果是一条 `Material(kind="code_diff")`：内容为文件清单摘要与 `base_sha`/`head_sha`，`object_id` 以 head 提交为版本键，因此同一 PR 换 head 会得到新材料而不是覆盖旧材料；它不产生生命周期事件，自身也没有创建时间，因此只有归档内存在同一 head 的 commit 时才能被判定为某日证据。开启后每个 PR 多一次请求，`pages`/`requests` 统计与回放校验随之变化；不开启时归档与旧版本完全一致。
