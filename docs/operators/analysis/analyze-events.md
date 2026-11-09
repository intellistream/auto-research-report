# AnalyzeEvents：按准备好的事件或 PR 单元完成首次分析

当前实现：[operators/analysis/analyze.py](../../../src/sage_vllm_daily/operators/analysis/analyze.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：事件分析与卡片生成。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-11-07；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L64)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

首次分析 Prompt 现明确问题、机制、测量与边界的表达职责，保留正反结果；公共 Analysis schema 不变；Research 内部可用短 evidence_span_ids 选择程序给定的原文段落，代码回填 evidence_quotes 后再执行业务校验。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归不代表已验证真实模型质量提升。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `AnalyzeEvents` | 首次分析 | `SelectDailyEvents` 或 `SearchEvents` | `ExplodeCards` |

## 职责与流程位置

SelectDailyEvents/SearchEvents → AnalyzeEvents → ExplodeCards。`PreparedInput.subjects` 非空时按 PR subject 顺序分析，同一 PR 的多条事件只调用一次。旧快照保持逐事件分析。annotations 存在时按分析单元 ID 校验 Analysis 并构造 fixture 卡，模型路径则为每卡创建共享 Budget，调用 ResearchAgent.analyze。两条路径都把首轮证据原样放入卡片，并拒绝代理改写或遗漏证据。可用 patch 优先用于核对实际代码改动，性能数字必须能在非 diff 证据中定位。事件列表说明当日发生的活动，机制说明归属于选定代码版本。初筛 relevant/uncertain 回执可随输入进入模型，帮助定位未决疑点，但 Prompt 明确禁止把筛选理由当作结论证据。

模型路径在生成 Analysis 前单独调用栏目提议，PR 候选为十一章模板的第三至第十章。第九章使用 `output_return`，第十章使用 `resource_reclaim`，二者在首次调用的输出约束中已经拆开。第一、二章由组稿生成，论文有单独的第十一章分类入口。

数字检查按字段执行。常见中文数量、带符号数值与小数按实际数值比较，如「两」「二」与 `2`、「二十四次」与 `24` 次。遇到无对应来源的数字时，用原证据和同一张卡的预算定向修正一次，其他字段和引用保持原样。性能数值只能在非补丁证据中核对，PR 编号和事件时间不能作为测量依据。性能数字仍无法核对时撤下性能结论，保留问题、改法和核查记录，卡片继续进入审查。非性能字段的数字仍无依据时记录 `InitialNumericError`。

## 接口与初始化

```python
def __init__(
    self, annotations, config, guard, *, checkpoint_path=None, agent_factory=None, budget_factory=None
):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| annotations | dict \| None；必填 | 非None时按分析单元 ID 读取预制Analysis；PR入口使用subject_id，旧快照使用event_id |
| config | ModelConfig \| None；必填 | 真实模型配置；fixture示例传None |
| guard | LoopGuardConfig；必填 | 每卡预算与轮数配置 |
| checkpoint_path | Path \| None；None | 失败检查点路径；生产入口提供本次运行专属.failed目录 |
| agent_factory | callable \| None；None | 模型分析代理注入点；默认ResearchAgent |
| budget_factory | callable \| None；None | 每卡预算工厂；生产图使用active计时 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.events | list[RawEvent]；已由上游筛选 |
| batch.subjects | list[PullRequestSubject]；SearchEvents 提供。非空时是唯一分析单元，每项含当日活动事件和明确 base/head/patch coverage |
| batch.evidence / evidence_gaps | `PreparedInput` 可选字段；按当前分析单元 ID 取材，PR入口的历史字段 `EvidenceAttachment.event_id` 承载subject_id |
| batch.body_semantics | `single_material` 或 `flattened_summary`；后者无附件时不合成正文证据，也不向模型传 event.body |
| batch.screening | 可选 `ScreeningReceipt`；提供时逐分析单元完整覆盖，只允许 relevant/uncertain。理由是路由上下文，不进入 evidence span |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.cards | list[EvidenceCard]；有subjects时每个PR一张，否则每事件一张 |
| cards[*].event | 兼容字段名；值可为RawEvent或PullRequestSubject，卡片ID分别为event_id或subject_id |
| cards[*].evidence_items | 该分析单元收到的首轮 EvidenceItem；fixture 和模型路径一致，保留材料 ID 与文本 |
| batch.trace | GraphTrace，共享运行追踪器 |
| batch.budgets | dict[card_id,Budget]；fixture模式为空 |
| batch.analysis_fingerprint | 当前分析策略、Prompt、schema、模型及预算参数的 SHA-256 |
| batch.analysis_receipts | 每输入一条 succeeded/failed/reused 回执，含模型输入摘要、安全失败分类和实际 token/tool/active seconds |
| 返回值 | 原 batch，透传其余字段 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

配置错误在运行前拒绝。各分析单元的 annotation、结构、引用、模型或预算错误收集为 AnalysisFailure。处理完本批后如有失败，保存 AnalysisCheckpoint；其 manifest 通过 `analysis_accounting` 汇总输入、成功、复用、失败和未追踪数量。失败记录与 failed receipt 的 `error_type/retryable` 必须逐项一致，避免恢复路径与审计产物读取到相反状态。默认抛 InitialAnalysisFailed，生产日报可继续用成功卡片组稿并保留失败条目的核查标记。恢复只复用 PreparedInput、`analysis_fingerprint` 和逐项 `input_sha256` 同时一致且带成功回执的 pending 初始卡；缺失/不完整回执、Prompt/模型/预算参数变化或逐项摘要变化均拒绝。普通恢复只重试明确标为 retryable 的失败；不可重试失败要求不带旧 checkpoint 发起新的独立运行。空输入生成空 cards。


## 状态与副作用

覆盖 batch.trace、budgets、cards、analysis_fingerprint 与 analysis_receipts。fixture 模式离线；模型模式调用模型并累计活动处理预算，其他卡的等待时间不计入。checkpoint_path 用于失败审计；agent_factory 和 budget_factory 是依赖注入点。失败检查点保留成功结果；`--analysis-checkpoint` 显式请求恢复，不能恢复审查环路状态。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case AnalyzeEvents
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def analyze_events():
    batch = analyzed_batch()
    assert len(batch["cards"]) == 3 and batch["budgets"] == {}
    assert {card.analysis_source for card in batch["cards"]} == {"fixture"}
    event = batch["events"][0]
    text = "Synthetic verified initial evidence."
    item = EvidenceItem(
        item_id="synthetic-material-1",
        source_type="pr_body",
        locator=str(event.url),
        text=text,
        retrieved_at=event.observed_at,
        retrieved_round=0,
    )
    attachment = EvidenceAttachment(
        event_id=event.event_id,
        record_id="synthetic-record-1",
        material_id=item.item_id,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        item=item,
    )
    prepared = PreparedInput(snapshot=batch["snapshot"], events=[event], evidence=[attachment])
    annotations = json.loads((EXAMPLES / "annotations.json").read_text(encoding="utf-8"))
    with_evidence = AnalyzeEvents(annotations, None, guard()).execute(prepared.apply_to())
    assert with_evidence["cards"][0].evidence_items == [item]
    error = expect_error(
        RuntimeError, lambda: AnalyzeEvents({}, None, guard()).execute({"events": batch["events"]})
    )
    return {
        "cards": 3,
        "analysis_source": "fixture",
        "budget_entries": 0,
        "handed_off_evidence_items": len(with_evidence["cards"][0].evidence_items),
        "missing_annotation": error,
    }
```

同一案例随后把 `synthetic_collection()` 交给 `SearchEvents`，以 `subject_id` 提供 fixture annotation，并断言两条 `activity_events` 只产生一张卡；完整构造（含版本绑定 patch）以脚本为准，避免在本页复制第二份可能漂移的采集包。

本次离线执行的输出摘要：

```json
{
  "cards": 3,
  "analysis_source": "fixture",
  "budget_entries": 0,
  "handed_off_evidence_items": 1,
  "events_grouped_into_pr_card": 2,
  "pr_cards": 1,
  "missing_annotation": "InitialAnalysisFailed"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

2026-11-02 接收补充：首轮 EvidenceItem 按空行拆成精确原文片段，保留表格和顺序；模型优先选择短 ID，无需重新抄写长引文。Research 私有 wire schema 延后“相关卡必须有引用”的检查，回填后严格验证公共 Analysis，未知 ID 被拒绝；旧离线 quote 适配器仍可使用。真实验证见[联调记录](../../agent-loop-assisted-review-20261102.md)。


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；开发阶段仅接受新版分类、输入和报告，不保留旧分类读取或升级路径。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，待审核工程条目同样填入唯一位置，论文不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。
