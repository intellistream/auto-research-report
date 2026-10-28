# 离线审查契约 fixture

三张卡均为合成开发数据，不对应真实论文、PR 或实验；`example.invalid` 不应被请求。
用 `sage_vllm_daily.schemas.EvidenceCardV2.model_validate_json()` 读取卡片。
每张卡保留既有 v2 的快照、证据片段和测量，并添加循环 evidence_items；初始状态均为
`round=0`、`pending`、`needs_review`。`annotation_origin=llm` 表示样例由助手构造。

| 文件 | 原文与分析 | 预期 |
| --- | --- | --- |
| correct.json | kernel microbenchmark 时延由 100 us 降到 80 us，下降 20%；明确没有端到端吞吐测量 | pass |
| overclaim.json | 相同原文被写成端到端吞吐提高 20% | revise，performance / overclaim / major |
| number_mismatch.json | 原文仍为 80 us，测量和结论错写为 70 us、下降 30% | revise，performance / number_mismatch / major |

`expected-verdicts.json` 是按文件主名索引的 ReviewVerdict 标签，独立于卡片审查历史。
这些标签用于离线测试，不是运行过规则或模型审查器的结果。三张卡均能通过结构校验；
语义错误需要后续审查器识别。重复使用的证据 ID `excerpt` 同时指向 v2 EvidenceSpan
和循环 EvidenceItem，两者保留同一逐字原文。
