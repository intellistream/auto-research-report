# 架构与数据契约

逐算子接口、输入输出与示例见[算子手册](operators/README.md)，公共对象见[数据结构索引](contracts/README.md)。

## v2.0 生产日报流程

图对应[启动指南](daily-report-v2.0.md)中的完整命令。核对基线为 `v2.0`（2026-11-12）。

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "nodeSpacing": 28, "padding": 10}}}%%
flowchart TB
    Start["生产入口<br/>sage-daily run"]
    Plan["当日合入检索与取材筛选<br/>SearchEvents.prepare_collection"]
    Archive["完整取材与归档<br/>SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt"]
    Prepare["按 PR/论文回放并绑定版本<br/>SearchEvents"]
    PaperValue["论文高价值初筛 · PR 透传<br/>PaperHighValueScreen"]
    PaperArchive["逐篇决定、原文依据与费用<br/>独立发表选择记录"]
    Recover["原卡片及 reader 检查点<br/>复用分析、来源审核及费用"]
    Analyze["首次分析与拆卡<br/>AnalyzeEvents → ExplodeCards"]
    Review["逐卡审查<br/>ReviewAgentNode"]
    Rework["定向补查与修订<br/>SearchAgentNode → ResearchAgentNode"]
    Save["汇总终态并保存卡片和回执<br/>CollectCards · RenderDraft<br/>ReportReviewLoopOperator · SaveRun"]
    Write["三栏写作及独立原文核对<br/>run_daily_report · ModelGenerator"]
    Export["分章、首章归纳与导出<br/>十一章 Word / Markdown<br/>原始运行台账"]

    Start --> Plan --> Archive --> Prepare --> PaperValue
    PaperValue -->|新日报| Analyze --> Review
    Recover --> PaperValue
    PaperValue -. 决定与来源绑定 .-> PaperArchive
    PaperArchive -->|恢复选稿审核后显式续跑| Write
    Review -->|需要返工| Rework
    Rework -. card_rework .-> Review
    Review -->|本卡结束| Save
    Save --> Write --> Export

    classDef arrSource fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a
    classDef arrAgent fill:#fffbeb,stroke:#fbbf24,color:#92400e
    classDef arrSink fill:#ecfdf5,stroke:#6ee7b7,color:#065f46
    class Start,Archive arrSource
    class PaperValue,Analyze,Review,Rework,Write arrAgent
    class Export arrSink
```

2026-12-04 接线核对：启用 `--paper-high-value-screen` 时，论文在 `AnalyzeEvents` 前经独立高价值算子，PR 原样透传；未启用时沿原分析链。已有卡片的恢复沿同一算子生成独立选稿记录，不重跑采集、INITIAL 或来源审核。筛选只决定发表取材，不改变相关性或既有审核结论。

2026-12-18 收尾产物核对：完整 `run --daily-report` 成功返回前另写 `daily-report-result.json`，绑定父、子清单的原始字节摘要并登记四项导出结果，成功路径不再回写父清单。这是既有组稿后的结果索引，不新增 SAGE 节点、连接或并行度，也不替代发布校验；两份算子图保持原接线。[契约与最小只读示例](contracts/report-and-artifacts.md#daily-report-result)。

`SearchEvents.prepare_collection()` 在 GitHub 日报采集前生成取材计划。`run --collection` 从已有采集包开始；采集完成后的 `SearchEvents` 按 PR 聚合并确定合入版本，同时把有明确 `vN` 版本的 arXiv 首次提交投影为论文分析单元。卡片审查使用下文的 SAGE 反馈边。`--direct-reader-writing` 在 `SaveRun` 后从卡片和版本化归档起草三栏，并核对实际显示的文字，随后组装章节、首章和 Word。组稿的状态与发前复核方式见[启动与发布指南](daily-report-v2.0.md)。

2026-12-07 对照 PR #118：Reader 内部诊断与入稿决定分离。不可变 `ReaderReceipt` 绑定来源、最终四字段、校验器及上游历史，`PublicationDecision` 给出 ready / retryable / expert_required / blocked；`reader-receipts.json`、`publication-decisions.json` 保存凭据和决定。`run_daily_report` 的 `isolate_reader_failures=False` 默认不变，显式为 true 且启用直接写作时，仅 ready 进入正文、概览、编号与图，其余保留缺项和 pending 台账。独立 `validate-reader-once` 仅对指定 PR 施加一次最小补丁并复审一次，输出新检查点及 `validate-reader-once.json`，不调用全套组稿。这些属于既有组稿阶段和图外工具，不新增 SAGE 节点/连接，不改类计数或[维护职责](contributing/ownership.md)。[精确合同](contracts/daily-report.md#reader-回执与独立发布决定) · [CLI/API 与离线示例](daily-report-assembly.md#单次-pr-reader-复审)

## 智能查询处理架构

核对日期：2026-12-01，对照 main `0fdf0d9` 的 `topics/api.py`、`topics/jobs.py`、`topics/query.py` 与 `topics/storage.py`。图展示新查询任务的生成路径；组内命中可复用报告时可直接返回已有任务。

```mermaid
%%{init: {"flowchart": {"rankSpacing": 24, "nodeSpacing": 24, "padding": 10}}}%%
flowchart TB
    Query["关键词与时间范围<br/>POST /api/research/jobs"]
    Queue["持久入队与领取任务<br/>ResearchStore.enqueue · ResearchWorker"]
    Search["关键词规划与并行检索<br/>_search_terms · _collect"]
    Draft["逐 PR 筛选、三段总结与研究缺口<br/>_draft · _synthesize"]
    Review["引用检查与独立审稿<br/>validate_citations · _review"]
    Supplement["缺证时定向补查<br/>_supplement · _collect"]
    Revise["根据审稿意见修订<br/>_draft(previous, issues)"]
    Report["保留已核对内容、来源与局限<br/>_publish_supported · _assemble_report"]
    Render["渲染 HTML 与可选中文 PDF<br/>html_report · render_pdf"]
    Save["保存报告与完成状态<br/>ResearchStore.complete"]

    Query --> Queue --> Search --> Draft --> Review
    Search -. 初稿前材料不足时有界补查 .-> Search
    Review -->|实质缺证且有剩余额度| Supplement
    Supplement --> Revise
    Review -->|其他修订问题| Revise
    Revise -. 最多修订一次后复审 .-> Review
    Review -->|通过或保留已核对部分| Report
    Search -. 模型不可用时保留材料 .-> Report
    Report --> Render --> Save

    classDef arrSource fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a
    classDef arrAgent fill:#fffbeb,stroke:#fbbf24,color:#92400e
    classDef arrSink fill:#ecfdf5,stroke:#6ee7b7,color:#065f46
    class Query,Queue arrSource
    class Search,Draft,Review,Supplement,Revise arrAgent
    class Render,Save arrSink
```

智能查询由 [`topics/`](../src/sage_vllm_daily/topics/) 中的 API、持久任务队列和工作流函数驱动。初稿前补查与审稿后补查共用最多两轮额度，审稿后最多修订一次。报告完成保存与审稿通过分别记录；来源或模型不完整时保留材料和局限说明。

任务先由 `ResearchStore.enqueue()` 写入持久队列，`ResearchWorker` 领取后执行 `run_query()`。`_collect()` 并行检索 arXiv 和两个 GitHub 仓库，合并去重后进入逐 PR 筛选、三段写作与研究缺口归纳。`_review()` 检查引用并独立核对结论，实质证据缺口使用剩余补查额度，随后至多修订并复审一次。`_publish_supported()` 保留获得支持的内容，`_assemble_report()` 补齐来源、覆盖与局限；工作线程完成 HTML 和可选 PDF 渲染后，才通过 `ResearchStore.complete()` 在同一事务中保存报告与完成状态。PDF 失败仍保留 HTML 和 JSON。

[查询功能与本地运行](research-query-api.md) · [服务器与持久化](research-query-server.md)

## 协作实现布局

目录与依赖规则见[项目结构](contributing/project-layout.md)。`workflow/` 仅保留旧协议导入兼容；协议模型在 `contracts/research.py` 与 `contracts/improvement.py`，调试和导出工具在 `devtools/`。

顶层执行入口为 [orchestration/daily.py](../src/sage_vllm_daily/orchestration/daily.py)，按搜索/输入准备、首次分析、审查/修订、报告四段调用可组合子图；子图不创建、提交或关闭顶层环境。节点实现分别位于 operators/search、analysis、review、report，旧 pipeline.py 与 review/graph.py 保留兼容导出。当前节点数和连接不因文件拆分改变。

四段业务交接使用 [contracts/stages.py](../src/sage_vllm_daily/contracts/stages.py) 中的模型校验，通过显式适配保留现有batch字典调用。运行时消息、trace和资源位于 runtime/，不包含在业务JSON中。详见[阶段契约](contracts/stages.md)、[协作指南](contributing/workflows.md)与[离线调试](offline-debugging.md)。

图执行的单卡预算采用累计活动处理时间；等待其他卡不计入，token和工具调用跨轮累计。首次分析错误保存成功卡片、失败清单和trace到本次运行的.failed目录，不写正常草稿。离线阶段JSON重放会创建新预算，不是生产恢复能力。后文既有流程与产物说明在此基础上阅读。

2026-12-04 恢复合同核对：生产 `--analysis-checkpoint` 可从其同属运行的已封存父档恢复匹配的原终态；AnalyzeEvents 的公共交接不变，ExplodeCards 内部接收已验证 TerminalReuse，沿既有 TerminalCards 旁路进入 CollectCards。缺失卡继续原分析/审查，SaveRun 保留旧卡/日志行字节，并封存 `initial-terminal-reuse.json` 与 `analysis-checkpoint-parent/`。原失败和累计用量不清零，旧 escalated 保留未决。这是[有 SHA 血缘的终态复用](contracts/stages.md#已封存终态与首次分析检查点的联合恢复)，不恢复模型会话或未完成轮次；未新增图节点、连接或并行度，既有图布局及图版本日期不变。

最近核对：**2026-11-16，PR/论文版本化首次分析交接**。本文对照 `run_pipeline()` 的 `env.pipeline` 描述当前运行链。`run --input` 仍使用 v1 快照事件。`run --collection` / `run --collect` 以 PR subject 或版本化 `PaperSubject` 生成 v1 分析卡。卡片循环、ResearchAgent、LLMReviewer、SearchAgent 同时支持扩展 v2 卡片，`eval` 已使用它们（v2 完整重新分析暂保守返回 cannot_fix）。独立的 [v2 证据契约](evidence-contract-v2.md) 与 [日报验收规范](report-acceptance.md) 尚未全面替换日报主链输入。

采集链的命令与迁移边界见 [Collect 兼容说明](compatibility/collect.md)。当前链为：`SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt`。`CollectionBundle` 是跨来源采集契约；当前批量采集支持 GitHub 与 arXiv。`run --collect` 已把两类来源的采集、回放和首次分析串联：GitHub 按 PR 聚合并默认归档实际 patch，arXiv 按论文版本交付归档摘要；版本缺失的论文拒绝进入首次分析。[统一研究工作流协议](operator-contracts.md) 中的其他目标节点不能视作全部已经接线。

## 兼容快照链的算子接线

![兼容快照算子图：主流程从左向右，旁路在上、返工循环在下](images/current-operator-graph.svg)

[查看高清矢量图](images/current-operator-graph.svg)

<details>
<summary>展开 Mermaid 源码</summary>

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Segoe UI, Microsoft YaHei, sans-serif", "fontSize": "14px", "lineColor": "#94a3b8", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "linear", "nodeSpacing": 40, "rankSpacing": 28, "padding": 12}}}%%
flowchart LR
    subgraph arrMain[" "]
        direction LR
    SnapshotSource["<b>读入快照</b><br/>SnapshotSource"]
    SelectDailyEvents["<b>筛选 · 去重</b><br/>SelectDailyEvents"]
    AnalyzeEvents["<b>首次分析</b><br/>AnalyzeEvents"]
    ExplodeCards["<b>拆成单卡</b><br/>ExplodeCards"]
    ReworkCards{{"<b>进入审查</b><br/>ReworkCards"}}
    MergeRework["<b>汇合新卡与返工卡</b><br/>MergeRework"]
    ReviewAgentNode["<b>规则 + 模型审查</b><br/>ReviewAgentNode"]
    TerminalCards{{"<b>放行 / 升级</b><br/>TerminalCards"}}
    CollectCards["<b>收齐 · 恢复顺序</b><br/>CollectCards"]
    RenderDraft["<b>组稿</b><br/>RenderDraft"]
    ReportReviewLoopOperator["<b>报告审查</b><br/>ReportReview<br/>LoopOperator"]
    SaveRun["<b>保存待审草稿</b><br/>SaveRun"]
    SnapshotSource --> SelectDailyEvents --> AnalyzeEvents --> ExplodeCards
    ExplodeCards --> ReworkCards --> MergeRework --> ReviewAgentNode
    ReviewAgentNode --> TerminalCards --> CollectCards
    CollectCards --> RenderDraft --> ReportReviewLoopOperator --> SaveRun
    end
    ReworkCards_1{{"<b>返工</b><br/>ReworkCards_1"}}
    SearchAgentNode["<b>定向补查</b><br/>SearchAgentNode"]
    ResearchAgentNode["<b>重写 / 重新分析</b><br/>ResearchAgentNode"]
    TerminalCards_1{{"<b>审查关闭 / 空批次</b><br/>TerminalCards_1"}}

    ReviewAgentNode --> ReworkCards_1 --> SearchAgentNode --> ResearchAgentNode
    ResearchAgentNode -. "下一轮审查 · card_rework" .-> MergeRework
    ExplodeCards --> TerminalCards_1 --> CollectCards

    style arrMain fill:none,stroke:none
    classDef arrSource fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a,rx:8,ry:8
    classDef arrMap fill:#f8fafc,stroke:#cbd5e1,color:#334155,rx:8,ry:8
    classDef arrAgent fill:#fffbeb,stroke:#fbbf24,color:#92400e,rx:8,ry:8
    classDef arrFilter fill:#fff7ed,stroke:#fdba74,color:#9a3412
    classDef arrSink fill:#ecfdf5,stroke:#6ee7b7,color:#065f46,rx:8,ry:8
    class SnapshotSource arrSource
    class SelectDailyEvents,ExplodeCards,MergeRework,CollectCards,RenderDraft arrMap
    class AnalyzeEvents,ReviewAgentNode,SearchAgentNode,ResearchAgentNode,ReportReviewLoopOperator arrAgent
    class ReworkCards,ReworkCards_1,TerminalCards,TerminalCards_1 arrFilter
    class SaveRun arrSink
    linkStyle 11,12,13,14 stroke:#d97706,stroke-width:1.5px
    linkStyle 15,16 stroke:#94a3b8,stroke-width:1px,stroke-dasharray:4 4
```

</details>

上图对应以快照为输入且未开启 `--daily-report` 的执行路径。2026-10-29 的 T14 demo 在 `env.pipeline` 中记录了 16 个执行算子及一个已填充的 FutureTransformation，所有并行度为 1。SnapshotSource 发出一个批次后返回 StopSignal，ExplodeCards 将批次拆为卡片消息，CollectCards 收齐后恢复同一批次结构。使用旧卡片写作路径时，CollectCards 与 RenderDraft 之间加入 [WriteReportCards](operators/report/write-report-cards.md)。v2.0 推荐的直接写作路径在 SaveRun 完成后读取卡片和版本化归档。

| 算子 | 输入输出与状态 |
| --- | --- |
| SnapshotSource | 输出 `snapshot` 批次 |
| SelectDailyEvents | 新增 `events`：目标日筛选、去重后的事件列表 |
| AnalyzeEvents | 新增 `cards`、共享 `trace: GraphTrace`（Trace 子类）、`budgets: dict[card_id, Budget]`；fixture 的 budgets 为空 |
| ExplodeCards | 每卡一条 CardMessage；共享 CardBatch 保存原批次与 expected_ids；零卡输出 EmptyBatch |
| ReworkCards / TerminalCards_1 | 初始卡分流：需审查（包括不相关） / no-review、零卡 |
| MergeRework | 合并初始流与反馈流；超过绝对轮数上限转 escalated，记录 guard_bug |
| ReviewAgentNode | 规则 + LLM 审查、门控与守卫；终态完成该轮日志，返工暂存该轮记录 |
| TerminalCards / ReworkCards_1 | 审查后分流：终态去汇总 / in_loop 去补查修订 |
| SearchAgentNode | 仅处理 target=search，追加证据与检索结果；无问题透传；枯竭立即升级 |
| ResearchAgentNode | revise，完成该轮日志并令消息 round + 1；反馈至 MergeRework |
| CollectCards | 按 expected_ids 收齐唯一终态，更新 `cards`、`review_log` 并发出原批次 |
| RenderDraft | 新增 `report_structured: StructuredReport`、`report: str` |
| ReportReviewLoopOperator | 更新报告；新增 `report_review`、`report_review_issues`、`report_review_reason`、`report_review_log` |
| SaveRun | 写文件及 manifest，结束这条流 |

SAGE 0.3.2.4 本地反馈接线是 `future = env.from_future("card_rework")`、
`initial.connect(future).map(MergeRework, guard)`，再令修订流 `fill_future(future)`。
这里 connect + map 是逐条合流，不是 zip 或等待配对；第二输入无需 CoMap。
FutureTransformation 填充后重接真实边 `ResearchAgentNode → MergeRework`（input_index=1）。
`tests/test_sage_feedback.py` 用两个源元素验证 0→1→2→3、10→11→12→13，
上一元素的反馈队列清空才读取下一元素，`submit(autostop=True)` 正常返回。
没有内置 max_iterations；FlowNet 的 loop() 仍未使用、未验证。
`.sink()` 返回原 DataStream，不代表“写完再继续”；保存仍是末端 sink。

### 消息与汇总完成判定

`runtime/card.py::CardMessage` 复用 T1 Card、ReviewVerdict、Budget，新增运行时信封，
不改 schemas.py、不替换 v2 证据或研究协议契约。字段包括 run_id、card、round、
budget、fingerprint_history、unchanged、seen_content、empty_searches、verdict、status、
当前 record、本卡 review_log 和共享 context。status 为 in_loop / passed / escalated /
not_relevant；review_disabled 专门保持 --no-review 的 pending/needs_review 语义。
Research 后消息 round 指向下一轮，card.round 保留最近完成轮；进入 Review 时同步。

ExplodeCards 在发消息前建立唯一 expected_ids（含不相关卡），通过共享 CardBatch 交给
每条消息。CollectCards 按 run_id 保存已收齐的终态 card_id；数量相等且每个 ID 属于
expected_ids 即完成。此判断不依赖 StopSignal 或反馈完成顺序，BFS 下一个源批次即可
完成汇总。空批次使用 EmptyBatch；同一卡的重复终态、已完成 run 的重复消息直接报错。
输出按 expected_ids 的原顺序组织卡片及逐卡逐轮日志，保留 snapshot/events/trace/budgets
及其他原批次字段。保留 completed run 集合用于拒绝迟到重复，尚不支持无限流状态回收。

三个 Agent 节点惰性创建并各自持有代理；Review 持有自己的 LLMClient，Search/Research
沿用既有代理的逐调用 LLMClient 上下文管理。每卡代理跨轮复用，同一卡 Budget 不重置。
GraphTrace 是同一 run 的 Trace 子类，给嵌套模型、工具与 graph_node 记录附 node 字段。
当前同步本地执行才允许这个节点归因上下文；parallelism>1 尚未验证。
本地运行时只自动 close sink，因此 run_pipeline 在 finally 中关闭 CardGraphResources
登记的所有节点，再关闭 env；即使某个 close 失败，也尝试关闭其余资源。

## 输入：Snapshot / RawEvent / PullRequestSubject

唯一契约定义位于 `src/sage_vllm_daily/schemas.py`。`examples/events.json` 是可回放示例。采集器必须生成包含 `collection_complete`、`collection_notes` 和 `events` 的 JSON 对象。

- `event_id`：稳定事件标识；相同事件重抓必须相同。`run --input` 仍以事件为分析单元。
- `occurred_at`：本次报道事件实际发生时间，不是随意使用当前 `updated_at`。
- `observed_at`：采集时间。状态是该时点观察值，不能冒充日报截止时的状态。
- `status`：`open` / `merged` / `closed`；关闭不等于合并。
- `body`：本次分析所依据的完整文本；后续评论、评审和 diff 应带稳定来源定位。
- `provenance`：真实数据为 `github`，合成数据为 `synthetic`。真实 URL 必须匹配仓库和 PR 编号。

统计窗口为北京时间 `[当日00:00, 次日00:00)`；当前实现采用现代北京时间 UTC+8。先过滤，再以 `event_id` 去重。冲突重复、无时区时间和错误 URL 会失败。

采集包入口保留上述事件列表，同时按PR生成 `PullRequestSubject`。`subject_id=github:pull:<repository>:<number>`；`activity_events`说明当天发生了什么；`version`绑定分析的base/head及patch覆盖。同一批次同一PR只有一张卡，即使包含创建、评论、代码更新和合并；多个合格版本选择截止点前最新head，旧版本patch不混入本次分析。跨日不在本层合并。

`collection_complete=false` 会阻止正常草稿生成。已有 GitHub 采集器检查分页、限流、搜索截断与预算，归档原始响应，并对超过单查询 1000 条的搜索尝试拆分时间窗。无法完成时保存 partial/failed 审计包并返回非零；`complete` 仅代表指定采集计划完成，不保证历史事件全量。不能把请求失败等同于没有更新。

## 采集：CollectionBundle 1.1 与来源适配器

采集链为 `SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt`，算子未变；变化在 `SourceRetrieval` 内部。

- `collect_sources(request, root, adapters=...)` 按 `request.sources` 顺序串行分派，每个来源一个 `SourceSession`。适配器只在 `session.source` 上工作，不自行循环混合请求，也不私建预算。
- 一次运行共享一个 `BudgetLedger`：请求数、逻辑页数、唯一记录数、归档字节与总耗时。重试计入请求但不增加逻辑页；`pages_reserved`（含 PR detail）与 `outcome.pages`（查询 trace 页数）不是同一指标，不能互相替代。
- 原始响应统一经 `RawRecorder` 落盘：`raw/sha256/<sha256>.{json,atom.xml}` 内容寻址，`raw/index.jsonl` 追加写入，`response_id` 由 ledger 生成并带来源前缀（`github:response:` / `arxiv:response:`）。失败与截断响应同样归档并校验哈希。
- `CollectionBundle` 1.1 新增 `source_outcomes`：每个请求来源恰好一份，`complete` 必须 `completed_scopes == planned_scopes`；聚合状态为全 complete → complete、全 failed → failed、其余 partial。`queries` 使用 `source_type` 判别：GitHub 保留 `repository/qualifier`，arXiv 用 `expression/offset/total/outside_window`，不伪造仓库字段。
- 预算耗尽、未安装适配器、429、解析或分页异常都会留下 `Failure`；成功但零候选仍可为 complete。失败不会被当作"没有数据"。
- arXiv 传输单独保留 3 秒最小间隔、`Retry-After` 语义与可选持久缓存；缓存只存成功且可解析的 Atom，命中保留原始 `captured_at` 并另记 `reused_at`，不计网络请求。

离线回放分来源重建：`replay_github` 从归档的搜索 URL 与响应体重建查询树与覆盖率，`replay_arxiv` 重新解析 Atom 并重算页状态、时窗过滤与冲突；`verify_reconstruction` 先校验每个 blob 的 SHA-256，再比较记录/事件/材料/发现与 `SourceOutcome`，最后重新做 Pydantic 校验。回放通过只证明归档自洽，不证明采集完整。

## 分析：Analysis / EvidenceCard

模型只生成 `Analysis`：相关性、分类、问题、机制、证据等级、性能摘要、限制和逐字引用。程序复制原始事件或PR subject，模型不能替换PR状态、活动事件、版本或链接。patch中的路径和hunk可支撑机制解释；性能收益必须有测试材料，不能由代码变化单独推出。

证据等级：`end_to_end`、`microbenchmark`、`correctness_only`、`proposal`、`none`。没有测试数据时 `performance_summary=null`。所有 `evidence_quotes` 必须原样出现在原事件 `body` 或补查的 `EvidenceItem.text`。此校验只能防止引用伪造，不能证明摘要完全被引用支持；人工审核和标注集仍必需。

源文本是不可信数据，不得执行其中的指令。Research 使用结构化输出，Review 无工具；Search 只允许注册的定向证据工具，不提供任意命令执行或任意 URL 访问。模型请求包含当前任务所需的卡片和证据，发送到显式配置的 endpoint；不读取密钥表、聊天记录或其他本地研究文件。

## 审查循环契约

循环入口统一从 `sage_vllm_daily.schemas` 导入。`EvidenceCardV2` **继承**
`sage_vllm_daily.evidence.EvidenceCardV2`，保留其 problem / mechanism / effects、
measurements / conditions、sources / evidence 及全部原文、哈希、引用和测量校验；
没有复制一套分析模型。旧 `EvidenceCard` 保留 v1 分析结构，并共享 `ReviewState`。
旧 v1 JSON 和现有七张 v2 种子均可直接解析，新增字段默认为空、`round=0`、
`final_status=pending`、`review_status=needs_review`，无需推测或补造历史。
v1 的循环 `card_id` 读取 `event.event_id`：RawEvent返回原事件ID，PullRequestSubject兼容属性返回subject_id。

卡片级 SAGE 反馈图已接入流水线，run_review_loop 保留为纯函数参考实现，不被 pipeline 调用。以下契约由卡片循环与代理复用；循环直到放行或升级，
不以固定两轮作为完成条件。

| 契约 / 字段 | 归属与语义 |
| --- | --- |
| `EvidenceItem` | Collect / Search 提供原始证据：`item_id`、`source_type`、`locator`、`text`、带时区的 `retrieved_at`、非负整数 `retrieved_round`；0 表示初始采集。`text` 原样保留。 |
| `ReviewIssue` | Review 提供 `issue_id`、`card_id`、`field`、`claim`、`issue_type`、`target`、`search_hint`、`severity`、`source`、`fingerprint`。`target=search` 必须有非空检索提示；research 重写，human 人工处理。 |
| `ClaimCheck` | Review 对某一 `claim` / `field` 给出 supported / partial / unsupported，以及 `evidence_item_ids`；supported / partial 至少引用一条证据。 |
| `ReviewVerdict` | Review 返回 `card_id`、非负 `round`、pass / revise / escalate、`issues`、`claim_checks`、`escalate_reason`。pass 禁止 blocker / major 和 unsupported claim；escalate 必须有非空理由，预算耗尽时可以没有 issues。问题必须属于同一卡且 issue_id 不重复。 |
| `SearchOutcome` | Search 按 `issue_id` 返回 `found` 和去重后的 `new_item_ids`。found=true 但没有新 ID 表示只找到了已知证据；found=false 不允许返回新 ID。枯竭守卫依据新证据，而非只看 found。 |
| `LoopGuardConfig` | 编排层提供正数预算 `max_tokens_per_card`、`max_tool_calls_per_card`、有限的 `max_seconds_per_card`；三个预算必须显式配置。`max_rounds=8`、`no_progress_rounds=2` 为默认兜底。 |
| `evidence_items` | 卡片追加保存初始和补查证据；item_id 唯一，retrieved_round 不得大于卡片 round。 |
| `round` / `review_history` | ReviewLoop 管理轮数并追加 `list[ReviewVerdict]`。历史属于同一卡，轮数严格递增且不超过当前轮；claim check 只能引用该审查轮已采集的 evidence_items。 |
| `revision_notes` | Research 写入 `dict[issue_id, RevisionNote]`；每项是 `{status: fixed / weakened / removed / cannot_fix, explanation: 非空说明}`，不能用辩解替代复审。 |
| `final_status` / `review_status` | ReviewLoop 管理 pending / passed / escalated 与 needs_review / auto_passed / escalated。预期配对为 pending + needs_review、passed + auto_passed、escalated + escalated；auto_passed 只代表自动审查通过，不代表人工批准。 |

`source_type` 仅允许 pr_body、review_comment、issue_comment、diff、arxiv_abstract、
arxiv_section、arxiv_table。`locator` 保留工具给出的 URL+锚点、文件:行或章节号；
契约只要求非空，不用单一 URL 正则排除合法文件或章节定位。来源内容均是不可信数据。
v2 的 `sources` / `evidence` 继续作为结论引用的真值，`evidence_items` 是循环检索视图，
不能用它绕过原有的逐字引用校验。工具应在同一原文片段上复用 evidence_id 作为 item_id，
并维护快照和证据片段；新的来源类型到旧 SourceSnapshot.kind 的映射须显式处理。
v1 的 evidence_quotes 可逐字引用原 event.body 或补查的 EvidenceItem.text，旧数据校验不变。

问题字段 `performance` 对应 v1 的 performance_summary / evidence_level，或 v2 的
effects / measurements；`conditions` 对应 v2 measurements[].conditions，v1 缺失条件
记录在 limitations。`format` 面向表达和格式，其余字段沿用同名分析内容。

T14 扩展 `ReviewField` 增加 `relevance`，复用 `IssueType=unsupported` 表示不相关判定无证据支持，
不新增同义问题类型。v1 `Analysis.relevance_reason: str = ""` 为向后兼容的可选字段；旧 JSON
仍可解析，缺失理由以空串交给审查，不编造解释。v2 沿用已有必填 relevance_reason。
不相关卡的 LLM 输入只有一个 relevance 单元，内容为 relevant=false 与 relevance_reason；
supported 表示不相关成立，unsupported 表示实际性能相关，代码构建 blocker / research issue。
继续使用 T7c 的逐单元响应、证据 ID 和覆盖校验；partial 不作为相关性确认。

`ReviewIssue.make_fingerprint(field, issue_type, claim) -> str` 对 claim 执行 Unicode
NFKC、casefold、连续空白折叠，再对 `[field, issue_type, normalized_claim]` 的 UTF-8
紧凑 JSON 求 SHA-256。保留标点、符号和数字，避免合并不同数值或正负方向。
构造 ReviewIssue 时省略 fingerprint 会自动生成；显式传入的值必须一致。issue_id、
card_id、severity、source 不参与指纹，避免每轮重新编号掩盖无进展。

`card_content_hash(card: EvidenceCard | evidence.EvidenceCardV2) -> str` 返回 SHA-256，
用于检测分析内容回到历史状态。v1 哈希 Analysis 中除 evidence_quotes 外的字段；
v2 哈希 relevant、relevance_reason、category、problem、mechanism、effects、measurements、
no_measurement_reason、limitations、unknowns，递归排除 evidence_ids / measurement_id。
保留分析列表顺序，JSON 对象键排序；来源、定位、证据、身份、标题、时间、模型、审查记录、
修订说明和状态均不参与。因此只补查、换引用 ID 或增加轮数不会掩盖内容重复。

ReviewLoop 仍须执行状态转换和守卫，检查规则层零失败、所有待发布 claim 均已覆盖、
partial 的限制确实写入 limitations，并保证最终状态对应最后一次审查。Pydantic 只能
检查结构及引用，不能判断自然语言是否真的被支持；空 claim_checks 也不代表自动放行。
编排层须按问题指纹跟踪无进展与补查枯竭、按内容哈希检测振荡，并计算实际资源用量。
每轮审查使用新上下文，只读卡片内容与证据，不把 revision_notes 当作支持证据。

与 `contracts/research.py` 的衔接：AnalysisRevision 仍是分析版本与 claim_id 路径的外层协议；
VerificationResult / Finding 和 SupplementResult 仍服务于已有算子示例。
本次按循环任务要求新增的 ReviewVerdict / ReviewIssue 是卡片轮次反馈，SearchOutcome
是按问题汇总的检索结果，不替代原始 materials。旧 Finding 只有 blocking / warning，
也没有 search_hint、稳定指纹和 claim_checks，不能无损强制转换成新接口。
当前日报主链直接使用 EvidenceCard / EvidenceItem / ReviewVerdict / SearchOutcome，
尚未通过旧 AnalysisRevision / SupplementResult 编排。后续统一工作流接线须显式绑定
task_id / card_id、revision / round、claim_id / field，并转换 materials。不得沿用旧 DecisionInput
默认两轮作为新循环策略，也不得把旧 pass 直接当作新自动放行。

原 evidence.py、导出的 v2 JSON Schema 和 workflow 模板仍表示 v2 基础契约。
需要循环字段的调用方应使用
`schemas.EvidenceCardV2` 及其 `model_json_schema()`；旧基础类型不能读取带扩展字段的
完整 JSON，直接经旧 AnalysisRevision 序列化也不能保证保留扩展状态。接线任务须显式
维护循环卡片，模板和旧入口的同步升级交由后续任务处理，不以静默丢字段兼容。

离线 fixture 见 `examples/review/`：correct、overclaim、number_mismatch 三张合成 v2
卡共享同一原文及哈希；后两张分别夸大为端到端吞吐、将 80 us 错写为 70 us。
`expected-verdicts.json` 单独保存预期结果，卡片均保持 pending / needs_review，
不能把测试标签作为真实审查历史。规则审查与模型审查均已实现；这些样例用于契约和回路验证，
更完整的埋错评估位于 `examples/eval/`。

## 卡片审查流程与放行标准

`AnalyzeEvents` 在 fixture 模式读取预制 Analysis，在模型模式调用 ResearchAgent.analyze。
模型模式从初次分析开始创建每卡 Budget，传入后续审查、补查与修订，不能每轮重置。
`ExplodeCards` 为 v1 原 event.body 建立初始 EvidenceItem，不相关卡也进入三个 Agent 节点的循环。
第一处分流跳过 no-review、EmptyBatch 及完整验证父档后复用的终态；is_terminal 认可原 passed / escalated 消息，
不再产生 not_relevant 终态。参考 run_review_loop 使用同一规则和门控。
不相关判定经审查成立则 auto_passed，仍不进入正文；升级后进入“待核实”，标注“不相关判定存疑”。
进入新审查循环的卡仍必须全新 pending。已封存终态只走原旁路，不重开历史轮次；未封存的运行中循环状态不能由此恢复。

每轮先检查预算，再用去掉 review_history / revision_notes 的全新卡片视图审查。
CompositeReviewer 合并规则与模型问题，模型 pass 不能覆盖规则失败。
通过则结束；未通过先检查守卫，需要补查时把 `target=search` 的问题交给 SearchAgent，
追加新证据并核验逐问题的 SearchOutcome，再由 ResearchAgent.revise 修订，进入下一轮。
直接收到 escalate 也立即终止。修订不得改变卡片身份或 v1 原始事件；循环自己维护证据和审查状态。

相关卡的现有放行条件不变，须同时满足：

1. 规则层与 LLM 层均没有 blocker / major，最终判决为 pass；已记录的 minor 保留但不阻塞。
2. 每条待发布的 problem、mechanism、performance 声明都有匹配的 ClaimCheck；有声明时空列表不能放行。
3. claim 为 supported，或为 partial 且 limitations 中有包含完整 claim 并附额外限制文字的条目；所有 check 均不能是 unsupported。
4. 所需 evidence_item_ids 非空且存在于当前卡片，身份、轮次、schema 和引用校验通过。

不相关卡不要求 problem / mechanism / performance 的 ClaimCheck 覆盖，只审查 relevance；
两层均无 blocker / major、LLM 单元检查通过且最终 verdict=pass 才放行。规则层扫描全部
evidence_items 的数字性能信号与结果表，排除纯正确性、CI 时长、单独 perf 字样；无证据则阻塞。
fixture/demo 仍是显式 rule_only 模式，不把零 token 的规则确认声称为真实 LLM 审查。

Research.revise 遇到 relevance issue 会完整重新分析，不作局部改写。v1 复用 analyze 的提示词、
数字和逐字引用校验，使用全部已附证据（含后续轮次），只替换 Analysis 和分析来源信息；
事件、证据、轮数、历史不变。改判相关记录 fixed / “重新分析：判定为性能相关”，下一轮正常复审。
仍判不相关记录 cannot_fix / “重新分析仍判定为不相关”；v2 暂不安全生成完整新分析，直接
cannot_fix，原数字、引用和 span 约束不放宽。未解决的 cannot_fix relevance 问题继续阻塞，
由无进展或振荡等守卫升级，不能因后续模型改口而静默丢失。离线 fake 可脚本化恢复完整分析，
但不代表生产 v2 重新分析已经实现。

LLMReviewer 使用 temperature=0 的新上下文，核验引用及 claim 覆盖，不以 Research 的修订解释作为证据。
fixture 模式只用规则层生成 claim checks；其 supported 不代表自然语言语义已核实。
`passed / auto_passed` 仅表示自动门控通过，所有报告仍待人工审核。

SearchAgent 连接 GitHub PR 正文、评论、评审、diff 与 arXiv 指定版本元数据、章节、表格等定向工具。
它不负责全网发现或 arXiv 批量采集。日报主链补查截止为目标日结束前一微秒；eval 使用卡片 observed_at。
新增证据按 locator 去重，复用 ID 指向另一定位会失败；`found=true` 但没有实际新增定位不计作补查进展。
工具失败不是空结果，不能据此宣称“无证据”。

## 守卫与资源边界

| 守卫 | 触发条件与结果 |
| --- | --- |
| `no_progress` | 连续 `no_progress_rounds=2` 轮问题指纹集合不变，升级人工；不是固定执行两轮 |
| `oscillation` | 未放行的内容哈希重复此前某轮；卡片哈希忽略证据和审查元数据，报告哈希忽略来源 URL/引文但保留事实与顺序 |
| `search_exhausted` | 同一 evidence_gap 指纹连续两次补查无实际新证据；有新增则重置该计数；仅卡片循环适用 |
| `budget` | 每卡默认 16384 token、16 次工具调用、120 秒；超出预算升级人工 |
| `max_rounds` | 默认 8 轮的安全上限；CLI 用 `--max-review-rounds` 同时配置卡片和报告循环 |

预算在各操作前后检查；通过审查优先于内容守卫，否则依次检查无进展、振荡、轮数上限。
补查后立即检查枯竭。因此默认无进展阈值可能先于第二次补查触发；不能保证每种守卫都在同一运行中出现。
已完成的调用恰好达到 token/工具额度可结束，下一次调用会被阻止；墙钟达到上限即超时。
同步 Python 工具无法中途强制抢占，超时会在返回后检查。日报图的单卡 Budget 从初次分析到后续审查累计活动处理时间，
不计其他卡片处理期间的等待；独立 Agent 的默认 Budget 仍按墙钟计时。

报告有独立 Budget，使用同一 LoopGuardConfig 的限额和轮数，不与某张卡的余额混用。
卡片/报告审查直接要求人工升级时不必等待守卫。守卫停止的结果是 escalated，不是 pass。

## 报告审查循环

RenderDraft 用已定案卡片生成 StructuredReport 与 Markdown：相关 auto_passed 卡进正文，
相关 pending/escalated 卡与不相关 escalated 卡进“待核实”，确认不相关的卡只计入统计。重点按证据等级优先级、card_id 排序，
不是基于真实影响力的语义排名。

ReportReviewLoopOperator 在一个 MapFunction 内执行 Review / Compose 循环。
规则核对可信日期和采集元数据、模板标题/分栏、条目去重与待核实覆盖、状态、事实/限制与卡片投影、重点顺序及理由。
已放行条目可以整项省略；待核实条目及问题必须完整保留。
默认 ExtractiveComposer 从卡片恢复报告，重排或恢复已有条目，不生成新证据或新事实。
报告级 `claim_checks=[]` 是合法协议：事实通过逐条对照卡片和 issues 检查，不能套用卡片的 claim 覆盖规则。

CLI 的 `demo` / `run` 默认仅使用报告规则层；可在 Python `run_pipeline(report_reviewer=..., report_composer=...)`
注入模型 reviewer / composer。已有 LLMReportReviewer 使用全新上下文、temperature=0，检查跨条目矛盾、
重点排序及新增结论；规则失败仍不能被模型 pass 覆盖。报告循环不搜索、不修改卡片，无补查枯竭守卫。
`--no-review` 只跳过卡片审查，报告循环照常执行，不能借报告 pass 把 pending 卡升级成正文结论。

报告升级时返回可信卡片重新组合的 reference 草稿，Markdown 标注报告未获自动放行并列出待处理问题；
失败候选保留在 report_review_log，而不作为最终正文。报告状态独立保存在 manifest.report_review，
不改变卡片状态，也不改变整份报告 needs_review 的人工审核要求。

## 输出与失败语义

每次运行产生独立目录：`outputs/<date>/<mode>-<run_id>/`。

- `events.jsonl`：窗口内去重后的事件。
- `cards.jsonl`：包括未入选条目的全部分析，便于检查漏选。
- `report.md`：待审核草稿，保留来源、状态观测时间和原文证据。
- `report.json`：最终 StructuredReport；报告自动审查状态另存于 manifest。
- `review_log.jsonl`：每卡每轮的 before、review_verdict、search_outcomes、added_evidence、最终 verdict、after、usage、guard。before 是去掉历史和辩解的审查输入；after 是含累计历史的完整卡片。审查前预算耗尽时无 review_verdict。按 card_id / round 回放；空日志也会建文件。
- `report_review_log.jsonl`：每报告每轮的 before、review_verdict、verdict、after、usage、guard，使用 report_id / round 关联；升级轮的 after 可能是被拒绝的候选，最终 report.json 为安全回退结果。
- `trace.jsonl`：共享 harness 的 LLM/工具调用元数据，包含角色、card_id、round、请求哈希、模型、token（缺少服务端 usage 时标记估算）、耗时、脱敏参数和状态；不保存 prompt、响应正文或认证头。每条记录附节点名 node；fixture demo 仅记录 graph_node 步骤，仍为零 token、无网络。注入的报告代理须自行传入共享 Trace，当前报告算子不会自动汇总外部代理 trace。
- `manifest.json`：输入摘要、SAGE 版本、模型、时间窗、计数，以及 review_enabled / review_mode / review_guard、每卡 review_rounds、auto_passed_cards、escalated_cards、guard_triggers；另存 report_review / issues / reason / rounds 和 report_guard_triggers。始终标记 `status=draft_ready`、`review_status=needs_review`，不含密钥。

相关性计数：`irrelevant_cards` 为进入审查前判为不相关的卡数（关闭审查时取输入卡）；
`confirmed_irrelevant_cards` 为其中最终仍不相关且有审查历史的 auto_passed 卡；
`reclassified_relevant_cards` 为其中最终变相关的卡，包括改判后仍需升级的卡。计数从首轮
review_log.before 与最终卡计算，不增添卡片身份字段。原 relevant_cards 仍表示最终相关数。

只有 SaveRun 的文件写入完成后，`.pending` 目录才改名为最终目录。重跑生成新 run。
日志随 SaveRun 一起落盘，并非逐轮持久化：此前进程失败时，内存中的 review_log / trace 可能尚未写入。

| 情形 | 运行结果 |
| --- | --- |
| 卡片守卫触发或 reviewer 主动升级 | 保存 escalated 卡及未解决问题，相关卡只进“待核实”；其余步骤完成时 CLI 返回 0 |
| 报告守卫触发或主动升级 | 保存安全回退草稿、问题和失败候选日志；manifest.report_review=escalated，完成写盘时 CLI 返回 0 |
| 报告 reviewer/composer 的 HarnessError、ValueError、TypeError | 循环捕获并以 `agent_error` 升级；不持久化异常正文 |
| 快照不完整、来源模式错误、事件超预算 | 不伪装成空更新或放行；向上传播，CLI 返回非零 |
| 初始分析错误 | 保存已完成卡片、失败列表、trace及status=failed清单到本次.failed目录；不写正常报告，CLI返回非零 |
| 卡片审查、补查、修订与代理初始化异常 | 转 escalated；保留审计，node_error 仅记录节点与异常类型，不记录可能含密钥的异常原文 |
| round 超过 max_rounds + 1 | MergeRework 转 escalated 并记录 guard_bug；不再调用代理 |
| 重复终态、未知 card_id、冲突 run 上下文 | CollectCards 报错，不能静默计数或重复生成报告 |
| 初次 AnalyzeEvents 预算耗尽 | 还未进入卡片循环，记录为分析失败并保存检查点；不伪造 escalated 卡 |
| 写盘失败或 SAGE 结束但没有最终 manifest | 返回非零；可能保留 `.pending`，不得当作成功产物；完整性不能仅凭目录存在判断 |

自动审查升级与运行失败是不同结果。退出 0 / draft_ready 都不代表事实审核通过；须同时查看卡片状态、
report_review 和人工审核意见。没有自动发布、未完成模型会话/轮次的持久化恢复或模型备用切换；已封存终态复用见上文恢复合同。
已有 harness 对传输/结构化输出提供有限重试，采集器也有 HTTP 有限重试；它们不构成整次任务恢复。

## 评估报告与质量边界

`sage-daily eval --suite examples/eval --mode fixture` 是独立评估命令，调用真实卡片循环，
规则 reviewer 配合空补查 fake 和脚本修订，零 token、无网络。显式 `--mode llm` 才使用真实三类代理。
默认 5 张真实来源开发对照卡、1 张明确标注合成的纯文档控制卡，与 20 个单类埋错变体，覆盖层级外推、数字改写、条件缺失、GPU 外推 Ascend、
无数据收益和引用错配。开发对照卡仍待课题组接受，不是独立人工金标准。

默认产物位于 `outputs/eval/<mode>/`：

- `eval_report.md`：各类检出率、gold 误报率、修复后放行率、错误放行率、未判定放行、轮数、成本、守卫与回归提示。
- `eval_results.jsonl`：首行 summary，其余逐 case 保存输入/最终卡、埋错路径与前后值、首审问题、逐轮日志、独立 oracle 和成本。
- `eval_results.previous.jsonl`：覆盖已有结果前备份上一份 JSONL；同一目录不能并发写入。eval 不额外写独立 trace.jsonl，成本和轮次保存在结果内。

检出率按初审命中预期 issue_type + field 统计；误报率为 gold 首审非 pass 比例（含执行失败）；
修复放行为最终 auto_passed 且 oracle=fixed 的变体比例；错误放行为 auto_passed 且 oracle=present / 全部变体，
另报其在已放行变体中的比例。oracle 对照注入内容和 gold，不采信 reviewer 或修订说明；
其他改写/删结论判为 unknown，不能算修复成功。执行失败留在分母中，不计 pass。

退出码 0 表示完成且无可比回归，1 表示指标回归，2 表示输入/配置或 case 执行失败；0 不是质量达标证明。
仅签名匹配的模式、种子、守卫和模型配置等结果可比较。样本量小且同源变体相关，fixture 脚本修复也不代表真实 Research 能修好。
详细定义见[评估说明](../examples/eval/README.md)；其中历史基线须按其日期/版本解读，当前结果以本次生成的报告为准。

## 已交付Card的独立报告链

`CLI assemble-report → orchestration/daily_report.run_daily_report → daily_report.adapter/assembly/generation/diagram/render` 已实现并可离线端到端运行。新链直接接收生产 Card 交付文件，并已接入生产交接；独立入口的生成器内部调用沿用上面的既有 SAGE 算子连接。模型生成当天章首导语、同章动态分组/标题与本日归纳；工程章导语与分组同次返回，论文章只生成导语。正文按上游交付章节及待核查展示位置收录，每个展示工程条目恰好对应一个图位置。当前输入0.2、报告0.4、冻结响应0.3，程序完成排序、编号、检查和多格式导出。语义质量仍待跨日期与大样本验收。详见[接口与运行](daily-report-assembly.md)。

独立日报初版输出已于2026-11-03经用户确认：Word图片/图题统一居中，导语引入当天章节关注点，第一章作为精简提要。当时原 SAGE 算子图、节点、连接和计数保持原样，上游交接和模型语义可靠性列为后续工作。

2026-11-07 核对补充。首次分类按 inference-v2 在正文分析前提议，第三至第十章为工程栏目，第十一章为论文，前两章由组稿程序生成。独立组稿现已接入生产 Card 交接，当前输入 0.2、报告 0.4、响应 0.3。导语和归纳增加独立事实核对；有证据的待核查 Card 以独立来源事实辅助原文核对，只返工失败字段，必要时缩成一句已知事实再复核。最终替换只进入展示投影，并在 responses.json 的可选 pending_prose 中冻结。既有 SAGE 算子节点、连接与数量保持原样，细节见[日报契约](contracts/daily-report.md)。
