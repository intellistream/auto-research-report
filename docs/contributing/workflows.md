# 四段工作流协作开发指南

本次交付落实职责边界、阶段契约、代码拆分和离线调试。原有 examples、scripts、schemas 不作清理。MingXuan 与 shiwen 共同负责 SearchEvents、AnalyzeEvents，Ruicheng 牵头与 Zhe、Changwu 打磨 Agent 环路，ziao 负责相关工作关联及两层分类组稿；共享职责与交接要求见[负责人登记](ownership.md)。算子细节沿用 [PR #15](https://github.com/intellistream/auto-research-report/pull/15) 合入的[手册](../operators/README.md)与[模板](../templates/operator.md)。

## 从哪里开始修改

完整目录、依赖规则和旧路径迁移表见[项目结构说明](project-layout.md)。构图在 `orchestration/`，离线调试在 `devtools/`，旧 `workflow/` 仅保留兼容导出。

| 工作 | 首先阅读 | 实现位置 |
| --- | --- | --- |
| 改整体阶段顺序或接线 | orchestration/daily.py | 顶层和对应子图；同步流程图与整图测试 |
| 改搜索结果如何进入分析 | orchestration/search.py、contracts/stages.py | operators/search/ 和阶段适配器 |
| 改首次分析 | orchestration/analysis.py | operators/analysis/、agents/research.py |
| 改审查、补查、重写 | orchestration/review.py | operators/review/；具体模型策略在 agents/、review/ |
| 改汇总与报告 | orchestration/report.py | operators/report/、reporting.py |
| 改跨阶段字段 | contracts/stages.py | 模型、两个相邻阶段和契约测试一起修改 |
| 改预算和资源关闭 | runtime/、agents/harness.py | 运行时实现与虚拟时钟/异常清理测试 |

`pipeline.py` 与 `review/graph.py` 保留兼容导出。旧代码可继续从那里导入；新增实现应从职责模块导入。模块拆分不意味着新增网络服务，当前仍是同进程执行，不能把运行上下文直接 JSON 化传给另一服务。

## 依赖方向与构图约定

依赖方向为 CLI → orchestration → operators → 领域实现/外部适配器。业务 contracts 只描述数据和约束；它不依赖 CLI 或 SAGE 节点。runtime 管理进程内计时、trace、连接及资源生命周期。devtools 调用生产实现用于离线开发，不成为算子或构图的依赖。

`daily.py` 是主流程的阅读入口。子流程接受已有环境/输入流并返回输出流，不自行创建或提交另一运行环境。顶层负责提交与关闭，错误也必须走资源释放路径。审查子图内部保留反馈边，不能用普通顺序循环替代后声称仍验证了 SAGE 接线。

四个逻辑阶段不要求四段各拥有独立进程。ExplodeCards 和 CollectCards 分属分析、报告职责，但由审查子图连接以形成拆卡—反馈—收齐路径；职责归属见负责人表。

## 接入 MingXuan、shiwen 共同开发的 SearchEvents

当前主链输入仍是 Snapshot，搜索/输入准备阶段负责校验、筛日与去重。新的每日发现 Search 应通过这一阶段的契约进入后续分析；它的网络采集实现不由本次重构重复开发。采集不完整必须明确失败，空结果必须与失败区分。原始材料、版本、时间窗口的保真映射由提供方和接收方共同验收。

不要仅将 CollectionBundle 强制转型成阶段对象，也不要把论文伪装为 GitHub RawEvent。超出当前 v1 数据模型的能力要在独立接口 PR 中同时修改分析与报告调用方。本次提供协作边界，不宣称每日发现或论文主链已完成。

## 成员交付一个改动的步骤

1. 在负责人表认领子流程；从最新 main 创建短 feature 分支，声明是否修改公共契约。
2. 先运行该阶段已有正常和失败样例，理解输入、输出、资源归属及错误状态。
3. 将外部服务替换为确定性依赖，修改真实节点或领域实现；不在调试入口另外复制一套业务逻辑。
4. 对新行为写有区分能力的回归：错误输入应被拒绝，正常结果不得被误判，且失败不能变成成功草稿。
5. 用标准业务输入独立运行子流程，再运行全链。节点案例解释接口，全链检查反馈与汇总，两者不能互相替代。
6. 同步算子页、阶段契约和参数说明；接线变化同步 README 图和架构图。邀请相邻流程负责人核对交接。

## 公共契约变更清单

| 检查项 | 需要提供的证据 |
| --- | --- |
| 身份与归属 | 事件、卡片、批次 ID 一致；重复和跨事件结果被拒绝 |
| 顺序 | 乱序返回仍按声明的输入顺序汇总 |
| 完整性 | 空批次可结束；partial/failed 不被解释成“没有更新” |
| 审查状态 | pending 不能悄悄当作通过；关闭审查仍保留待核实语义 |
| 错误 | 类型/安全错误码可见；不记录任意异常文本、模型正文或密钥 |
| 资源 | 网络客户端、trace writer 与时钟留在运行上下文；失败也能释放资源 |
| 兼容 | 旧公开导入、demo/run 和已有节点示例不失效；明确新增字段的默认值与迁移方式 |

## 验收范围

必须覆盖全链正常运行、空批次、不完整输入拒绝、补查重写后通过、重复终态、预算升级和首次分析失败。单卡活动预算应跨轮累计但不消耗其他卡的等待时间；首次分析失败须保留已完成结果与安全错误记录，不能写正常成功清单。

默认调试不发 HTTP、不读取个人模型密钥。离线流程证明结构和控制逻辑，不证明真实模型质量。真实模型/来源验证单独记录范围和限制，不以 fixture 的通过率代替内容评估。

通用检查：`python -m pytest`、`ruff check .`、`ruff format --check .`、`python examples/operators/run_examples.py --all`，以及当前阶段与全链调试命令。命令用法见[离线调试](../offline-debugging.md)。
