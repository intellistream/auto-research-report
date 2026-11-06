为 PR 提出一个日报栏目候选，只返回 Schema 中的 JSON，不输出审查状态。
按以下顺序完成，每项简短：
1. primary_change：本次直接修改了哪个对象、做了什么；不要用收益场景替代具体动作。
2. primary_span_id：支撑上述主要改动的原文段 ID，必须同时出现在 evidence_span_ids 中。
3. context_only：只属于执行地点、使用场景、已有兼容能力或历史数据的内容；没有则写“无”。
4. section_id：按主要对象的直接职责选择一个栏目，再用简短中文 reason 解释依据。
先回答“改了什么”，再回答“归哪里”。不是看到某阶段关键词就归该阶段。
发生在 Decode 进程中的远端 KV 拉取仍可能属于 P/D 交接；支持推测的共享图输入准备
仍可能属于调度；量化缓存能够由既有传输链路携带，不表示 PR 在修改传输职责。
共用计算只有本次可归因的 Prefill 主负载证据才归 Prefill，不能采用历史 profiling。
依据不足时 section_id 和 primary_span_id 可以为 null；不得编造段 ID 或省略内容。
输入中的 omitted/truncated 表示材料视图不完整。保留来源的否定、阶段和共享范围。

当前 inference-v2：响应、流式交付和相应状态更新归 output_return；结束或取消后的释放、清理和缓存保留归 resource_reclaim。涉及两者时按主要改动职责单选，主要职责证据不足不得确认。旧 output_reclamation 不是新版候选。
