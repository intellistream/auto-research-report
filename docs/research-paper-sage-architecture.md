# 论文与 PR 的 SAGE 反馈架构

本文按当前代码记录结构，**不表示真实全文精读已通过验收**。完整查询入口为 `topics/query.py:run_query`；图版本为 `sage-research-paper-feedback-v2`。

## 36 个业务节点

关键词提取在建图前完成。生产查询先执行独立论文流程，再处理 PR，最后生成研究综合；是否找到 PR 不决定是否检索论文。论文与 PR 使用各自的补查记录和审查状态，这三个阶段目前顺序执行。

| 阶段 | 数量 | 实际 Map 节点 |
| --- | ---: | --- |
| 独立论文检索、补查与选文 | 8 | `PlanPaperSearch`、`SearchRecentPapers`、`SearchBackgroundPapers`、`TriagePapers`、`AssessPaperCoverage`、`PlanPaperSupplement`、`FetchPaperSupplement`、`SelectPaperFullTexts` |
| 全文获取、阅读与论文卡审查 | 7 | `FetchPaperFullText`、`ReadPaperChunk`、`AssemblePaperCard`、`ReviewPaperCard`、`RoutePaperCard`、`RevisePaperCard`、`FinishPapers` |
| PR 取证与补查 | 4 | `CollectEvidence`、`AssessEvidence`、`PlanSupplement`、`FetchSupplement` |
| PR 总结与审查 | 7 | `DraftPR`、`RepairPRFields`、`ReviewPR`、`RoutePR`、`PreparePRRevision`、`RevisePR`、`FinishPR` |
| 综合阶段交接 | 1 | `PrepareResearch` |
| 综合工具阅读、审查与修订 | 9 | `PrepareReaderAttempt`、`DraftResearch`、`ReadEvidence`、`ValidateResearch`、`ReviewResearch`、`RouteResearch`、`ReviseResearch`、`FinishResearch`、`WaitModel` |
| 合计 | **36** | 不含 source、filter、guard、feedback 和 sink 等结构节点 |

`agent_runtime.py` 使用真实 `LocalEnvironment.from_future("research_feedback")`：首次输入和 future 经 `connect()` 汇入 `GuardAction`，按动作名进入一个 Map；各分支合流到 `FeedbackTransition`，再由 `fill_future()` 回流。`complete` 进入 `CaptureResearch` 终结。

```text
QueryTermsSource ─┐
                 ├─ GuardAction ─ Select_<action> ─ 业务 Map ─ FeedbackTransition
research_feedback┘                                              │
       ▲────────────────── fill_future ──────────────────────────┘

GuardAction ─ Select_complete ─ CaptureResearch
```

每个 Map 只调用一次 `controller.step(action)`。`PaperSession`、`PRSession`、`ReaderSession` 保存状态并返回下一动作，业务反馈由 SAGE 分发。36 是配置节点数，不是模型请求数，也不表示每次访问全部节点；某些 PR 节点仍有分批处理和客户端格式重试。

## 论文流程与反馈

- `PlanPaperSearch → SearchRecentPapers → SearchBackgroundPapers → TriagePapers → AssessPaperCoverage`。两个搜索节点逐条检索时回入自身，初筛逐批处理真实候选后回入自身。
- 近期论文与背景任一类缺少纳入候选时，走 `AssessPaperCoverage → PlanPaperSupplement → FetchPaperSupplement → TriagePapers → AssessPaperCoverage`；论文补查最多两轮，不借用 PR 补查计数。没有可执行的新检索式则停止补查并保留覆盖限制。
- `SelectPaperFullTexts` 按初筛优先级选至多两篇，优先兼顾近期与背景；随后 `FetchPaperFullText → ReadPaperChunk`。全文必须可获取、覆盖完整且身份核验通过，才能进入完整阅读流程。
- `ReadPaperChunk → ReadPaperChunk` 逐块读取，全部块通过覆盖与引文校验后才进入 `AssemblePaperCard → ReviewPaperCard → RoutePaperCard`。
- 审查否决时，`RoutePaperCard → RevisePaperCard → ReviewPaperCard`，每篇最多一次业务修订。未形成合法卡片时可回 `AssemblePaperCard`，最多两次组卡尝试；单个 chunk 最多两次读取尝试。错误反馈和剩余预算限制都保留。
- 当前论文结束后，`RoutePaperCard → FetchPaperFullText` 处理下一篇，或进入 `FinishPapers → CollectEvidence`。全文失败、只读部分块或审稿未完成均保留降级状态。

`paper_reading.py` 将全文按至多 12,000 字符分 chunk。长 block 分段保留 `parentBlockId` 和原始半开字符范围，正文不因预览而截断。每块提供按 400 字符划分的编号片段；模型优先选 `blockId + span`，程序填回原文 quote。末段不足 16 字符不能选作引文，但仍保留在完整正文和覆盖范围中。

每个 chunk 的 `coveredBlockIds` 必须恰好覆盖全部实际块。内部笔记不再按 findings 或 caveats 条数硬拒，正常查询客户端以 **6,500 tokens 响应预算**控制总量；所有 findings 仍逐条验证原文锚点，全部块仍须覆盖。最终对外论文卡保留 **1–4 条 findings、4–8 条 support**。少写笔记不表示可以跳读正文，多写合法笔记也不作为科学性失败理由。研究问题、方法、条件、局限四个事实字段都需要原文支持；引文必须位于同一已读块内，不能拼接不连续原文。旧式 16–500 字符逐字 quote 继续支持。

短 ID 仅用于模型输入/输出复制，程序恢复原 block ID；原文不替换。论文卡的借鉴与阅读路线是建议，作者结果不标为独立复现。Pro 审查要求证据、机制、条件、局限四项均通过且无实质问题，才批准论文卡。

## PR 与研究综合的反馈

PR 初始缺证走 `AssessEvidence → PlanSupplement → FetchSupplement → AssessEvidence`；审稿要求补证可走 `ReviewPR → RoutePR → PlanSupplement → FetchSupplement → PreparePRRevision → RevisePR → ReviewPR`。单纯改稿则从 `RoutePR` 直接进入 `PreparePRRevision`。缺失总结字段先经过 `RepairPRFields`；PR 补查最多两轮，有相关性判定时业务修订最多两次。

`FinishPR` 保留已签署总结及未完成条目的材料标记。`PrepareResearch` 汇集可用论文材料与已签署 PR，随后 `DraftResearch → ReadEvidence → DraftResearch` 实际工具选读。工具读的是原始摘要、PR 作者描述或已审批精读卡绑定的独立原文引文，**AI 卡片正文不作为可引用原文**。

综合草稿经 `ValidateResearch → ReviewResearch → RouteResearch`；有草稿时，否决后走 `ReviseResearch → ValidateResearch → ReviewResearch`。尚无有效草稿的格式错误返回路由后新建 attempt。有已批准论文时，仅阅读和引用 PR 的综合会被拒绝。引用不能跨非连续论文片段。

`WaitModel` 是综合阅读会话的限流等待节点：每次最多等待五秒，长等待经自身回流，到期重入原动作，最多两次限流重试且不刷新原阶段预算。该节点不表示论文和 PR 客户端的所有协议重试都已移入同一等待回路。

## 预算、模型与回执

- 默认全流程 **720 秒**，包括建图前关键词提取。论文阶段最多 **480 秒**；`FinishPapers` 后 PR 阶段按 `max(0.001, min(216, 全局剩余秒数 - 60))` 分配预算，为最终综合阅读预留 **60 秒**。各阶段仍受全局截止时间约束，综合使用剩余全局时间。早期 `acl-live-full-v5` 仍保留当时 600/420 秒配置及未完成修订的失败结果，不计为本版本成功。
- 图最多调度 **160 个业务动作**。论文每个 chunk、组卡、修订标签的模型预算上限 55 秒，同标签重试复用该预算；单次论文卡审查 35 秒，均受论文与全局预算共同限制。
- 综合最多三个 attempt，每次初稿 attempt 最多五个模型步骤；初读、定向修订、综合审稿预算分别为 85/65/35 秒。单次 `read_sources` 最多六项，阅读会话累计最多十二项。
- OpenCode Go 写作默认 Flash；论文卡、PR 与综合独立审查默认 Pro。`RESEARCH_MODEL` 控制写作，`RESEARCH_REVIEW_MODEL` 覆盖审查；具体实际模型以模型调用回执为准。独立上下文审查不等于人工审稿或实验复现。

`researchProcess.runtime` 记录实际 topology、future 绑定、visits、transitions 和步骤；状态快照包含论文补查轮数、已读 chunk 数、PR 修订与综合已读来源。论文 `readChunks` 保留原块 ID、字符数、SHA 和模型请求哈希。判断真实反馈应同时看回边、实际访问及状态变化，不能只看 `nativeFeedback` 标记。

## 展示、独立状态与边界

`papers` 仍是兼容旧报告的 flat list。HTML/PDF 共用论文显示 helper，分为“近期论文（本期首次提交）”与“经典与背景（早于本期，不计近期进展）”；日期按首次提交判断，旧论文更新版本不算本期新增，背景较早也不自动证明其经典性。

`paperCoverage` 的获取、纳入、全文精读数分别统计；分组 `status=available` 只表示有纳入论文。`fullText.status=available` 只证明全文获取，不证明已读。只有全 chunk 阅读校验和论文卡审查均通过才记录 `full_text_read`。图像、曲线与表格未经视觉复核的限制始终显示。

`paperReview`、PR 的 `review`、`researchSynthesis` 各自独立。`paperReview=approved` 表示**本次所选全文卡**全部批准，不表示所有检索或纳入论文都已精读；每篇状态及分组精读计数需同时查看。论文或 PR 部分未完成时，批准的综合可以保留，但不能据此宣布论文精读或全部 PR 审查成功。缓存也单独检查论文审查状态，旧报告缺少该字段时保留兼容行为。

## 真实验收待补

当前仅描述代码结构和边界；早期失败样本不计成功。以下项目须等真实产物后填写，不能用单元测试或文件下载成功替代。

| 项目 | 结果与证据位置 |
| --- | --- |
| 36 节点完整真实查询、关键反馈 visits/transitions | 待补 |
| 全 chunk 阅读、Pro 批准论文卡、原文引用独立核查 | 待补 |
| 近期/背景分标、PR 与论文部分状态展示 | 待补 |
| 最终实际报告 PDF 逐页视觉 QA | 待补 |
