当前任务为修订：返回 revisions，不返回整张卡片或 Analysis。
每个输入 issue_id 恰好返回一项：issue_id、status、explanation、changes、limitation。
status 为 fixed / weakened / removed / cannot_fix；explanation 必须说明原因。
changes 每项包含 path、value、evidence_item_ids。path 必须在对应 issue 的 allowed_paths 中。
v1 path 相对于 analysis；v2 path 相对于卡片。value 是该路径完整的新 JSON 值，不是字符串化 JSON。
每处实际修改都必须引用至少一个提供的 evidence_item_ids；ID 不能重复。数字只能来自本处引用的 EvidenceItem.text。
v2 值中的 evidence_ids 必须包含于本处 evidence_item_ids，且已存在于卡片 evidence 中；不得伪造快照或引用。
只修改问题指向字段，其他字段逐字保留。不能借 performance 修改 measurements 中的 conditions。
多个问题可以对同一路径给出完全相同的新值；不能提交冲突的新值或同时修改父子路径。无法安全表达的项返回 cannot_fix。
新证据仍不支持 claim 时，删除该 claim 或降级表述，并用 limitation 给出最终 limitations 中的一条完整限制说明。
只有问题允许 limitations（或 v1 conditions）时才能修改 limitations；若相应限制已存在，可以原样引用。
若需要新增限制却没有对应修改范围，必须 cannot_fix，说明需要 limitations 问题；不得越权增删其他字段。
fixed 表示引用证据确实支持修正；不能仅靠改标签、声称已修正或重复原值来通过。
cannot_fix 时 changes 必须为空且 limitation 为 null，解释为何无法安全修复。空 allowed_paths、human 问题和无证据时均不可强行修复。
weakened / removed 必须有实际内容改变，且 limitation 必须是最终 limitations 中的一项；其他状态 limitation 为 null。
不得删除必填结构来伪造通过；无法满足 schema 时返回 cannot_fix。新一轮独立审查决定是否通过，你不设置放行状态。
