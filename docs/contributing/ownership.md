# 工作流职责与负责人登记

具体负责人均为**待定**；认领时填写姓名或 GitHub 账号，每个范围指定一位主责，同一人可负责多项。以下职责同时覆盖代码、测试和文档；未认领不代表已经有人负责。

## 四个子流程与代码边界

| 子流程 | 主责 | 主要代码范围 | 对外交付 | 接收评审方 |
| --- | --- | --- | --- | --- |
| 搜索与输入准备 | 待定 | workflows/search.py、operators/search/；来源实现仍在 retrieval/、lookup/ | 快照、筛选后事件、范围与完整性信息 | 首次分析主责（待定） |
| 首次分析与卡片生成 | 待定 | workflows/analysis.py、operators/analysis/ | 事件和初始卡片；失败时已完成卡片及安全错误记录 | 审查主责（待定） |
| 审查与修订 | 待定 | workflows/review.py、operators/review/、review/ | 已终结卡片、逐轮记录和升级原因 | 报告主责（待定） |
| 汇总与报告 | 待定 | workflows/report.py、operators/report/、reporting.py | 顺序恢复后的卡片、报告草稿与运行清单 | 主流程协调人和人工审核人（均待定） |

SnapshotSource/SelectDailyEvents 属于输入准备；AnalyzeEvents/ExplodeCards 属于分析；六种审查节点属于审查；CollectCards/RenderDraft/ReportReviewLoopOperator/SaveRun 属于报告。反馈子图负责连接拆卡与汇总节点，节点实现仍由对应主责维护，构图调用不改变代码所有权。

当前搜索阶段接收标准快照，未来每日发现 Search 接入由搜索主责负责。定向补查的外部查询实现由来源维护者评审，何时补查、如何进入修订由审查主责评审。另一开发线的采集能力不在本次重构中重复实现或删除。

## 共享部分

| 范围 | 主责 | 责任与评审 |
| --- | --- | --- |
| 顶层 DAG 与 CLI | 待定 | workflows/daily.py 及 CLI；四段组装、配置、环境生命周期、端到端验收；子流程不得自行提交或关闭顶层环境 |
| 公共业务契约 | 待定 | contracts/；现有 schemas.py、retrieval/contracts.py、workflow/contracts.py 按领域维护；提供方与所有直接接收方共同评审 |
| 运行资源与预算 | 待定 | runtime/、agents/harness.py；计时、trace、连接和关闭；运行状态不冒充业务 JSON |
| 模型研究共享实现 | 待定 | agents/research.py 同时服务首次分析与修订，两个子流程主责共同评审共享修改 |
| 离线调试与回归 | 待定 | 子流程调试入口、tests/、现有节点样例；各段维护自己的正常与失败例，集成主责验收全链 |

## 算子文档对应责任

| 范围 | 算子或材料 | 主责 | 交接评审方 |
| --- | --- | --- | --- |
| 采集与归档 | SourceRetrieval、PersistCollectionCheckpoint、CollectionReceipt、RequireComplete | 待定 | 输入与筛选维护者（待定） |
| 输入与筛选 | SnapshotSource、SelectDailyEvents | 待定 | 首次分析维护者（待定） |
| 事件分析与卡片生成 | AnalyzeEvents、ExplodeCards | 待定 | 卡片审查维护者（待定） |
| 卡片审查与修订 | ReworkCards、MergeRework、ReviewAgentNode、SearchAgentNode、ResearchAgentNode、TerminalCards | 待定；可逐节点细分 | 相邻节点与汇总维护者（待定） |
| 汇总与报告输出 | CollectCards、RenderDraft、ReportReviewLoopOperator、SaveRun | 待定 | 审查维护者和报告审核负责人（待定） |
| 公共数据结构 | contracts/、共享类型与样例 | 待定一人统一协调 | 所有受影响模块维护者 |
| 文档入口和规则 | docs/README、operators索引、模板与维护规范 | 待定 | 各模块主责 |

认领后用具体GitHub账号/姓名替换待定；记录到对应PR。谁改实现谁同步文档，主责核对长期准确性。交接时更新人员、核对版本与待解决项，接收者运行正常例和关键失败例后记录实际结果。

## 交接与分支规则

1. 提供方给出输入/输出模型、正常与异常状态、字段归属、样例和命令；接收方不依赖提供方的私有字典键。
2. 接收方运行一个正常例和一个关键失败例，检查事件/卡片身份、顺序、完整性、审查状态以及失败是否可观察。
3. 公共契约变更列出所有受影响调用方，在同一 PR 更新边界校验、调用方、样例和文档；破坏性变化不得沿用旧版本语义。
4. 从 main 创建短 feature 分支，一个 PR 聚焦一个子流程或一项公共契约变更。公共契约优先合入，依赖方随后更新；堆叠 PR 标注依赖顺序，不把长期共享分支当作 main。

本表约定评审职责，不代表 GitHub 已配置审批权限。人员认领后再决定 CODEOWNERS；技术交接不替代日报最终人工审核。
