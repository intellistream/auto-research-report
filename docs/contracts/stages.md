# 四段业务交接契约

可执行定义位于 [contracts/stages.py](../../src/sage_vllm_daily/contracts/stages.py)。这些模型用于实际节点边界和离线子流程交接，不替换既有领域模型。当前 schema_version 为 1.0，未知字段被拒绝。

| 阶段 | 输入 | 输出 | 关键约束 |
| --- | --- | --- | --- |
| 搜索与输入准备 | Snapshot 或已验证采集包、日期、事件上限 | PreparedInput | 采集完整；事件唯一且与原快照一致；采集包入口按 PR 或论文版本形成 `subjects`，再执行取材与字符预算 |
| 首次分析 | PreparedInput、分析依赖 | AnalyzedBatch | 有 `subjects` 时每个 subject 一张卡，否则保持旧快照的每事件一卡；卡片身份、顺序及首轮证据与分析输入相符 |
| 审查与修订 | AnalyzedBatch、审查配置 | ReviewedBatch | 卡片终结或显式关闭审查；保留逐轮记录；关闭审查不代表通过 |
| 报告 | ReviewedBatch、报告配置 | ReportBatch | 结构报告、Markdown、报告审查状态与日志齐全 |

每个阶段输出继承前段必要的业务字段。PreparedInput 包含兼容用 `snapshot/events`、可选的来源分析单元 `subjects`、首轮证据 `evidence`、缺口 `evidence_gaps` 与正文语义 `body_semantics`；AnalyzedBatch 增加 cards；ReviewedBatch 增加 review_log/review_disabled；ReportBatch 增加 report_structured、report、report_review、report_review_issues、report_review_reason、report_review_log。

## PR 分析单元与版本

`SearchEvents` 仍用 `events` 保留当天发生了什么，但以 `subjects: list[PullRequestSubject]` 指定真正的分析/卡片单元。同一批次内按 `repository + pr_number` 只生成一个 subject；其 `activity_events` 保留事件 ID、精确类型、发生时间、来源定位、时间依据及与选定 head 的关系。`subject_id` 固定为 `github:pull:<repository>:<pr_number>`，也是卡片 ID。

`PullRequestVersion` 必须给出 `base_sha`、`head_sha` 和选择原因。存在可归因到截止时间的归档 diff 时选择最新 head，附 `PatchCoverage(material_id,total_files,files_with_patch,unavailable)`；该字段描述归档覆盖，不等于分析实际收到全文，交付范围仍以卡内EvidenceItem及其truncated为准。没有归档 patch 时仍明确记录观察到的版本，但 `selection=observed_record_without_patch` 且 `patch=null`，不得伪装成已检查代码。同一 PR 出现多个版本也只生成一张卡，旧版本 diff 记入 `omitted`，事件列表仍完整保留。旧 `run --input` 快照没有 `subjects`，继续逐事件分析，保持兼容。

报告阶段内部用 RenderedBatch 表示 ReviewedBatch 加 report_structured/report；它是 RenderDraft 的直接输出。ReportBatch 继承 RenderedBatch 并增加报告审查字段。RenderDraft 在组稿前校验 ReviewedBatch，非法未终结卡不能先触发报告工作、到保存时才被拒绝。

## 首次证据与缺口

`PreparedInput` 用两个并列列表描述首次分析的取数结果，二者都默认为空，因此旧批次与旧检查点继续成立：

| 字段 | 语义 |
| --- | --- |
| `evidence: list[EvidenceAttachment]` | 分析真正收到的材料。`item.item_id` 等于采集 `material_id`，另带 `record_id`/`response_id`/`sha256`，可回指归档；`truncated=true` 表示只保留了材料前缀，`item.text` 就是全部可用内容 |
| `evidence_gaps: list[EvidenceGap]` | 分析没收到什么、为什么。`reason` 为闭集：`record_missing`、`no_materials`、`material_excluded`、`char_budget`；`cause` 保留选择判定的原文；`material_excluded` 与 `char_budget` 必须列出被排除的材料及各自原因 |
| `evidence_as_of` | 可选的带时区材料截止时间；日内实验必须明确写入。旧快照默认 null。后续 Search 使用该值与运行限制中较早者，不将补查扩展到新时间。 |
| `body_semantics` | `single_material`（默认，`event.body` 是单一材料原文）或 `flattened_summary`（`event.body` 是多材料拼接摘要）。为 `flattened_summary` 时，无证据的事件不得回退到 `event.body` |

约束：有 `subjects` 时证据、缺口和 omitted 的 `event_id` 字段承载 `subject_id`；旧快照输入仍承载事件 ID。每个分析单元至多一条缺口，单元内 locator 唯一；同一 `material_id` 重复出现时必须文本与摘要完全一致；缺口声明“没有证据”时该单元不得同时存在附件。

截断只发生在预算不足时：材料按 `pr_body` 优先、其次按创建时间顺序尽量整份放入，放不下的那一份保留前缀并置 `truncated`（`EvidenceItem.truncated` 为真，`EvidenceAttachment.truncated` 是它的校验别名）；剩余预算不足 200 字符时整份丢弃。同一材料在多个事件间只算一次前缀，因此不会出现同一 `material_id` 两种文本。

`evidence_gaps` 只表示**该分析单元没有任何可用首轮证据**；已有证据、但部分材料因预算、截止时间、版本隔离或资格规则没有交付时，记入 `omitted`（`OmittedMaterial`：event_id、material_id、cause）。两者互斥，避免把“有一些证据”读成“证据已经完整”。

缺口会阻止卡片自动通过：审查节点在本卡存在缺口、且卡上没有属于同一 subject 的补查证据时把 `pass` 改为 `escalate`；GitHub 按完整仓库/PR 号边界及 GitHub 证据类型、arXiv 要求同一论文 ID 和显式固定版本的 abs/pdf/html locator；无版本、其他版本或其他来源类型不能解除缺口。补查成功后才解除。多事件 subject 只按 subject ID 记一条缺口，不会重复阻止或重复清除。每轮 review_log 的 `evidence_completeness` 记录 `{gap, truncated, omitted, backfilled}`。截断与被舍弃材料只记录，不阻止通过。

采集包入口使用统一的 `subjects`：GitHub 为 `PullRequestSubject`，论文为 `PaperSubject`。两者都直接放在 `EvidenceCard.event` 兼容字段中，不再另设 `AnalysisUnit`/`unit/events` 平行卡片模型。每个 subject 自带其 `activity_events`，并必须恰好覆盖入选事件一次；`AnalyzedBatch` 与失败检查点按 subject ID 对齐。

PR 卡是**PR 级**：当天事件只负责选入 PR，并说明当天发生了什么；代码结论对应 `version.base_sha → version.head_sha`，不能归因到其中某一事件的发生时刻。实际 patch 可支持机制解释，不能单独证明性能收益。

论文卡是**arXiv ID + 版本级**：`PaperSubject.subject_id = arxiv:<id>@<vN>`，其全部 `PaperEvent` 必须具有同一 ID 与版本。`PaperEvent` 是独立类型，含 `arxiv_id`、`version`、`abstract` 和论文事件类型，不伪造 repository/pr_number/status。subject 卡的引用只能来自 `evidence_items`，元数据中的 ID、版本和时间不能充当性能数字证据。

旧快照没有 `subjects` 时仍按事件生成卡片，维持既有 `RawEvent` 兼容链。`AnalysisFailure.event_id` 保留历史字段名，但 subject 输入时承载 subject ID。

`evidence_index()` 与 `gap_index()` 是算子内部索引，不进入传输格式。`AnalyzedBatch`、`ReviewedBatch`、`AnalysisCheckpoint` 继承 `PreparedInput`，所以证据与缺口随阶段自动下传，失败检查点也保留。

`AnalyzeEvents` 在 fixture 与模型路径都把当前分析单元的附件写入卡片。模型代理收到的是附件副本；若返回的卡片改写、删去或增加了已交接的首轮证据，该单元分析失败。`flattened_summary` 且无附件时，卡片必须保持零证据。PR subject 使用代码提示，论文 subject 使用论文提示；正文、patch 与摘要都只从所选 `EvidenceItem.text` 进入。论文 ID、版本和时间戳只用于追溯，不进入性能数字允许集合。

## 兼容适配与运行状态

生产节点仍可接收既有 Python batch 字典，通过 from_batch 校验业务投影、apply_to 将已校验对象写回。这是显式兼容适配，不承诺整个字典可序列化。新调用方应使用阶段模型；旧调用方仍能使用公开算子和字段。

Budget、GraphTrace、CardMessage、CardBatch、资源管理器保留在运行时。业务 JSON 不包含连接、时钟、锁或 trace writer；它不能用于恢复中断时的模型会话和真实预算。离线阶段重放创建新的运行时预算，适合接口联调，不是生产断点续跑。

## 首次分析失败

首次分析失败由 InitialAnalysisFailed 携带 AnalysisCheckpoint，保留输入事件/PR subject、成功卡片与 AnalysisFailure 列表。失败记录字段名仍为 `event_id` 以兼容旧检查点；PR 输入时其值是 `subject_id`。记录另含 stage=analysis、error_type，不保存任意异常正文。

完整运行把检查点保存到本次运行对应的 `.failed/analysis.json`，另有 `analysis.trace.jsonl` 和 status=failed 的 manifest.json。失败不会生成正常 report.md 或 draft_ready manifest。单独分析阶段把失败检查点保存到输出文件名对应的 `.failed/analysis.json`，正常交接 JSON 不生成。

缺少 fixture annotation 也属于明确分析失败，不能被看作空结果。对于配置类型错误和不完整输入应在运行前或边界验证时拒绝；不能用失败空卡替代合法 EvidenceCard。

## 预算语义

图执行为每卡使用 active 计时预算：仅在该卡首次分析、审查、补查、修订的处理上下文中累计时间；等待其他卡不消耗该卡活动时间。token 与工具调用累计不重置。已有独立 agent 调用默认 wall 计时行为保留，避免静默改变外部调用约定。

活动计时不等于整份日报的墙钟截止，也不保证能强制抢占同步 Python 工具。当前没有新增整批 deadline、并发执行或分布式恢复；这些需要另外设计和验收。

## 调试输入与边界

离线阶段只接受 synthetic provenance，日期必须与筛选事件一致。分析阶段必须提供 fixture annotations；报告阶段不能接受尚未终结且未显式关闭审查的卡片。阶段输出可按顺序作为下一阶段输入，具体命令见[离线调试](../offline-debugging.md)。

搜索交接已能接受 `CollectionBundle`：`SearchEvents` 从已验证归档筛事件并选材料（`run --collection`）。GitHub 事件按 PR 聚合并绑定代码版本与 patch；arXiv 论文由 typed projection 转为 `PaperEvent`，再按 ID+版本形成 `PaperSubject`，摘要作为 `arxiv_abstract` 证据。旧快照输入继续逐事件兼容。
