# 算子接口手册

协作开发按[四个子流程](../contributing/workflows.md)认领；本手册仍保留原有五类导航，避免改变既有文档入口。顶层构图在 orchestration/daily.py，节点实际实现在 operators/，旧 pipeline.py/review/graph.py 兼容导出。阶段业务契约见[交接模型](../contracts/stages.md)，人员均在[职责表](../contributing/ownership.md)登记。节点名称、数量和连接保持原图一致。

本手册按仓库 [README 的当前算子图](../../README.md#当前算子图)定位，按职责分五类：采集与归档、输入与筛选、事件分析与卡片生成、卡片审查与修订、汇总与报告输出。

[查看横向高清矢量图](../images/current-operator-graph.svg) · [架构与数据契约](../architecture.md) · [公共数据结构](../contracts/README.md) · [离线示例](../../examples/operators/README.md)

2026-11-02 取材核对：[SearchEvents 材料优先级](input/search-events.md)、[SearchAgent 可选正文版本观测](card-review/search-agent-node.md)及 [A7 自动来源实验](../agent-loop-auto-research-20261102.md)。公共节点接口与图连接未改；新增底层可选观测不表示默认 CLI 已接通 GraphQL。

## 日报主链输入输出详图（固定版本）

这张详图展示日报主链的输入输出、构造参数、字段变化、审查终态、直接汇总旁路和补查返工路径。矩形表示数据，斜框表示算子；它在算子之间展开数据对象及参数输入，因此图中的47条箭头不等于上方当前算子图的17条算子连接。

**适用仓库版本：** [`intellistream/auto-research-report`](https://github.com/intellistream/auto-research-report) 的 **main 历史提交 [`fb12e5ddce272e6b3901e0952e857b44ce5071c7`](https://github.com/intellistream/auto-research-report/commit/fb12e5ddce272e6b3901e0952e857b44ce5071c7)**，即 [`feat/review-loop` 经 PR #5 合入 main](https://github.com/intellistream/auto-research-report/pull/5) 的版本。静态源码核对及制图日期为 **2026-10-30**。

**版本边界：** 本图描述上述 main 历史提交的实现，不会随 main 的后续提交自动更新。当前 main 已将实现拆分到 `orchestration/`、`operators/` 等目录，并将图执行中的单卡时间预算改为累计活动处理时间；本图对应旧实现从预算创建起累计经过时间的语义。查看当前行为请使用本页上方的当前算子图及下方算子详情；不要把本图的旧源码位置或时间预算说明直接套用于后续版本。

固定源码依据：[pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py) · [review/graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py) · [review/loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/loop.py) · [报告审查](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/report_loop.py)。本图为静态代码讲解，不表示已运行真实模型，也不覆盖旧 Collect 采集入口。

[打开原尺寸 PNG](../images/daily-dataflow-fb12e5d.png) · [打开可缩放 SVG](../images/daily-dataflow-fb12e5d.svg)

<details>
<summary>展开固定版本的日报主链输入输出详图</summary>

![日报主链输入输出详图，对应 main 提交 fb12e5d](../images/daily-dataflow-fb12e5d.png)

</details>

## 先按图找到位置

README 的日报主图从左向右展示日报流程，包含 **16 个执行实例、17 条连接**，当前并行度均为1：

- **中间主线**：读入快照 → 筛选与去重 → 首次分析 → 拆成单卡 → 进入审查、汇合新卡与返工卡 → 规则与模型审查 → 放行或升级 → 收齐并恢复顺序 → 组稿 → 报告审查 → 保存待审草稿。
- **下方返工路径**：`ReviewAgentNode → ReworkCards_1 → SearchAgentNode → ResearchAgentNode → MergeRework`。反馈边 `card_rework` 表示进入下一轮审查；修订本身不直接放行。
- **上方旁路**：`ExplodeCards → TerminalCards_1 → CollectCards`。用于关闭审查、空批次及完整校验 INITIAL/父档后的原终态复用；跳过审查不等于自动放行，旧 escalated 仍未通过。不相关新卡默认仍接受审查。

`MergeRework` 汇合两路消息后逐条交给审查，不合并卡片内容、不等待两张卡配对；`CollectCards` 才按批次收齐并恢复顺序。升级（escalated）表示结束自动返工，保留问题供人工核实。报告审查在 `ReportReviewLoopOperator` 内部循环；自动放行仍需人工审核。

`ReworkCards` 与 `ReworkCards_1`、`TerminalCards` 与 `TerminalCards_1` 分别是同一类的两处实例，所以日报主图的16个节点对应14个算子类页面。下面逐项保留当前图的实例名和中文标签。

[Collect 入口](../compatibility/collect.md#当前入口)负责采集与归档，涵盖4个类，其中 `RequireComplete` 可独立调用。加上采集包入口的 `SearchEvents` 及生产日报的 `WriteReportCards`，本手册共说明 **21 个公共算子类**。内部基类、Agent 服务和构图函数见各算子依赖说明。

2026-12-04 核对：终态恢复只给 ExplodeCards 增加内部参数、给 SaveRun 增加条件审计产物，复用既有 TerminalCards 旁路；没有新算子或图连接，因此该恢复改动对应的 16 实例/17 连接/20 公共类历史计数不变。新增联合案例 `InitialTerminalReuse` 不是算子类，详见[阶段契约](../contracts/stages.md#已封存终态与首次分析检查点的联合恢复)。 本次论文高价值功能另新增一个 `PaperHighValueScreen` 公共类，当前总数为21；兼容快照图的16实例和17连接保持。

## 采集与归档

| 算子详情 | 当前调用入口 | 接入情况 | 职责 |
| --- | --- | --- | --- |
| [SourceRetrieval](collection/source-retrieval.md) | `run_collection()` | 检索并逐请求归档 | 按请求采集来源材料 |
| [PersistCollectionCheckpoint](collection/persist-collection-checkpoint.md) | `run_collection()` | 保存采集包 | 保存采集包并生成检查点 |
| [CollectionReceipt](collection/collection-receipt.md) | `run_collection()` | 校验检查点 | 校验保存的manifest |
| [RequireComplete](collection/require-complete.md) | 未接入 `run_collection()` | 可独立使用 | 继续处理前的采集完整性门控 |

## 输入与筛选

| 算子详情 | README图中实例或位置 | README中文标签 | 职责 |
| --- | --- | --- | --- |
| [SnapshotSource](input/snapshot-source.md) | `SnapshotSource` | 读入快照 | 发送已解析的快照批次 |
| [SelectDailyEvents](input/select-daily-events.md) | `SelectDailyEvents` | 筛选 · 去重 | 筛选当日事件、去重与数量检查 |
| [SearchEvents](input/search-events.md) | `run --collection`，未入兼容快照图 | 采集包 → 首次分析输入 | 用事件筛 PR/论文；PR 按工作聚合并绑定代码版本，论文绑定 arXiv 版本与摘要证据 |

## 事件分析与卡片生成

| 算子详情 | README图中实例或位置 | README中文标签 | 职责 |
| --- | --- | --- | --- |
| [PaperHighValueScreen](input/paper-high-value-screen.md) | 生产图 `PaperValue` | 论文高价值筛选 | 新日报在首次分析前筛论文，PR透传；恢复复用同一判定并封存独立发表选择 |
| [AnalyzeEvents](analysis/analyze-events.md) | `AnalyzeEvents` | 首次分析 | 采集包按 PR/论文版本、旧快照按事件完成首次分析 |
| [ExplodeCards](analysis/explode-cards.md) | `ExplodeCards` | 拆成单卡 | 拆为单卡消息，空批次也保留标记 |

## 卡片审查与修订

| 算子详情 | README图中实例或位置 | README中文标签 | 职责 |
| --- | --- | --- | --- |
| [ReworkCards](card-review/rework-cards.md) | `ReworkCards`<br>`ReworkCards_1` | 进入审查<br>返工 | 两处实例分别筛选初始需审查消息和返工消息 |
| [MergeRework](card-review/merge-rework.md) | `MergeRework` | 汇合新卡与返工卡 | 汇合首次进入与反馈消息，检查异常轮数 |
| [ReviewAgentNode](card-review/review-agent-node.md) | `ReviewAgentNode` | 规则 + 模型审查 | 审查、放行判定与循环守卫 |
| [TerminalCards](card-review/terminal-cards.md) | `TerminalCards`<br>`TerminalCards_1` | 放行 / 升级<br>审查关闭 / 空批次 | 两处实例分别选择审查终态和直接汇总消息 |
| [SearchAgentNode](card-review/search-agent-node.md) | `SearchAgentNode` | 定向补查 | 根据问题定向补充证据 |
| [ResearchAgentNode](card-review/research-agent-node.md) | `ResearchAgentNode` | 重写 / 重新分析 | 修订或重新分析后返回下一轮审查 |

## 汇总与报告输出

| 算子详情 | README图中实例或位置 | README中文标签 | 职责 |
| --- | --- | --- | --- |
| [CollectCards](report/collect-cards.md) | `CollectCards` | 收齐 · 恢复顺序 | 收齐同批结果并恢复原分析单元顺序 |
| [WriteReportCards](report/write-report-cards.md) | `run/demo --daily-report`，位于 `CollectCards` 与 `RenderDraft` 之间 | 正文写作与审查 | 按卡写入有来源的正文及写作凭据 |
| [RenderDraft](report/render-draft.md) | `RenderDraft` | 组稿 | 组织并渲染报告草稿 |
| [ReportReviewLoopOperator](report/report-review-loop.md) | `ReportReviewLoopOperator` | 报告审查 | 算子内部完成整篇报告的审查循环 |
| [SaveRun](report/save-run.md) | `SaveRun` | 保存待审草稿 | 保存待人工审核草稿及审计文件 |

## 使用与维护

详情页给出构造/执行接口、参数、输入输出、异常、副作用、离线示例和源码位置。图中的中文标签用于定位，真实接口仍以对应类和方法为准。

新增说明使用[算子模板](../templates/operator.md)，负责人和接收评审方登记在[负责人表](../contributing/ownership.md)。**每次修改都必须在同一PR完整核对并同步接口文档和示例**；逐项执行[新增与修改文件清单、完整性要求和提交前必查表](maintenance.md)，不得遗漏相关页面、公共字段、案例、输出或链接。

生产图新增论文筛选节点与恢复选择分支的接线核对日期：2026-12-04；兼容快照图保持原连接，图示与位置核对日期：2026-10-29；基线：[main ce7209f](https://github.com/intellistream/auto-research-report/blob/ce7209f480de4016631cf316abb130e2ccc61343/README.md#当前算子图)。这是图示核对记录，各详情页的接口源码基线另行保留；模型案例为fake/fixture，不代表真实服务质量。

## 独立报告交付入口

[assemble-report](../daily-report-assembly.md) 直接消费已交付的目标 Card 文件，在 SaveRun 后生成十一章日报，不经过 RenderDraft/ReportReviewLoopOperator 的草稿审查。2026-12-07 对照 PR #118：组稿内部以 `ReaderReceipt / PublicationDecision` 独立守住最终入稿，`isolate_reader_failures=True` 仅供直接写作 API 显式隔离失败，保存独立回执、决定及缺项。图外工具 [validate-reader-once](../daily-report-assembly.md#单次-pr-reader-复审) 只对指定 PR 做一次最小修订和复审，产出新检查点及审计。两者均不新增 SAGE 算子类、节点或连接，本页现有计数与[维护职责](../contributing/ownership.md)保持。
