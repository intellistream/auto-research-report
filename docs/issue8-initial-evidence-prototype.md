# Issue #8：首次分析材料适配试验

状态：内部离线原型，未接入 SearchEvents、AnalyzeEvents 的 SAGE 图，也未确定公共阶段契约。两位共同负责人及审查、报告接收方仍需评审。

`operators/search/_initial_evidence.py` 从完整 CollectionBundle 中，按调用方明确给出的 material ID 选择同一 GitHub 记录的 issue/review comment，映射为第 0 轮 EvidenceItem。item_id 保留原 material_id，原始 response_id、JSON locator、内容哈希和时间语义仍由原 bundle 查询；EvidenceItem.locator 使用来源 URL。`initial_evidence_from_archive` 先执行现有离线回放校验，再返回 bundle 和证据，以保留原始材料索引；它只接受 1.1 归档，因为现有 1.0 回放没有同等来源计划重建。既有 1.0 读取路径不变。低层 `initial_evidence` 本身不验证 raw 或 manifest；不能把 EvidenceItem 当作完整来源账本。该入口每次回放整份归档，不应在正式实现中未经评估地对每个事件重复调用。

适配器不调用网络、不选择候选、不做关键词筛选，单次按 `max_chars` 限制选中材料总字符数，超限直接失败，不静默截断。它拒绝非完整采集、不在窗口的事件、跨记录引用、未知或重复材料/locator、空内容、缺少时间、截止后修改以及截止前已捕获的旧状态。即便通过时间检查，也不能证明已删除材料或历史内容绝对完整。PR 正文、review summary、diff 和论文尚未适配；不将未适配材料宣称为已检查。

测试使用 MockTransport 采集的合成 PR，先保存并离线回放，再用独立的 SAGE 测试图验证证据传递；另将评论交给 ResearchAgent 的假模型入口，检查证据 ID、来源和逐字引文，并覆盖不完整采集、跨记录、日期、预算、重复输入，以及归档和原始响应被篡改（包括同步更新 manifest）的失败。测试图不等于接入生产日报图。它不证明真实模型质量或真实来源端到端运行。

下一步需共同确认：阶段交接的数据结构、持久化与 Replay 关系、缺失和截断信息如何到达 ReviewAgent、同 locator 多版本处理、共享 API/字符/token 预算，以及论文独立身份。未确认前不能将本原型作为正式公共接口。
