# 工作流职责与负责人登记

项目负责人于 2026-11-07 确认当前分组。**采集组为明轩、世文，Agent 组为李昶吾、王子澳、张睿诚，网站组为曹哲。** 具体节点的责任在组内登记。当前交付、验收和待决事项见[项目基线与验收入口](../project-baseline.md)。

帐号沿用已有任务记录：明轩 @sad-and-bad1231、世文 @YWHUTER（#2 / #8）；李昶吾 @Li-changwu、张睿诚 @KimmoZAG、曹哲 @xmdhb（#9–#11）；王子澳 @ZeroJustMe（#12）。这些对应关系不代表 GitHub 审批权限已经配置。

分组决定职责方向；具体节点认领、报告生产与网站交接的细分责任由阶段 issue 进一步登记。以下不重新指定组长，也不把历史个人分工自动变成新分工。

## 当前三组任务与交接边界

| 团队 | 开发目标 | 交接要求 |
| --- | --- | --- |
| MingXuan Kuang、shiwen（Slack 显示名 yao） | 共同设计 SearchEvents 与 AnalyzeEvents，使首次结构化分析准确贴合 PR 的实际改动或固定版本的论文 | 联合确定取材范围、输入输出与证据字段；分析结论可追溯到原始材料，区分事实、推断和缺失信息；与审查组共同验收初始卡片 |
| 李昶吾、王子澳、张睿诚（Agent 组） | 承接 ReviewAgent、SearchAgent、ResearchAgent 的环路质量；个人节点和报告生产分工待阶段 issue 登记 | 补查、修订与复审使用一致接口，提供正常和失败交接；不得由环路或网站隐式替代最终人工审核 |
| 曹哲（网站组） | 维护独立网站、报告导入和固定版本展示 | 与采集组、Agent 组确认原文定位、全候选状态和版本。内容保持可追溯，公开范围及最终发布责任见 #55。 |

主干支持快照和采集包，生产日报采用十一章结构。固定版本的论文已接入分析、补查、审查和三段成稿。PR 与论文的有证据关联继续由 #12 承接。[论文接入验收](../integration/arxiv-production-acceptance.md)

SearchEvents 负责主流程入口的事件发现与取材；SearchAgent 负责评审环路中的定向补查，两者分别由上述第一组、第二组负责。共用来源适配器时共同评审接口，避免两套互不兼容的证据结构。

## 四个子流程与代码边界

下表路径相对于 `src/sage_vllm_daily/`；完整目录和兼容迁移见[项目结构](project-layout.md)。分工按职责维护，不随人员变化重命名模块。

| 子流程 | 主责 | 主要代码范围 | 对外交付 | 接收评审方 |
| --- | --- | --- | --- | --- |
| 搜索与输入准备 | MingXuan、shiwen 共同负责 | orchestration/search.py、operators/search/；来源实现仍在 retrieval/、lookup/ | 快照、筛选后事件、PR聚合、所选代码版本、patch覆盖与完整性信息 | MingXuan、shiwen 联合验收分析输入 |
| 首次分析与卡片生成 | MingXuan、shiwen 共同负责 | orchestration/analysis.py、orchestration/analysis_recovery.py、operators/analysis/ | 采集包每 PR 或论文版本一张初始卡、旧快照每事件一卡；失败时保存已完成卡片及安全错误记录 | Agent 组 |
| 审查与修订 | Agent 组；个人分工待登记 | orchestration/review.py、operators/review/、review/；模型策略在 agents/ | 已终结卡片、逐轮记录和升级原因 | 报告生产接收方待确认；网站组参与展示交接 |
| 汇总与报告 | 新分工下细分主责待阶段 issue 确认（历史维护：ziao） | orchestration/report.py、operators/report/、reporting.py | 顺序恢复后的卡片、报告草稿与运行清单；后续扩展相关工作关联和两层分类 | 主流程协调人和最终发布审核人（均待定） |

SnapshotSource/SelectDailyEvents 属于输入准备；AnalyzeEvents/ExplodeCards 属于分析；六种审查节点属于审查；CollectCards/RenderDraft/ReportReviewLoopOperator/SaveRun 属于报告。反馈子图负责连接拆卡与汇总节点，节点实现仍由对应主责维护，构图调用不改变代码所有权。

2026-12-04 论文高价值筛选新增 `PaperHighValueScreen`，归搜索与输入准备子流程；新日报交接给首次分析，已有卡片恢复交接独立发表选择给组稿。原相关性、事实审核和完整父档由原阶段继续维护，接收方按同版本来源和选择集合验收。该接线不重新分配个人负责人。

2026-12-04 核对：INITIAL/终态联合恢复未增加算子或改分组。首次分析方维护父 INITIAL、来源/回执绑定，Agent 组核对保留的原终态/历史/用量，报告方核对 SaveRun 原字节与审计文件交接；上述人员和接收评审责任不变。`TerminalReuse` 是内部校验对象，不另登记为新算子或新增负责人。

搜索阶段接受标准快照或已验证采集包。`SearchEvents` 接入 `run --collection` 和 `run --collect`，负责同批次 PR 聚合、版本选择及改动证据交接，并将带 `vN` 的 arXiv 论文和归档摘要交给首次分析。定向补查的外部查询由来源维护者评审，补查时机、范围和修订由 Agent 组评审。

## 共享部分

| 范围 | 主责 | 责任与评审 |
| --- | --- | --- |
| 顶层 DAG 与 CLI | 待定 | orchestration/daily.py 及 CLI；四段组装、配置、环境生命周期、端到端验收；子流程不得自行提交或关闭顶层环境 |
| 公共业务契约 | 待定 | contracts/（stages、research、improvement）；现有 schemas.py、evidence.py、retrieval/contracts.py 按领域维护；提供方与所有直接接收方共同评审 |
| 运行资源与预算 | 待定 | runtime/、agents/harness.py；计时、trace、连接和关闭；运行状态不冒充业务 JSON |
| 模型研究共享实现 | 待定 | agents/research.py 同时服务首次分析与修订，两个子流程主责共同评审共享修改 |
| 离线调试与回归 | 待定 | devtools/、tests/、现有节点样例；各段维护自己的正常与失败例，集成主责验收全链 |

`retrieval/tasks.py` 的任务构造随输入准备由 MingXuan、shiwen 维护；`review/decision.py` 的研究协议决策由 Agent 组维护。这两项尚未接入日报主链，接入需单独评审。旧 `workflow/` 只导出新位置的对象，其兼容调整由共享接口维护者与相关领域主责共同核对。

## 算子文档对应责任

| 范围 | 算子或材料 | 主责 | 交接评审方 |
| --- | --- | --- | --- |
| 采集与归档 | SourceRetrieval、PersistCollectionCheckpoint、CollectionReceipt、RequireComplete | 旧流水线维护主责待定 | MingXuan、shiwen |
| 输入与筛选 | SnapshotSource、SelectDailyEvents；采集包入口 SearchEvents | MingXuan、shiwen | 两人联合验收PR聚合、版本与首次分析接口 |
| 事件分析与卡片生成 | AnalyzeEvents、ExplodeCards | MingXuan、shiwen | Agent 组 |
| 卡片审查与修订 | ReworkCards、MergeRework、ReviewAgentNode、SearchAgentNode、ResearchAgentNode、TerminalCards | Agent 组；逐节点分工待登记 | 相邻节点维护者及报告接收方（待确认） |
| 汇总与报告输出 | CollectCards、WriteReportCards、RenderDraft、ReportReviewLoopOperator、SaveRun | 新分工下待确认（历史维护：ziao） | 审查组；最终发布审核人待定 |
| 公共数据结构 | contracts/、共享类型与样例 | 待定一人统一协调 | 所有受影响模块维护者 |
| 文档入口和规则 | docs/README、operators索引、模板与维护规范 | 待定 | 各模块主责 |

新增认领和组内分工确定后更新本表，并记录到对应 PR。谁改实现谁同步文档，主责核对长期准确性。交接时更新人员、核对版本与待解决项，接收者运行正常例和关键失败例后记录实际结果。

## 交接与分支规则

1. 提供方给出输入/输出模型、正常与异常状态、字段归属、样例和命令；接收方不依赖提供方的私有字典键。
2. 接收方运行一个正常例和一个关键失败例，检查事件/卡片身份、顺序、完整性、审查状态以及失败是否可观察。
3. 公共契约变更列出所有受影响调用方，在同一 PR 更新边界校验、调用方、样例和文档；破坏性变化不得沿用旧版本语义。
4. 从 main 创建短 feature 分支，一个 PR 聚焦一个子流程或一项公共契约变更。公共契约优先合入，依赖方随后更新；堆叠 PR 标注依赖顺序，不把长期共享分支当作 main。

本表约定评审职责，不代表 GitHub 已配置审批权限。人员认领后再决定 CODEOWNERS；技术交接不替代日报最终人工审核。

## 日报生产的历史维护与新交接

历史记录由 Ziao Wang 维护 `daily_report/`、`contracts/daily_report.py` 与 `orchestration/daily_report.py`。王子澳现归 Agent 组；报告生产的具体主责与网站接收接口须在阶段 issue 中确认，不能仅按组名推断为全部转交网站组。现有业务边界继续有效：报告消费上游正文与审核凭据，网站负责的展示层不得自行改写事实或把待核查内容变为已审核。独立组稿入口不是新增算子。
