# Auto Research Report

基于 SAGE 的 vLLM / vLLM-Ascend 性能优化情报日报流水线。

## 当前能力

- 使用真实的 `SAGE LocalEnvironment` 执行输入、日期筛选、分析、审查循环、渲染和保存。
- 无密钥、无网络的合成样例回放；样例报告显著标注“合成样例”。
- 读取标准化 GitHub 快照，通过 OpenAI 兼容接口生成证据卡。
- 校验结构、原文引用、北京时间边界和重复事件；采集不完整或初始分析异常时退出失败；卡片审查、补查和修订异常时升级待核实。
- 卡片级规则与 LLM 审查、定向补查和 Research 修订已接入真实模式；报告级审查循环默认使用规则和抽取式重组。
- 每次运行生成事件、卡片、结构化报告与 Markdown、运行清单、卡片/报告审查日志和调用 trace。报告均为待审核草稿。
- `sage-daily eval` 提供离线埋错评估及显式启用的 LLM 评估，记录检出、误报、修复和错误放行指标。

新增真实 GitHub 采集：`sage-daily collect` 通过 SAGE 自动检索两个仓库、归档原始响应和事件，并通过 `replay-collection` 离线复核。采集器支持分页、有限重试、搜索拆分和预算控制；`complete` 只表示指定采集计划完成，不表示历史事件绝对全量。

**尚未实现：采集到日报的一体化 `daily` 命令、arXiv 批量发现/采集适配器、v2 证据卡在日报主链的全面接入、策略自动晋升、PR 跨日进展合并、基于影响力的语义排序、模型备用切换、持久化循环恢复、定时调度、Word 导出和发布。** arXiv 定向证据工具已实现；报告重点目前按证据等级和 card_id 确定性排序。精确引用校验不能替代人工事实审核。

**已知限制：** flownet 的 `loop()` 未验证；卡片已拆为 `flatmap` 消息并通过本地反馈边迭代；各算子并行度为 1，parallelism>1、分布式执行和持久化恢复未验证，有界并发尚未实现。报告级 LLM reviewer 可由 Python API 注入，CLI 尚未接入该选项。

- [五阶段项目计划与验收](docs/superpowers/plans/2026-10-28-self-correcting-workflow.md)
- [14 个算子的固定输入输出协议](docs/operator-contracts.md)
- [JSON Schema 与可校验模板索引](examples/workflow/index.json)
- [真实采集与回放验证记录](docs/retrieval-validation-20261028.md)

## 当前算子图

最近核对：**2026-10-28（T13，实际运行 demo 时读取 `env.pipeline`）**。第一张图对应 [`run_pipeline()`](src/sage_vllm_daily/pipeline.py) 及 [`build_card_review_graph()`](src/sage_vllm_daily/review/graph.py) 构建的 `demo` / `run` 流水线，所有算子并行度为 1。实际 pipeline 包含 16 个执行算子和一个 `card_rework` FutureTransformation 占位；`fill_future` 将占位的下游重接到 ResearchAgentNode，因此图中将它表示为反馈边。第二张图是独立执行的 `collect` 前缀，尚未直接连接日报主链。

<!-- 算子图维护入口：改变节点、连接、数据契约、并行度或产物时，在同一个 PR 中同步更新此图、下方说明和核对日期。只画当前已实现并接入的节点。 -->
```mermaid
flowchart TB
    SnapshotSource["SnapshotSource · BatchFunction"]
    SelectDailyEvents["SelectDailyEvents · MapFunction"]
    AnalyzeEvents["AnalyzeEvents · MapFunction"]
    ExplodeCards["ExplodeCards · FlatMapFunction<br/>CardMessage / 零卡标记"]
    ReworkCards["ReworkCards · FilterFunction<br/>相关且启用审查"]
    TerminalCards_1["TerminalCards_1 · FilterFunction<br/>不相关 / 跳过审查 / 零卡"]
    MergeRework["MergeRework · MapFunction<br/>合流与 guard_bug 兜底"]
    ReviewAgentNode["ReviewAgentNode · MapFunction<br/>审查、门控、守卫"]
    TerminalCards["TerminalCards · FilterFunction<br/>passed / escalated"]
    ReworkCards_1["ReworkCards_1 · FilterFunction<br/>in_loop"]
    SearchAgentNode["SearchAgentNode · MapFunction<br/>补查；无 search 问题则透传"]
    ResearchAgentNode["ResearchAgentNode · MapFunction<br/>修订、记日志、round + 1"]
    CollectCards["CollectCards · MapFunction<br/>收齐终态，恢复原事件顺序"]
    RenderDraft["RenderDraft · MapFunction"]
    ReportReviewLoopOperator["ReportReviewLoopOperator · MapFunction<br/>报告级内部循环保持现状"]
    SaveRun["SaveRun · SinkFunction"]

    SnapshotSource -->|snapshot| SelectDailyEvents
    SelectDailyEvents -->|snapshot + events| AnalyzeEvents
    AnalyzeEvents -->|原批次 + cards + trace + budgets| ExplodeCards
    ExplodeCards --> ReworkCards --> MergeRework --> ReviewAgentNode
    ExplodeCards --> TerminalCards_1 --> CollectCards
    ReviewAgentNode --> TerminalCards --> CollectCards
    ReviewAgentNode --> ReworkCards_1 --> SearchAgentNode --> ResearchAgentNode
    ResearchAgentNode -->|"fill_future / from_future: card_rework"| MergeRework
    CollectCards -->|原批次 + review_log，更新 cards| RenderDraft
    RenderDraft -->|原批次 + report_structured + report| ReportReviewLoopOperator
    ReportReviewLoopOperator -->|原批次 + 报告审查字段| SaveRun

    classDef arrSource fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef arrMap fill:#eef2ff,stroke:#6366f1,color:#1e1b4b
    classDef arrFilter fill:#fff7ed,stroke:#ea580c,color:#7c2d12
    classDef arrSink fill:#dcfce7,stroke:#16a34a,color:#14532d
    class SnapshotSource arrSource
    class SelectDailyEvents,AnalyzeEvents,ExplodeCards,MergeRework,ReviewAgentNode,SearchAgentNode,ResearchAgentNode,CollectCards,RenderDraft,ReportReviewLoopOperator arrMap
    class ReworkCards,TerminalCards_1,TerminalCards,ReworkCards_1 arrFilter
    class SaveRun arrSink
```

- **数据粒度：** SnapshotSource 只发一条批次 dict。AnalyzeEvents 仍批内串行分析；ExplodeCards 为每张卡发送 CardMessage，携带 run 上下文引用、每卡 Budget、轮数与守卫历史；无关卡直接走终态分支。CollectCards 对照预期 card_id 集合收齐终态后只发一次原批次，cards 和 review_log 按原事件顺序排列；零卡发送 EmptyBatch 标记。重复终态报错。trace 仍为 run 级共享对象，budgets 字段保持兼容（fixture 为空，预算随消息携带）。完整字段表见[架构说明](docs/architecture.md)。
- **分析方式：** 默认 demo 使用既有规则审查、脚本修订和 fixture 补查，零 token、无网络。真实模式由 ReviewAgentNode、SearchAgentNode、ResearchAgentNode 分别持有代理，共用 run 级 Trace 和随卡 Budget；资源在 finally 中关闭。卡片循环采用 `initial.connect(future).map(MergeRework)` 与 `fill_future(future)`；报告级循环仍在一个 MapFunction 内执行，默认规则审查与 ExtractiveComposer。
- **反馈与终止：** 本地 BFS 队列处理完反馈才读下一条源消息；完成判定依靠预期卡数及唯一 ID，不等待源 StopSignal。五种守卫复用参考循环函数，保留“通过先于内容守卫、补查后立即判枯竭”的顺序。节点异常转 escalated；round 超过 max_rounds + 1 时 MergeRework 记录 guard_bug 并转终态。补查/修订产生的终态经反馈边返回后透传 ReviewAgentNode，不再调用代理。
- **完成边界：** 保存全部分析卡（包含未入选项）；仅相关且自动放行的卡片进正文，pending/escalated 的相关卡进入“待核实”。报告审查升级时输出基于卡片重新组合的安全草稿和升级标记，失败候选留在日志。先写 `.pending` 目录，完成后改名。`draft_ready` 只表示产物写完，`needs_review` 始终保留。
- **采集与研究接线：** GitHub 采集前缀已实现；GitHub PR 和指定版本 arXiv 的定向补查工具已接入 SearchAgent，但 arXiv 批量采集尚未实现。`validate-evidence` 和 `eval` 均为图外独立命令。

`collect` 对应 [`run_collection()`](src/sage_vllm_daily/retrieval/pipeline.py)，三个真实 SAGE 算子均为并行度 1：

```mermaid
flowchart TB
    Request["RetrievalRequest<br/>时间窗、来源、预算"]
    Retrieval["SourceRetrieval · BatchFunction<br/>检索并逐请求归档"]
    Checkpoint["PersistCollectionCheckpoint · MapFunction<br/>保存采集包，发出检查点"]
    Receipt["CollectionReceipt · SinkFunction<br/>校验检查点，结束 collect 模式"]
    Files["采集包与原始响应<br/>manifest.json · snapshot-v1.json"]
    Request --> Retrieval
    Retrieval -->|CollectionBundle| Checkpoint
    Checkpoint -->|CollectionCheckpoint| Receipt
    Checkpoint -.-> Files
    classDef arrSource fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef arrMap fill:#eef2ff,stroke:#6366f1,color:#1e1b4b
    classDef arrSink fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef arrExternal fill:#f3f4f6,stroke:#6b7280,color:#111827
    class Retrieval arrSource
    class Checkpoint arrMap
    class Receipt arrSink
    class Request,Files arrExternal
```

这是目标统一图中可单独执行的采集前缀。后续仍需从检查点连接日报主链。当前尚无 `daily` 命令；`RequireComplete` 已有测试，供后续下游接线；collect 模式允许保存 partial/failed 审计包，由 CLI 返回非零状态。

**维护约定：** 本节是当前执行图的维护入口。每次修改算子、连接关系、输入输出、并行度或产物时，在同一个 PR 中更新图、对应说明及核对日期；未实现的阶段继续通过 issue 跟踪。提交前对照 `run_pipeline()` 检查节点名称、顺序和数据粒度，并在 Markdown 预览中确认完整图没有重叠、裁切或错位。样式类统一使用 `arr` 前缀，避免 `transform` 等通用类名与预览器样式冲突。具体要求见 [协作规则](CONTRIBUTING.md)。

## 日报验收与 v2 证据契约

新增独立的 v2 证据卡，覆盖 PR、论文与文章，多组实验、日期精度和逐结论证据引用。首批 5 个 PR 与 2 篇文章已对照原始来源整理为开发样本，仍需课题组审核。

```bash
sage-daily validate-evidence --input examples/evidence
```

此命令离线验证结构、哈希和引用，不调用模型。现有 `demo` / `run` 仍使用 v1；v2 已用于独立评估和代理接口，尚未接入日报主链。样本不是完整日报或独立保留验收集。

- [日报验收规范](docs/report-acceptance.md)
- [v2 数据契约与兼容边界](docs/evidence-contract-v2.md)
- [7 个真实样本的核验记录](docs/seed-review.md)
- [10 月 23–24 日写作审阅与改写示例](docs/editorial-review-20261023-24.md)
- [周报流程分类与归纳设计](docs/weekly-report-design.md)
- [两日 79 项工作的流程映射](docs/weekly-stage-map-20261023-24.md)
- [可导出的 JSON Schema](schemas/evidence-card-v2.schema.json)

## 快速开始

需要 Python 3.11–3.13。SAGE 核心固定为 `isage==0.3.2.4`，不安装推理引擎，不需要 GPU/NPU。

```bash
git clone https://github.com/intellistream/auto-research-report.git
cd auto-research-report
python -m venv .venv
```

Linux/macOS 激活：`source .venv/bin/activate`。PowerShell 激活：`.\.venv\Scripts\Activate.ps1`。

```bash
python -m pip install -e ".[dev]"
sage-daily demo --date 2026-10-24
```

在仓库根目录运行。预期：5 条合成输入中，3 条属于目标日，1 条补查、重写后放行进入正文，1 条因无进展升级进入“待核实”。终端输出本次草稿路径。无需 API key，也不会联网。

### 自动审查循环

默认在 AnalyzeEvents 之后、RenderDraft 之前逐卡审查，只处理 relevant 卡片。五类守卫分别是连续相同问题、内容振荡、同一证据缺口两次补查无新增定位、单卡资源预算和轮数兜底；优先检查预算，再检查无进展、振荡和上限，补查后立即检查枯竭。两轮相同问题即触发无进展，因而可能先于补查枯竭触发；可通过 LoopGuardConfig 调整无进展阈值独立验证其他守卫。

默认兜底上限为 8 轮，可用 `--max-review-rounds N` 调整。单卡默认预算为 16384 token、16 次工具调用和 120 秒；代理须共享 Budget 并记录实际消耗。已完成的调用恰好达到 token/工具预算允许结束，继续调用由 Budget 拦截；同步调用超时只能在返回后升级。

`--no-review` 只跳过卡片循环，相关卡保留 pending / needs_review，并进入“待核实”；报告循环仍执行。默认 fixture demo 的两条已知合成 ID 分别演示补查条件后放行、故意保留无证据的收益表述后升级；这些测试修改和补充材料不用于真实 PR。真实模式已接入模型审查、补查和修订；补查以目标日结束前一微秒为截止时间，工具错误不会伪装成“未找到证据”。

`review_log.jsonl` 每行对应一张卡的一轮，包含 before（提供给 reviewer 的全新视图）、review_verdict（原判决）、search_outcomes、added_evidence、verdict（含守卫后的最终判决）、after（修订后完整卡片）、usage 和 guard。预算在审查前耗尽时没有 review_verdict。before 不携带研究辩解和审查历史；after 保留完整累计历史。可重新解析 before 并执行 CompositeReviewer 验证离线判决，按 card_id / round 回放修订轨迹。manifest 的 review_rounds、auto_passed_cards、escalated_cards、guard_triggers 记录轮数、计数和守卫分布。

接口位于 `review/loop.py`：

- `Reviewer.review(card, round) -> ReviewVerdict`
- `Searcher.search(card, issues, round) -> tuple[list[EvidenceItem], list[SearchOutcome]]`
- `Researcher.revise(card, issues, evidence) -> card`
- `run_review_loop(card, reviewer, searcher, researcher, guard, budget, *, review_log=None) -> card`

复用 v1/v2 卡片与 rule_review。有待发布声明时，空 claim_checks 不能放行；每条 problem / mechanism / performance 声明须被覆盖。规则层零失败与 LLM 零 blocker/major 是共同条件，且 claim 为 supported 或带明确限制的 partial。无 LLM 的 fixture 模式中，supported 只表示通过可执行规则，不表示语义核验或人工批准。ClaimCheck 缺少 partial 对应的限制引用，因此门控保守要求 limitations 某项包含完整 claim 并附额外限制文字。ReviewIssue 没有 reason 字段，“待核实”展示 claim 中的诊断及 search_hint 或按类型生成的原因。

当前仅接受全新 pending 卡；持久化恢复仍需保存守卫状态。报告循环已接入 RenderDraft 之后，检查模板、分栏、卡片事实投影、限制及重点顺序。它不补查、不改卡片，因而没有补查枯竭守卫。CLI 默认规则审查；Python 调用方可通过 `report_reviewer` 注入 LLMReportReviewer，通过 `report_composer` 注入重组器。详见[审查流程、日志与失败语义](docs/architecture.md)。

### 埋错评估

```bash
sage-daily eval --suite examples/eval --mode fixture
```

默认离线评估使用 5 张开发对照卡及 16 个埋错变体，输出 `outputs/eval/fixture/eval_report.md` 和 `eval_results.jsonl`，已有结果另备份为 `eval_results.previous.jsonl`。报告按错误类型统计初审检出率，并分别记录 gold 误报率、修复后放行率、错误放行率、轮数、成本和守卫分布。退出 0 表示完成且没有可比回归，不代表质量验收通过。`gold` 尚未获课题组人工接受；fixture 修订可恢复对照分析，不能证明真实模型修订质量。LLM 评估仅在显式 `--mode llm` 时启用，详见[评估口径与样本限制](examples/eval/README.md)。

## 自动采集与回放

```bash
# 采集不调用模型；GitHub 凭据可配置在 GITHUB_TOKEN。
sage-daily collect --date 2026-10-27 --output collections

# 可指定精确窗口和预算；超预算明确保存 partial 并返回退出码 2。
sage-daily collect --start 2026-10-28T01:00:00Z --end 2026-10-28T02:00:00Z --max-records 4

# 校验原始响应哈希，并离线重复规范化。
sage-daily replay-collection --input collections/2026-10-28/collect-RUN_ID

# 重新生成各算子的 JSON Schema 和合成模板。
sage-daily export-workflow-contracts --output examples/workflow
```

每次采集包含 `collection.json`、原始响应及请求账本、记录/事件/材料 JSONL、覆盖与失败清单。详细字段及日期依据见 [算子协议](docs/operator-contracts.md)。默认匿名 API 额度较低；完整日期可能需要令牌和更高的显式预算。原始材料默认不进入 Git。

## 使用模型接口

默认模型：`Qwen/Qwen3.5-35B-A3B`。默认 A100：`https://a100-engine.sage.org.ai/v1`；备用 A6000：`https://a6000-engine.sage.org.ai/v1`。

由开发者将自己的个人密钥放入当前进程的 `SAGE_CODEX_API_KEY` 环境变量。密钥不得进入 Git、命令参数、样例或日志。`.env.example` 仅说明变量，CLI 不会自动加载 `.env`。

```bash
# 使用真实模型分析合成输入，输出仍标注合成样例。
sage-daily demo --date 2026-10-24 --analyzer llm --backend a100

# 分析采集同学提供的真实快照。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a100

# 手动切换备用；不会自动重复请求。
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a6000
```

`SAGE_DAILY_BASE_URL` 如已设置，会覆盖 `--backend` 对应地址；切换备用前需清除该覆盖。只向你信任的 HTTPS 服务发送个人密钥。

默认每次最多分析 20 个窗口内事件，每个模型请求最多 1536 输出 token；超过条目数会明确失败，不会悄悄截断。确认调用预算后可设置 `--max-events`。当前逐条串行调用、关闭思考模式，拒绝截断、非 JSON、未正常完成或证据引用不匹配的输出。

## 开发检查

```bash
python -m pytest
ruff check .
ruff format --check .
```

CI 只使用合成样例和模拟 HTTP 响应，不需要个人密钥，不调用共享推理服务。手动 Demo 工作流可生成报告 artifact；尚未设置定时任务。

## 分工与资料

以下保留原分工与验收方向，其中采集、审查和评估的部分任务已完成，当前实现状态以上文为准；具体负责人姓名确定后替换 A / B / C。三人均覆盖 vLLM 和 vLLM-Ascend，按流水线模块协作。

### 同学 A：采集与归档

**输入：** 仓库列表、报告日期和采集范围。**输出：** 符合 `Snapshot` 契约的 JSON、原始 API 响应和采集记录。主修改目录为 `src/sage_vllm_daily/collectors/`。

1. **打通 GitHub 读取。** 读取两个仓库的 PR，提取标题、正文、链接、创建/合并时间和当前状态；先为每个仓库提供可核验样本。
2. **定义事件和时间。** 区分新建、合并、关闭与实质更新；生成稳定 `event_id`；按北京时间取窗口，保留发生时间和抓取时间。
3. **补齐证据。** 获取分析所需的评论、评审和代码变更片段，记录来源及时间；补采历史日报时，避免把截止时间之后的材料混入当天证据。
4. **处理采集异常。** 完成分页、限流处理、有限重试、搜索截断检测和失败记录；缺页或请求失败时标记 `collection_complete=false`。
5. **交付可回放数据。** 保存原始响应和标准化快照，提供离线转换方式及去重、时间边界、失败场景测试。

**验收重点：** B 能直接读取快照；C 能据完整性标记判断是否继续；任何条目都能回到原始证据；相同事件不重复出现。

### 同学 B：筛选、证据卡与质量评估

**输入：** A 的标准化快照，以及负责人审核过的样本。**输出：** 证据卡、筛选理由、标注集和质量评估结果。主修改目录为 `src/sage_vllm_daily/analyzers/`。

1. **建立判断标准。** 明确哪些改动值得进入性能日报，统一 KV cache、调度、量化、算子、通信、内存等分类，记录不入选的原因。
2. **制作人工标注集。** 从共同核验的 5 个 PR 开始，扩展到约 30 条；覆盖无关改动、无数字、微基准、端到端结果、性能回退和未合并条目。
3. **完善证据抽取。** 用中文解释瓶颈和机制，保留原文引用；区分作者报告与本项目复现，记录硬件、模型、工作负载、基线和限制。
4. **校验性能结论。** 推进数字、单位、比较对象和测试层级的结构化表达；缺失信息留空，不把算子提速推成服务吞吐提升或 Ascend 收益。
5. **评估和排序。** 在保留的验收样本上统计漏选、误选、数字错误和证据错误；给重要条目排序，并提供可解释的理由。

**验收重点：** 关键结论能定位到证据；无数据时不生成收益数字；状态和来源保持原始记录；重要条目召回以 90% 为起步目标，同时报告样本数与误选情况。

### 同学 C：SAGE 集成、运行与报告交付

**输入：** A 的快照、B 的分析接口和报告口径。**输出：** 可执行流程、日报草稿、运行清单和部署说明。主修改 `pipeline.py`、`reporting.py`、`cli.py`、`config.py` 及 `.github/workflows/`。

1. **接入真实数据。** 将 A / B 模块串入现有 SAGE 数据流，保留离线演示；检查数据契约，明确每一步的失败位置。
2. **管理模型调用。** 记录模型、参数、耗时和 token 用量；增加调用预算与有界并发，定义超时、限流和备用入口切换规则。
3. **完善报告呈现。** 按 B 的重要性结果组织条目，展示问题、机制、证据、条件、限制和来源；按约定合并同 PR 进展，并记录未展开条目的数量。
4. **保证运行可追溯。** 保存输入摘要、代码/提示词版本和逐条结果；区分成功、部分失败和失败，设计恢复与重跑，避免把失败当作“今日无更新”。
5. **部署每日草稿。** 在约定环境配置定时运行、日志和保留策略；连续观察 5 天，整理运行记录、错误说明和人工审核入口。

**验收重点：** 一条命令运行；无密钥的 CI 保持通过；失败有明确记录；重跑不会重复交付；生成内容保持待审核，发布由负责人决定。

### 项目负责人：口径、接口与验收

- 组织核验首批 5 个真实 PR，确定日报样稿、统计范围和证据标准。
- 确定运行环境、模型调用预算和报告交付时间，协调跨模块依赖。
- 审核共享 `schemas.py` 的变更；A 负责原始事件字段，B 负责分析字段，C 负责运行记录，涉及的同学共同检查兼容性。
- 每周检查一次真实日报的漏报、误报与修改时间；根据证据决定是否进入连续运行或发布阶段。

| 检查点 | A 交付 | B 交付 | C 交付 |
| --- | --- | --- | --- |
| 第 1 天 | 两仓库的字段映射和样本计划 | 5 个共同样本的标注规则 | 跑通现有演示，确认输入/输出契约 |
| 第 3 个工作日 | 可被读取的真实快照 | 5 个 PR 的证据卡 | 真实快照到日报草稿的完整演示 |
| 第一周末 | 采集异常测试和回放数据 | 标注集初版及错误统计 | 运行清单、错误处理和报告联调 |
| 第二周末 | 每日采集与补采记录 | 独立样本验收和每日抽查 | 连续 5 天运行记录及交付说明 |

上述计划以每人每周约 10–15 小时为参考，具体任务顺序、交接材料和验收方法见 [详细任务书](docs/student-tasks.md)。公共契约见 [架构与接口](docs/architecture.md)，提交要求见 [协作规则](CONTRIBUTING.md)。

## 上游参考

- [SAGE](https://github.com/RIDE-Lab/SAGE)：数据流运行时。
- [vLLM](https://github.com/vllm-project/vllm) 与 [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)：目标信息源。
- [Qwen 模型说明](https://huggingface.co/Qwen/Qwen3.5-35B-A3B)：模型接口与思考模式参数。

本仓库未收录个人密钥、群聊记录或既有研究材料。开源范围与许可证由项目负责人另行确定。
