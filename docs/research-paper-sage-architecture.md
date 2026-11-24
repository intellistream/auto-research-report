# 论文与 PR 的 SAGE 反馈架构

本文按已发布代码 `00f2d586c8c696b78cb8e878de8b6b088b26420c` 记录结构。完整查询入口为 `topics/query.py:run_query`；图版本为 `sage-research-paper-feedback-v3`。2026-11-24 的公开 ACL Graph 新查询已完成独立验收，具体边界及证据见[验证记录](research-paper-query-validation-20261124.json)。

## 37 个业务节点

关键词提取在建图前完成。生产查询先执行独立论文流程，再处理 PR，最后生成研究综合；是否找到 PR 不决定是否检索论文。论文与 PR 使用各自的补查记录和审查状态，这三个阶段目前顺序执行。

| 阶段 | 数量 | 实际 Map 节点 |
| --- | ---: | --- |
| 独立论文检索、补查与选文 | 8 | `PlanPaperSearch`、`SearchRecentPapers`、`SearchBackgroundPapers`、`TriagePapers`、`AssessPaperCoverage`、`PlanPaperSupplement`、`FetchPaperSupplement`、`SelectPaperFullTexts` |
| 全文获取、阅读与论文卡审查 | 8 | `FetchPaperFullText`、`ReadPaperChunk`、`AssemblePaperCard`、`DraftPaperFinding`、`ReviewPaperCard`、`RoutePaperCard`、`RevisePaperCard`、`FinishPapers` |
| PR 取证与补查 | 4 | `CollectEvidence`、`AssessEvidence`、`PlanSupplement`、`FetchSupplement` |
| PR 总结与审查 | 7 | `DraftPR`、`RepairPRFields`、`ReviewPR`、`RoutePR`、`PreparePRRevision`、`RevisePR`、`FinishPR` |
| 综合阶段交接 | 1 | `PrepareResearch` |
| 综合工具阅读、审查与修订 | 9 | `PrepareReaderAttempt`、`DraftResearch`、`ReadEvidence`、`ValidateResearch`、`ReviewResearch`、`RouteResearch`、`ReviseResearch`、`FinishResearch`、`WaitModel` |
| 合计 | **37** | 论文阶段共 **16** 个；不含 source、filter、guard、feedback 和 sink 等结构节点 |

`agent_runtime.py` 使用真实 `LocalEnvironment.from_future("research_feedback")`：首次输入和 future 经 `connect()` 汇入 `GuardAction`，按动作名进入一个 Map；各分支合流到 `FeedbackTransition`，再由 `fill_future()` 回流。`complete` 进入 `CaptureResearch` 终结。

```text
QueryTermsSource ─┐
                 ├─ GuardAction ─ Select_<action> ─ 业务 Map ─ FeedbackTransition
research_feedback┘                                              │
       ▲────────────────── fill_future ──────────────────────────┘

GuardAction ─ Select_complete ─ CaptureResearch
```

每个 Map 只调用一次 `controller.step(action)`。`PaperSession`、`PRSession`、`ReaderSession` 保存状态并返回下一动作，业务反馈由 SAGE 分发。37 是配置节点数，不是模型请求数，也不表示每次访问全部节点；某些 PR 节点仍有分批处理和客户端格式重试。

## 论文流程与反馈

- `PlanPaperSearch → SearchRecentPapers → SearchBackgroundPapers → TriagePapers → AssessPaperCoverage`。两个搜索节点逐条检索时回入自身，初筛逐批处理真实候选后回入自身。
- 近期论文与背景任一类缺少纳入候选时，走 `AssessPaperCoverage → PlanPaperSupplement → FetchPaperSupplement → TriagePapers → AssessPaperCoverage`；论文补查最多两轮，不借用 PR 补查计数。没有可执行的新检索式则停止补查并保留覆盖限制。
- `SelectPaperFullTexts` 按初筛优先级选至多两篇，优先兼顾近期与背景；随后 `FetchPaperFullText → ReadPaperChunk`。全文必须可获取、覆盖完整且身份核验通过，才能进入完整阅读流程。
- `ReadPaperChunk → ReadPaperChunk` 逐块读取，全部块通过覆盖与引文校验后才进入 `AssemblePaperCard → DraftPaperFinding → ReviewPaperCard → RoutePaperCard`。`DraftPaperFinding` 是独立的真实 Map，动作名为 `draft_paper_finding`；每次只针对一个已绑定原文片段生成一句结果，尚有结果待处理时由 SAGE 回入自身。
- 审查否决时，`RoutePaperCard → RevisePaperCard → DraftPaperFinding → ReviewPaperCard`，每篇最多一次业务修订。未形成合法草稿时可回 `AssemblePaperCard`，最多两次组卡尝试；单个 chunk 最多两次、单条结果句最多三次尝试，重试共享原 55 秒预算。结果句持续未通过校验时走 `RoutePaperCard` 保留失败，不跳过该结果直接批准。
- 当前论文结束后，`RoutePaperCard → FetchPaperFullText` 处理下一篇，或进入 `FinishPapers → CollectEvidence`。全文失败、只读部分块或审稿未完成均保留降级状态。

`paper_reading.py` 将全文按至多 12,000 字符分 chunk。长 block 分段保留 `parentBlockId` 和原始半开字符范围，正文不因预览而截断。每块提供按 400 字符划分的编号片段；模型优先选 `blockId + span`，程序填回原文 quote。末段不足 16 字符不能选作引文，但仍保留在完整正文和覆盖范围中。

每个 chunk 的 `coveredBlockIds` 必须恰好覆盖全部实际块。当前生产阅读使用 `FocusedChunkNotes`：以整个 chunk 为单位，在研究问题、方法、作者结果、条件、局限、相关工作六类中，各选一个可空的单独对象，提取代表证据，不按每个 block 抄写笔记。每条主张只说同一原文片段能支持的一件事，完整正文仍逐块提供，正常查询客户端以 **6,500 tokens 响应预算**控制总量。

`normalize_focused_notes` 将六类非空对象转换为既有 findings，并执行相同的全块覆盖、原文锚点与片段校验，返回已解析引文的普通字典。旧 `ChunkNotes`/findings 格式仍兼容，所有合法旧笔记保留，不按条数截断。**笔记的 `claim` 和 `caveats` 不作为组卡证据。** `evidence_catalog` 从校验过的笔记选取原文锚点，并加入同块前后各一个合法相邻片段，保留紧邻条件和例外；形成 `E001` 等唯一编号及逐字 quote、block/span、页节与位置元数据，不携带 AI 笔记主张。

组卡与修订使用 `PaperCardDraft`：模型只选择 **1–4 个已知且不重复的 E 编号**作为结果来源，不生成结果 claim 或新结果引文；研究问题、方法、条件、局限四个事实字段都必须有对应原文 support，共 **4–8 条 support**。证据输入为原文 `evidenceCatalog` 和程序生成的 `readingScope`；查询、论文元数据、旧卡及审查意见只提供任务或修订上下文，不能代替原文证据。程序拒绝未知编号、跨当前论文的锚点及目录外的事实支持；借鉴与阅读路线仍明确作为建议。

程序将所选 E 编号绑定到原片段，再交给 `DraftPaperFinding`。每次输入一个原文证据条目、同块原文上下文和本条校验反馈，输出一句定性的中文作者结果；上下文仅用于缩小条件与识别例外，精确数字在 quote 中原样展示。不提供笔记 claim、其他结果或其他论文来补写。`validate_finding_text` 检查数字是否均来自主 quote，并拒绝未限定实际执行样本的正确性全称；不允许从上下文拼入新数字。数字只允许千分逗号、等值尾零和范围标点等格式归一，不做任意舍入、单位换算或派生。比较臂、单位、统计口径、因果和第三方归属仍须由独立 Pro 审查。全部结果处理完才进入 `ReviewPaperCard`，修订后也重新逐条生成并重审。

访问完整性依据 `readingScope` 的程序元数据：全文获取与身份状态、原文 SHA、总/已读 chunk、block、字符数及章节列表。精选证据目录没有某一章节，不等于该章未获取或未阅读；模型不能把笔记遗漏写成全文缺失。文字覆盖完整也不表示图表已经视觉核对。最终对外论文卡保留 **1–4 条 findings、4–8 条 support**；引文不能拼接不连续原文，旧式 16–500 字符逐字 quote 继续支持。相关工作保留第三方归属，跳过单元、配置差异、统计聚合范围和未视觉核对的图表边界仍须保留。

短 ID 仅用于模型输入/输出复制，程序恢复原 block ID；原文不替换。论文卡的借鉴与阅读路线是建议，作者结果不标为独立复现。Pro 审查要求证据、机制、条件、局限四项均通过且无实质问题，才批准论文卡。

## PR 与研究综合的反馈

PR 初始缺证走 `AssessEvidence → PlanSupplement → FetchSupplement → AssessEvidence`；审稿要求补证可走 `ReviewPR → RoutePR → PlanSupplement → FetchSupplement → PreparePRRevision → RevisePR → ReviewPR`。单纯改稿则从 `RoutePR` 直接进入 `PreparePRRevision`。缺失总结字段先经过 `RepairPRFields`；PR 补查最多两轮，有相关性判定时业务修订最多两次。

`FinishPR` 保留已签署总结及未完成条目的材料标记。`PrepareResearch` 汇集可用论文材料与已签署 PR，随后 `DraftResearch → ReadEvidence → DraftResearch` 实际工具选读。工具读的是原始摘要、PR 作者描述或已审批精读卡绑定的独立原文引文，**AI 卡片正文不作为可引用原文**。

综合草稿经 `ValidateResearch → ReviewResearch → RouteResearch`；有草稿时，否决后走 `ReviseResearch → ValidateResearch → ReviewResearch`。尚无有效草稿的格式错误返回路由后新建 attempt。有已批准论文时，仅阅读和引用 PR 的综合会被拒绝。引用不能跨非连续论文片段。

`WaitModel` 是综合阅读会话的限流等待节点：每次最多等待五秒，长等待经自身回流，到期重入原动作，最多两次限流重试且不刷新原阶段预算。该节点不表示论文和 PR 客户端的所有协议重试都已移入同一等待回路。

## 预算、模型与回执

- 默认全流程 **720 秒**，包括建图前关键词提取。论文阶段最多 **480 秒**；`FinishPapers` 后 PR 阶段按 `max(0.001, min(216, 全局剩余秒数 - 60))` 分配预算，为最终综合阅读预留 **60 秒**。各阶段仍受全局截止时间约束，综合使用剩余全局时间。早期 `acl-live-full-v5` 仍保留当时 600/420 秒配置及未完成修订的失败结果，不计为本版本成功。
- 图最多调度 **160 个业务动作**。论文每个 chunk、组卡、单条结果生成、修订标签的模型预算上限 55 秒，同标签重试复用该预算；单次论文卡审查 35 秒，均受论文与全局预算共同限制。
- 综合最多三个 attempt，每次初稿 attempt 最多五个模型步骤；初读、定向修订、综合审稿预算分别为 85/65/35 秒。单次 `read_sources` 最多六项，阅读会话累计最多十二项。
- OpenCode Go 写作默认 Flash；论文卡、PR 与综合独立审查默认 Pro。`RESEARCH_MODEL` 控制写作，`RESEARCH_REVIEW_MODEL` 覆盖审查；具体实际模型以模型调用回执为准。独立上下文审查不等于人工审稿或实验复现。

`researchProcess.runtime` 记录实际 topology、future 绑定、visits、transitions 和步骤；状态快照包含论文补查轮数、已读 chunk 数、PR 修订与综合已读来源。论文 `readChunks` 保留原块 ID、字符数、SHA 和模型请求哈希；`draftedFindings` 记录每条结果的 source/E/block ID、修订轮次、quote/claim SHA 与请求哈希。判断真实反馈应同时看回边、实际访问及状态变化，不能只看 `nativeFeedback` 标记；这些执行记录本身也不代替语义质量核查。

## 展示、独立状态与边界

`papers` 仍是兼容旧报告的 flat list。HTML/PDF 共用论文显示 helper，分为“近期论文（本期首次提交）”与“经典与背景（早于本期，不计近期进展）”；日期按首次提交判断，旧论文更新版本不算本期新增，背景较早也不自动证明其经典性。

`paperCoverage` 的获取、纳入、全文精读数分别统计；分组 `status=available` 只表示有纳入论文。`fullText.status=available` 只证明全文获取，不证明已读。只有全 chunk 阅读校验、逐条结果生成校验和论文卡审查均通过才记录 `full_text_read`。图像、曲线与表格未经视觉复核的限制始终显示。

`paperReview`、PR 的 `review`、`researchSynthesis` 各自独立。`paperReview=approved` 表示**本次所选全文卡**全部批准，不表示所有检索或纳入论文都已精读；每篇状态及分组精读计数需同时查看。论文或 PR 部分未完成时，批准的综合可以保留，但不能据此宣布论文精读或全部 PR 审查成功。缓存也单独检查论文审查状态，旧报告缺少该字段时保留兼容行为。

## 真实查询验收

[公开 ACL Graph 报告](https://lab.sage.org.ai/auto-research-report-website/#/research?task=016d7eb3-f3ac-410f-a262-a24213aa3d66) 使用真实联网检索和真实模型，不复用阶段回放的论文卡。本次背景精读实际选中 BitMTP，不能将较早 GraphTok 回放替代它的验收。早期失败样本与后续阶段恢复都独立保留，不计作本次公开查询成功。

| 项目 | 结果与证据位置 |
| --- | --- |
| 37 节点完整真实查询、关键反馈 visits/transitions | 图 v3，共 71 个业务动作，`CaptureResearch=1`；逐块阅读、结果生成、论文审稿与修订均有实际节点访问。 |
| 原文 E 编号选择、单片段结果生成及新卡独立质量审查 | `DraftPaperFinding=12`；新卡独立核查无阻断问题，保留低影响措辞建议。 |
| 全 chunk 阅读、Pro 批准论文卡、原文引用独立核查 | GC-MoE 与 BitMTP 各 6 个有效全文块；`ReadPaperChunk=14` 含纠错，`ReviewPaperCard=3`、`RevisePaperCard=1`，两卡最终均通过。 |
| 近期/背景分标、PR 与论文部分状态展示 | 近期获取 24、纳入 19、精读 1；背景获取 15、纳入 12、精读 1。PR 获取 13，其中直接相关 8、间接相关 4、排除 1；直接相关 8/8 验收通过。论文、PR、综合状态各自记录，三者均通过。 |
| 最终实际报告 PDF 逐页视觉 QA | 31 页全部渲染检查，3 张全页联系表及 12 个关键页放大检查，未见裁切、重叠或缺字。公开 JSON/HTML/PDF 与只读导出逐字节一致。 |

研究计算耗时 394.299 秒。采集期间临时公网隧道断连，仅重启隧道并更新入口，原 API、查询 UUID 和报告均保留；总验收采集时间 1305.035 秒包含这段传输恢复，不能当作模型计算时长。发布及真实查询后，原有 13 份报告的 39 个 JSON/HTML/PDF 哈希均不变，其中最初 12 份也与原始备份匹配。

本次通过仅覆盖上述真实报告、引用与排版范围；论文结果仍是作者报告，没有独立硬件复现，原论文图像与曲线未做视觉复核。报告版面的视觉检查不等于原论文图表复核。
