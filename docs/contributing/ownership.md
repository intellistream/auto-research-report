# 文档负责人登记

姓名/账号尚待团队认领。本表先给清晰职责和接收方，不从历史任务代号推定当前人员。每个算子应有一名主责；同一人可负责多页。

| 范围 | 算子或材料 | 主责 | 交接评审方 |
| --- | --- | --- | --- |
| 采集与归档 | SourceRetrieval、PersistCollectionCheckpoint、CollectionReceipt、RequireComplete | 待指定 | 输入与筛选维护者（待指定） |
| 输入与筛选 | SnapshotSource、SelectDailyEvents | 待指定 | 首次分析维护者（待指定） |
| 事件分析与卡片生成 | AnalyzeEvents、ExplodeCards | 待指定 | 卡片审查维护者（待指定） |
| 卡片审查与修订 | ReworkCards、MergeRework、ReviewAgentNode、SearchAgentNode、ResearchAgentNode、TerminalCards | 待指定；可逐节点细分 | 相邻节点与汇总维护者（待指定） |
| 汇总与报告输出 | CollectCards、RenderDraft、ReportReviewLoopOperator、SaveRun | 待指定 | 审查维护者和报告审核负责人（待指定） |
| 公共数据结构 | contracts/、共享类型与样例 | 待指定一人统一协调 | 所有受影响模块维护者 |
| 文档入口和规则 | docs/README、operators索引、模板与维护规范 | 待指定 | 各模块主责 |

认领后用具体GitHub账号/姓名替换待指定；记录到对应PR。谁改实现谁同步文档，主责核对长期准确性。交接时更新人员、核对版本与待解决项，接收者运行正常例和关键失败例后记录实际结果。
