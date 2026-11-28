\n## 网站与内部研究执行

v4.0网站的GitHub登录、准入、个人用量和研究/报告权限由
[auto-research-report-website](https://github.com/intellistream/auto-research-report-website)
中的网站后端负责。本仓库提供研究查询引擎，通过服务器认证的持久内部HTTP执行协议调用，
不保存网站白名单、GitHub会话或个人额度。运行方式见
[内部研究执行服务](docs/internal-research-engine.md)。此调整不迁移或替换日报流水线；
不要把旧匿名topics API作为网站鉴权后的回退入口。

# Auto Research Report

基于 SAGE 编排，按北京时间自然日追踪 vLLM、vLLM Ascend 当天合入的 PR 及指定 arXiv 查询的新论文，生成十一章推理性能优化日报。每条入稿 PR 或论文分「问题、优化方法、效果与边界」三段，首章按当天入稿内容归纳主要工程主题。

[v2.0 发布版](https://github.com/intellistream/auto-research-report/releases/tag/v2.0) · [安装与运行指南](docs/daily-report-v2.0.md) · [开发文档](docs/README.md)

[项目现状、分工与验收入口](docs/project-baseline.md)

需要按主题查询论文、近期 PR 和研究缺口，可使用[研究查询页面与 API](docs/research-query-api.md)。

## 快速开始

按[安装指南](docs/daily-report-v2.0.md#安装)检出 `v2.0`，用 Python 3.11–3.13 创建虚拟环境并安装 `.[report]`。在运行终端配置 `GITHUB_TOKEN` 和 `OPENCODE_GO_API_KEY`。下面的生产配置使用 OpenCode Go 付费版 DeepSeek V4.1 Flash，关闭思考模式。

当前开发分支的分析、补查、审查、三栏写作和组稿均默认使用 `deepseek-v4.1-flash`；省略 `--backend` 时读取 `SAGE_DAILY_BACKEND`，未设置则选择 `opencode-go`。如果终端留有旧后端设置，请改为 `opencode-go`，或使用下面命令中的显式参数。

在项目目录运行以下 PowerShell 命令，把日期改为北京时间已经结束的一天。

```powershell
$reportDate = '2026-10-22'
$runRoot = "outputs/daily-$reportDate-$(Get-Date -Format 'yyyyMMdd-HHmmssfff')"
& .\.venv\Scripts\sage-daily.exe run --collect --date $reportDate `
    --repository vllm-project/vllm --repository vllm-project/vllm-ascend `
    --backend opencode-go --daily-report --direct-reader-writing --one-event-per-work `
    --screen-input-policy editorial-v2 --shortlist-high-value --recheck-archived-evidence `
    --search-plan-directory "$runRoot/plan" --collection-root "$runRoot/collections" --output $runRoot
```

有往期定稿时，加 `--screen-history history.json` 识别重复报道和新增贡献。已有采集归档或卡片时，可从相应阶段续跑。详见[完整运行与交付步骤](docs/daily-report-v2.0.md)。

## 查看并交付日报

从终端打印的 `Word draft` 路径打开 `daily-report/report.docx`。同目录保存 Markdown、记录出稿状态的 `manifest.json` 和逐项记录候选去向的 `candidate-outcomes.json`。

发送前核对首章是否覆盖当天重点、是否漏选重要 PR，以及正文关键数字对应的版本、指标和测试条件。若运行状态为 `partial_draft`，先根据清单和诊断处理缺项。

## v2.0 生产日报算子架构

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "nodeSpacing": 28, "padding": 10}}}%%
flowchart TB
    Start["生产入口<br/>sage-daily run"]
    Plan["当日合入检索与取材筛选<br/>SearchEvents.prepare_collection"]
    Archive["完整取材与归档<br/>SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt"]
    Prepare["按 PR/论文回放并绑定版本<br/>SearchEvents"]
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

检索与筛选按运行影响、证据和往期增量决定完整取材名单。分析与审查以归档绑定的 PR 版本或 arXiv 版本为依据，需返工的卡片走定向补查。论文首次分析以归档摘要为必需证据：问题写成陈述句，优化方法按 `Key idea` 与编号 `Design` 组织，效果只引用实验或结论材料。组稿读取卡片和同批归档，独立核对实际入稿文字，再按入稿条目写首章。

[筛选配置与历史索引](docs/operators/input/search-events.md) · [架构与数据契约](docs/architecture.md) · [日报组稿接口](docs/daily-report-assembly.md)

## 开发与维护

在已激活的虚拟环境中安装 `.[dev,report]` 后，可用合成输入离线试跑，无需模型或 GitHub 密钥。

```powershell
sage-daily demo --date 2026-10-24
```

[开发文档索引](docs/README.md) · [算子接口手册](docs/operators/README.md) · [协作与检查清单](CONTRIBUTING.md)

### 当前算子图

`run --input` 的接线、旁路和返工路径见[兼容快照链](docs/architecture.md#兼容快照链的算子接线)。
