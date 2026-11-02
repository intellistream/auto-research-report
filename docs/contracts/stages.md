# 四段业务交接契约

可执行定义位于 [contracts/stages.py](../../src/sage_vllm_daily/contracts/stages.py)。这些模型用于实际节点边界和离线子流程交接，不替换既有领域模型。当前 schema_version 为 1.0，未知字段被拒绝。

| 阶段 | 输入 | 输出 | 关键约束 |
| --- | --- | --- | --- |
| 搜索与输入准备 | Snapshot 或已验证采集包、日期、事件上限 | PreparedInput | 采集完整；事件唯一且与原快照一致；筛日、选材料与字符预算由输入准备节点执行，缺失原因记入 `evidence_gaps` |
| 首次分析 | PreparedInput、分析依赖 | AnalyzedBatch | 默认每个事件一张卡；声明 `units` 时每个分析单位一张卡，卡片身份与单位相符、顺序与 `units` 一致；已交接首轮证据原样进入卡片 |
| 审查与修订 | AnalyzedBatch、审查配置 | ReviewedBatch | 卡片终结或显式关闭审查；保留逐轮记录；关闭审查不代表通过 |
| 报告 | ReviewedBatch、报告配置 | ReportBatch | 结构报告、Markdown、报告审查状态与日志齐全 |

每个阶段输出继承前段必要的业务字段。PreparedInput 包含 snapshot/events，以及可选的首轮证据 `evidence`、缺口 `evidence_gaps` 与正文语义 `body_semantics`；AnalyzedBatch 增加 cards；ReviewedBatch 增加 review_log/review_disabled；ReportBatch 增加 report_structured、report、report_review、report_review_issues、report_review_reason、report_review_log。

报告阶段内部用 RenderedBatch 表示 ReviewedBatch 加 report_structured/report；它是 RenderDraft 的直接输出。ReportBatch 继承 RenderedBatch 并增加报告审查字段。RenderDraft 在组稿前校验 ReviewedBatch，非法未终结卡不能先触发报告工作、到保存时才被拒绝。

## 首次证据与缺口

`PreparedInput` 用两个并列列表描述首次分析的取数结果，二者都默认为空，因此旧批次与旧检查点继续成立：

| 字段 | 语义 |
| --- | --- |
| `evidence: list[EvidenceAttachment]` | 分析真正收到的材料。`item.item_id` 等于采集 `material_id`，另带 `record_id`/`response_id`/`sha256`，可回指归档；`truncated=true` 表示只保留了材料前缀，`item.text` 就是全部可用内容 |
| `evidence_gaps: list[EvidenceGap]` | 分析没收到什么、为什么。`reason` 为闭集：`record_missing`、`no_materials`、`material_excluded`、`char_budget`；`cause` 保留选择判定的原文；`material_excluded` 与 `char_budget` 必须列出被排除的材料及各自原因 |
| `body_semantics` | `single_material`（默认，`event.body` 是单一材料原文）或 `flattened_summary`（`event.body` 是多材料拼接摘要）。为 `flattened_summary` 时，无证据的事件不得回退到 `event.body` |

约束：证据与缺口都只能指向被选事件；每个事件至多一条缺口；同一事件内 locator 唯一；同一 `material_id` 在多事件间出现时必须文本与摘要完全一致；缺口声明"没有证据"时该事件不得同时存在附件。

截断只发生在预算不足时：材料按 `pr_body` 优先、其次按创建时间顺序尽量整份放入，放不下的那一份保留前缀并置 `truncated`（`EvidenceItem.truncated` 为真，`EvidenceAttachment.truncated` 是它的校验别名）；剩余预算不足 200 字符时整份丢弃。同一材料在多个事件间只算一次前缀，因此不会出现同一 `material_id` 两种文本。

`evidence_gaps` 只表示**该事件没有任何可用首轮证据**；事件已有证据、但部分材料因预算、截止时间或资格规则没有交付时，记入 `omitted`（`OmittedMaterial`：event_id、material_id、cause）。两者互斥，避免把“有一些证据”读成“证据已经完整”。

缺口会阻止卡片自动通过：审查节点在本事件存在缺口、且卡上没有属于同一 PR 的补查证据（`retrieved_round>0` 且 locator 与事件仓库/编号一致）时把 `pass` 改为 `escalate`；补查成功后才解除。每轮 review_log 的 `evidence_completeness` 记录 `{gap, truncated, omitted, backfilled}`。截断与被舍弃材料只记录，不阻止通过。

卡片有两种作用域，由 `EvidenceCard` 的互斥校验决定：

- **单事件卡**（默认，旧形态）：`event` 非空，卡片描述该事件（`occurred_at`），`card_id` 为 `event_id`。材料本身是捕获状态（`temporality`），不是该事件发生时的历史文本。
- **单位卡**：`unit` 非空且 `events` 列出该单位覆盖的全部事件，`card_id` 为 `unit_id`。卡片描述被分析的代码版本或论文版本，事件列表说明当天为什么关注它。

分析、审查与报告都不得把整个 PR 的改动表述为某一条事件发生时刻的改动。单位卡因此不能用某条事件的正文充当单位正文：它的逐字引用只能来自 `evidence_items`。

## 分析单位与来源无关事件

事件决定候选，版本决定分析对象。`AnalysisUnit`（`schemas.py`）是分析身份，不是新的卡片模型：

| 字段 | 语义 |
| --- | --- |
| `unit_id` | 版本已证明为 `源:标识@版本`；未证明为 `源:标识@unknown:{event_id}`，既不会与已知版本相等，也不会让同一 PR 的两个未证明分析撞号 |
| `source_type` | `github` 或 `arxiv` |
| `source_identity` | `vllm-project/vllm#12345` 或 `2407.08608`（类型不重复出现在标识里） |
| `version_identity` | `v2` 形式的 arXiv 版本，或 `None`。GitHub 目前必须是 `None`：没有任何到达此处的 GitHub 事件携带版本，声称版本会被模型直接拒绝 |
| `event_ids` | 按入选顺序列出的事件 ID；至少一个。`version_identity` 为 `None` 时必须恰好一个——未经版本证明的多个事件不得共享分析单位 |
| `title` / `url` | 被分析对象自身的标题与链接，不从某条事件里挑代表 |

`PreparedInput.units` 默认为空，表示旧的逐事件映射；当前由 `SearchEvents` 在**批次含论文**时生成（论文没有 PR 身份，不能是事件级卡片）。非空时必须**恰好分区** `events`：没有事件被两个单位认领、没有一个入选事件漏掉、单位内每个事件与单位的来源与版本一致、单位 URL 就是其事件上报的 URL。这条校验是"同一 PR 同一版本聚合、不同版本隔离、版本未知不伪造成已知"的唯一落点。

`AnalyzedBatch` 与 `AnalysisCheckpoint` 在 `units` 非空时按单位序对齐，并检查卡片重述的事件与交接的 `events` 逐字段相等。卡片可以携带事件副本，但不能改写它——同 ID 事件被改了时间、标题、正文或状态，在交接处即被拒绝，下游无需重复判断。

论文事件是独立类型 `PaperEvent`，不是填了空值的 `RawEvent`：它有 `arxiv_id`、`version`、`abstract`、`first_submission`/`version_update`，没有 `repository`、`pr_number` 或 `status`。`url` 的 `vN` 后缀必须与 `version` 一致，不允许用未固定版本的地址冒充已固定版本。`InputEvent = RawEvent | PaperEvent` 是普通联合而非判别联合：旧归档没有 `source_type` 判别值，而两个模型的必填字段互斥，选择仍然唯一。

`AnalysisFailure.event_id` 记录失败作用域的卡片身份：单事件模式是事件 ID，单位模式是单位 ID。失败仍按分析记账，不按事件记账。

`evidence_index()` 与 `gap_index()` 是算子内部索引，不进入传输格式。`AnalyzedBatch`、`ReviewedBatch`、`AnalysisCheckpoint` 继承 `PreparedInput`，所以证据与缺口随阶段自动下传，失败检查点也保留。

`AnalyzeEvents` 在 fixture 与模型路径都把当前事件的附件写入卡片。模型代理收到的是附件副本；若返回的卡片改写、删去或增加了已交接的首轮证据，该事件分析失败。`flattened_summary` 且无附件时，卡片必须保持零证据。模型提示只携带事件元数据和所选 `EvidenceItem.text`，不再额外传入 `event.body`。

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

搜索交接已能接受 `CollectionBundle`：`SearchEvents` 从已验证归档筛事件并选材料（`run --collection`）。arXiv 论文现已由 typed projection 转为 `PaperEvent` 并进入首次分析，摘要作为 `arxiv_abstract` 证据；GitHub-only 采集仍走旧的逐事件映射，输出不变。**单位粒度仍是临时的**：每个事件一个单位，PR 级聚合属 Stage 3。
