# Auto Research Report

基于 SAGE 的 vLLM / vLLM Ascend 推理性能优化日报工具。v2.0 按北京时间自然日筛选两仓当天合入的 PR，按合入版本取材、逐卡审查，生成十一章 Word。每条 PR 写「问题、优化方法、效果与边界」，第一章归纳当天主要工作。日报发前复核关键选题和事实。

## 接口文档与示例同步（强制）

**每次修改都必须核对并在同一PR完整同步受影响算子的接口文档和使用示例。新增、修改、重命名或删除算子时，必须逐项核对全部相关说明、案例、公共结构、索引和交接记录，不得遗漏或先提交后补；未完整同步的变更不得合入，也不得视为交接完成。**

具体文件清单、完整性要求与提交前必查表见[算子文档与示例维护规范](docs/operators/maintenance.md)。无需改动的项目也必须给出具体文件和核对依据，不能用一句“不涉及文档”跳过。本要求只覆盖文档与示例同步。

## 当前能力

- **SAGE 数据流**：编排采集、卡片分析与审查。审查、补查、重写是独立算子，返工卡沿反馈边回到下一轮审查。
- **自动审查与放行**：规则审查（零 token）+ LLM 审查；两层都没有 blocker / major 才放行。五种守卫防止死循环：连续相同问题、内容振荡、补查无新证据、单卡预算、轮数上限。直接写作路径对实际入稿文字另做原文核对，待处理原因记录在运行台账。
- **定向补查**：按审查问题读取 GitHub PR 的 diff、评论、关联 issue，以及 arXiv 论文的章节和表格。
- **兼容采集入口**：`collect` 可采集 GitHub PR 与 arXiv 论文（GitHub 只发现**报告窗口内合并**的 PR，半开区间，默认 `Asia/Shanghai`），共享预算、归档和离线回放；`run --collect` 已可采集并分析 GitHub 事件，arXiv 论文尚未进入日报主链。使用方式见[兼容说明](docs/compatibility/collect.md)。
- **可追溯**：每次运行保存证据卡、结构化报告、逐轮审查日志和模型调用 trace。
- **评估**：`sage-daily eval` 用开发对照样本和埋错变体，统计检出率、误报率和错误放行率；对照样本仍待课题组审定。

所有输出都是**待人工审核的草稿**。精确引用校验不能替代事实审核。

## v2.0 生产日报算子架构

核对基线为 [`v2.0`](https://github.com/intellistream/auto-research-report/releases/tag/v2.0)（2026-11-12）。下图对应[启动指南](docs/daily-report-v2.0.md)中的完整运行命令，包含取材筛选、卡片审查及 `--direct-reader-writing` 的原生组稿。

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "nodeSpacing": 28, "padding": 10}}}%%
flowchart TB
    Start["生产入口<br/>sage-daily run"]
    Plan["当日合入检索与取材筛选<br/>SearchEvents.prepare_collection"]
    Archive["完整取材与归档<br/>SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt"]
    Prepare["按 PR 回放并绑定版本<br/>SearchEvents"]
    Analyze["首次分析与拆卡<br/>AnalyzeEvents → ExplodeCards"]
    Review["逐卡审查<br/>ReviewAgentNode"]
    Rework["定向补查与修订<br/>SearchAgentNode → ResearchAgentNode"]
    Save["汇总终态并保存卡片和回执<br/>CollectCards · RenderDraft<br/>ReportReviewLoopOperator · SaveRun"]
    Write["三栏写作及独立原文核对<br/>run_daily_report · ModelGenerator"]
    Export["分章、首章归纳与导出<br/>十一章 Word · Markdown · 运行台账"]

    Start --> Plan --> Archive --> Prepare --> Analyze --> Review
    Review -->|需要返工| Rework
    Rework -. card_rework .-> Review
    Review -->|本卡结束| Save
    Save --> Write --> Export

    classDef arrSource fill:#eff6ff,stroke:#60a5fa,color:#1e3a8a
    classDef arrAgent fill:#fffbeb,stroke:#fbbf24,color:#92400e
    classDef arrSink fill:#ecfdf5,stroke:#6ee7b7,color:#065f46
    class Start,Archive arrSource
    class Analyze,Review,Rework,Write arrAgent
    class Export arrSink
```

| 阶段 | 职责与产物 |
| --- | --- |
| [检索与筛选](docs/operators/input/search-events.md) | 按北京时间自然日确认两仓合入 PR。相关性、往期对照、取材初选、全日终筛与归档补证形成 `selection-plan.json`。 |
| [取材与分析](docs/operators/analysis/analyze-events.md) | 按选中名单归档证据及版本差异，回放为 PR 分析输入，每个 PR 生成一张卡片。 |
| [卡片审查与保存](docs/architecture.md#兼容快照链的算子接线) | 规则和模型逐卡审查。需返工的卡片定向补查并重审。达到轮数或预算限制时保留结果和失败原因，汇总后写入 `cards.jsonl` 及运行日志。 |
| [正文与 Word](docs/daily-report-assembly.md) | 从已保存的卡片和同批归档起草、核对标题及三栏。首章使用全部实际入稿条目。导出 `daily-report/report.docx`、Markdown 和核对台账。可从同源检查点续跑。 |

在线筛选计划在 SAGE 采集图之前生成。`SaveRun` 完成后由顶层编排调用 `run_daily_report()`。可用 `run --collection` 从已有采集包开始，也可用 `assemble-report` 直接续跑已有卡片的组稿。见 [`run_pipeline()`](src/sage_vllm_daily/orchestration/daily.py) 和 [`run_daily_report()`](src/sage_vllm_daily/orchestration/daily_report.py)。

## 当前算子图

下图记录 `run --input` 的兼容快照链。**从左向右阅读：读取快照 → 分析事件 → 逐卡审查 → 汇总出稿。** 下方是补查、重写后返回审查的路径，上方是关闭审查或空批次时的旁路。

这里的**算子**是数据处理节点，例如筛选、分析或审查。**卡片**是一个结构化分析记录：旧快照链中对应事件，采集包链中对应 PR，并保留该 PR 当日全部入选事件及所分析 base/head 版本；多张卡片最终汇总成一份日报。

最近核对 **2026-11-06**。下图展示以快照为输入且未开启 `--daily-report` 的执行路径，共 16 个执行算子、17 条连接，当前并行度为 1。使用旧的卡片写作路径时，在 `CollectCards` 与 `RenderDraft` 之间插入 [`WriteReportCards`](docs/operators/report/write-report-cards.md)。v2.0 推荐的直接写作路径见上方生产图。实际接线见 [`run_pipeline()`](src/sage_vllm_daily/orchestration/daily.py) 和 [`build_card_review_graph()`](src/sage_vllm_daily/orchestration/review.py)。

<!-- 算子图维护入口：改变节点、连接、数据契约、并行度或产物时，在同一个 PR 中同步更新此图、下方说明和核对日期。只画当前已实现并接入的节点。 -->
![当前算子图：主流程从左向右，旁路在上、返工循环在下](docs/images/current-operator-graph.svg)

[查看高清矢量图](docs/images/current-operator-graph.svg)

<details>
<summary>展开兼容快照链的 Mermaid 源码</summary>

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

图例：蓝色为数据源，浅灰色为确定性处理，浅黄色为分析 / 审查节点，橙色六边形为过滤算子，绿色为输出。点击“查看高清矢量图”可放大查看完整算子名。

- **首次分析与拆卡**：默认快照链逐事件分析；采集包链先按 PR 聚合事件，再对每个 PR 的选定版本分析一次。`ExplodeCards` 随后拆成单卡消息，每张卡分别记录审查轮数、预算和历史。
- **审查入口**：`MergeRework` 汇合首次进入的新卡和重写后返回的卡，将它们逐条交给审查算子；它不合并卡片内容，也不等待两张卡配对。
- **审查与返工**：通过审查的卡片结束循环；需要修改的卡片经过定向补查、重写，再回到审查入口。达到轮数或预算限制、反复无进展，或审查代理发生异常时，卡片会被“升级”（`escalated`），即停止自动返工并保留问题供人工核实。
- **所有卡片默认都审查**：包括初次被判断为“不相关”的卡片。审查确认不相关后不进入正文；发现误判则重新分析；无法确认时进入“待核实”，标注“不相关判定存疑”。只有显式关闭卡片审查或空批次走上方旁路，跳过审查不等于自动放行。
- **汇总与报告审查**：`CollectCards` 收齐卡片并恢复输入分析单元的顺序，然后组稿。报告级审查在 `ReportReviewLoopOperator` 内部循环，CLI 默认只用规则审查；自动放行也不替代最终人工审核。
- **保存产物**：输出 `report.md`、`report.json`，同时保留事件、卡片、两层审查日志、调用轨迹和运行清单。文件先写入 `.pending` 目录，完整写入后改名。详细字段及失败处理见[架构文档](docs/architecture.md#输出与失败语义)。

`run --collection` 与 `run --collect` 都用 `SearchEvents` 取代上图前两个节点（快照读入与按日筛选）：前者复用已有归档，后者先跑一次 `collect` 链再回放。默认快照链不变，故图中未新增节点；旧命令与迁移边界见[Collect 兼容说明](docs/compatibility/collect.md)。

- **来源适配器在 `SourceRetrieval` 内部**，不是新算子：`collect_sources()` 按 `request.sources` 顺序串行调用 GitHub / arXiv 适配器，两者共用一个 `BudgetLedger`、一个 sha256 blob 库和一个 `raw/index.jsonl`。单个来源失败只产生该来源的 `Failure` 与 `SourceOutcome`，不吞掉另一来源的已得证据；聚合状态为全 complete → complete、全 failed → failed、其余 partial。
- **标准产物差异**：GitHub 复用 `snapshot-v1.json`；arXiv 记录只写入 `collection.json`，不伪装成 `RawEvent`。`manifest.json` 的 `source_protocols` 记录每个来源的协议版本，`collection.json` 与 manifest 的 `schema_version` 必须一致，旧 1.0 归档仍可读取与回放。
- **arXiv 缓存**：`--cache-dir`（默认 `<output>/.cache/arxiv`）保存成功且可解析的 Atom；命中时沿用原始 `captured_at`、另记 `reused_at`，不计网络请求但仍计页数与字节；`--offline-cache` 下未命中即失败。

### 采集入口（可选，不在上图中）

`run --collection` 与 `run --collect` 用 `SearchEvents` 替换上图的**读入快照 → 筛选·去重**两个节点，其余分析、审查、出稿复用同一条链。下图展示已接线的独立采集入口，最近核对 **2026-11-06**。

```mermaid
flowchart LR
    SourceRetrieval["<b>采集</b><br/>SourceRetrieval"] --> PersistCollectionCheckpoint["<b>保存归档</b><br/>PersistCollectionCheckpoint"] --> CollectionReceipt["<b>回执</b><br/>CollectionReceipt"]
    Bundle["已验证采集包<br/>CollectionBundle"] --> SearchEvents["<b>筛事件 · 聚合 PR · 取证</b><br/>SearchEvents"] --> AnalyzeEvents["<b>每 PR 一次首次分析</b><br/>AnalyzeEvents"]
```

- `run --collect` 先跑上排采集链（GitHub 仅发现当日合并的 PR，逐个用详情 `merged_at` 复核），并默认归档 `/files` 的真实 patch 片段，再回放归档交给 `SearchEvents`；`run --collection` 直接复用已有归档，旧归档没有 patch 时会在 PR 版本字段中明确标记。
- 归档不是 `complete` 时入口拒绝出稿，不会静默生成草稿。

**维护约定**：修改算子、连接、输入输出、并行度或产物时，同步对应的生产图或兼容图、说明和核对日期，并在 Markdown 预览中检查布局。样式类统一用 `arr` 前缀。详见 [协作规则](CONTRIBUTING.md)。

## 快速开始

生产日报见 [v2.0 启动与发布](docs/daily-report-v2.0.md)，包含安装、模型配置、完整运行和 Word 交付。

需要 Python 3.11–3.13。SAGE 核心固定为 `isage==0.3.2.4`，不需要 GPU/NPU。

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

无需密钥、不联网、零 token。预期：5 条合成输入中 3 条属于目标日；1 张卡被打回、补查重写后放行进入正文，1 张因连续相同问题升级到“待核实”，1 张不相关卡经审查确认不相关（不进正文）。

## 使用真实模型

GitHub 的 `run --collect` 现在默认先确认报告日范围、筛选性能相关性，再补齐选中 PR 的缺失材料。可用 `--reuse-collection PATH` 复用现成或中断归档；不再默认先对全部候选完整取材。范围、筛选理由与缓存边界见 [SearchEvents 分阶段取材](docs/search-events-planning.md)。`--search-scope all` 显式选择全量详细取材，旧 `--performance-candidates N` 保留为兼容限额策略。

默认后端 `longcat`、模型 `LongCat-2.5`，HTTP 基地址为 `https://api.longcat.chat/openai/v1`。密钥只从 `LONGCAT_API_KEY` 环境变量读取，CLI 不会读取 `.env`。旧 Qwen 后端可显式选择 `--backend a100` 或 `--backend a6000`，使用独立的 `SAGE_CODEX_API_KEY`。迁移时清理旧 `SAGE_DAILY_MODEL` 和 `SAGE_DAILY_BASE_URL` 覆盖；详见 [LongCat 配置与验证边界](docs/longcat.md)。

```bash
# 真实模型分析合成输入（输出仍标注合成样例）
sage-daily demo --date 2026-10-24 --analyzer llm --backend longcat

# 分析真实快照；真实运行建议显式放宽每卡预算（见下）
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend longcat \
  --max-tokens-per-card 200000 --max-seconds-per-card 900
```

**每卡预算**：默认 16384 token、16 次工具调用、120 秒。此前 Qwen 实测每卡约 50–80k token（不是 LongCat 实测）、30–40 秒，默认值会让多数卡因预算升级，所以真实运行需显式放宽（`--max-tokens-per-card`、`--max-tool-calls-per-card`、`--max-seconds-per-card`）。轮数兜底默认 8，可用 `--max-review-rounds` 调整；`--no-review` 跳过卡片审查。默认每次最多 20 个事件（`--max-events`），超过会明确失败。`SAGE_DAILY_BASE_URL` 会覆盖 `--backend`。

## 评估与证据校验

```bash

# 离线评估（零 token）；--mode llm 用真实模型
sage-daily eval --suite examples/eval --mode fixture

# 离线校验 v2 证据卡
sage-daily validate-evidence --input examples/evidence
```

评估口径和样本限制见 [评估说明](examples/eval/README.md)。

## 开发检查

```bash
python -m pytest
ruff check .
ruff format --check .
```

CI 只使用合成样例和模拟 HTTP 响应，不需要密钥，不调用推理服务。

## 当前欠缺与分工

代码入口与迁移说明见[项目目录与依赖边界](docs/contributing/project-layout.md)：`orchestration/` 组装生产流程，`operators/` 实现各段算子，`contracts/` 定义交接数据，`devtools/` 提供离线调试与协议导出。旧 `workflow/` 仅保留兼容导出。

协作开发从[四段工作流指南](docs/contributing/workflows.md)进入。`orchestration/daily.py` 集中组装搜索/输入准备、首次分析、审查/修订、报告四段；实际节点分别位于 `operators/`，业务交接模型在 `contracts/stages.py`，运行时资源位于 `runtime/`。MingXuan 与 shiwen 共同负责 SearchEvents、AnalyzeEvents，Ruicheng 牵头与 Zhe、Changwu 负责 Agent 环路，ziao 负责报告组稿，具体交接见[职责表](docs/contributing/ownership.md)。搜索阶段有两条入口：`run --input` 走标准快照（`SnapshotSource → SelectDailyEvents`），`run --collection` / `run --collect` 走 `SearchEvents`（事件筛选 → 同批次按 PR 聚合 → 选择版本及证据）。arXiv 论文尚未进入首次分析。

新增[离线调试入口](docs/offline-debugging.md)：`sage-daily debug --stage search|analysis|review|report|all` 可按标准 JSON 独立运行子流程；`sage-daily debug --node AnalyzeEvents` 调用已有节点案例。默认不联网，各阶段 JSON 不含运行时预算和连接，重放不能当作生产断点恢复。

图执行中的每卡时间预算改为累计活动处理时间，等待其他卡不计入；首次分析失败保存已完成卡和安全错误记录到本次运行的 `.failed` 目录，停止正常出稿。具体契约和失败语义见[阶段交接说明](docs/contracts/stages.md)。

真实模型评估（2026-10-28，Qwen3.5-35B-A3B，21 例）：最近一次运行中，**错误放行 0/16**，首轮检出埋错 15/16，打回后放行 4/16，正确卡被误打回 3/5；已有 6 次运行的错误放行均为 0。样本量较小，这些结果尚不足以证明实际日报中的稳定表现。当前重点是提高修复后放行率、打通每日运行，并扩大经人工审定的评估样本。

| 方向 | 当前欠缺 | 完成标志 |
| --- | --- | --- |
| **采集（A）** | ① `run --collect` 已串联采集、回放与日报，但尚无一次完整真实采集到日报的端到端验证。② arXiv 已能按日批量发现并与 GitHub 共用一份 `CollectionBundle`，但论文尚未进入日报首次分析；双来源的完整真实运行仍受匿名 GitHub 额度与 arXiv 限流制约，尚无一次双来源全 complete 的实跑记录。③ 同一 PR 的跨日进展没有合并。 | 验证一次真实采集到日报草稿；论文进入每日来源；采集缺口有明确记录 |
| **分析与评估（B）** | ① 重写成功率低：最近一次 119 次修订中 86 次失败（模型给出与原文相同的文本 28 次；条件其实在证据里，却试图记为“来源未说明” 17 次；记录“来源未说明”时漏写条件名 14 次）。② 正确卡误报 2–3/5，且同一张卡在不同运行中结果会翻转，目前只有单次运行数据。③ 只有 5 张 gold 卡，尚未经课题组审定；vllm-62850 的 gold 卡 `model` 应标注“不适用”。④ 日报主链仍用 v1 证据卡，v2 只用于评估；v2 卡被判“误判为不相关”时生产 Research 还不能重新分析，只能升级到“待核实”（离线评估中这一路径由脚本化 fake 完成，真实能力未验证）。⑤ “不相关”审查尚未用真实模型评估过，会给每张不相关卡增加一次审查调用。 | 修复后放行率明显提高且错误放行保持 0；约 30 张经审定的样本、多次运行的指标区间；主链切换到 v2 |
| **集成与交付（C）** | ① 真实运行偏慢偏贵（约 50–80k token、30–40 秒/卡），全部串行，没有有界并发；默认预算偏小。② 节点异常仍会导致少量漏检（本次 1 例）。③ 没有持久化恢复、备用后端自动切换、定时调度。④ 报告级 LLM 审查 CLI 未接入；重点排序只按证据等级；Word 导出和发布未做。 | 一份真实日报在可接受时间内完成；中断可恢复；每日定时产出草稿 |
| **负责人** | 人工审核入口仍只是 `needs_review` 标记：没有“谁审核、改了什么、发布哪一版”的记录；日报验收口径与模型调用预算待定。 | 审核记录可追溯；每周统计漏报、误报与人工修改时间 |

尚未验证：`parallelism > 1`、FlowNet `loop()`、分布式执行。

## 资料

- [开发文档与算子接口手册](docs/README.md)：五类算子、输入输出、离线示例、模板与维护责任
- [架构、数据契约与失败语义](docs/architecture.md)：审查循环、日志字段、守卫顺序的完整说明
- [算子输入输出协议](docs/operator-contracts.md) · [JSON Schema 索引](examples/workflow/index.json)
- [日报验收规范](docs/report-acceptance.md) · [v2 证据契约](docs/evidence-contract-v2.md) · [真实样本核验记录](docs/seed-review.md)
- [评估口径与样本限制](examples/eval/README.md) · [采集与回放验证记录](docs/retrieval-validation-20261028.md)
- [原分工任务书（2026-10-27，部分已完成）](docs/student-tasks.md) · [协作规则](CONTRIBUTING.md)

## 上游参考

- [SAGE](https://github.com/RIDE-Lab/SAGE)：数据流运行时。
- [vLLM](https://github.com/vllm-project/vllm) 与 [vLLM-Ascend](https://github.com/vllm-project/vllm-ascend)：目标信息源。
- [Qwen 模型说明](https://huggingface.co/Qwen/Qwen3.5-35B-A3B)：模型接口与思考模式参数。

本仓库不收录个人密钥、群聊记录或非公开研究材料。开源范围与许可证由项目负责人另行确定。

## 已交付 Card 的十一章日报初版

全日运行可显式启用 `run --one-event-per-work --continue-on-analysis-error --daily-report`：前者在日期/截止时间筛选后，每个仓库 PR 只分析最新事件，`--max-events` 此时按工作数计；完整输入保留在 `snapshot.json`，合并映射与原始事件数写入 `search.json`。该模式仍保持每卡 8000 字符上限，仅将全批证据容量扩展到所选工作数乘以每卡上限，避免先到事件用尽全局额度。

`--continue-on-analysis-error` 保留成功卡片进入原审查图；初始失败不伪造卡片，也不放宽审查规则。失败 checkpoint 和 trace 留在同名 `.failed` 目录，运行根目录及日报目录均写出 `analysis-failures.json`，独立 diagnostics.json / diagnostics.md 保留全部失败事件与错误类型，Word 开篇仅显示中文数量。存在初始失败时根报告为 `partial_draft` 且报告审查升级；日报有可用卡片时为 `partial_draft`，全部无可用卡片时为 `no_cards`。默认仍遇初始分析失败即停止。单独重新组装时可传 `assemble-report --analysis-failures PATH` 保留该范围说明；卡片本身不变。

`run --daily-report` 使用 LongCat 完成分析、审查、分步写作与组稿，按参考日报的十一章模板导出 Markdown 和 Word。`assemble-report --input cards.jsonl --date YYYY-MM-DD --model` 可从已有卡片单独组稿，严格校验相邻 `writing-audit.json` 中绑定输入和正文的凭据，也可通过 `--writing-audit PATH` 指定。正文按「问题」「优化方法」「效果与边界」组织。需要核查的条目仍进入对应的一、二级标题，条目末尾附「需要人工核查。」。写作诊断保存在 `diagnostics.json` 和 `diagnostics.md`。详见[运行说明](docs/daily-report-assembly.md)和[交接契约](docs/contracts/agent-report-handoff.md#2026-11-04-生产链集成)。

当前输入0.2、报告0.4、冻结响应0.3；分类 inference-v2 拆分“九 输出返回与状态更新”“十 资源回收与缓存保留”，论文顺延十一章。开发阶段统一使用新版分类、输入和报告，不提供旧分类的读取、迁移或历史字段。全部展示工程编号跨图恰好一次，待审核工程条目同样填入唯一位置，论文不填执行图；输入的跨条目引用使用稳定PR身份。中文展示标题统一用于两种导出、JSON和归纳，原题独立保留；只补标题不改正文，失败写入 titles.json 并标记 partial_draft。实时组稿对导语与归纳增加事实核对，待核查字段按原文逐栏核对并定向修正，冻结响应保存最终展示替换。分组、标题、导语及归纳仍需语义验收，详见运行说明中的已知限制；当前保持Draft。

2026-11-03，图片与图题居中、动态章首导语及精简开篇归纳的当前实测效果经用户确认为初版基准。2026-11-04 已加入真实上游适配；模型能力限制继续保留；固定离线案例仍用于程序回归，不替代真实模型质量验收。
