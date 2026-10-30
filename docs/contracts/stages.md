# 四段业务交接契约

可执行定义位于 [contracts/stages.py](../../src/sage_vllm_daily/contracts/stages.py)。这些模型用于实际节点边界和离线子流程交接，不替换既有领域模型。当前 schema_version 为 1.0，未知字段被拒绝。

| 阶段 | 输入 | 输出 | 关键约束 |
| --- | --- | --- | --- |
| 搜索与输入准备 | Snapshot、日期、事件上限 | PreparedInput | 采集完整；事件唯一且与原快照一致；筛日、去重和预算上限由输入准备节点执行 |
| 首次分析 | PreparedInput、分析依赖 | AnalyzedBatch | 每个事件有一张卡，卡片身份与原事件相符，顺序与输入一致 |
| 审查与修订 | AnalyzedBatch、审查配置 | ReviewedBatch | 卡片终结或显式关闭审查；保留逐轮记录；关闭审查不代表通过 |
| 报告 | ReviewedBatch、报告配置 | ReportBatch | 结构报告、Markdown、报告审查状态与日志齐全 |

每个阶段输出继承前段必要的业务字段。PreparedInput 包含 snapshot/events；AnalyzedBatch 增加 cards；ReviewedBatch 增加 review_log/review_disabled；ReportBatch 增加 report_structured、report、report_review、report_review_issues、report_review_reason、report_review_log。

报告阶段内部用 RenderedBatch 表示 ReviewedBatch 加 report_structured/report；它是 RenderDraft 的直接输出。ReportBatch 继承 RenderedBatch 并增加报告审查字段。RenderDraft 在组稿前校验 ReviewedBatch，非法未终结卡不能先触发报告工作、到保存时才被拒绝。

## 兼容适配与运行状态

生产节点仍可接收既有 Python batch 字典，通过 from_batch 校验业务投影、apply_to 将已校验对象写回。这是显式兼容适配，不承诺整个字典可序列化。新调用方应使用阶段模型；旧调用方仍能使用公开算子和字段。

Budget、GraphTrace、CardMessage、CardBatch、资源管理器保留在运行时。业务 JSON 不包含连接、时钟、锁或 trace writer；它不能用于恢复中断时的模型会话和真实预算。离线阶段重放创建新的运行时预算，适合接口联调，不是生产断点续跑。

## 首次分析失败

首次分析失败由 InitialAnalysisFailed 携带 AnalysisCheckpoint，保留输入事件、成功卡片与 AnalysisFailure 列表。失败记录包含 event_id、stage=analysis、error_type；不保存任意异常正文。

完整运行把检查点保存到本次运行对应的 `.failed/analysis.json`，另有 `analysis.trace.jsonl` 和 status=failed 的 manifest.json。失败不会生成正常 report.md 或 draft_ready manifest。单独分析阶段把失败检查点保存到输出文件名对应的 `.failed/analysis.json`，正常交接 JSON 不生成。

缺少 fixture annotation 也属于明确分析失败，不能被看作空结果。对于配置类型错误和不完整输入应在运行前或边界验证时拒绝；不能用失败空卡替代合法 EvidenceCard。

## 预算语义

图执行为每卡使用 active 计时预算：仅在该卡首次分析、审查、补查、修订的处理上下文中累计时间；等待其他卡不消耗该卡活动时间。token 与工具调用累计不重置。已有独立 agent 调用默认 wall 计时行为保留，避免静默改变外部调用约定。

活动计时不等于整份日报的墙钟截止，也不保证能强制抢占同步 Python 工具。当前没有新增整批 deadline、并发执行或分布式恢复；这些需要另外设计和验收。

## 调试输入与边界

离线阶段只接受 synthetic provenance，日期必须与筛选事件一致。分析阶段必须提供 fixture annotations；报告阶段不能接受尚未终结且未显式关闭审查的卡片。阶段输出可按顺序作为下一阶段输入，具体命令见[离线调试](../offline-debugging.md)。

本次 Search 交接边界仍使用 Snapshot/RawEvent；CollectionBundle 与论文材料的映射需要来源和分析维护者共同完成，不能把此页理解为已经完成多来源主链。
