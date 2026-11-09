# 工作流职责与负责人登记

以下记录已确认的团队分工，职责同时覆盖代码、测试和文档。mingxuan 与 shiwen 共同负责 SearchEvents、AnalyzeEvents，具体算子分工由两人商定；Ruicheng 牵头 Agent 环路，Zhe、Changwu 参与；ziao 负责报告组稿。未明确安排的共享职责继续标为**待定**。

## 2026-11-07 网站组职责补充

按 issue #41/#45/#51—#53，曹哲（Zhe Cao / @xmdhb）当前负责网站信息架构、只读展示与报告生产端交接；代码在独立仓库 [auto-research-report-website](https://github.com/intellistream/auto-research-report-website)，本仓库保留导入工具与说明，见 [网站交接](../website-preview.md)。采集组提供候选回执，Agent/报告端提供正文、来源、状态和版本，接收范围由对应提供方共同评审。旧段落中 Zhe 参与 Agent 环路的个人分工保留为历史记录，不作为当前网站任务指派依据；不默认承担全项目接口审核或上游模型实现。报告生产、集成及发布细分责任依最新 issue 登记，不据此指派给网站组。原型不表示已完成跨组验收或已经上线。

## 三组开发任务与交接目标

| 团队 | 开发目标 | 交接要求 |
| --- | --- | --- |
| MingXuan Kuang、shiwen（Slack 显示名 yao） | 共同设计 SearchEvents 与 AnalyzeEvents，使首次结构化分析准确贴合 PR 的实际改动 | 联合确定取材范围、输入输出与证据字段；分析结论可追溯到原始材料，区分事实、推断和缺失信息；与审查组共同验收初始卡片 |
| Ruicheng Zhang（牵头）、Zhe Cao、Changwu Li | 打磨 ReviewAgent、SearchAgent、ResearchAgent 的职责、执行策略与内容质量 | 明确评审问题如何转成补查任务、补查证据如何支持修订、修订如何重新接受评审；提供通过、补查、重写和无法解决时的样例；三个子 Agent 的个人分工由组内商定 |
| Ziao Wang | 将通过评审的 PR 与论文关联相关工作，按推理环节两层分类组稿，把关报告质量 | 与审查组约定通过状态、来源标识和证据交接；关联有依据、可追溯；明确两层分类的具体定义与归类规则，并与上游共同确认所需字段 |

以上是开发职责和验收方向，不代表功能已经实现。当前主链仍以 Snapshot/RawEvent 为输入；论文主链、相关工作 join 和两层分类的新增模型与实现，需要相应接口和实现 PR。具体分类名称尚未确定，不在此预设。

SearchEvents 负责主流程入口的事件发现与取材；SearchAgent 负责评审环路中的定向补查，两者分别由上述第一组、第二组负责。共用来源适配器时共同评审接口，避免两套互不兼容的证据结构。

## 四个子流程与代码边界

下表路径相对于 `src/sage_vllm_daily/`；完整目录和兼容迁移见[项目结构](project-layout.md)。分工按职责维护，不随人员变化重命名模块。

| 子流程 | 主责 | 主要代码范围 | 对外交付 | 接收评审方 |
| --- | --- | --- | --- | --- |
| 搜索与输入准备 | MingXuan、shiwen 共同负责 | orchestration/search.py、operators/search/；来源实现仍在 retrieval/、lookup/ | 快照、筛选后事件、PR聚合、所选代码版本、patch覆盖与完整性信息 | MingXuan、shiwen 联合验收分析输入 |
| 首次分析与卡片生成 | MingXuan、shiwen 共同负责 | orchestration/analysis.py、operators/analysis/ | 采集包每PR一张初始卡、旧快照每事件一卡；失败时已完成卡片及安全错误记录 | Ruicheng 牵头的审查组 |
| 审查与修订 | Ruicheng 牵头；Zhe、Changwu 参与 | orchestration/review.py、operators/review/、review/；模型策略在 agents/ | 已终结卡片、逐轮记录和升级原因 | ziao |
| 汇总与报告 | ziao | orchestration/report.py、operators/report/、reporting.py | 顺序恢复后的卡片、报告草稿与运行清单；后续扩展相关工作关联和两层分类 | 主流程协调人和最终发布审核人（均待定） |

SnapshotSource/SelectDailyEvents 属于输入准备；AnalyzeEvents/ExplodeCards 属于分析；六种审查节点属于审查；CollectCards/RenderDraft/ReportReviewLoopOperator/SaveRun 属于报告。反馈子图负责连接拆卡与汇总节点，节点实现仍由对应主责维护，构图调用不改变代码所有权。

搜索阶段接受标准快照或已验证采集包：`SearchEvents` 已接入 `run --collection` / `run --collect`，并负责同批次按PR聚合、版本选择及首轮patch交接，仍由 MingXuan、shiwen 共同负责。定向补查的外部查询实现由来源维护者评审，何时补查、如何进入修订由 Ruicheng 牵头的审查组评审。arXiv 主链接入属于另一开发线，本次不实现或宣称完成。

## 共享部分

| 范围 | 主责 | 责任与评审 |
| --- | --- | --- |
| 顶层 DAG 与 CLI | 待定 | orchestration/daily.py 及 CLI；四段组装、配置、环境生命周期、端到端验收；子流程不得自行提交或关闭顶层环境 |
| 公共业务契约 | 待定 | contracts/（stages、research、improvement）；现有 schemas.py、evidence.py、retrieval/contracts.py 按领域维护；提供方与所有直接接收方共同评审 |
| 运行资源与预算 | 待定 | runtime/、agents/harness.py；计时、trace、连接和关闭；运行状态不冒充业务 JSON |
| 模型研究共享实现 | 待定 | agents/research.py 同时服务首次分析与修订，两个子流程主责共同评审共享修改 |
| 离线调试与回归 | 待定 | devtools/、tests/、现有节点样例；各段维护自己的正常与失败例，集成主责验收全链 |

`retrieval/tasks.py` 的任务构造随输入准备由 MingXuan、shiwen 维护；`review/decision.py` 的研究协议决策由 Ruicheng 牵头的审查组维护。这两项尚未接入日报主链，接入需单独评审。旧 `workflow/` 只导出新位置的对象，其兼容调整由共享接口维护者与相关领域主责共同核对。

## 算子文档对应责任

| 范围 | 算子或材料 | 主责 | 交接评审方 |
| --- | --- | --- | --- |
| 采集与归档 | SourceRetrieval、PersistCollectionCheckpoint、CollectionReceipt、RequireComplete | 旧流水线维护主责待定 | MingXuan、shiwen |
| 输入与筛选 | SnapshotSource、SelectDailyEvents；采集包入口 SearchEvents | MingXuan、shiwen | 两人联合验收PR聚合、版本与首次分析接口 |
| 事件分析与卡片生成 | AnalyzeEvents、ExplodeCards | MingXuan、shiwen | Ruicheng 牵头的审查组 |
| 卡片审查与修订 | ReworkCards、MergeRework、ReviewAgentNode、SearchAgentNode、ResearchAgentNode、TerminalCards | Ruicheng 牵头；Zhe、Changwu 参与，逐节点分工组内商定 | 相邻节点维护者及 ziao |
| 汇总与报告输出 | CollectCards、WriteReportCards、RenderDraft、ReportReviewLoopOperator、SaveRun | ziao | 审查组；最终发布审核人待定 |
| 公共数据结构 | contracts/、共享类型与样例 | 待定一人统一协调 | 所有受影响模块维护者 |
| 文档入口和规则 | docs/README、operators索引、模板与维护规范 | 待定 | 各模块主责 |

新增认领和组内分工确定后更新本表，并记录到对应 PR。谁改实现谁同步文档，主责核对长期准确性。交接时更新人员、核对版本与待解决项，接收者运行正常例和关键失败例后记录实际结果。

## 交接与分支规则

1. 提供方给出输入/输出模型、正常与异常状态、字段归属、样例和命令；接收方不依赖提供方的私有字典键。
2. 接收方运行一个正常例和一个关键失败例，检查事件/卡片身份、顺序、完整性、审查状态以及失败是否可观察。
3. 公共契约变更列出所有受影响调用方，在同一 PR 更新边界校验、调用方、样例和文档；破坏性变化不得沿用旧版本语义。
4. 从 main 创建短 feature 分支，一个 PR 聚焦一个子流程或一项公共契约变更。公共契约优先合入，依赖方随后更新；堆叠 PR 标注依赖顺序，不把长期共享分支当作 main。

本表约定评审职责，不代表 GitHub 已配置审批权限。人员认领后再决定 CODEOWNERS；技术交接不替代日报最终人工审核。

## 日报聚类与组装增量

Ziao Wang 负责 `daily_report/`、`contracts/daily_report.py` 与 `orchestration/daily_report.py` 的目标Card接收、章内动态分组和日报组装；上游一级章节、标题、三段正文及图位置由上游提供。交接评审方为分析/审查组。该入口不承接上游语义审核或 harness 改造；用户原接口审核与全局协作职责继续并行。独立入口不是新增算子，既有算子主责表不变。
