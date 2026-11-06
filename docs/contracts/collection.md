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

GitHub 1.1 离线回放支持三种完整根计划：合并窗口（每仓库一条 `merged`）、历史仓库优先与限定符优先的四条生命周期查询；均从请求重建，并校验窗口、拆分树、预算及归档 URL。顺序无法单独证明采集器版本或归档真实性，但区间端点的形状（半开或闭）必须与来源的 `discovery_mode` 一致。

### GitHub 每日发现：只看窗口内合并的 PR

`GitHubSource.discovery_mode` 默认 `merged_window`：每个配置仓库只发一条 `repo:<repo> is:pr is:merged merged:>=START merged:<END`，窗口取自 `RetrievalRequest.window`（默认 `Asia/Shanghai`），两端先换算为 UTC 再写入查询。不再发 created / closed / updated，因此也不存在跨查询去重。

- **半开区间**：`QueryTrace.end_exclusive` 记录右端点，此时 `end_inclusive` 必须为 `null`，二者只能有一个。拆分时子区间是 `[start, middle)` 与 `[middle, end)`，不留缝、不重叠。旧归档的 `end_inclusive` 记录保持原义，迁移时把这类来源标为 `discovery_mode="legacy"`；新的采集被拒绝使用 legacy 计划（replay 仍接受）。
- **搜索只是发现，合并时间才是准绳**：候选取回 PR 详情后，用 `merged_at` 校验 `window.start <= merged_at < window.end_exclusive`。详情缺失或时间不可解析记 `invalid_merged_at` 失败并保留原始响应；时间合法但越界则整条排除，不产生 record/event/discovery，越界条数写入 `coverage_limitations`。归一化与回放独立重算同一规则，离线夹具与回放都绕不过它。
- **代价是一次详情请求**：`performance_profile` 在合并时间校验之后生效，省下的是每个被跳过 PR 的 5 个列表端点，而不是详情本身。相关性规则不变，只是作用域收窄到已确认合并的候选。
- **`complete` 的含义随之收窄**：它只表示"声明窗口内合并的 PR 已采集完成"，不表示仓库当天没有别的活动——未合并 PR 的评论、评审、提交不在范围内。这条限制固定写入 `coverage_limitations`。

`GitHubSource.archive_pull_files`（默认 `false`）会请求并归档每个 PR 的 `/files` 响应。`run --collect` 和独立的 `collect --archive-pull-files` 同时启用 `versioned_patch_evidence`，将 GitHub 返回的 patch/hunk 与文件路径、状态、增删统计、观察到的 base/head 写入 `Material(kind="code_diff")`。配置文件启用版本化 patch 时必须同时开启这两个字段。`patch_scope=github_files_api_fragments_may_be_truncated` 表示 API 片段，缺少 patch 时记为 `binary_or_unavailable`，空字符串记为 `empty_patch`。旧请求无 `versioned_patch_evidence` 时继续重建原来的文件摘要和材料 ID。

`object_id` 以 head 提交为版本键，换 head 后生成新材料。diff 本身没有创建时间，也不产生生命周期事件。版本化模式保留窗口前的归档 commit。只有同一 PR 归档中能找到日期不晚于截止点的 head commit 时，才使用对应 patch；窗口内的 commit 另生成 `code_revision` 事件。该日期是提交者时间，不能证明该提交何时推到 PR，也不能排除详情和 `/files` 请求之间的更新。每个 PR 至少多一次请求，分页计入预算。旧归档继续可用，只声明观察版本及实际交付的材料。

`GitHubSource.performance_profile`（默认 `off`）在**深度抓取之前**按候选自身的搜索元数据做一次判定，取值 `performance` 时启用。判定只读 `title`、`body`、`labels` 与时间戳这些发现阶段已有的字段，不额外请求；启用后每个被跳过的候选零请求、零 `max_records` 占用。规则版本见 `retrieval/relevance.py` 的 `RULE_VERSION`（当前 `relevance/3`），会被写进 `coverage_limitations`。

三类判定与语义：

- `relevant`：**标题**点名了一个推理性能机制的改动，或作者直接声明性能意图（`[Perf]` 类型标签、"optimize"/"speedup" 等）。这是"修改"，不是"提及"。
- `uncertain`：有信号但不足以称为性能改动——机制只出现在正文、模型接入类标题、Scope 与收益声明冲突。默认保留。
- `irrelevant`：标题声明了非运行时段范围（`[Doc]`/`[CI]`/`[Test]`/`[Docker]`/`chore:` 等），或改动限于外围子系统（`[Frontend]`/`[Tool Parser]`/`tracing:`/audio 等）且全文没有任何性能措辞。**只有这一类会被跳过。**

三条实现约束，都是这一版与前两版的差别：

1. **labels 按真实 API 形状读取。** Search API 返回 `[{"name": "performance"}]`，规范化 fixture 是 `["performance"]`，两种都解析；只认字符串会让线上运行的 labels 全部失效。label 只作为弱信号：vLLM 的 `performance` 标签由 `.github/mergify.yml` 按**改动路径**自动加（`benchmarks/`、`.buildkite/performance-benchmarks/`），删掉一个 benchmark 也会带上它。
2. **正文先清模板再判断。** 两社区模板都带大段固定文本：HTML 注释提示、`<details>` 里的 checklist、未勾选的 `- [ ]` 条目，`vllm-ascend` 还固定含一条 `**Performance impact**`。未清理时任何原样提交模板的 ascend PR 都会被判成有性能声明。围栏代码块（复现命令、粘贴日志）只参与"是否阻止跳过"的判断，不产生收益声明。
3. **泛化词不做决定。** `regression`、`router`、`expert`、`memory`、`cache`、`compile`、`dispatch`、`pipeline`、`stream`、`benchmark` 等只记为 `weak`，不足以把候选判成 `relevant`。

被跳过的候选在 `discoveries` 里记为 `resolution="skipped_by_profile"`，并由新增的可选字段 `reasons` 记录判定依据（例如 `["scope:docs"]`、`["peripheral:tool parser"]`），因此**从归档本身即可复原每条跳过决定**，不必重跑规则；`coverage_limitations` 同时记录计数与 `RULE_VERSION`。`skipped_by_profile` 与 `fetch_failed` 区分：前者是决策，后者是故障，二者都允许没有对应 `records` 条目。因此启用该 profile 时，`status="complete"` 只表示**声明的（已筛选）范围**完成，不能读成"该仓库当天没有其他更新"，也不能读成"被跳过的 PR 都不重要"。回放从同一份归档重算同一判定，因此 `reserved` 记录数、`requests`/`pages` 统计与原始运行一致；`off` 时归档与旧版本的行为完全相同（`reasons` 为空数组）。

误判边界（已实测，见 `tests/fixtures/github/gold-20261105.json`）：判定的唯一依据是标题、清理后的正文与 labels，**看不到 diff**。因此"只在 diff 里体现优化、标题与正文毫无性能语义"的 PR 里，只有那些标题自称 `[Doc]`/`[CI]`/`[Test]` 的才会被跳过；其余按 `uncertain` 保留。

