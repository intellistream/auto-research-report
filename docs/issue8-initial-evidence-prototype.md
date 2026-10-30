# Issue #8：首次分析材料适配试验

状态：首次分析接线已落地（`PreparedInput.evidence` → `AnalyzeEvents`），但**阶段契约仍待两位共同负责人确认**，SearchEvents 尚未实现。设计与未决项见 [交接设计](./issue8-evidence-handoff-design.md)。

`operators/search/_initial_evidence.py` 从完整 CollectionBundle 中，按调用方明确给出的 material ID 选择同一 GitHub 记录的 PR 正文、issue/review comment，映射为第 0 轮 EvidenceItem。item_id 保留原 material_id，原始 response_id、JSON locator、内容哈希和时间语义仍由原 bundle 查询；EvidenceItem.locator 使用来源 URL。`initial_evidence_from_archive` 先执行现有离线回放校验，再返回 bundle 和证据，以保留原始材料索引；它只接受 1.1 归档，因为现有 1.0 回放没有同等来源计划重建。既有 1.0 读取路径不变。低层 `initial_evidence` 本身不验证 raw 或 manifest；不能把 EvidenceItem 当作完整来源账本。单事件入口每次调用都会回放归档；`initial_evidence_batch_from_archive` 对一组事件只回放一次，再分别检查材料与单事件字符预算，并限制整个批次的字符总量。批次任何一项失败都不返回部分结果；即使没有选中事件，也必须拒绝不完整采集。

适配器不调用网络、不选择候选、不做关键词筛选，单次按 `max_chars` 限制选中材料总字符数，超限直接失败，不静默截断。它拒绝非完整采集、不在窗口的事件、跨记录引用、未知或重复材料/locator、空内容、缺少时间、截止后修改以及截止前已捕获的旧状态。即便通过时间检查，也不能证明已删除材料或历史内容绝对完整。正文采用采集时记录的 PR `updated_at` 保守检查，它不证明正文历史版本；原文通过 material_id 回指 raw response 和 JSON locator。`ResearchAgent.analyze` 现在只在没有显式证据时才合成 event.body，因此接入路径不再重复输入正文；旧快照入口保留该兜底。review summary、diff 和论文尚未适配；不将未适配材料宣称为已检查。

测试使用 MockTransport 采集的合成 PR，先保存并离线回放，再用独立的 SAGE 测试图验证证据传递；另将评论交给 ResearchAgent 的假模型入口，检查证据 ID、来源和逐字引文，并覆盖不完整采集、跨记录、日期、预算、重复输入，以及归档和原始响应被篡改（包括同步更新 manifest）的失败。测试图不等于接入生产日报图。它不证明真实模型质量或真实来源端到端运行。

diff 尚不能安全映射：现有统一采集和严格回放未归档或重建 `/files` patch，`lookup.github.pr_files` 输出不绑定可回放的 base/head SHA；单靠 `Material.temporality` 或现有 record 的 SHA 不能证明某个 patch 的版本。需要在不引入第二套协议的前提下先实现并验证原始响应和版本绑定，再映射为 `EvidenceItem(source_type="diff")`。

下一步需共同确认：阶段交接的数据结构、持久化与 Replay 关系、缺失和截断信息如何到达 ReviewAgent、同 locator 多版本处理、共享 API/字符/token 预算，以及论文独立身份。未确认前不能将本原型作为正式公共接口。
