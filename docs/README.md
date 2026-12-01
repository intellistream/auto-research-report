# 开发文档

## 先看什么

生成日报请从 [v2.0 安装、运行与交付指南](daily-report-v2.0.md)开始。

按主题查询近期 PR、论文与研究缺口，见[研究查询 API 与页面接入](research-query-api.md)；两部分的处理节点见[生产日报架构](architecture.md#v20-生产日报流程)和[智能查询处理架构](architecture.md#智能查询处理架构)。

查阅当前主干和网站的交付范围、各项未完成验收及三组分工，见[项目基线与验收入口](project-baseline.md)。

先用[项目目录与依赖边界](contributing/project-layout.md)定位代码、规范导入路径和兼容入口。

新成员先看[四段工作流协作指南](contributing/workflows.md)、[职责与负责人](contributing/ownership.md)、[阶段交接契约](contracts/stages.md)和[离线全链/子流程调试](offline-debugging.md)。具体算子接口继续沿用下面的手册。

Agent与报告生成的最新对接：[给caozhe的Card正文接口](contracts/agent-report-handoff.md)，包含report_content、完整JSON Schema及可执行样例。

1. [架构与数据流](architecture.md)说明生产日报、卡片反馈和失败语义。图示见 [v2.0 生产日报流程](architecture.md#v20-生产日报流程)及[兼容快照链横向图](images/current-operator-graph.svg)。
2. [算子接口手册](operators/README.md)：按当前图的中文标签、实例名和上下游定位，按五类查19个公共算子类的职责、输入输出、调用与例子。
3. [公共数据结构](contracts/README.md)：批次、单卡消息、证据/审查、报告产物、采集检查点。
4. [离线算子示例](../examples/operators/README.md)：不联网、不用模型密钥的运行示例。
5. [算子文档模板](templates/operator.md)、[维护规范](operators/maintenance.md)和[负责人表](contributing/ownership.md)：各成员维护自己部分的统一入口。

## 现有专题资料

| 内容 | 入口 |
| --- | --- |
| 统一工作流协议与示例 | [operator-contracts](operator-contracts.md)、[workflow索引](../examples/workflow/index.json)；适用阶段以原文为准 |
| v2证据约束 | [evidence-contract-v2](evidence-contract-v2.md) |
| 报告验收 | [report-acceptance](report-acceptance.md) |
| Agent 环路与中文编辑 | [问题诊断与实施边界](agent-loop-quality.md)、[编辑 Prompt 包](prompts/editorial/README.md)、[真实模型开发集实验](agent-loop-experiment-20261102.md) |
| 成品条目样板 | [A7：证据、事实包、Qwen 写作与局部修订](editorial-pilot-a7-20261102.md)，含全部失败与候选输出 |
| 自动来源接写作 | [A7：真实取材、自动事实失败与分段写作](agent-loop-auto-research-20261102.md)，不使用人工事实包作为模型输入 |
| 可执行编辑约束 | [write-entry 接口与算子边界](editorial-entry.md)、[实验绑定与补丁验收实测](agent-loop-editorial-contracts-20261102.md)；始终待语义评阅 |
| 材料、事实与表格编译 | [统一表格观测、固定事实字段与真实 Qwen 评阅](agent-loop-facts-tables-20261102.md)，包含所有失败和可重放归档 |
| 逐断言绑定与分句审查 | [同源提取、前提保留与有限修订](agent-loop-claims-20261103.md)，区分模型误判、程序验收和服务失败 |
| 冻结版本与整稿对照 | [同材料复测及完整阅读稿评估](agent-loop-validation-20261103.md)，区分诊断收益与日报质量，不再按少数失败样例叠加规则 |
| 一级栏目分类在线验证 | [43 个真实 PR 的初判与环路对照](report-section-validation-20261103.md)，含限流恢复、预算失败、漏字段和标签争议；当前未通过上线效果验收 |
| 日报聚类与组装初版 | [十章格式、字段拼接与优化位置图母版](templates/daily-report/README.md)；已接通生产 Card，参见 [集成命令](contracts/agent-report-handoff.md#2026-11-04-生产链集成) |
| 评估 | [examples/eval](../examples/eval/README.md) |
| 旧采集入口与迁移 | [Collect 兼容说明](compatibility/collect.md)；SearchEvents 接入前的命令和完整性边界 |
| 采集验证记录 | [retrieval-validation](retrieval-validation-20261028.md) |
| arXiv 主题质量对照 | [固定参考清单、全候选评估和断点续跑](arxiv-topic-evaluation.md)；未标注和请求失败不计为负例 |
| 历史分工 | [student-tasks](student-tasks.md)；当前文档维护认领填负责人表 |

现有专题保持原路径；按算子使用时从手册进入，共享字段引用公共结构说明。生产日报使用 `run --collect` 或 `run --collection`，已有快照可用 `run --input` 回放。

## 技术参考

| 材料 | 分享人 | 日期 | 参考用途 |
| --- | --- | --- | --- |
| [AscendNPU IR 分享材料](references/2026-10-30-AscendNPU_IR.pptx) | yanbo | 2026-10-30 | 昇腾 NPU 编程与编译优化背景，涉及 Triton、Cube/Vector 协同、Tile 与多 NPU 编译。 |

- [逐项评测、PR #22 接收与真实 Search 联调](agent-loop-assisted-review-20261102.md)
- [Card动态聚类与日报组装](daily-report-assembly.md)：用户确认的初版基准、独立可执行入口、目标交付接口、示例与检查边界。
