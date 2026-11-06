# Issue #8：首次分析材料适配试验

本页记录最初的离线适配原型；当前生产交接、取材规则和未决项以[交接设计](./issue8-evidence-handoff-design.md)、[SearchEvents](./operators/input/search-events.md)及[阶段契约](./contracts/stages.md)为准。`SearchEvents` 已接入 `run --collection` 和 `run --collect`；公共交接仍待共同负责人及下游评审确认。

原型入口 `initial_evidence_from_archive` 先严格回放 CollectionBundle 1.1，再按显式 material ID 映射同一 GitHub 记录的材料。现行批量入口是 `SearchEvents` 使用的 `plan_evidence` + `evidence_attachments`：按事件选择材料、超预算时保留前缀并在 `omitted` 记账，材料缺失不中断整批。旧的一次性严格批量入口已移除，避免与“缺失记缺口、继续出稿”的现行策略并存。`EvidenceItem.item_id` 保留 material ID，原始 response ID、JSON locator 和原文仍通过 bundle 回查。低层 `initial_evidence` 不自行验证 raw 或 manifest，不能把单独的 EvidenceItem 当成完整来源账本。

当前 SearchEvents 对旧事件接口保留 `plan_evidence`/`evidence_attachments`，生产采集包入口使用 `plan_subject_evidence`/`subject_evidence_attachments`：同批次按PR聚合、选择明确base/head，再记录 `EvidenceGap`、`omitted` 与 `truncated`。可用材料包括 PR 正文、issue/review 评论，以及选定版本的实际 GitHub patch/hunk；文件路径与patch_status随材料交付，API片段可能截断或缺失的范围显式记录。ResearchAgent 只在旧快照路径无显式证据时合成正文证据，模型提示不重复携带 `event.body`。

测试以 MockTransport 合成 PR、严格回放归档，并通过真实 SAGE 算子图和假模型入口核对交接、缺口、时间、预算及篡改反例。这些离线结果不等于真实模型质量或真实网络端到端验收。
