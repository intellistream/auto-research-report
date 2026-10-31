# Issue #8：首次分析材料适配试验

本页记录最初的离线适配原型；当前生产交接、取材规则和未决项以[交接设计](./issue8-evidence-handoff-design.md)、[SearchEvents](./operators/input/search-events.md)及[阶段契约](./contracts/stages.md)为准。`SearchEvents` 已接入 `run --collection` 和 `run --collect`；公共交接仍待共同负责人及下游评审确认。

原型入口 `initial_evidence_from_archive` 先严格回放 CollectionBundle 1.1，再按显式 material ID 映射同一 GitHub 记录的材料。`initial_evidence_batch_from_archive` 对一批事件只回放一次，并检查单事件及批次字符预算；失败不返回部分结果。`EvidenceItem.item_id` 保留 material ID，原始 response ID、JSON locator 和原文仍通过 bundle 回查。低层 `initial_evidence` 不自行验证 raw 或 manifest，不能把单独的 EvidenceItem 当成完整来源账本。

当前 SearchEvents 另用 `plan_evidence` 选择材料、记录 `EvidenceGap` 和 `truncated`，再用 `evidence_attachments` 建立带身份的 `PreparedInput.evidence`。可用材料包括 PR 正文、issue/review 评论，以及满足归档 head 提交时间约束的 diff **文件清单摘要**；patch 全文引用规则仍未确定。ResearchAgent 只在旧快照路径无显式证据时合成正文证据，模型提示的事件元数据不再重复携带 `event.body`。

测试以 MockTransport 合成 PR、严格回放归档，并通过真实 SAGE 算子图和假模型入口核对交接、缺口、时间、预算及篡改反例。这些离线结果不等于真实模型质量或真实网络端到端验收。
