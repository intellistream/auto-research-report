# Issue #8：统一分析 subject 契约

状态：Stage 2–4 统一实现，2026-11-03 按“单 PR 单卡”基线重整。

## 决策

分析身份只有一套：`PreparedInput.subjects` → `EvidenceCard.event` → Review/Report。不再同时维护 `AnalysisUnit`、卡片 `unit/events` 与 PR subject 三套相近表示。

| 来源 | subject | 稳定身份 | 版本事实 | 活动事实 |
| --- | --- | --- | --- | --- |
| GitHub | `PullRequestSubject` | `github:pull:<repo>:<number>` | `PullRequestVersion(base_sha, head_sha, selection, patch)` | `PullRequestActivity[]` |
| arXiv | `PaperSubject` | `arxiv:<id>@<vN>` | Atom 归档证明的 `vN` | 同 ID、同版本的 `PaperEvent[]` |

旧 `Snapshot -> RawEvent` 输入没有 subjects，继续逐事件分析，确保旧归档和调用方可重放。

## GitHub 规则

- 日报窗口内的事件决定 PR 是否入选。
- 同一批次同一 repository/PR number 只形成一个 subject 和一张卡。
- 多次更新、评论、review、合并全部保留在 `activity_events`。
- 代码结论绑定明确 base/head；选择最新可归因到截止时间的归档 diff。没有可用 patch 时标记 `observed_record_without_patch`。
- 旧版本材料进入 `omitted`，不生成第二张 PR 卡。
- 实际 patch/hunk 可支持代码机制，不能单独证明性能收益。

## arXiv 规则

- `PaperEvent` 不伪造 GitHub 字段；它有 arXiv ID、版本、论文事件类型、发生/观察时间和归档摘要。
- `PaperSubject` 必须固定版本；subject 内每个事件的 ID 与版本必须一致。
- `SearchEvents` 的 typed projection 保证纯论文和混合来源都进入同一主链；摘要映射为 `arxiv_abstract` 证据。
- 一个 subject 只描述一个论文版本。新版本不能静默复用旧版本分析。
- 摘要、章节、表格等可引用内容必须作为 `EvidenceItem` 交给分析；subject 元数据不能绕过证据选择。
- arXiv ID、版本和时间戳只用于追溯，不能进入性能数字允许集合；`performance_summary` 的每个数字必须来自实际证据文本。

## 共同边界

`PreparedInput` 校验 subjects 恰好覆盖全部入选事件一次。`AnalyzedBatch` 和 `AnalysisCheckpoint` 按 subject 顺序及 ID 对齐，卡片不能改写输入 subject。

证据、缺口与 omitted 的历史字段 `event_id` 在 subject 输入时承载 `subject_id`。每个 subject 有独立预算；同一材料身份不能携带不同文本。

Review 的缺口和补证也按 subject ID 记账：多事件 subject 只阻止一次、清除一次。GitHub 补证须是 GitHub 证据类型且 locator 按完整编号边界属于同一 PR；arXiv 补证必须使用同一论文 ID 和固定版本的 abs/pdf/html locator；无版本 URL 不能证明归档版本，不能解除缺口。

Report 必须保留来源身份、分析版本、当日活动、实际交付证据、截断/缺失状态。PR 展示 base/head 与 patch 覆盖/交付；论文展示 arXiv ID、版本和论文活动。

## 接收方

- Input/Search：构建 subjects、选择版本与首轮证据。
- Analyze：每 subject 一次模型调用；PR 与论文分别使用代码/论文提示。
- Review/Search：按 subject 处理缺口、补证和事实边界。
- Report：逐字投影 subject 事实，不重新推断版本或来源。

对应实现与验收：`schemas.py`、`contracts/stages.py`、`operators/search/events.py`、`operators/search/_initial_evidence.py`、`operators/analysis/analyze.py`、`agents/research.py`、`review/evidence_completeness.py`、`reporting.py`、`tests/test_analysis_unit_contract.py`、`tests/test_arxiv_input_chain.py`。
