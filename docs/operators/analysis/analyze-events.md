# AnalyzeEvents：按准备好的事件、PR 或论文单元完成首次分析

当前实现：[operators/analysis/analyze.py](../../../src/sage_vllm_daily/operators/analysis/analyze.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：事件分析与卡片生成。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L64)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

2026-11-24 编号兼容：论文 Design 允许 `1. 内容`、`1.内容`、`1、内容`，首次分析与返工仅忽略行首步骤编号，正文数字和小数仍核查来源。

2026-11-24 数字误判修正：“二次复杂度”“三次时间/空间复杂度”是数学术语，不再把其中的“次”当成执行次数；实际的“二次测量”、阿拉伯数字和性能读数继续核验。首次分析及返工共享数字识别，回归见 `tests/test_paper_complexity_numbers.py`。独立[主题评估](../../arxiv-topic-evaluation.md)逐篇调用现有ResearchAgent，不改变本算子的交接与预算。

首次分析 Prompt 现明确问题、机制、测量与边界的表达职责，保留正反结果；公共 Analysis schema 不变；Research 内部可用短 evidence_span_ids 选择程序给定的原文段落，代码回填 evidence_quotes 后再执行业务校验。论文使用独立 `research_paper.md`：摘要是问题与核心方法的首要依据，全文只用于补足摘要未给出的设计和实验条件。设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归验证接口和守卫，不代表已验证真实模型质量提升。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `AnalyzeEvents` | 首次分析 | `SelectDailyEvents` 或 `SearchEvents` | `ExplodeCards` |

## 职责与流程位置

SelectDailyEvents/SearchEvents → AnalyzeEvents → ExplodeCards。`PreparedInput.subjects` 非空时按 subject 顺序分析：同一 PR 的多条事件只调用一次，每个 arXiv 版本论文调用一次。旧快照保持逐事件分析。annotations 存在时按分析单元 ID 校验 Analysis 并构造 fixture 卡，模型路径则为每卡创建共享 Budget，调用 ResearchAgent.analyze。两条路径都把首轮证据原样放入卡片，并拒绝代理改写或遗漏证据。PR 可用 patch 核对代码改动；论文以 `arxiv_abstract` 形成首次结论，后续正文证据可由 SearchAgent 定向补查。性能数字必须能在非 diff 证据中定位。

论文卡在模型输出和公共卡片边界同时执行负责人要求：`problem` 必须是陈述句，按“场景/已有做法 → 瓶颈 → 后果”描述，不得以“如何、是否、为什么”等疑问形式表达，也不得把本文方案倒写进问题；`mechanism` 必须以 `Key idea：` 开头，随后是 `Design：` 和从 1 开始的编号设计项；`performance_summary` 只能在摘要、实验或结论证据明确给出结果时生成，并保留工作负载、基线和适用条件。摘要未给出组件细节时只写可证实的一项设计并把缺口写入 limitations，不从常识补造架构。

模型路径在生成 Analysis 前提议栏目，PR 使用独立模型调用，候选为十一章模板的第三至第十章。第九章使用 `output_return`，第十章使用 `resource_reclaim`。第一、二章由组稿生成。明确的论文实体（PaperEvent、PaperSubject 或 v2 paper origin）通过共享来源判断直接归入 `papers`，栏目提议和后续确认均不调用模型；缺少证据时保留待确认。正文分析与事实审查仍照常执行。

数字检查按字段执行。等价的中文数量、小数、误差范围写法和算式空格使用相同的数值口径，独立的正负读数保留符号。遇到无对应来源的数字时，用原证据和同一张卡的预算定向修正，最多两次，其他字段和引用保持原样。性能数值只能在非补丁证据中核对，PR 编号和事件时间不能作为测量依据。性能数字仍无法核对时撤下性能结论，保留问题、改法和核查记录，卡片继续进入审查。问题、机制等必填字段的数字仍无依据时记录 `InitialNumericError`，追踪保留未解决的字段名。

数字不匹配时，原 trace 另记 `initial_numeric_gap`，区分 `initial`、`repair_1` 和 `repair_2`。每次记录对应候选自己的数字缺口、比较范围、缺口与来源数字集合的计数/摘要，以及有界来源标识和文本 SHA；不以未写回的旧字段冒充新候选。每字段最多显示 8 个完整且不超过 32 字符的 canonical 数字，长值只计数和摘要，不截断成另一个数。不会记录字段原文、引文、提示词、模型回复或异常正文。原通过条件、两次修复上限、失败状态与预算保持。

## 接口与初始化

```python
def __init__(
    self, annotations, config, guard, *, checkpoint_path=None, progress_path=None,
    agent_factory=None, budget_factory=None, continue_analysis_failures=False,
    reuse_checkpoint=None,
):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| annotations | dict \| None；必填 | 非None时按分析单元 ID 读取预制Analysis；PR/论文入口使用subject_id，旧快照使用event_id |
| config | ModelConfig \| None；必填 | 真实模型配置；fixture示例传None |
| guard | LoopGuardConfig；必填 | 每卡预算与轮数配置 |
| checkpoint_path | Path \| None；None | 失败检查点路径；生产入口提供本次运行专属.failed目录 |
| progress_path | Path \| None；None | 每完成一项原子保存 INITIAL 进度；父目录必须尚不存在 |
| continue_analysis_failures | bool=False | 为 true 时保留明确分析失败分区并继续后续步骤；不伪造缺失卡 |
| reuse_checkpoint | Path \| None；None | 只接收 INITIAL pending 卡，按策略与逐项输入核对成功结果；不接收审查后的终态卡 |
| agent_factory | callable \| None；None | 模型分析代理注入点；默认ResearchAgent |
| budget_factory | callable \| None；None | 每卡预算工厂；生产图使用active计时 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.events | list[RawEvent \| PaperEvent]；已由上游筛选 |
| batch.subjects | list[PullRequestSubject \| PaperSubject]；SearchEvents 提供。非空时是唯一分析单元；PR 含活动事件和 base/head/patch coverage，论文含固定 arXiv ID、版本、URL 与摘要 |
| batch.evidence / evidence_gaps | `PreparedInput` 可选字段；按当前分析单元 ID 取材，历史字段 `EvidenceAttachment.event_id` 承载subject_id；论文首次证据必须是 `arxiv_abstract` |
| batch.body_semantics | `single_material` 或 `flattened_summary`；后者无附件时不合成正文证据，也不向模型传 event.body |
| batch.screening | 可选 `ScreeningReceipt`；提供时逐分析单元完整覆盖，只允许 relevant/uncertain。理由是路由上下文，不进入 evidence span |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.cards | list[EvidenceCard]；有subjects时每个PR或论文版本一张，否则每事件一张 |
| cards[*].event | 兼容字段名；值可为RawEvent、PaperEvent、PullRequestSubject或PaperSubject，卡片ID分别为event_id或subject_id |
| cards[*].evidence_items | 该分析单元收到的首轮 EvidenceItem；fixture 和模型路径一致，保留材料 ID 与文本 |
| batch.trace | GraphTrace，共享运行追踪器 |
| batch.budgets | dict[card_id,Budget]；fixture模式为空 |
| batch.analysis_fingerprint | 当前分析策略、Prompt、schema、模型及预算参数的 SHA-256 |
| batch.analysis_receipts | 每输入一条 succeeded/failed/reused 回执，含模型输入摘要、安全失败分类和实际 token/tool/active seconds |
| 返回值 | 原 batch，透传其余字段 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

配置错误在运行前拒绝。各分析单元的 annotation、结构、引用、模型或预算错误收集为 AnalysisFailure。处理完本批后如有失败，保存 AnalysisCheckpoint。默认抛 InitialAnalysisFailed，生产日报可继续用成功卡片组稿并保留失败条目的核查标记。空输入生成空 cards。

Pydantic 后验证失败的 trace 另存 `validation_model` 和最多 8 项 `validation_details`：仅字段位置、错误类型及应用自定义校验消息，不保存输入值、模型回复、prompt、HTTP 内容或任意异常正文；字段路径与消息限长，仍经原 Trace 凭证过滤。AnalysisFailure/Receipt 的公共字段、失败状态与实际费用不变。

首次数字校验把 `84--94%` 这样的无符号左端点 TeX 区间按正端点比较，保留带符号负数、负区间和真实调用次数；“二次规划”表示优化问题，不作为执行两次的依据。论文结果线索补认有谓语、明确百分比或倍数以及对照对象的 `faster than` 实际比较，目标、预测和纯动机句不据此通过。逐字引用、数字、实验条件与后续独立审核仍按原规则执行。

## 状态与副作用

覆盖 batch.trace、budgets、cards、analysis_fingerprint 与 analysis_receipts。fixture 模式离线，模型模式调用模型并累计活动处理预算，其他卡的等待时间不计入。checkpoint_path 用于失败审计。agent_factory 和 budget_factory 是依赖注入点。

整日报首次分析在相邻的 `<运行名>.analysis/analysis.json` 中保存已完成的条目和对应回执。每完成一条原子更新一次，状态为 `running`，全批结束后更新为 `complete` 或 `failed`。可用 `--analysis-checkpoint` 传入该文件续跑。模型、提示、预算、证据截止点和材料语义须匹配。取材名单变化时逐条核对输入摘要、事件和附带证据，已成功且匹配的卡片直接复用，其余按本次输入重新分析。旧版无逐条回执的检查点仍要求整批输入一致。实用量见运行清单的 `analysis_accounting` 和 `analysis_usage`。

2026-12-04 核对：AnalyzeEvents 的公共 AnalyzedBatch/AnalysisCheckpoint 交接不变。符合条件的生产运行另由 `load_terminal_reuse` 校验 INITIAL 同属运行的已封存终态，在下游 [ExplodeCards](explode-cards.md) 恢复原 passed/escalated 记录；不是把终态改写为 INITIAL，也不恢复运行中的模型会话。缺失卡继续真实分析和审查，旧失败及用量保留。没有对应父运行目录的独立 INITIAL 仍走原首次分析复用。完整边界与离线 `InitialTerminalReuse` 示例见[联合恢复契约](../../contracts/stages.md#已封存终态与首次分析检查点的联合恢复)。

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

同一案例随后把 `synthetic_collection()` 交给 `SearchEvents`，以 `subject_id` 提供 fixture annotation，并断言两条 `activity_events` 只产生一张卡；再把版本化 arXiv 论文与摘要送入同一路径，验证问题为陈述句、机制采用 `Key idea + Design` 结构，并验证论文栏目提议/确认消耗零模型 token。完整构造以脚本为准，避免在本页复制可能漂移的采集包。

本次离线执行的输出摘要：

```json
{
  "cards": 3,
  "analysis_source": "fixture",
  "budget_entries": 0,
  "handed_off_evidence_items": 1,
  "events_grouped_into_pr_card": 2,
  "pr_cards": 1,
  "paper_cards": 1,
  "paper_problem_is_declarative": true,
  "paper_mechanism_is_structured": true,
  "missing_annotation": "InitialAnalysisFailed",
  "safe_validation_failures": 1,
  "initial_literal_checks": 4,
  "bounded_numeric_gap_diagnostics": 1
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

同一 CASE 还以缺失引文的完整 fixture 调用真实 `AnalyzeEvents`，确认只保存安全校验位置且不产生 Card；4 项字面数字检查分别覆盖 TeX 正区间、二次规划术语、负数符号和真实两次调用。另用完整合成 EvidenceItem 调用真实数字诊断 helper，确认有界 gap 记录且字段原文和来源文本未进入 trace。额外边界见 `tests/test_initial_failure_diagnostics.py`、`tests/test_initial_numeric_source_notation.py`、`tests/test_paper_quantified_faster_evidence.py`。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)、[tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py)；论文主链、写法守卫、效果证据和模型 Prompt 见 `tests/test_arxiv_analysis_chain.py`。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

2026-11-02 接收补充：首轮 EvidenceItem 按空行拆成精确原文片段，保留表格和顺序；模型优先选择短 ID，无需重新抄写长引文。Research 私有 wire schema 延后“相关卡必须有引用”的检查，回填后严格验证公共 Analysis，未知 ID 被拒绝；旧离线 quote 适配器仍可使用。真实验证见[联调记录](../../agent-loop-assisted-review-20261102.md)。


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；开发阶段仅接受新版分类、输入和报告，不保留旧分类读取或升级路径。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，待审核工程条目同样填入唯一位置，论文不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。

## 高价值筛选后的分析输入

启用论文高价值筛选时，上游是 PaperHighValueScreen；只对入选论文和原 PR 执行首次分析，被排论文的选择理由与源版本留在独立归档。PreparedInput 的论文 evidence 仍只接受 arxiv_abstract，不把筛选全文混入 INITIAL。已有日报恢复走独立发表选择与组稿，复用真实 INITIAL，见 [选择契约](../../contracts/paper-screening.md)。
