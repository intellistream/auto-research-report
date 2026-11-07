# 项目基线 v1

记录日期：2026-11-07。核查对象：`main@66bdad4f59a72b1ef6181b33a215855eba440b85`（PR #39 合并后）。

本文固定已有依据，不把规划方案当成已批准决策，也不把主干代码、开放 PR 或历史实验当成完整产品验收。下述“已确认分工”“现有需求基线”“已核实事实”和“待决事项”分别维护。后续调整须给出来源、影响和对应 issue / PR，保留 Git 历史。

## 1. 本次已确认的分工与保留要求

2026-11-07 项目负责人明确调整为：

| 小组 | 成员 | 已确认范围 |
| --- | --- | --- |
| 采集组 | 明轩、世文 | 采集方向；继续承接 SearchEvents / AnalyzeEvents 的既有联合交接 |
| Agent 组 | 李昶吾、王子澳、张睿诚 | Agent 方向；组内各节点和报告生产的细分任务在阶段 issue 中确认 |
| 网站组 | 曹哲 | 网站方向；需要规划网页设置和内容展示 |

- 先记录能确定的内容，再整理现有 issue 和分阶段计划。阶段计划应标出需要新增的子 issue。
- **论文搜索入口 PR 保留。** 本次基线整理不关闭论文相关 PR，不把“保留”解释为可以直接合并或已经验收。现有论文来源与主链接入分别见 [#6](https://github.com/intellistream/auto-research-report/pull/6)、[#28](https://github.com/intellistream/auto-research-report/pull/28)，整合候选见 [#30](https://github.com/intellistream/auto-research-report/pull/30)。
- 本次没有指定新的组长、个人节点分工、网站技术栈、公开访问范围、部署平台、发布时间、自动发布权限或质量阈值。
- 人员帐号及职责边界统一登记在[职责表](contributing/ownership.md)。旧分工不再作为新任务分配依据。

## 2. 现有需求基线

以下来自已有项目说明和 issue，不表示这些要求已经全部实现或验收。存在冲突时，日报候选范围按后出的 #32 / #38 核对；旧活动采集入口的兼容范围单独说明。

### 2.1 目标与来源

项目基于 SAGE 生成证据可追溯的中文 vLLM / vLLM-Ascend 推理性能优化日报草稿。工程来源为 `vllm-project/vllm` 和 `vllm-project/vllm-ascend`；论文来源及其版本保真继续保留为工作方向。

正常链路包括候选发现、首次取材与分析、Review / Search / Research 反馈、写作与组稿。来源不足、采集不完整、分析失败和未解决问题必须可见，不能伪装成“当天没有更新”或已经审核通过。

依据：[README](../README.md)、[架构](architecture.md)、[#3](https://github.com/intellistream/auto-research-report/issues/3)、[#8](https://github.com/intellistream/auto-research-report/issues/8)。

### 2.2 日报的 GitHub 候选范围

- 日报常规候选按**目标日合并的 PR**确定，以 `merged_at` 为准。默认时区 `Asia/Shanghai`，窗口为 `[当天 00:00, 次日 00:00)`。
- 当天新建未合并、关闭未合并、仅有活动但合并时间在窗口外的 PR 不属于当天合入候选。
- 同一仓库同一 PR 在同一批次保留一个分析主体 / Card，同时保留相关活动、材料来源和版本；不能因旧日报曾报道创建事件而直接删除今天的合入事件。
- 日期归属、相关性、取材完整性、分析和审查状态分别记录。

依据：[#32](https://github.com/intellistream/auto-research-report/issues/32)、[#38](https://github.com/intellistream/auto-research-report/issues/38)。这些是日报要求；独立 `collect` 和旧归档的兼容行为不能未经迁移直接改写。

### 2.3 PR 初筛与成本边界

复用 [#38](https://github.com/intellistream/auto-research-report/issues/38) 作为详细需求入口，不另建一套互相竞争的筛选标准。

1. 完整发现并登记候选，随后初筛、有界复核、按需取材，再进入首次分析和审查。
2. 判断实际改动对象与动作。标题、标签、性能关键词和模板中的性能勾选不能单独决定去留。
3. 保留 `relevant / irrelevant / uncertain` 三态。只有材料充分的明确无关项支持自动排除；模型失败、空材料、截断和预算耗尽不能写成无关。
4. 有明确优化机制但缺少 benchmark 的工作可以相关；直接阻塞推理服务的启动、持续运行或资源可用性修复也可以相关。不得编造量化收益。
5. 所有候选都需要当前状态及可追溯处理回执。保留排除依据、原始材料引用、规则和模型版本、预算与失败信息。
6. 条目数、页数和固定 Top-N 不是业务筛选配额。质量与成本分别报告；没有全体参考标注，不能声称全量召回率已经测得。

摘取策略、字符 / token 上限、复核预算、字段名和数值验收线仍须实现与验证后确定。#38 中标为建议的 Prompt、抽样方案和实现细节不因本文而升级为不可更改决策。

### 2.4 内容与发布约束

- 事实、推断、测量条件、版本与缺失信息必须有区别；引用存在不等于结论正确。
- 报告消费经校验的 Card 正文与凭据，不自行改写受保护的结果、条件、限制和引用关系。生产写作失败不得静默回退成旧分析正文。
- 自动流程产出仍是 `needs_review` 草稿；尚未确认最终人工审核人和发布责任。网站展示方式必须继续区分草稿、待核查和已批准发布状态。
- API key 只由环境配置提供；默认 CI 和演示不使用个人密钥或真实推理服务。
- 修改实现时，同 PR 同步接口、受影响调用方、文档、正常与失败示例。

依据：[Card 正文交接](contracts/agent-report-handoff.md)、[日报契约](contracts/daily-report.md)、[协作规则](../CONTRIBUTING.md)、[维护规范](operators/maintenance.md)。本文不授权部署、对外公开或自动发布。

## 3. 已核实的主干事实

这是固定提交的实现和文档快照，不是新的验收结论。

| 领域 | 主干事实 | 尚不能由此得出的结论 |
| --- | --- | --- |
| 运行与采集 | `run --input` 快照链、`run --collection` 归档链与 `run --collect` 采集链已存在；采集包按 PR 聚合并带版本和首轮证据 | 不代表每天完整真实采集到成稿均稳定通过 |
| 候选初筛 | 已有 `ModelScreen`、`candidate_policy`、`selected-v1` 和缓存；来源契约已有 `activity / merged` 两种 `discovery_scope` | 不代表 #32 / #38 所有入口、异常和归档兼容已经验收 |
| Agent 与写作 | 已有审查、定向补查、修订反馈和生产写作；Card 正文、证据绑定及写作审计进入报告交接 | 不代表语义准确率、修复率、成本和真实日链已达到最终验收线 |
| 日报格式 | #39 已合并；当前使用 `inference-v2` 与 `stage-role-v5`，十一章日报，分别保留“输出返回与状态更新”和“资源回收与缓存保留”；Markdown / Word 生产路径已存在 | 不代表旧 issue 中“未做 Word”“未定一级分类”的描述仍然有效，也不代表整报无需人工审核 |
| 论文 | 统一采集包已有 arXiv 记录；主干 README 仍明确论文尚未进入首次分析。独立来源与主链接入存在开放 PR | 不代表论文已经端到端进入主干日报，不能将论文伪造成 GitHub PR |
| 网站 | 核查的主干文件树未见独立前端应用或网站交付目录；当前可核实产物以 CLI、归档和报告文件为主 | 不代表仓库外没有原型，也不能宣称已有网站上线 |

实现依据：
- [固定版本 README](https://github.com/intellistream/auto-research-report/blob/66bdad4f59a72b1ef6181b33a215855eba440b85/README.md)
- [SearchEvents 初筛实现](https://github.com/intellistream/auto-research-report/blob/66bdad4f59a72b1ef6181b33a215855eba440b85/src/sage_vllm_daily/operators/search/planning.py)
- [采集契约](https://github.com/intellistream/auto-research-report/blob/66bdad4f59a72b1ef6181b33a215855eba440b85/src/sage_vllm_daily/retrieval/contracts.py)
- [日报交接契约](https://github.com/intellistream/auto-research-report/blob/66bdad4f59a72b1ef6181b33a215855eba440b85/docs/contracts/daily-report.md)
- [主干文件树](https://github.com/intellistream/auto-research-report/tree/66bdad4f59a72b1ef6181b33a215855eba440b85)

## 4. 未合入工作的处理边界

核查时 [#34](https://github.com/intellistream/auto-research-report/pull/34) 仍开放，HEAD 为 `f77eaa096b34444e1da92d455d12a945271112c0`。#38 已记录搜索 / 详情合并时间冲突和旧 merged 归档兼容问题，不能只凭旧 CI 通过宣称这些问题已修复。#31 的筛选经验可以审阅吸收，但不能把它与 main 现有通道并排合并形成双重筛选。

论文相关 #6、#27、#28、#30 及前置 #22 需要逐一比较当前 main、独有改动、依赖和实际验证。本文不改变它们的状态，不抹掉原作者提交，也不把“包含在整合候选中”当成已合入主干。

Issue / PR 状态会变化；本节记录本次核查，不作为自动关闭列表。关闭过时 issue 时应记录替代任务与未完成项的去向，不能用关闭动作冒充交付完成。

## 5. 必须留到阶段计划或设计子 issue 的事项

- **人员与接口：** 各组个人节点分工、是否指定组长、报告生产与网站接收的细分责任、顶层 DAG、公共契约、运行预算及最终人工审核 / 发布责任。
- **采集验收：** #34 / #38 修复及实际入口一致性、完整日候选回执、错误排除评估、预算 / 续跑语义、论文版本与主链交接。
- **Agent 验收：** 经人工核对的测试集、误放行 / 误报 / 修复能力的口径和阈值、真实模型多次结果、成本上限与失败恢复。
- **网站设计：** 使用者和访问范围、信息架构、页面与路由、日报 / 条目 / 来源 / 审核信息如何展示、搜索筛选、空结果 / 部分失败状态、移动端与无障碍；待审核条目是否填入位置图、是否移除重复定位展示也须单独决定，不能把当前实现当成永久产品规则。
- **网站实现与发布：** 前后端框架、持久化、API 契约、是否需要账号与编辑审核、权限、部署域名、运维和公开发布规则。
- **阶段顺序与完成条件：** 每阶段目标、依赖、交付物、负责人和验收证据；进入各阶段前新增可独立验收的子 issue。具体排期及承诺未由本文预设。

阶段方案可以提出默认选择，但应明确标注“提案 / 待确认”，在形成决定后再更新本基线。网站展示原型与完整上线、离线测试与真实日链、历史实验与当前质量须分别验收。

## 6. 更新规则

每次更新至少写清：改变了哪项决定或事实、依据是什么、影响哪些接口 / 文档 / issue、哪些内容仍未验收。本文的版本号用于决策基线演进，代码状态始终另记精确提交。不得用后来的编辑抹去旧的证据边界。
