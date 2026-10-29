# 算子接口手册

协作开发按[四个子流程](../contributing/workflows.md)认领；本手册仍保留原有五类导航，避免改变既有文档入口。顶层构图在 workflows/daily.py，节点实际实现在 operators/，旧 pipeline.py/review/graph.py 兼容导出。阶段业务契约见[交接模型](../contracts/stages.md)，人员均在[职责表](../contributing/ownership.md)登记。节点名称、数量和连接保持原图一致。

按职责分五类：采集与归档、输入与筛选、事件分析与卡片生成、卡片审查与修订、汇总与报告输出。

用户提供的主流程图从SnapshotSource到SaveRun，共16个执行实例；ReworkCards和TerminalCards各有两个实例，对应14个类。加上采集与归档4个类，本手册说明18个公共算子类。内部_AgentNode、普通Agent服务和构图函数不另算业务节点，依赖在相关页面解释。

主流程仍按[README当前算子图](../../README.md#当前算子图)定位；[采集入口](collection/source-retrieval.md)先形成快照，再供日报读取。保留图中节点名及两条终态路径。

同一套文档可从[公共数据结构](../contracts/README.md)、[离线示例](../../examples/operators/README.md)或[负责人表](../contributing/ownership.md)进入。

## 采集与归档

| 算子详情 | 职责 | 图中位置/入口 |
| --- | --- | --- |
| [SourceRetrieval](collection/source-retrieval.md) | 按请求采集来源材料 | run_collection |
| [PersistCollectionCheckpoint](collection/persist-collection-checkpoint.md) | 保存采集包并生成检查点 | run_collection |
| [CollectionReceipt](collection/collection-receipt.md) | 校验检查点中的manifest哈希 | run_collection |
| [RequireComplete](collection/require-complete.md) | 在继续处理前检查采集完整性 | run_collection；RequireComplete仅作为可单独调用门控 |

## 输入与筛选

| 算子详情 | 职责 | 图中位置/入口 |
| --- | --- | --- |
| [SnapshotSource](input/snapshot-source.md) | 发送已解析的快照批次 | SnapshotSource |
| [SelectDailyEvents](input/select-daily-events.md) | 筛选目标日事件并检查数量 | SelectDailyEvents |

## 事件分析与卡片生成

| 算子详情 | 职责 | 图中位置/入口 |
| --- | --- | --- |
| [AnalyzeEvents](analysis/analyze-events.md) | 逐事件完成首次分析 | AnalyzeEvents |
| [ExplodeCards](analysis/explode-cards.md) | 将卡片批次拆成单卡消息 | ExplodeCards |

## 卡片审查与修订

| 算子详情 | 职责 | 图中位置/入口 |
| --- | --- | --- |
| [ReworkCards](card-review/rework-cards.md) | 筛出需要进入或继续审查的消息 | 图中ReworkCards与ReworkCards_1 |
| [TerminalCards](card-review/terminal-cards.md) | 筛出可以进入汇总的消息 | 图中TerminalCards与TerminalCards_1 |
| [MergeRework](card-review/merge-rework.md) | 接收初始与返工消息并检查异常轮次 | MergeRework |
| [ReviewAgentNode](card-review/review-agent-node.md) | 逐轮审查卡片并决定下一步 | ReviewAgentNode |
| [SearchAgentNode](card-review/search-agent-node.md) | 按审查问题补充证据 | SearchAgentNode |
| [ResearchAgentNode](card-review/research-agent-node.md) | 根据反馈修订卡片并返回复审 | ResearchAgentNode |

## 汇总与报告输出

| 算子详情 | 职责 | 图中位置/入口 |
| --- | --- | --- |
| [CollectCards](report/collect-cards.md) | 收齐同批终态卡并恢复原顺序 | CollectCards |
| [RenderDraft](report/render-draft.md) | 组织并渲染报告草稿 | RenderDraft |
| [ReportReviewLoopOperator](report/report-review-loop.md) | 审查整篇报告并修订 | ReportReviewLoopOperator |
| [SaveRun](report/save-run.md) | 保存报告、证据卡与运行记录 | SaveRun |

## 使用与维护

每页包含构造/执行接口、输入输出、失败和副作用、正常/关键边界示例与源码位置。方法签名保留源码写法，继承接口注明来源。

使用[算子模板](../templates/operator.md)，按[维护规范](../contributing/operator-docs.md)更新。节点、连接、数据契约或产物改变时，同PR同步图、架构、详情和样例。

核对日期：2026-10-29；源码基线：fb12e5ddce272e6b3901e0952e857b44ce5071c7。模型示例仅为fake/fixture，不是模型质量实测。
