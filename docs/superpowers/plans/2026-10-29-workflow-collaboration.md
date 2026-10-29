# 工作流协作重构实施计划

> **For agentic workers:** Use subagent-driven-development to implement and review this plan. Each stage must use the production code path and preserve existing public commands.

**Goal:** 落实四段职责、可执行公共契约、集中构图和离线全链/子流程/算子调试，便于成员独立开发与交接。

**Architecture:** 顶层工作流拥有环境与资源生命周期，四个子流程只组装节点；业务契约与进程内运行状态分开。旧 pipeline 和 review.graph 导出兼容接口，采集侧实现留给正在进行的独立工作。

**Tech Stack:** Python 3.11–3.13、SAGE 0.3.2.4、Pydantic、pytest、ruff。

## 范围与验收

- [x] 职责：搜索/输入、首次分析、审查/修订、报告四段；列出代码所有权、提供方/接收方与正常/异常交接要求。人员只登记已确认安排。
- [x] 契约：实际阶段边界校验事件、卡片、失败结果与报告；业务状态可导出，Budget/Trace/客户端不冒充 JSON 协议。
- [x] 分层：真实节点实现迁入 operators，子图进入 workflows，daily 集中组装，CLI 只做参数和调用。现有公开导入与命令保持兼容。
- [x] 离线：完整图、四个子流程、单节点入口走真实接线/节点，外部调用用可注入替身。覆盖空输入、采集不完整、重复终态、补查反馈、预算与分析失败。
- [x] 回归：三张卡各45秒的假时钟测试证明其他卡等待不会耗尽单卡活动预算；首次分析中途失败保留已完成结果与失败审计，不产生假成功清单。
- [x] 文档：沿用 PR #15 模板更新手册、契约、负责人、运行示例；当前节点/连接变化才更新图结构。
- [x] 验证：全量 pytest、ruff check、ruff format --check、demo、节点示例、子流程调试、git diff --check；独立规格审查后再做代码质量审查。

## 边界

不删除/重整 examples、scripts、schemas，不做种子去重；不实现或退役另一位成员负责的 Collect/Search；不加入服务部署。旧采集入口继续工作，输入准备层提供可替换接入点。不得把目标 Search 节点画成当前已经实现的每日发现能力。

## 交付顺序

1. 在 feature 分支冻结现有接口与测试基线。
2. 提取生产节点、子图和运行时上下文；增加阶段边界及回归测试。
3. 完成离线调试命令、交接说明和算子手册同步。
4. 完成独立规格审查与代码质量审查，修复发现后运行全量验收并提交可评审变更。
