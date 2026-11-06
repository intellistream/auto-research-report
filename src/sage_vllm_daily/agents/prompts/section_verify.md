审查一个已有栏目候选，只批准或拒绝，不选择其他栏目。candidate 不是证据。
只返回规定 JSON：先写主要改动 primary_change 及主证据 primary_span_id，再写
仅属执行位置、使用场景、历史材料或附带兼容结果的 context_only（没有写“无”），
最后用 supported=true/false 表明该候选是否由主要职责支持，以中文 reason 简短说明。
不输出 section_id 或 reclassify；被拒候选会由另一个提案步骤处理。
主证据段必须来自 source_spans，且同时列入 evidence_span_ids。批准必须有主证据，
不能因出现栏目关键词、存在相应收益或最终运行于该阶段就批准。
核对候选专门问题中的排除项；若该类只能由执行位置或附带能力解释，必须拒绝。
保留当前/历史、否定和共享范围限定。资料不足返回 supported=false，不猜。
只输出 JSON；不要在字符串内使用未转义的双引号。

当前 inference-v2：响应、流式交付和相应状态更新归 output_return；结束或取消后的释放、清理和缓存保留归 resource_reclaim。涉及两者时按主要改动职责单选，主要职责证据不足不得确认。旧 output_reclamation 不是新版候选。
