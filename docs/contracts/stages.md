# 四段业务交接契约

2026-12-04 新增论文取材阶段：启用时，`SearchEvents → PaperHighValueScreen → AnalyzeEvents`。筛选按入选论文同步裁减当前 `PreparedInput` 的 subjects、events 及其附件，PR 和原 Snapshot 保留；原论文 INITIAL 附件仍只接受归档摘要。独立选择记录见[论文高价值契约](paper-screening.md)，不混入仅覆盖 PR 的 `screening` 字段。运行消息 `_paper_screen_selection` 只携带文件引用，既有公共交接版本和字段约束保持。

可执行定义位于 [contracts/stages.py](../../src/sage_vllm_daily/contracts/stages.py)。这些模型用于实际节点边界和离线子流程交接，不替换既有领域模型。当前 schema_version 为 1.0，未知字段被拒绝。

| 阶段 | 输入 | 输出 | 关键约束 |
| --- | --- | --- | --- |
| 搜索与输入准备 | Snapshot 或已验证采集包、日期、事件上限 | PreparedInput | 采集完整；事件唯一且与原快照一致；采集包入口把同一 PR 聚合为 `PullRequestSubject`，把版本化 arXiv 论文投影为 `PaperSubject`，再执行取材与字符预算 |
| 首次分析 | PreparedInput、分析依赖 | AnalyzedBatch | 有 `subjects` 时每个 PR 或论文版本一张卡，否则保持旧快照的每事件一卡；卡片身份、顺序及首轮证据与分析输入相符 |
| 审查与修订 | AnalyzedBatch、审查配置 | ReviewedBatch | 卡片终结或显式关闭审查；保留逐轮记录；关闭审查不代表通过 |
| 报告 | ReviewedBatch、报告配置 | ReportBatch | 结构报告、Markdown、报告审查状态与日志齐全 |

每个阶段输出继承前段必要的业务字段。PreparedInput 包含兼容用 `snapshot/events`、可选的 PR/论文分析单元 `subjects`、首轮证据 `evidence`、缺口 `evidence_gaps`、保留项筛选回执 `screening` 与正文语义 `body_semantics`；AnalyzedBatch 增加 cards、`analysis_fingerprint`、`analysis_receipts` 与失败分区；ReviewedBatch 增加 review_log/review_disabled；ReportBatch 增加 report_structured、report、report_review、report_review_issues、report_review_reason、report_review_log。

## PR/论文分析单元与版本

栏目提议与卡片校验共用 `is_paper_source`，同时识别 PaperEvent、PaperSubject 与 v2 paper origin；论文只能归 `papers`，PR 不能归 `papers`。论文栏目通过来源身份确定，无证据时不确认；确认回执绑定当前输入摘要，证据或正文改变后需要重新确认。

`SearchEvents` 仍用 `events` 保留当天发生了什么，但以 `subjects: list[PullRequestSubject]` 指定真正的分析/卡片单元。同一批次内按 `repository + pr_number` 只生成一个 subject；其 `activity_events` 保留事件 ID、精确类型、发生时间、来源定位、时间依据及与选定 head 的关系。`subject_id` 固定为 `github:pull:<repository>:<pr_number>`，也是卡片 ID。

`PullRequestVersion` 必须给出 `base_sha`、`head_sha` 和选择原因。存在可归因到截止时间的归档 diff 时选择最新 head，附 `PatchCoverage(material_id,total_files,files_with_patch,unavailable)`；该字段描述归档覆盖，不等于分析实际收到全文，交付范围仍以卡内EvidenceItem及其truncated为准。没有归档 patch 时仍明确记录观察到的版本，但 `selection=observed_record_without_patch` 且 `patch=null`，不得伪装成已检查代码。同一 PR 出现多个版本也只生成一张卡，旧版本 diff 记入 `omitted`，事件列表仍完整保留。旧 `run --input` 快照没有 `subjects`，继续逐事件分析，保持兼容。

arXiv 记录必须带 `vN` 才能进入首次分析。`PaperSubject.subject_id` 固定为 `arxiv:<identifier>@<version>`，同时保存 versioned abs URL、归档摘要、观察时间和唯一 `first_submission` 活动。首次附件必须来自同一 `arxiv:<identifier>` 记录且 `source_type=arxiv_abstract`；没有版本或摘要证据时失败关闭，不能把当前页面当成历史版本证据。

报告阶段内部用 RenderedBatch 表示 ReviewedBatch 加 report_structured/report；它是 RenderDraft 的直接输出。ReportBatch 继承 RenderedBatch 并增加报告审查字段。RenderDraft 在组稿前校验 ReviewedBatch，非法未终结卡不能先触发报告工作、到保存时才被拒绝。

## 首次证据与缺口

`PreparedInput` 用两个并列列表描述首次分析的取数结果，二者都默认为空，因此旧批次与旧检查点继续成立：

| 字段 | 语义 |
| --- | --- |
| `evidence: list[EvidenceAttachment]` | 分析真正收到的材料。`item.item_id` 等于采集 `material_id`，另带 `record_id`/`response_id`/`sha256`，可回指归档；`truncated=true` 表示只保留了材料前缀，`item.text` 就是全部可用内容 |
| `evidence_gaps: list[EvidenceGap]` | 分析没收到什么、为什么。`reason` 为闭集：`record_missing`、`no_materials`、`material_excluded`、`char_budget`；`cause` 保留选择判定的原文；`material_excluded` 与 `char_budget` 必须列出被排除的材料及各自原因 |
| `evidence_as_of` | 可选的带时区材料截止时间；日内实验必须明确写入。旧快照默认 null。后续 Search 使用该值与运行限制中较早者，不将补查扩展到新时间。 |
| `body_semantics` | `single_material`（默认，`event.body` 是单一材料原文）或 `flattened_summary`（`event.body` 是多材料拼接摘要）。为 `flattened_summary` 时，无证据的事件不得回退到 `event.body` |
| `screening: list[ScreeningReceipt]` | 仅包含进入分析的 relevant/uncertain 项，记录理由、阶段、筛选输入摘要和策略/Prompt/模型配置摘要。完整候选及 irrelevant 回执保留在 Collection request 与 selection-plan；筛选理由是路由上下文，不是事实证据 |

约束：有 `subjects` 时证据、缺口和 omitted 的 `event_id` 字段承载 `subject_id`；旧快照输入仍承载事件 ID。每个分析单元至多一条缺口，单元内 locator 唯一；同一 `material_id` 重复出现时必须文本与摘要完全一致；缺口声明“没有证据”时该单元不得同时存在附件。

首轮优先交付 PR 正文和行内评审，再选版本匹配的 patch 和普通讨论；论文首轮交付归档的完整摘要。材料尽量整份交付，放不下时保留前缀并置 `truncated`，不足 200 字符的前缀整份丢弃。版本化卡片的附件必须来自同一记录，PR diff 必须与选定版本的材料 ID 一致。

`evidence_gaps` 只表示**该分析单元没有任何可用首轮证据**；已有证据、但部分材料因预算、截止时间、版本隔离或资格规则没有交付时，记入 `omitted`（`OmittedMaterial`：event_id、material_id、cause）。两者互斥，避免把“有一些证据”读成“证据已经完整”。

缺口会阻止卡片自动通过：审查节点在本卡存在缺口、且卡上没有属于同一 PR 的补查证据（`retrieved_round>0` 且 locator 与仓库/编号一致）时把 `pass` 改为 `escalate`；补查成功后才解除。每轮 review_log 的 `evidence_completeness` 记录 `{gap, truncated, omitted, backfilled}`。截断与被舍弃材料只记录，不阻止通过。

采集包入口的卡片是**工作单元级**：PR 当天事件只负责选入 PR 并说明当天发生了什么，代码结论对应 `version.base_sha → version.head_sha`；论文卡绑定一个 arXiv 版本。实际 patch 可支持机制解释，不能单独证明性能收益；论文效果声明必须能在摘要、实验或结论材料中定位。旧快照入口仍是事件级，不能把不同输入语义混用。

`evidence_index()`、`gap_index()` 与 `screening_index()` 是算子内部索引，不进入传输格式。`AnalyzedBatch`、`ReviewedBatch`、`AnalysisCheckpoint` 继承 `PreparedInput`，所以证据、缺口与筛选回执随阶段自动下传，失败检查点也保留。旧快照与旧 Collection 可不含筛选回执；一旦提供，必须恰好覆盖全部分析单元，且不能夹带 irrelevant 项。

`AnalyzeEvents` 在 fixture 与模型路径都把当前分析单元的附件写入卡片。模型代理收到的是附件副本；若返回的卡片改写、删去或增加了已交接的首轮证据，该单元分析失败。`flattened_summary` 且无附件时，卡片必须保持零证据。PR subject 的提示包含事件列表与选定版本，正文和 patch 仍只从所选 `EvidenceItem.text` 进入。

## 兼容适配与运行状态

生产节点仍可接收既有 Python batch 字典，通过 from_batch 校验业务投影、apply_to 将已校验对象写回。这是显式兼容适配，不承诺整个字典可序列化。新调用方应使用阶段模型；旧调用方仍能使用公开算子和字段。

Budget、GraphTrace、CardMessage、CardBatch、资源管理器保留在运行时。业务 JSON 不包含连接、时钟、锁或 trace writer；它不能用于恢复中断时的模型会话和真实预算。离线阶段重放创建新的运行时预算，适合接口联调，不是生产断点续跑。

## 首次分析失败

首次分析失败由 InitialAnalysisFailed 携带 AnalysisCheckpoint，保留输入事件/PR subject、成功卡片与 AnalysisFailure 列表。失败记录字段名仍为 `event_id` 以兼容旧检查点；PR 输入时其值是 `subject_id`。记录另含 stage=analysis、error_type、retryable，不保存任意异常正文。

`analysis_fingerprint` 摘要覆盖分析策略版本、Analysis schema、Research Prompt、数字修复 Prompt、模型配置、预算配置、fixture annotation 与 agent 类型。恢复要求指纹、材料语义和证据截止点一致。有逐条回执时按输入摘要、事件与附件核对成功结果，无逐条回执的旧检查点要求 PreparedInput 完全一致。`analysis_receipts` 记录每次已完成的尝试、模型输入摘要、分析指纹、token/tool/active seconds 及安全失败类型。运行中的检查点可以保留尚未尝试的输入，终态必须逐项对账。SaveRun 将该分区汇总为 manifest 的 `analysis_accounting`，没有回执的兼容输入以 `untracked` 记录。

数字校验允许针对失败字段修正一次，修正使用原材料与本卡预算。若仅性能字段仍无依据，移除该结论并保留卡片进入审查。若其他字段仍有无依据的数字，`AnalysisFailure.error_type` 记录 `InitialNumericError`。运行追踪记录受影响字段与修正状态，交接字段和 Schema 沿用现有定义。

字面规范化区分无符号左端点的 TeX `--` 正区间与带符号测量值；“二次规划”不是执行次数，真实次数继续校验。论文效果的结果线索接受明确量化且包含对照对象的实际 `faster than` 比较，不把目标或预测句当结果。引用必须逐字对应原材料，数字、实验条件和独立审查门保持。

直接 Pydantic 验证失败只在安全 trace 附加有界 `validation_model`/`validation_details`（最多 8 项字段位置、类型与应用校验消息），不加入公共阶段模型，也不记录输入或模型全文。普通异常仍只保留安全错误类型；失败回执、预算与检查点不改变。

首次分析数字不匹配的 `initial_numeric_gap` 同样只进入原 trace：区分初稿和两次修复候选，记录有界 canonical 数字缺口、比较范围、集合计数/SHA 与有界来源标识及文本 SHA。每字段最多 8 个完整短数字，长值只留计数/SHA；字段原文、来源文本和模型响应不进入诊断。公共 AnalysisCheckpoint/Failure/Receipt 没有新增字段，原失败、修复次数和费用累计保持。

整日报在相邻的 `<运行名>.analysis/analysis.json` 保存分析进度，允许显式传入 `--analysis-checkpoint` 恢复。发生分析失败时仍保存 `.failed/analysis.json`、`analysis.trace.jsonl` 和失败清单。允许部分草稿的运行在正常清单中保留分析失败，其他运行停止在分析阶段。单独分析阶段把失败检查点保存到输出文件名对应的 `.failed/analysis.json`，正常交接 JSON 不生成。

缺少 fixture annotation 也属于明确分析失败，不能被看作空结果。对于配置类型错误和不完整输入应在运行前或边界验证时拒绝；不能用失败空卡替代合法 EvidenceCard。

### 已封存终态与首次分析检查点的联合恢复

2026-12-04 核对：[analysis_recovery.py](../../src/sage_vllm_daily/orchestration/analysis_recovery.py) 为现有 `run --analysis-checkpoint` 增加窄范围的终态复用；不增加公共阶段字段或 schema 版本。顶层仅在 `daily_report`、`direct_reader_writing`、同批 `collection`、`targeted_rework` 均启用，且无 fixture annotations、未关闭审查时尝试加载。INITIAL 必须位于 `<run>.analysis/analysis.json` 或 `<run>.failed/analysis.json`，且存在同名 `<run>` 父运行；没有父运行的独立 INITIAL 保留原行为。

`load_terminal_reuse(checkpoint, day=..., source_sha256=..., guard=...)` 核对同日同源、分析策略指纹、原 guard、逐项 INITIAL 回执与失败分区、inventory 的 cards/source SHA、原卡身份/顺序、首轮输入与全部审查历史。INITIAL 只能包含零轮 pending 卡；父卡必须是真实已封存的 passed/escalated 终态，最终 review_log.after/轮次/历史必须与卡一致，累计用量不得少于真实 INITIAL 用量。输入不符或父档加载后改变即拒绝，不通过改写旧卡状态来恢复。

AnalyzeEvents 仍输出原 AnalyzedBatch：成功输入以 `reused` 回执记录本轮零新增分析用量，缺失卡照常分析。内部 TerminalReuse 对象只在运行时传给 ExplodeCards；其匹配的原终态经既有 TerminalCards 旁路进入 CollectCards，保留 escalated 状态与原历史，缺失卡仍进入原审查环。SaveRun 保留复用卡和日志的原行字节，另封存 `initial-terminal-reuse.json`、父档和 INITIAL 原字节，区分 prior/attempt/cumulative 用量并保留历史失败。`validated_initial_receipts` 递归核对这条 SHA 血缘，把新 `reused` 回执解析回原真实初分析回执，不修改原回执。

这不是恢复运行中的模型会话或任意未完成轮次。普通阶段 JSON 不携带 TerminalReuse，也不能据此恢复生产历史预算。完整合成输入、真实 SAGE 分流与关键拒绝案例已登记：

严格的 INITIAL/reader 联合恢复也可沿原 `guidance-seed` 复用已封存概览。模型 factory 的角色和预算不变，只有原概览恢复装饰器接收 `run_daily_report` 实际输出路径的一次性晚绑定；随后仍执行原源哈希、定性字段、方法引文与 fresh Flash 检查。冷启动不能使用此例外，也不能借它接入尚无完整 INITIAL 的来源审核；旧 INITIAL 的失败和当前真实用量仍保留。

```bash
python examples/operators/run_examples.py --case InitialTerminalReuse
```

案例在临时目录产生完整 INITIAL/父卡/逐轮记录/用量/inventory，使用真实规则和图，只替换外部分析模型：2 张旧终态原行不变、仅第 3 张缺失卡新增分析和审查，原失败 3 tokens 仍计入累计 12 tokens；错 source SHA、加载后父档改变均拒绝。不是实际模型质量或人工批准证明。

## 预算语义

图执行为每卡使用 active 计时预算：仅在该卡首次分析、审查、补查、修订的处理上下文中累计时间；等待其他卡不消耗该卡活动时间。token 与工具调用累计不重置。已有独立 agent 调用默认 wall 计时行为保留，避免静默改变外部调用约定。

活动计时不等于整份日报的墙钟截止，也不保证能强制抢占同步 Python 工具。当前没有新增整批 deadline、并发执行或分布式恢复；这些需要另外设计和验收。

## 调试输入与边界

离线阶段只接受 synthetic provenance，日期必须与筛选事件一致。分析阶段必须提供 fixture annotations；报告阶段不能接受尚未终结且未显式关闭审查的卡片。阶段输出可按顺序作为下一阶段输入，具体命令见[离线调试](../offline-debugging.md)。

搜索交接已能接受 `CollectionBundle`：`SearchEvents` 从已验证归档筛事件并选材料（`run --collection`），默认旧快照链不变。GitHub 与版本化 arXiv 事件都会进入首次分析；arXiv 当前只交付摘要，正文/章节/表格仍由后续定向补查获取，不应把摘要覆盖描述成全文分析。
