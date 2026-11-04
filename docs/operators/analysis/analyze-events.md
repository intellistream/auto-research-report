# AnalyzeEvents：按事件或聚合 subject 完成首次分析

当前实现：[operators/analysis/analyze.py](../../../src/sage_vllm_daily/operators/analysis/analyze.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)；跨阶段契约见[四段业务交接](../../contracts/stages.md)。

分类：事件分析与卡片生成。SAGE 类型：`MapFunction`。最近核对：2026-11-03。

## 2026-11-02 Prompt 校准

首次分析 Prompt 现明确问题、机制、测量与边界的表达职责，保留正反结果；公共 Analysis schema 不变；Research 内部可用短 evidence_span_ids 选择程序给定的原文段落，代码回填 evidence_quotes 后再执行业务校验。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归不代表已验证真实模型质量提升。

## 图中位置

`SelectDailyEvents` / `SearchEvents` → `AnalyzeEvents` → `ExplodeCards`。

## 职责

`PreparedInput.subjects` 非空时按 subject 顺序分析；为空时维持旧快照的逐事件行为。当前 subject 有两种：

- `PullRequestSubject`：同一日报批次一个 PR 一张卡，保留全部当日事件并绑定 base/head 与 patch 覆盖。
- `PaperSubject`：同一 arXiv ID 和版本一张卡，保留该版本的论文事件。

两种 subject 都直接存入 `EvidenceCard.event` 兼容字段，`card_id` 等于 `subject_id`。不再维护 `AnalysisUnit`、`card.unit`、`card.events` 这套平行模型。

Fixture 模式按分析 ID 读取 `annotations`；模型模式为每卡创建共享预算并调用 `ResearchAgent.analyze`。两条路径都保留上游交付的首轮 `EvidenceItem`，代理不得改写、删去或添加首轮材料。

## 初始化

```python
AnalyzeEvents(
    annotations,
    config,
    guard,
    checkpoint_path=None,
    agent_factory=None,
    budget_factory=None,
)
```

| 参数 | 用途 |
| --- | --- |
| `annotations` | Fixture 分析，键为当前分析 ID；subject 输入使用 `subject_id`，旧输入使用 `event_id` |
| `config` | 真实模型配置；fixture 模式可为空 |
| `guard` | 每卡 token、工具调用、时间与轮次上限 |
| `checkpoint_path` | 首次分析失败检查点 |
| `agent_factory` / `budget_factory` | 测试与运行时依赖注入 |

## 输入

| 字段 | 要求 |
| --- | --- |
| `events` | `RawEvent | PaperEvent`；必须来自同一 `Snapshot` 且 ID 唯一 |
| `subjects` | `PullRequestSubject | PaperSubject`；可选；非空时必须恰好覆盖 `events` 一次 |
| `evidence` / `evidence_gaps` / `omitted` | 按当前分析 ID 记账；历史字段 `event_id` 在 subject 输入时承载 `subject_id` |
| `body_semantics` | `single_material` 或 `flattened_summary`；后者禁止从拼接正文重建证据 |

## 输出

| 字段 | 语义 |
| --- | --- |
| `cards` | 有 subjects 时每 subject 一张，否则每事件一张 |
| `cards[*].event` | 当前事件或 subject；卡片身份和内容必须与准备输入逐字段一致 |
| `cards[*].evidence_items` | 本分析实际收到的首轮证据 |
| `trace` | 运行追踪 |
| `budgets` | 模型模式下的 `dict[card_id, Budget]`；fixture 模式为空 |

## 事实边界

- PR 的事件列表只说明日报窗口内发生了什么；代码机制结论属于明确的 base/head 版本。
- patch/hunk 可以支持具体代码机制，不能单独证明性能提升。
- 论文 ID、版本号、发布日期和观察时间是来源元数据，不能被模型当作测量数值。
- subject 卡只能逐字引用 `evidence_items`；不能从 subject 元数据或某一事件正文绕过证据预算。

## 失败与兼容

每个分析 ID 的 annotation、结构、引用、模型或预算错误记为 `AnalysisFailure`。批次处理完成后若存在失败，抛出 `InitialAnalysisFailed` 并保留成功卡、原输入和失败清单；不会生成正常报告。

旧 `run --input` 快照没有 subjects，仍逐事件生成卡片。旧 `RawEvent` 卡允许把其 verbatim `body` 作为直接调用的引用来源；采集包使用 `flattened_summary` 时不允许该回退。

## 离线案例

```bash
python examples/operators/run_examples.py --case AnalyzeEvents
```

案例同时验证：旧事件卡、一个 PR 多事件只生成一张卡、论文版本 subject 聚合两条事件、证据身份保持和 annotation 缺失失败。

对应测试：

- `tests/test_analysis_unit_contract.py`
- `tests/test_search_events.py`
- `tests/test_evidence_identity_chain.py`
- `tests/test_research_agent.py`

```json
{
  "cards": 3,
  "analysis_source": "fixture",
  "budget_entries": 0,
  "handed_off_evidence_items": 1,
  "events_grouped_into_pr_card": 2,
  "pr_cards": 1,
  "missing_annotation": "InitialAnalysisFailed",
  "paper_cards": 1,
  "paper_event_counts": [
    2
  ],
  "paper_ids": [
    "arxiv:2407.00001@v1"
  ]
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

2026-11-02 接收补充：首轮 EvidenceItem 按空行拆成精确原文片段，保留表格和顺序；模型优先选择短 ID，无需重新抄写长引文。Research 私有 wire schema 延后“相关卡必须有引用”的检查，回填后严格验证公共 Analysis，未知 ID 被拒绝；旧离线 quote 适配器仍可使用。真实验证见[联调记录](../../agent-loop-assisted-review-20261102.md)。

修改本算子时必须同步本页、阶段契约、标准案例及相关 Review/Report 接收方说明。
