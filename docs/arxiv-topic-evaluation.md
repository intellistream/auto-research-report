# arXiv 主题检索的逐篇评估

`scripts/evaluate_arxiv_topic.py` 对固定时间窗中被主题查询发现的全部论文逐篇分析，再与事先冻结的参考清单对照。它使用生产采集图、完整性检查、版本投影和 ResearchAgent 的摘要分析，不会只评估几个种子。旧 `check_arxiv_relevance.py` 保留为已知种子的开发复跑工具。

输入格式见[完整种子示例](../examples/arxiv-topic/reference.seed.json)。每份输入只能描述一段明确的半开时间窗；query和category属于冻结范围。参考集必须保存来源与纳入规则，论文ID不得重复，include严格接受 true/false/null。human_reviewed必须给出 reviewed_by；exhaustive不能同时包含未标注论文。字段声明本身不能证明标签正确或清单完备，因此输出始终保留 general_quality_certified=false。种子示例不穷尽；负责人未确认的标签继续标为development。

```bash
python scripts/evaluate_arxiv_topic.py --reference examples/arxiv-topic/reference.seed.json --backend opencode-go --output outputs/TOPIC-NEW
python scripts/evaluate_arxiv_topic.py --reference MY-REFERENCE.json --collection VERIFIED-COLLECTION-DIRECTORY --max-papers 20 --output outputs/TOPIC-ARCHIVED
python scripts/evaluate_arxiv_topic.py --reference MY-REFERENCE.json --resume-from outputs/TOPIC-ARCHIVED --max-papers 20 --output outputs/TOPIC-RESUMED
```

例如，复跑 1 月 19 日的真实对照可使用下面的命令。当天最终查询有 21 篇候选，预算需要覆盖这 21 篇。换查询时使用同一缓存目录可以复用仍在有效期内的相同请求；已有完整归档时，使用上面的 `--collection` 可直接离线重放采集部分。失败的请求仍需成功取得材料才能评分。

```bash
python scripts/evaluate_arxiv_topic.py --reference examples/arxiv-topic/reference.2024-01-19.json --cache-dir outputs/arxiv-cache --max-papers 30 --output outputs/JAN19-EVAL
```

要复查参考清单是否漏了同日同类的记录，可以独立按类别采集，再对照返回的 ID 和版本。保留 complete 归档；若遇到限流，可先复用之前完整的归档，单独记录本次请求失败。

```bash
sage-daily collect --source arxiv --date 2024-01-19 --query 'cat:cs.DC OR cat:cs.LG OR cat:cs.PF' --category cs.DC --category cs.LG --category cs.PF --cache-dir outputs/arxiv-cache --output outputs/reference-collections
```

新采集先保存plan.json，再运行生产采集图并校验归档。`--collection`重用已经通过完整性校验的采集目录，不能拿HTML读取成功替代失败的元数据请求。窗口、查询或类别不匹配时，在调用模型之前拒绝该归档。

`candidates.json`在模型请求前保存全部候选。跨查询同一论文只分析一次，存在多个观察版本时选择最新观察版本；它不代表历史首版摘要。默认本轮最多20次论文分析尝试，失败也消耗预算；ResearchAgent内部可能重试，analysis_attempts不等于HTTP模型请求次数。剩余项标记budget_exhausted，不丢弃候选。

每项完成后原子更新analysis.json与results.json。续跑默认校验并复用原采集目录，已完成分析只有在来源、版本、模型、Prompt及分析实现哈希一致时复用；失败和未处理项继续分析。改标签只重新评分，不把参考标签传给分析模型。模型或分析实现发生变化时重新分析，不能沿用旧判定。正文、表格补查与最终成稿不属于这个摘要主题评估。

`model.trace.jsonl` 保存实际模型请求的安全运行信息，包括耗时、返回的 token 用量及重试。它可用来区分论文分析尝试与实际模型调用。真实预设评估和可重放的 Atom 归档见[验收记录](arxiv-topic-acceptance.md)。

| 结果 | 含义 |
| --- | --- |
| missed_by_query | 采集完整，参考正例没有被发现 |
| rejected_relevant | 已发现的参考正例被模型判不相关 |
| included_irrelevant | 参考负例被模型纳入 |
| excluded_by_query | 完整查询未发现参考负例；不计作模型正确排除 |
| discovery_unconfirmed | 采集失败或部分完成，无法确认是否漏收 |
| analysis_unconfirmed | 版本缺失、模型失败、未处理或预算耗尽，不能计为模型排除 |
| unlabelled | 候选未标注，单列清单，不能自动当成负例 |

reference_discovery_recall只在采集完整时计算参考正例发现比例。reference_inclusion_recall还要求候选分析完整；候选未全部标注或分析不完整时，candidate_precision为null。labelled_observed_confusion只计算已发现、有标签且成功分析的项目。输出逐篇列出漏收、误收、程序理由、失败类型、未标注项和未完成范围。

status=evaluated仅表示这份开发对照已经可评分，不表示达到质量标准。退出码0要求对照可评分且没有已确认的漏收/误收；否则为2。无正例或无纳入项时，对应分母为零的指标为null，不写成100%。参考集不完整时不能把参考正例比例说成全量召回率。

本工具新增的是独立评估入口，生产算子、Card及阶段交接JSON、采集预算与默认缓存TTL没有变化。所有默认测试离线；真实验证结果和限制记录在[PR后续核对](pr68-followup-20261124.md)。
