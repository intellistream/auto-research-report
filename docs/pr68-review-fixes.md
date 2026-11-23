# PR #68 审查修复（2026-11-23）

针对 49aae47 的审查意见，修复论文栏目校验与 Design 返工数字校验，并落实论文直接归栏和采集缓存建议。

- 来源判断由 `schemas.is_paper_source` 统一，支持 PaperEvent、PaperSubject 和 v2 paper origin。完整 SearchEvents → AnalyzeEvents 路径验证论文成功生成卡片；来源与栏目冲突仍被拒绝。
- 首次分析和返工共用步骤编号清理，只作用于论文机制行首序号；正文新增无来源性能数字仍拒绝。
- 论文栏目提议及确认直接使用来源身份，不发模型请求；证据缺失不确认，回执继续绑定当前输入摘要。事实分析与审查仍执行。
- `run --collect` 的默认 collector 启用 `<collection-root>/.cache/arxiv`。模拟两次采集，有/无 reuse_roots 均覆盖：禁用缓存请求两次，启用仅第一次请求，第二次零请求，原抓取时间和 3600 秒 TTL 保持。

## 同步核对

| 检查项 | 文件 | 结果与依据 |
| --- | --- | --- |
| 算子行为 | operators/analysis/analyze-events.md、operators/card-review/{research-agent-node,review-agent-node}.md、compatibility/collect.md | 已更新归栏、返工和缓存说明 |
| 示例及输入输出 | ../examples/operators/run_examples.py、../examples/operators/README.md | 已增加零模型 token 断言，执行全部 20 个案例；CASES 和输出字段不变 |
| 公共结构和 Schema | contracts/stages.md、../schemas/、../examples/workflow/ | 已更新来源约束说明；无字段或 JSON Schema 结构变化，现有 Schema 回归负责核对 |
| 索引、图和上下游 | operators/README.md、../README.md、architecture.md | 已核对无节点、连接、并行度、算子计数变化；原数据流适用 |
| 主责和接收方 | contributing/ownership.md | 已核对无职责变化 |

新增验证位于 `tests/test_arxiv_analysis_chain.py`、`tests/test_run_arxiv_cache.py`；`tests/test_section_classifier.py` 的模型协议测试改用 PR 场景，保留模型审查覆盖，论文场景验证程序归栏。
