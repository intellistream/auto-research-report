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

### 失败的公告来源恢复

原 `scheduler.py run-once --date D --retry` 从已有采集/归档目录恢复，仅适用于已登记在 `state.json` 的 `days` 中的日期：没有完整采集包、但存在唯一同日 partial 谱系时，改走原 `run --resume-collection PARENT`，不再运行 planning、editorial 或 shortlist。下游仍使用原分析、reader、导出和覆盖检查。若日期既未登记又完全没有磁盘目录，裸 `--retry` 按既有契约人工触发首发，`automatic_attempts=0`；调用方须先核对登记状态，不能把首发当成已有档案恢复。

未登记日期若磁盘 `days/D` 已存在（包括空目录或悬空链接），调度器只读拒绝：`status=unregistered_disk_artifacts`、`action=refused`、`reason=day_path_exists_without_state_record`，另有 `day`、绝对 `day_dir`、`source_qa=pending`；CLI 退出 1，stdout 为 JSON。自动窗口用 `skipped_days` 列出拒绝日期并继续扫描后续到期日，不把这些信息补入台账。调用方须先核对返回 `day` 和 `status/action`，不能把所有退出 1 当成可重试故障；禁止自动加 `--retry`、挪走旧目录或伪造登记绕过保护。保留原目录和台账，只读核对来源，交操作员按可信历史证据处置。

单用户锁模型下，本防护确定性覆盖既有未登记孤儿目录、坏父目录、元数据 I/O 异常、预提交失败撤销及脱离台账的内部作业重放，并在提交前、提交后启动前和 worker 认领前复核全新日目录洁净性。它不承诺对忽略 `state.lock` / `generator.lock`、在内核系统调用微秒间隙替换目录的同 UID 对手提供内核级隔离。线上运行约束为单个 `07:05` `dailyreport` 调度器，关闭远端 daemon。

旧 `failed-announcement-source-recovery/1` 合同保持：1.1 归档，GitHub merged/selected-v1 来源完整，announcement arXiv 的所有类别列表均在接收语义页之前失败，且没有成功 arXiv 记录或事件。HTTP 200 的完整原文不等于已接受的语义页。其他来源组合、多条不相接的 partial 谱系，以及不满足下述窄元数据合同的部分成功来源仍明确拒绝。

恢复先核父 manifest 的全部 SHA、typed graph 和原 GitHub 独立回放，原 request、selected_records、screening_receipts、GitHub 对象及 raw 身份保持相同。当前严格日期/类别 parser 接受的原 HTTP 200 列表通过原 ArxivCache 复用，保留 captured_at，新观察标记 cache/reused_at；只请求缺失的同日、同类别页或固定 v1 元数据。正常零结果不追加检索或回退 first_submission。

`archived-announcement-metadata-reparse/1` 是另一条仅离线重解析的窄合同：原始 sealed partial 包（不是已有 recovery 子包）中，GitHub merged/selected-v1 已完整，公告来源已部分成功；全部剩余失败必须恰为原 metadata query 的 `invalid_arxiv_abs_metadata`，并绑定已保存的完整 HTTP 200 固定 v1 响应。原类别列表、主题匹配、查询身份、日期及发现集合均由原 announcement 状态机重放，不能换日期、加入候选或改原筛选。旧失败事件按其原 query/response 保留在父档，修复后的 parser 不必继续重现旧显示比较错误。

该模式只允许原失败的 metadata query 从未接受变为 complete，以及对应 discovery 从 fetch_failed 变为 supported；全部 GitHub 和已成功 arXiv 的 record/event/material、成功 query、raw 身份、原捕获时间及 raw/index 字节保持原样。`collection-recovery.json` 明示新模式、精确 query/response/hash、旧失败与 parser 来源哈希；parser 哈希是历史实现出处，不替代当前独立原文回放。新 HTTP、发现与重筛请求均为 0，不创建缓存观察或冒认新的捕获时间。此前响应已计入采集预算，因此 requests、pages_reserved、raw_bytes、query_splits 不变；只按原 record budget 新增准入数，例如 83 个原记录加两项变为 85，预算不足立即拒绝。

输出是新归档，旧归档和 plan 不修改。`recovery-parent/` 原字节保留父 manifest、失败及 raw；子 manifest 包含嵌套父 manifest 的 SHA，并用 `source_recovery` 和 `collection-recovery.json` 绑定父 manifest SHA、原统计及新增真实用量。完整子档须通过原 replay；若仍 partial，则保留失败并阻止后续生成。

两种模式共用底层 `collect --resume-collection PARENT --output NEW_ROOT`，不能同时覆盖原日期、来源或预算。该入口不运行模型；正常任务仍使用同一个 `scheduler.py run-once --date D --retry`，只对已登记日期按已核验的父档形状分派。底层归档恢复能力不等于调度器允许重跑未登记的磁盘日期；无新增控制器或恢复命令。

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

GitHub 1.1 离线回放支持两种完整根计划：合并窗口（每仓库一条 `merged`）与限定符优先的四条生命周期查询；均从请求重建，并校验窗口、拆分树、预算及归档 URL。顺序无法单独证明采集器版本或归档真实性，但区间端点的形状（半开或闭）必须与来源的 `discovery_scope` 一致。

### GitHub 发现范围：`discovery_scope`

`GitHubSource.discovery_scope` 是**唯一**的发现范围开关，取代先前分支里的 `discovery_mode`：

| 取值 | 查询 | 区间端点 | 用途 |
| --- | --- | --- | --- |
| `activity`（默认） | `created` / `merged` / `closed` / `updated` 四条 | `end_inclusive`，闭区间 | 普通 `collect`、历史归档兼容 |
| `merged` | 每仓库一条 `merged` | `end_exclusive`，半开 | 生产日报 `run --collect --daily-report` |

默认保持 `activity`，因为普通 `collect` 的既有归档与回放必须原样可读。合并窗口是**显式选择**，由生产日报路径注入，而不是全局默认值。

合并窗口的持久化 `snapshot-v1.json` 只导出每个 PR 的合并事件，用于日报清单核对；`SearchEvents` 对同一采集包构造完整活动视图，将该 PR 的当日评论、Review 与评审评论保留到 **一 PR 一 Subject / Card**。`PreparedInput.events` 与 `PullRequestSubject.activity_events` 必须精确匹配；此模式下 `--max-events` 按 PR Subject 数量限制，而不是同一 PR 的活动数。日内 cutoff 未到合并时，不得因较早评论提前加入该 PR。

### 合并窗口的查询必须是一个范围限定符

`merged` 范围下，每个配置仓库只发一条：

```text
repo:<repo> is:pr merged:START..END_MINUS_ONE_SECOND
```

窗口取自 `RetrievalRequest.window`（默认 `Asia/Shanghai`），两端先换算为 UTC。三条实测约束（2026-11-06，真实 Search API）决定了这个形状：

1. **一个查询里出现两个 `merged:` 限定符时，日期约束会被整体丢弃，而不是取交集。** 2026-11-03（Asia/Shanghai）的 vLLM 窗口，`merged:>=S merged:<E` 返回 24,729 条——约等于该仓库全部已合并历史；`merged:S..(E-1s)` 返回 117 条。vllm-ascend 同样：8,613 对 54。所以范围只能写成一个限定符。
2. **`..` 范围两端都是闭的。** `merged:X..X` 恰好命中在 X 合并的那个 PR，`merged:X..X` 换成 X 之后一秒返回 0。
3. **单个 `merged:<B`（24,415）与 `merged:>=A`（314）各自有效，但不能并存**，原因同上。

因此业务半开区间 `[start, end)` 映射为闭区间 `start..(end - 1s)`。窗口是秒粒度的，减一秒正好把闭端点变成半开：`end - 1s` 合并的 PR 入选，`end` 合并的 PR 不入选，中间没有漏掉的秒。实现见 `retrieval/search_query.py`，采集器与回放共用同一个 `build_query()`；回放把归档 URL 与 `build_query()` 的输出做**字符串相等**比较，而不是另写一个解析器，这样协议只有一处定义。

- **半开区间**：`QueryTrace.end_exclusive` 记录右端点，此时 `end_inclusive` 必须为 `null`，二者只能有一个。拆分时子区间是 `[start, middle)` 与 `[middle, end)`，两半各自再映射为闭区间，不留缝、不重叠。`activity` 范围继续用 `end_inclusive` 与原 `middle + 1s` 拆分，旧归档保持原义。
- **搜索只是发现，合并时间才是准绳**：候选取回 PR 详情后，用详情里的 `merged_at` 校验 `window.start <= merged_at < window.end_exclusive`。`activity` 范围的搜索元数据只用于排序，不参与准入判定。

### 候选消失必须是可审计的

`merged` 范围下，一个候选只有四种结局，其中三种会在归档里留下条目：

| 情况 | 结局 |
| --- | --- |
| 详情 `merged_at` 在窗口内 | record → 预留 → 五点扇出 |
| 详情 `merged_at` 合法但越界 | 正常排除；条数写入 `coverage_limitations` |
| 详情 `number` 与候选不符 | `detail_identity_mismatch` 失败 |
| 详情缺 `number` 字段 | `detail_identity_missing` 失败 |
| `merged_at` 缺失／不可解析／无时区 | `invalid_merged_at` 失败 |
| 详情根本没取到 | `detail_missing` 失败（预算截断时由一条区间失败覆盖） |

失败条目带 `scope`（`github:pull:<repo>:<number>`）与 `response_id`，因此从归档本身即可定位是哪一次响应判定了哪条候选，不需要重跑采集。回放会用同一份字节重算这套判定，并与归档里的失败集合逐条比对；任何一方多出或少一条都会让回放失败。

`candidate_policy`（`all` / `performance-v1` / `selected-v1`）是**唯一**的候选筛选器，`performance_profile` 与 `retrieval/relevance.py` 已从本分支移除——那是 PR #31 的独立议题。合并窗口与 `performance-v1` 互斥，由契约校验直接拒绝：完整合并清单不能被按分数取 Top‑N 的筛选器削掉，两者叠加就会二次误筛。

- **`complete` 的含义随之收窄**：它只表示"声明窗口内合并的 PR 已采集完成"，不表示仓库当天没有别的活动——未合并 PR 的评论、评审、提交不在范围内。这条限制固定写入 `coverage_limitations`。

### 候选台账 `candidate-ledger.json`

`discoveries.jsonl` 只记录走到扇出的候选，`coverage_limitations` 只记数字。两者都无法回答"搜索页提到过的那 N 个 PR 各自怎么了"。归档因此多一个文件：

```text
<archive>/candidate-ledger.json      # 每个唯一 (repository, number) 一行，含证据与结局
<archive>/manifest.json              # files 中列出并哈希该文件；另有 candidate_ledger 摘要
```

**它是派生视图，不是新的事实来源。** `build(bundle, root)` 只读归档里的搜索响应、详情响应、`failures`、`discoveries` 与 `request.sources[].screening_receipts`，不读临时目录、不联网、不调用模型。因此 `save_collection` 会先写它、再算 manifest 哈希；`replay_collection` 会重新推导并与归档逐字段比对。**manifest 只能证明字节没变，证明不了台账与证据一致**，所以两者都要。

两轴一态：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `index_date` | `in` / `out` / `unknown` | 搜索页自己说的合并日期，只是观察 |
| `detail_date` | `in` / `out` / `unmerged` / `invalid` / `absent` | 详情 `merged_at`，唯一的准入依据 |
| `date_state` | `confirmed_in` / `confirmed_out` / `index_only_in` / `index_only_out` / `unresolved` | 派生 |

`index_only_in` = "索引说在窗口内，但详情从未取过"。它**不是**已确认的合并，报告不得据此声称已合入。`index_only_out` 同理：它是**未经验证**的排除，绝不并入 `confirmed_out`。

`disposition` 是唯一当前业务状态，由这两轴加 `screening` / `policy` / `failure` / `budget_stopped` 派生，并在 `CandidateEntry` 的 validator 里重算比对——手改一行让它显得更有利，会先被模型拒绝，再被回放拒绝。

| disposition | 含义 |
| --- | --- |
| `confirmed_out` | 详情证明合并在窗口外 |
| `index_out_unverified` | 索引说窗口外，未取详情 |
| `failed` | 有失败记录（身份不符、时间非法、详情缺失） |
| `screened_out` | 相关性判定为无关，或被 `candidate_policy` 排除 |
| `budget_stopped` | 预算在读完该候选前停止 |
| `retained` | 判定相关/不确定，等待分析 |
| `not_screened` | 日期已确认，没有筛选结论 |
| `date_unconfirmed` | 日期问题未解决，且没有其它结论 |

三条轴各自对所有候选做一次划分（`date_states` / `dispositions` / `screening` 三个计数，写盘前校验总和等于候选数），因此"全部唯一候选 = 范围外 + 日期未解决 + 日期已确认"可以直接从归档算出来。

**报告只排除两种状态**：`confirmed_out` 与 `index_out_unverified`。其余状态（含 `failed`、`budget_stopped`、`screened_out`）都进报告清单，作为 pending / excluded 行出现——否则一次详情失败会从报告里消失。`audit_inventory` 永远返回全部候选，`merged_pr_inventory` 只返回报告行，两者读同一个台账。

`discovery_complete` 与 `complete_merge_discovery` 是两个问题：前者说"搜索发现本身完整"（每条 `merged` 查询都 `complete`，且没有读不出的响应），后者仍是 #34 的定义（`source_outcomes` 判定的合并集合完整）。台账不改后者。

旧归档没有这个文件：`replay_collection` 仅在 manifest 列出它时才校验（源码里 `LEDGER_FILE in manifest["files"]`），因此 1.0/1.1 历史归档原样可读；`activity` 范围的请求得到空台账加一条说明，不猜合并日期。

### 筛选回执 `ScreeningReceipt`：verdict 与 outcome 正交

`ScreeningReceipt` 是唯一的相关性回执（与 PR #58 共用，不另建一套）。S4 只做**增量可选字段**，旧 1.1 归档原样通过校验。

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `verdict` | `relevant` / `irrelevant` / `uncertain` | 筛选说了什么 |
| `outcome` | `judged` / `failed` / `budget_stopped` / `legacy_unknown`（默认） | 筛选是否真的跑完并校验通过 |
| `citations[]` | `{segment_id, quote, start, end, sha256}` | 判断依据；坐标与哈希由 `resolve_citation` 从原文算出，模型只给 id 和逐字引用 |
| `object` / `action` / `gap` | 文本 | 改动对象、动作、以及缺什么材料 |
| `material_state` | 与 `screen_input.prepare()` 同域 | 模型实际看到的材料完整度 |
| `input_rule_version` / `attempt` | 文本 / 整数 | 输入构造规则版本、第几次判断 |

**唯一合法的自动排除是 `verdict == "irrelevant" and outcome == "judged"`**（`receipt.excludes`）。等价地，保留集合是"不是一次经校验的排除"，而**不是** `verdict != "irrelevant" and outcome == "judged"`——后者会把 `failed` 与 `budget_stopped` 的候选一起丢掉，正是要避免的事。

- `failed`：模型调用或输出校验失败。候选保留，`gap` 写明 `screening_failed:<type>`。
- `budget_stopped`：筛选预算耗尽。候选保留。
- `legacy_unknown`：字段出现前写入的回执。**不**被视为已验证；旧归档重放时按它当时记录的规则核对 `selected_records`，但不会被提升为"已验证"。

`outcome == "judged" and verdict == "irrelevant"` 必须至少带一条 citation，由 `ScreeningReceipt` 自身校验。`custom-*` policy（替代筛选器注入点）看不到 segment，无法引用，因此不受这条约束，并在 `policy_version` 中显式标出。

软约束（`relevant` 必须有 object/action、`uncertain` 必须有 gap）由筛选器在 `validate_screen` 里执行：它可以降级为 `uncertain` 并标 `failed`，而不是把不合规的答案存成判定。

**缓存键**：`ModelScreen` 的检查点摘要覆盖 `(screened rows, SCREEN_PROMPT, inference 配置, RULE_VERSION)`；`ScreeningReceipt.input_sha256` 是经筛选输入的摘要，因此规则版本、prompt、模型或推理参数任一变化都会让旧检查点与旧回执失配。检查点里存的是**模型原始答案**，加载时重新校验，规则变化不会被缓存的判定掩盖。失败的调用只写 `screen-*.failed.json`，**不写**成功检查点。

`PreparedInput.screening` 的约束同步收紧：只有 `receipt.excludes` 的回执不得进入分析；未验证的 `uncertain`/`irrelevant` 是因为"没跑完"而被保留，不是被认可。
