# Auto Research Report v3.0

基于 [SAGE](https://github.com/RIDE-Lab/SAGE) 的推理性能研究报告工具。支持按日生成 vLLM / vLLM-Ascend 优化日报，也支持围绕自定义主题检索近期 PR 和 arXiv 论文，整理相关进展与待验证的研究缺口。分析、补查、审查和写作保留来源与运行记录，报告交付前仍需人工复核。

[日报网站](https://workbench.sage.org.ai/) · [研究查询 API](docs/research-query-api.md) · [开发文档](docs/README.md) · [项目现状与验收入口](docs/project-baseline.md)

## 算子架构

<a id="v30-生产日报算子架构"></a>

### 日报生成算子架构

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

2026-12-18 收尾产物核对：完整 `run --daily-report` 成功返回前另写 `daily-report-result.json`，绑定父、子清单的原始字节摘要并登记四项导出结果，成功路径不再回写父清单。这是既有组稿后的结果索引，不新增 SAGE 节点、连接或并行度，也不替代发布校验；两份算子图保持原接线。[契约与最小只读示例](docs/contracts/report-and-artifacts.md#daily-report-result)。

检索与筛选按运行影响、证据和往期增量决定完整取材名单。分析与审查以归档绑定的 PR 版本或 arXiv 版本为依据，需返工的卡片走定向补查。论文首次分析以归档摘要为必需证据：问题写成陈述句，优化方法按 `Key idea` 与编号 `Design` 组织，效果只引用实验或结论材料。组稿读取卡片和同批归档，独立核对实际入稿文字，再按入稿条目写首章。

Reader 合同以来源、最终四字段和历史告警绑定的 `ReaderReceipt / PublicationDecision` 记录发布资格，输出 `reader-receipts.json / publication-decisions.json`。直接读者写作达到完整草稿率门槛（默认 85%）即可交付全部已写草稿和四件套；未通过审读的完整草稿保留待审标记，原收据不升级。待核项统一列入 `review-checklist.json`，交付 `complete_with_pending`，不自动发布。`assemble-from-checkpoint` 可在新目录零模型调用续装失败检查点。指定 PR 的轻量复审仍使用 `validate-reader-once`；[合同与离线样例](docs/daily-report-assembly.md)。这些是既有阶段内部守卫和独立工具，图中节点、连接与算子类计数不变，维护职责沿用原登记。

[筛选配置与历史索引](docs/operators/input/search-events.md) · [架构与数据契约](docs/architecture.md) · [日报组稿接口](docs/daily-report-assembly.md)

### 智能查询处理架构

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

智能查询由 [`topics/`](src/sage_vllm_daily/topics/) 中的 API、持久任务队列和工作流函数驱动。初稿前补查与审稿后补查共用最多两轮额度，审稿后最多修订一次。报告完成保存与审稿通过分别记录；来源或模型不完整时保留材料和局限说明。

## 快速开始

以下命令面向当前 **v3.0**，使用最新 `main`。需要 Python 3.11 或以上，CI 覆盖 Python 3.11 / 3.13、Linux / Windows；不需要 GPU 或 NPU。复现历史发布版请使用 [v2.0 标签](https://github.com/intellistream/auto-research-report/releases/tag/v2.0)和[对应安装指南](docs/daily-report-v2.0.md)。

```powershell
git clone --branch main https://github.com/intellistream/auto-research-report.git
Set-Location auto-research-report
python -m venv .venv
& .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[report,api]"
```

Linux / macOS 激活虚拟环境使用 `source .venv/bin/activate`。Linux 生成中文图和报告需安装 Noto CJK 字体，例如 Debian / Ubuntu 的 `fonts-noto-cjk`。私有仓库需先配置 GitHub 访问权限。

先用合成数据离线试跑，无需密钥、不调用模型：

```powershell
sage-daily demo --date 2026-10-24
```

### 模型与凭据

在当前终端通过环境变量配置 `GITHUB_TOKEN` 和 `OPENCODE_GO_API_KEY`。CLI 不自动读取 `.env`，[`.env.example`](.env.example)仅用于说明配置项。

日报默认使用 OpenCode Go 付费版 `deepseek-v4.1-flash`，关闭思考模式。省略 `--backend` 时读取 `SAGE_DAILY_BACKEND`，未设置则选择 `opencode-go`；下面显式指定后端。也可选择 `longcat`，使用独立的 `LONGCAT_API_KEY`，详见 [LongCat 配置](docs/longcat.md)。

可选启用[自有 9470 Flash 主通道与 OpenCode 容灾](docs/daily-flash-9470.md)：只有独立 Key 与显式开关同时配置才生效，Kimi 和深研路由保持原样。

## 日报生成

### 功能

日报按北京时间自然日追踪 vLLM、vLLM-Ascend 当天合入的 PR，以及指定查询下当天首次提交的 arXiv 论文，支持纯 PR、纯论文和混合输入。每条入稿内容按「问题、优化方法、效果与边界」组织，十一章报告的首章根据实际入稿内容归纳当天重点。

系统先筛选候选并归档取材，再逐卡分析与审查。需要返工的卡片经过定向补查、修订和复审；无法确认的内容保留待核状态。候选去向、版本身份、来源证据和审查记录可供追溯。

### 使用方法

在项目目录运行以下 PowerShell 命令，把日期改为北京时间已经结束的一天。

```powershell
$reportDate = '2026-11-30'
$runRoot = "outputs/daily-$reportDate-$(Get-Date -Format 'yyyyMMdd-HHmmssfff')"
sage-daily run --collect --date $reportDate `
    --repository vllm-project/vllm --repository vllm-project/vllm-ascend `
    --backend opencode-go --daily-report --direct-reader-writing --one-event-per-work `
    --screen-input-policy editorial-v2 --shortlist-high-value --recheck-archived-evidence `
    --search-plan-directory "$runRoot/plan" --collection-root "$runRoot/collections" --output $runRoot
```

在上面的命令中加 `--arxiv-inference`，可同时采集预设推理性能主题的论文。只生成论文日报可使用：

```powershell
sage-daily run --collect --date $reportDate --arxiv-inference `
    --backend opencode-go --daily-report --direct-reader-writing `
    --collection-root "$runRoot/papers/collections" --output "$runRoot/papers"
```

自定义论文检索可用 `--query` 或 `--keyword` 替换 `--arxiv-inference`，三种入口不能混用。论文使用固定版本来源；历史日报不会把无法归属于当日截止时间的新版本当作当日证据。见[论文接入与验收记录](docs/integration/arxiv-production-acceptance.md)。

有往期定稿时，加 `--screen-history history.json` 识别重复报道和新增贡献。已有材料时可按阶段复用：

| 参数 / 命令 | 用途 |
| --- | --- |
| `run --reuse-collection PATH` | 复用已有或中断采集包中成功取得的 GitHub 响应 |
| `run --collection PATH` | 从已验证的采集归档重新进入分析链 |
| `run --analysis-checkpoint PATH` | 复用来源与配置匹配的首次分析；有同属运行的完整封存终态时，验证父档后保留其原卡、审查记录与累计用量，仅缺失卡继续分析/审查 |
| `run --daily-report --paper-high-value-screen` | 在首次分析前用独立 SAGE 算子筛论文，保留版本化取材理由，PR透传 |
| `assemble-report --paper-screen-only` | 先封存已有候选的逐篇取材清单，停在读者稿之前；显式用 `--paper-selection-checkpoint PATH` 继续 |
| `assemble-report --source-collection PATH --reader-checkpoint PATH` | 配合 `--input cards.jsonl`，从卡片和同批来源归档继续组稿与核对 |
| `validate-reader-once --input cards.jsonl --reader-checkpoint PATH --targets FULL_CARD_ID --corrections FILE` | 另须选择来源和模型/冻结回复；指定 PR 最多一次最小修订与原 Reader 复审，不组稿，整批 ready 返回 0，否则 2；[完整调用](docs/daily-report-assembly.md#单次-pr-reader-复审) |

完整参数、历史索引和续跑命令见[运行与交付指南](docs/daily-report-v2.0.md)、[SearchEvents 接口](docs/operators/input/search-events.md)及[组稿接口](docs/daily-report-assembly.md)。

2026-12-04 恢复合同核对：上述终态复用沿既有 TerminalCards 旁路，不改变算子图节点/连接；旧 escalated 不会升级为通过。新档另存 `initial-terminal-reuse.json` 和父档原字节，原失败与成本保留，不重置旧预算。边界、检查点布局及零模型完整示例见[阶段契约](docs/contracts/stages.md#已封存终态与首次分析检查点的联合恢复)。

### 查看与交付

从终端打印的 `Word draft` 路径打开 `daily-report/report.docx`。同目录保存 `report.md`、`report.json`、优化位置图、记录出稿状态的 `manifest.json` 和逐项记录候选去向的 `candidate-outcomes.json`；来源归档和分析、审查记录保存在相应运行目录。

发送前核对当天重点是否漏选，正文数字对应的版本、指标、比较对象和测试条件是否准确，并检查 Word 实际分页。`completed_program_checks` 表示程序检查通过；`complete_with_pending`、`partial_draft` 或 `no_cards` 需结合清单与诊断核对待处理项或空结果。程序检查、模型核对、人工审批与发布分别记录。

## 智能查询

### 功能

输入研究关键词和 7–365 天范围，查询两仓近期 PR 与 arXiv 论文。系统逐条判断 PR 的相关性，为直接相关的变更生成「问题、优化方法、效果与边界」三段总结，再结合相关论文提出待验证的研究缺口。

智能查询围绕指定主题追踪近期创建、更新、关闭或合入的 PR。报告支持 HTML、JSON 和可选中文 PDF；组内模式保留查询历史、运行阶段及审稿回执。

### 启动与调用 API

在已安装依赖的虚拟环境中，显式选择模型后启动 API 服务：

```powershell
$env:RESEARCH_MODEL_BACKEND = 'opencode-go'
python -m uvicorn sage_vllm_daily.topics.api:app --host 127.0.0.1 --port 8765
```

服务沿用启动终端中的 `OPENCODE_GO_API_KEY`；`GITHUB_TOKEN` 用于提高检索配额。打开 [本地 API 文档](http://127.0.0.1:8765/docs)，或另开一个 PowerShell 终端提交查询：

```powershell
$job = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8765/api/research/jobs' `
    -ContentType 'application/json' -Body '{"query":"KV cache","days":30}'
```

接口返回任务 ID。在提交查询的终端执行下面的命令查看进度，可重复查询直到 `status` 为 `complete` 或 `failed`。完成后返回的 `report` 字段提供 HTML、JSON 和可用的 PDF 地址，`reviewStatus` 单独记录审稿结果。

```powershell
Invoke-RestMethod -Uri ("http://127.0.0.1:8765/api/research/jobs/{0}" -f $job.id)
```

### 使用查询页面

查询页面位于独立的 [auto-research-report-website](https://github.com/intellistream/auto-research-report-website) 仓库。另开终端，在该网站仓库根目录运行：

```powershell
npm ci
$env:RESEARCH_API_PROXY = 'http://127.0.0.1:8765'
npm run dev -- --host 127.0.0.1 --port 5178
```

打开 [本地查询页面](http://127.0.0.1:5178/#/research)，输入主题和时间范围，提交后查看进度并下载报告。服务端保留模型密钥，前端通过代理调用 API。

### 输出与运行边界

组内模式支持持久任务、历史记录和已通过审稿报告的一小时复用，服务使用单个 Uvicorn worker。公开部署使用独立数据库，并关闭组内历史、删除和共享缓存。详见[查询 API 与前端接入](docs/research-query-api.md)和[服务器部署说明](docs/research-query-server.md)。

研究查询使用有数量上限的 PR 描述摘录、论文摘要和元数据，检索、来源或审稿不完整时会保留局限说明。研究缺口是基于本次材料提出的待验证问题。中文 PDF 依赖可用字体，生成失败时仍可提供 HTML 和 JSON。

## 开发与维护

安装全部开发依赖后，在仓库根目录执行检查。测试与默认演示使用离线样例和模拟响应，不需要个人密钥。

```powershell
python -m pip install -e ".[dev,report,api]"
python -m pytest
ruff check .
ruff format --check .
python examples/operators/run_examples.py --all
sage-daily demo --date 2026-10-24
```

代码主要位于 `src/sage_vllm_daily/`：`orchestration/` 组装 SAGE 流程，`operators/` 实现处理节点，`contracts/` 定义阶段数据，`retrieval/` 采集与归档，`daily_report/` 组稿导出，`topics/` 提供研究查询服务。前端及日报网站部署在独立网站仓库维护。

当前仍需持续验收全候选覆盖、成稿保真、独立日期端到端运行及发布恢复。具体证据、责任和待交付项见[项目基线](docs/project-baseline.md)。

[开发文档索引](docs/README.md) · [算子接口手册](docs/operators/README.md) · [阶段契约](docs/contracts/stages.md) · [离线调试](docs/offline-debugging.md) · [协作与检查清单](CONTRIBUTING.md)

### 当前算子图

`run --input` 的接线、旁路和返工路径见[兼容快照链](docs/architecture.md#兼容快照链的算子接线)。
