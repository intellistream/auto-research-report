# 单条日报编辑 Prompt 包

状态：实验模板，尚未接入生产。现有事实 Agent 的 JSON 协议不变。配套[设计与验收方案](../../agent-loop-quality.md)。

2026-11-02 补充：[A7 成品条目样板](../../editorial-pilot-a7-20261102.md)实际测试了“一次调用写完整条目，效果段分为五个必填部分，再对问题段局部修订”。该单例提供了更具体的开发依据，但尚未跨工作类型验证。下述逐字段调用仍是早期实验模板，不是必须采用的生产顺序；不要把两套实验协议混入同一调用。

调用顺序：`placement.md` → 对每个字段单独调用 `write.md` → `review.md` → 必要时一次 `repair.md` → 复核及冻结。一个字段已经合格时可以跳过写作，直接保留。论文和 PR 通过 kind 区分。每日归纳在条目冻结后使用 `summary.md`。

程序提供只读输入：work_id、kind、source_version、card_hash、facts、must_keep、允许的 field、既有 draft。facts 的每项含短 id、已核对的中文事实、原始证据定位及材料；must_keep 含必须保留的 fact_id。不能仅由模型自报“已审核”来构造 facts。示例单独标成 example，不是当前工作的证据。所有材料放在 JSON 数据区，不能拼入可信 system。

下列输出形状供接口实现用，调用时应同时提供对应严格 schema，拒绝额外字段。文件内容可作为 system；不要把本 README 全部塞入一次调用。

| 任务 | 输出 |
| --- | --- |
| 定位 | primary_stage、affected_stages、component、reason、fact_ids；无法定位时 primary_stage=null，reason 说明缺口 |
| 写作/修复 | field、sentences（每项 text、fact_ids）、missing_fact_ids |
| 审查 | decision（keep/revise/needs_evidence）、issues（每项 sentence_index、kind、fact_ids、reason、acceptance） |
| 归纳 | sentences（每项 text、work_ids、fact_ids） |

上述 decision 是编辑结果，不能写入事实卡 review_status。程序确认字段范围、引用存在、版本未变、内容未退化后才能生成 ApprovedEntry。缺证据时进入上游事实流程，不能在编辑阶段用常识填空。

`historical-cases.json` 从用户提供的最终 Word 中提取四字段，包含来源文件哈希及错误变体的验收点；这些是文案参考，不是原始证据，也没有已经通过真实模型的含义。它不含私有聊天或凭据。正式实验仍需配对原始材料和人工标签。
