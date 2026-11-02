# AnalyzeEvents：逐事件完成首次分析

当前实现：[operators/analysis/analyze.py](../../../src/sage_vllm_daily/operators/analysis/analyze.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：事件分析与卡片生成。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-31；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L64)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

首次分析 Prompt 现明确问题、机制、测量与边界的表达职责，保留正反结果；公共 Analysis schema 不变；Research 内部可用短 evidence_span_ids 选择程序给定的原文段落，代码回填 evidence_quotes 后再执行业务校验。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归不代表已验证真实模型质量提升。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `AnalyzeEvents` | 首次分析 | `SelectDailyEvents` 或 `SearchEvents` | `ExplodeCards` |

## 职责与流程位置

SelectDailyEvents/SearchEvents → AnalyzeEvents → ExplodeCards。按事件顺序分析；annotations存在则校验Analysis并构造fixture卡，否则为每卡创建共享Budget，调用 ResearchAgent.analyze。两条路径都把交接的首轮证据原样放入卡片，并拒绝代理改写或遗漏证据。后续审查、补查、修订继续使用该预算。提示词为 agents/prompts/research_system.md；修订不是在本节点完成。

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
| annotations | dict \| None；必填 | 非None时按event_id读取预制Analysis |
| config | ModelConfig \| None；必填 | 真实模型配置；fixture示例传None |
| guard | LoopGuardConfig；必填 | 每卡预算与轮数配置 |
| checkpoint_path | Path \| None；None | 失败检查点路径；生产入口提供本次运行专属.failed目录 |
| agent_factory | callable \| None；None | 模型分析代理注入点；默认ResearchAgent |
| budget_factory | callable \| None；None | 每卡预算工厂；生产图使用active计时 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.events | list[RawEvent]；已由上游筛选 |
| batch.evidence / evidence_gaps | `PreparedInput` 可选字段；SearchEvents 交接已选材料及缺口，分析保留它们并按 event_id 取材 |
| batch.body_semantics | `single_material` 或 `flattened_summary`；后者无附件时不合成正文证据，也不向模型传 event.body |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.cards | list[EvidenceCard]；当前日报主链为v1卡 |
| cards[*].evidence_items | 该事件收到的首轮 EvidenceItem；fixture 和模型路径一致，保留材料 ID 与文本 |
| batch.trace | GraphTrace，共享运行追踪器 |
| batch.budgets | dict[event_id,Budget]；fixture模式为空 |
| 返回值 | 原 batch，透传其余字段 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

配置错误在运行前拒绝；每事件的annotation、结构、引用、模型或预算错误收集为AnalysisFailure。处理完本批后，如有失败则保存AnalysisCheckpoint并抛InitialAnalysisFailed；已成功卡片保留，不生成正常报告。空events生成空cards。

## 状态与副作用

覆盖batch.trace、budgets和cards。fixture模式离线；模型模式调用模型并累计活动处理预算，其他卡的等待时间不计入。checkpoint_path用于失败审计；agent_factory和budget_factory是依赖注入点。失败检查点保留成功结果，不自动恢复或继续成稿。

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

本次离线执行的输出摘要：

```json
{
  "cards": 3,
  "analysis_source": "fixture",
  "budget_entries": 0,
  "handed_off_evidence_items": 1,
  "missing_annotation": "InitialAnalysisFailed"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

2026-11-02 接收补充：首轮 EvidenceItem 按空行拆成精确原文片段，保留表格和顺序；模型优先选择短 ID，无需重新抄写长引文。Research 私有 wire schema 延后“相关卡必须有引用”的检查，回填后严格验证公共 Analysis，未知 ID 被拒绝；旧离线 quote 适配器仍可使用。真实验证见[联调记录](../../agent-loop-assisted-review-20261102.md)。
