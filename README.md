# Auto Research Report

基于 SAGE 的 vLLM / vLLM-Ascend 推理性能优化日报流水线：分析 PR 与论文的研究问题、优化方法、效果与边界，并通过**自动审查循环**——审查不通过就打回补查或重写，直到审查放行——输出待人工审核的日报草稿。

## 当前能力

- **SAGE 数据流**：用 `LocalEnvironment` 执行完整日报链；卡片审查循环是图级反馈边（`from_future` / `fill_future`），审查、补查、重写是三个独立算子。
- **自动审查与放行**：规则审查（零 token）+ LLM 审查；两层都没有 blocker / major 才放行。五种守卫防止死循环：连续相同问题、内容振荡、补查无新证据、单卡预算、轮数上限。未放行的卡进入日报“待核实”栏，不进入结论。
- **定向补查**：按审查问题读取 GitHub PR 的 diff、评论、关联 issue，以及 arXiv 论文的章节和表格。
- **自动采集**：`sage-daily collect` 按北京时间窗检索 GitHub PR 与 arXiv 论文，一次运行可同时覆盖两个来源，归档原始响应并支持离线回放；两条来源共用一个预算与一份 `CollectionBundle`。
- **可追溯**：每次运行保存证据卡、结构化报告、逐轮审查日志和模型调用 trace。
- **评估**：`sage-daily eval` 用已核验样本和埋错变体，统计检出率、误报率和错误放行率。

所有输出都是**待人工审核的草稿**。精确引用校验不能替代事实审核。

## 当前算子图

最近核对：**2026-10-29**，对照 [`run_pipeline()`](src/sage_vllm_daily/pipeline.py) 与 [`build_card_review_graph()`](src/sage_vllm_daily/review/graph.py) 实际构建的 `env.pipeline`。全部算子并行度为 1。

<!-- 算子图维护入口：改变节点、连接、数据契约、并行度或产物时，在同一个 PR 中同步更新此图、下方说明和核对日期。只画当前已实现并接入的节点。 -->
```mermaid
%%{init: {"flowchart": {"nodeSpacing": 22, "rankSpacing": 30}}}%%
flowchart LR
    subgraph S1["① 输入与首次分析"]
        direction TB
        SnapshotSource["<b>SnapshotSource</b><br/>读入快照"]
        SelectDailyEvents["<b>SelectDailyEvents</b><br/>筛当日事件、去重"]
        AnalyzeEvents["<b>AnalyzeEvents</b><br/>首次分析，生成证据卡"]
        ExplodeCards["<b>ExplodeCards</b><br/>拆成每卡一条消息"]
        TerminalCards_1{{"<b>TerminalCards_1</b><br/>审查关闭 / 零卡<br/>直接去汇总"}}
        SnapshotSource --> SelectDailyEvents --> AnalyzeEvents --> ExplodeCards --> TerminalCards_1
    end

    subgraph S2["② 卡片审查循环（图级反馈边）"]
        direction TB
        ReworkCards{{"<b>ReworkCards</b><br/>需审查的卡"}}
        MergeRework["<b>MergeRework</b><br/>合并新卡与返工卡"]
        ReviewAgentNode["<b>ReviewAgentNode</b><br/>规则 + LLM 审查<br/>放行判定、守卫"]
        TerminalCards{{"<b>TerminalCards</b><br/>放行或升级 → 汇总"}}
        ReworkCards_1{{"<b>ReworkCards_1</b><br/>打回返工"}}
        SearchAgentNode["<b>SearchAgentNode</b><br/>定向补查 PR / arXiv"]
        ResearchAgentNode["<b>ResearchAgentNode</b><br/>重写 / 重新分析相关性"]
        ReworkCards --> MergeRework --> ReviewAgentNode
        ReviewAgentNode --> TerminalCards
        ReviewAgentNode --> ReworkCards_1 --> SearchAgentNode --> ResearchAgentNode
        ResearchAgentNode -. "反馈边 card_rework" .-> MergeRework
    end

    subgraph S3["③ 汇总与出稿"]
        direction TB
        CollectCards["<b>CollectCards</b><br/>收齐全部卡、恢复顺序"]
        RenderDraft["<b>RenderDraft</b><br/>组稿并渲染"]
        ReportReviewLoopOperator["<b>ReportReview</b><br/><b>LoopOperator</b><br/>报告级审查"]
        SaveRun["<b>SaveRun</b><br/>保存产物，标记待审"]
        CollectCards --> RenderDraft --> ReportReviewLoopOperator --> SaveRun
    end

    S1 --> S2
    S2 --> S3

    classDef arrSource fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef arrMap fill:#eef2ff,stroke:#6366f1,color:#1e1b4b
    classDef arrAgent fill:#fef3c7,stroke:#d97706,color:#78350f
    classDef arrFilter fill:#fff7ed,stroke:#ea580c,color:#7c2d12
    classDef arrSink fill:#dcfce7,stroke:#16a34a,color:#14532d
    class SnapshotSource arrSource
    class SelectDailyEvents,ExplodeCards,MergeRework,CollectCards,RenderDraft arrMap
    class AnalyzeEvents,ReviewAgentNode,SearchAgentNode,ResearchAgentNode,ReportReviewLoopOperator arrAgent
    class ReworkCards,ReworkCards_1,TerminalCards,TerminalCards_1 arrFilter
    class SaveRun arrSink
```

图例：蓝色为数据源，黄色为调用模型的 Agent 算子，紫色为确定性处理，橙色六边形为过滤分支，绿色为输出。为便于展示，阶段之间画成一条箭头：实际是 `ExplodeCards` 连到 `ReworkCards`，`TerminalCards` 与 `TerminalCards_1` 都连到 `CollectCards`。

- **数据粒度**：`SnapshotSource` 发出一个批次；`AnalyzeEvents` 在批内逐条分析；`ExplodeCards` 之后每张卡是一条独立消息，携带自己的轮数、预算和守卫历史；`CollectCards` 按预期卡片 ID 收齐全部终态后，恢复原事件顺序再发出一个批次（零张卡时也会发出）。
- **循环怎么结束**：每条消息都必须经 `TerminalCards` 离开循环——放行，或被守卫升级。节点异常也会转为升级，不会让卡卡在环里。
- **不相关也审查**：只有审查关闭或零卡从第一处分支直接汇总。不相关卡进入同一审查循环；判错则打回 Research 完整重新分析，判对则 `auto_passed` 但不进入正文，无法修复则升级到“待核实”并标注“不相关判定存疑”。
- **报告级审查**仍在 `ReportReviewLoopOperator` 一个算子内部循环，默认只用规则审查。
- **产物**：`events.jsonl`、`cards.jsonl`、`report.md`、`report.json`、`review_log.jsonl`、`report_review_log.jsonl`、`trace.jsonl`、`manifest.json`。先写 `.pending` 目录，完成后改名。

`collect` 是独立执行的采集链，尚未与日报主链连成一条命令：

```mermaid
flowchart LR
    Request["<b>RetrievalRequest</b><br/>时间窗、来源、预算"]
    Retrieval["<b>SourceRetrieval</b><br/>检索并逐请求归档"]
    Checkpoint["<b>PersistCollectionCheckpoint</b><br/>保存采集包"]
    Receipt["<b>CollectionReceipt</b><br/>校验检查点"]
    Files["采集包与原始响应<br/>snapshot-v1.json 等"]
    Request --> Retrieval --> Checkpoint --> Receipt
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

- **来源适配器在 `SourceRetrieval` 内部**，不是新算子：`collect_sources()` 按 `request.sources` 顺序串行调用 GitHub / arXiv 适配器，两者共用一个 `BudgetLedger`、一个 sha256 blob 库和一个 `raw/index.jsonl`。单个来源失败只产生该来源的 `Failure` 与 `SourceOutcome`，不吞掉另一来源的已得证据；聚合状态为全 complete → complete、全 failed → failed、其余 partial。
- **标准产物差异**：GitHub 复用 `snapshot-v1.json`；arXiv 记录只写入 `collection.json`，不伪装成 `RawEvent`。`manifest.json` 的 `source_protocols` 记录每个来源的协议版本，`collection.json` 与 manifest 的 `schema_version` 必须一致，旧 1.0 归档仍可读取与回放。
- **arXiv 缓存**：`--cache-dir`（默认 `<output>/.cache/arxiv`）保存成功且可解析的 Atom；命中时沿用原始 `captured_at`、另记 `reused_at`，不计网络请求但仍计页数与字节；`--offline-cache` 下未命中即失败。

**维护约定**：修改算子、连接、输入输出、并行度或产物时，在同一个 PR 中更新上图、说明和核对日期，并在 Markdown 预览中确认图没有重叠或裁切。样式类统一用 `arr` 前缀。详见 [协作规则](CONTRIBUTING.md)。

## 快速开始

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

默认模型 `Qwen/Qwen3.5-35B-A3B`；默认地址 A100 `https://a100-engine.sage.org.ai/v1`，备用 A6000 `https://a6000-engine.sage.org.ai/v1`。把个人密钥放在 `SAGE_CODEX_API_KEY` 环境变量中；密钥不得进入 Git、命令参数、样例或日志，CLI 不会读取 `.env`。

```bash
# 真实模型分析合成输入（输出仍标注合成样例）
sage-daily demo --date 2026-10-24 --analyzer llm --backend a100

# 分析真实快照；真实运行建议显式放宽每卡预算（见下）
sage-daily run --input data/snapshot.json --date 2026-10-24 --backend a100 \
  --max-tokens-per-card 200000 --max-seconds-per-card 900
```

**每卡预算**：默认 16384 token、16 次工具调用、120 秒。真实模型实测每卡约 50–80k token、30–40 秒，默认值会让多数卡因预算升级，所以真实运行需显式放宽（`--max-tokens-per-card`、`--max-tool-calls-per-card`、`--max-seconds-per-card`）。轮数兜底默认 8，可用 `--max-review-rounds` 调整；`--no-review` 跳过卡片审查。默认每次最多 20 个事件（`--max-events`），超过会明确失败。`SAGE_DAILY_BASE_URL` 会覆盖 `--backend`。

## 采集、回放与评估

```bash
# GitHub 双仓（不调用模型；GITHUB_TOKEN 可提高 API 额度）
sage-daily collect --date 2026-10-27 --output collections

# arXiv 按日发现（--keyword 是短语，编码为 all:"..."；--query 是原样 API 表达式，二者不可混用）
sage-daily collect --date 2026-10-21 --source arxiv --keyword "KV cache" --category cs.DC --output collections

# 双来源同一次运行（配置里声明 window / sources / budget）
sage-daily collect --config config/retrieval-both.example.json --output collections

# 离线回放：校验 blob 哈希并按来源重建记录与覆盖率
sage-daily replay-collection --input collections/2026-10-27/collect-RUN_ID

# 离线评估（零 token）；--mode llm 用真实模型
sage-daily eval --suite examples/eval --mode fixture

# 离线校验 v2 证据卡
sage-daily validate-evidence --input examples/evidence
```

采集包里的 `snapshot-v1.json` 与 `run --input` 的格式一致。`complete` 只表示指定的采集计划完成，不代表历史事件绝对全量；采集未完成时 `run` 会拒绝生成日报。评估口径和样本限制见 [评估说明](examples/eval/README.md)。

## 开发检查

```bash
python -m pytest
ruff check .
ruff format --check .
```

CI 只使用合成样例和模拟 HTTP 响应，不需要密钥，不调用推理服务。

## 当前欠缺与分工

真实模型评估（2026-10-28，Qwen3.5-35B-A3B，21 例，单次运行）：**错误放行 0/16**（6 次运行均为 0），首轮检出埋错 15/16，打回后放行 4/16，正确卡被误打回 3/5。审查已能可靠拦错；欠缺主要在“修好并放行”“端到端每日运行”和“样本与验收”三处。

| 方向 | 当前欠缺 | 完成标志 |
| --- | --- | --- |
| **采集（A）** | ① 没有采集→日报的一体化命令：`collect` 与 `run` 只能手动串联，且尚未在一次完整的真实采集上端到端跑通。② arXiv 已能按日批量发现并与 GitHub 共用一份 `CollectionBundle`，但双来源的完整真实运行仍受匿名 GitHub 额度与 arXiv 限流制约，尚无一次双来源全 complete 的实跑记录。③ 同一 PR 的跨日进展没有合并。 | 一条命令从采集到日报草稿；论文进入每日来源；采集缺口有明确记录 |
| **分析与评估（B）** | ① 重写成功率低：最近一次 119 次修订中 86 次失败（模型给出与原文相同的文本 28 次；条件其实在证据里，却试图记为“来源未说明” 17 次；记录“来源未说明”时漏写条件名 14 次）。② 正确卡误报 2–3/5，且同一张卡在不同运行中结果会翻转，目前只有单次运行数据。③ 只有 5 张 gold 卡，尚未经课题组审定；vllm-62850 的 gold 卡 `model` 应标注“不适用”。④ 日报主链仍用 v1 证据卡，v2 只用于评估；v2 卡被判“误判为不相关”时生产 Research 还不能重新分析，只能升级到“待核实”（离线评估中这一路径由脚本化 fake 完成，真实能力未验证）。⑤ “不相关”审查尚未用真实模型评估过，会给每张不相关卡增加一次审查调用。 | 修复后放行率明显提高且错误放行保持 0；约 30 张经审定的样本、多次运行的指标区间；主链切换到 v2 |
| **集成与交付（C）** | ① 真实运行偏慢偏贵（约 50–80k token、30–40 秒/卡），全部串行，没有有界并发；默认预算偏小。② 节点异常仍会导致少量漏检（本次 1 例）。③ 没有持久化恢复、备用后端自动切换、定时调度。④ 报告级 LLM 审查 CLI 未接入；重点排序只按证据等级；Word 导出和发布未做。 | 一份真实日报在可接受时间内完成；中断可恢复；每日定时产出草稿 |
| **负责人** | 人工审核入口仍只是 `needs_review` 标记：没有“谁审核、改了什么、发布哪一版”的记录；日报验收口径与模型调用预算待定。 | 审核记录可追溯；每周统计漏报、误报与人工修改时间 |

尚未验证：`parallelism > 1`、FlowNet `loop()`、分布式执行。

## 资料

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
