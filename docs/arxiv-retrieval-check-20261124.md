# arXiv 检索开发检查（2026-11-24）

## 上次遗漏原因与修正

上次编号清理使用 `\s+`，比格式校验的 `\s*` 更严格；新增测试只使用带空格列表，因此没有发现无空格列表失败。本次共用清理规则，覆盖三种格式的首次分析和返工，同时验证新增 99% 被拒绝、小数仍保留数值校验。

取表问题在原有定向补查中：表号未传到底层，所有表依页面顺序竞争字符预算。本次传递明确表号，过滤后再应用预算；保留表头及完整数据，缺表和超长分别记录原因。测试包含长 Table 1 和目标 Table 3，以及缺表、目标表超长、中英文提示。

超量时保留上限，程序和异常携带完整候选；生产运行额外保存 `.failed/search-candidates.json`。21 个候选（1 个推理相关摘要和 20 个网页缓存摘要）的测试验证数量、标题、身份和停止状态。

## 固定真实论文名单与检索结果

复跑脚本：`python scripts/check_arxiv_relevance.py --output outputs/arxiv-check-NEW --backend a100`。脚本先保存 plan.json，再请求采集和模型；外部原文留在指定输出目录，不上传凭据或 HTTP 模型日志。

固定查询为 `all:"cache"`、`all:"KV cache"`；类别为 `cs.DC`、`cs.LG`、`cs.PF`；每行日期分别使用北京时间自然日。只核查摘要，原始名单由本次 agent 根据论文主题预先标注，**尚待负责人确认，不能称为人工审核金标准或独立验收集**。其他当天候选没有标注，不计入准确率。

| ID / 标题 | 报告日 | 预期收录及理由 | 发现结果 | 观察版本 | 模型相关性结果 |
| --- | --- | --- | --- | --- | --- |
| [2407.00079 — Mooncake: A KVCache-centric Disaggregated Architecture for LLM Serving](https://arxiv.org/abs/2407.00079) | 2024-06-24 | 是；LLM KV Cache 存储、调度 | 找到；当天3条去重记录 | v5 | 未完成，HTTP 502 |
| [2405.16444 — CacheBlend: Fast Large Language Model Serving for RAG with Cached Knowledge Fusion](https://arxiv.org/abs/2405.16444) | 2024-05-26 | 是；推理 KV 复用 | 找到；当天2条去重记录 | v3 | 未完成，HTTP 502 |
| [2610.21035 — Caching Policies based on Object Sizes](https://arxiv.org/abs/2610.21035) | 2026-10-15 | 否；通用对象缓存淘汰，未体现 LLM 推理贡献 | 找到；当天11条去重记录 | v1 | 未完成，HTTP 502 |

三次采集均为 complete，规范化结果中重复 record ID 数均为0；调用共享采集器执行跨查询去重。上述名单未发现漏收；负例被发现并不等于误收，相关性过滤结果仍未知。

A6000 首次检查与 A100 复查均未得到模型结果；A100 三项安全错误信息均为 `Model request failed with HTTP 502`。没有把失败记成不相关，也没有使用模拟结果替代实跑。当前不能报告误收率或筛选准确率，模型服务恢复后需复跑并请负责人确认标签。

版本边界：arXiv 日发现以首次提交时间选候选，但返回当前观察版本。对照脚本仅评估当前摘要的主题相关性，不重建历史 v1 摘要，也不宣称这些较新版本符合历史日报截止点。生产入口的截止规则没有放宽。

## 同步核对

- 已更新 `operators/input/search-events.md`、`operators/analysis/analyze-events.md`、`operators/card-review/{search-agent-node,research-agent-node}.md`，分别说明异常清单、编号和表号传递。
- 公共阶段 JSON 字段、schemas、`contracts/stages.md` 已核对无结构变化；`overflow_path` 是可选节点参数，异常清单是独立诊断产物。`lookup/arxiv.py` 的工具规格增加可选表号数组。
- `operators/README.md`、`contributing/ownership.md`、README/architecture 图已核对：无节点、连接、计数或职责变更。
- `examples/operators/run_examples.py` 的既有输入输出保持兼容，新增边界在上述 pytest 中执行；全部算子示例另行执行。
