# AnalyzeEvents：逐事件完成首次分析

当前实现：[operators/analysis/analyze.py](../../../src/sage_vllm_daily/operators/analysis/analyze.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：事件分析与卡片生成。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-11-02（Stage 2）；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L64)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `AnalyzeEvents` | 首次分析 | `SelectDailyEvents` 或 `SearchEvents` | `ExplodeCards` |

## 职责与流程位置

SelectDailyEvents/SearchEvents → AnalyzeEvents → ExplodeCards。默认按事件顺序各生成一张卡；当上游交接声明了 `units` 时，改为按分析单位生成一张卡，卡片携带该单位覆盖的全部事件。单位只在版本可证明时才聚合多个事件：论文用 Atom 版本，GitHub 目前无法证明事件属于哪个 commit，因此一个 GitHub 单位只含一个事件、`version_identity` 必须为空。两条作用域都只使用交接的首轮证据，并拒绝代理改写或遗漏证据。annotations 存在则校验 Analysis 并构造 fixture 卡，否则为每卡创建共享 Budget 并调用 ResearchAgent：单事件卡走 `analyze`，单位卡走 `analyze_unit`——论文单位使用 `research_paper.md` 提示词，GitHub 单位沿用 `research_system.md`。同一批次可同时包含两类单位。后续审查、补查、修订继续使用该预算。提示词为 agents/prompts/research_system.md；修订不是在本节点完成。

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
| batch.events | list[RawEvent \| PaperEvent]；已由上游筛选。论文事件是独立类型，不含 repository/pr_number |
| batch.units | list[AnalysisUnit]；默认为空。非空时必须恰好分区 batch.events，每个入选事件属于且仅属于一个单位；单位 URL 必须与其事件一致 |
| batch.evidence / evidence_gaps | `PreparedInput` 可选字段；SearchEvents 交接已选材料及缺口，分析保留它们并按 event_id 取材 |
| batch.body_semantics | `single_material` 或 `flattened_summary`；后者无附件时不合成正文证据，也不向模型传 event.body |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.cards | list[EvidenceCard]；当前日报主链为v1卡；卡的作用域与 targets 一致 |
| cards[*].card_id | 单事件卡为 event_id；单位卡为 unit_id（`源:标识@版本`，版本未证明时为 `@unknown:{event_id}`） |
| cards[*].unit / cards[*].events | 单位卡的来源版本身份与当天全部事件；单事件卡两者为空 |
| cards[*].evidence_items | 该作用域收到的首轮 EvidenceItem；fixture 和模型路径一致，保留材料 ID 与文本。单位卡按 material_id 去重 |
| batch.trace | GraphTrace，共享运行追踪器 |
| batch.budgets | dict[card_id,Budget]；fixture模式为空；单位模式下键为单位 ID |
| 返回值 | 原 batch，透传其余字段 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

配置错误在运行前拒绝；每个作用域（事件或单位）的annotation、结构、引用、模型或预算错误收集为AnalysisFailure，其中 `event_id` 记录失败作用域的卡片身份。处理完本批后，如有失败则保存AnalysisCheckpoint并抛InitialAnalysisFailed；已成功卡片保留，不生成正常报告。空events生成空cards。单位卡只能从 `evidence_items` 逐字引用，不能用某条事件的正文代替单位正文；因此没有证据的单位分析会以引用校验失败。`PaperEvent` 不允许进入单事件卡路径，遇到时会明确报错（论文没有 PR 正文与状态），而不是在 PR 提示词里失败。卡片携带的事件必须与交接 `events` 逐字段相等——改了时间、标题或正文会在交接校验处被拒绝，而不是在下游。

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
    # Two scopes at once. The pull request has no provable code version, so its
    # single event is its own unit; the paper's two events share the version its
    # Atom entry names, which is the only version this contract can prove.
    paper = PaperEvent(
        event_id="synthetic-paper-1:first_submission",
        arxiv_id="2407.00001",
        version="v1",
        title="Synthetic paged cache paper",
        url="https://arxiv.org/abs/2407.00001v1",
        event_type="first_submission",
        occurred_at=event.occurred_at,
        observed_at=event.observed_at,
        abstract="Synthetic abstract about paged caches.",
        provenance="synthetic",
    )
    paper_update = paper.model_copy(
        update={"event_id": "synthetic-paper-1:version_update", "event_type": "version_update"}
    )
    paper_material = EvidenceItem(
        item_id="synthetic-paper-material",
        source_type="arxiv_abstract",
        locator=str(paper.url),
        text=paper.abstract,
        retrieved_at=paper.observed_at,
        retrieved_round=0,
    )
    unit_batch = PreparedInput(
        snapshot=Snapshot(collection_complete=True, events=[event, paper, paper_update]),
        events=[event, paper, paper_update],
        units=[
            AnalysisUnit.create(
                source_type="github",
                source_identity=f"{event.repository}#{event.pr_number}",
                version_identity=None,
                event_ids=[event.event_id],
                title=event.title,
                url=str(event.url),
            ),
            AnalysisUnit.create(
                source_type="arxiv",
                source_identity=paper.arxiv_id,
                version_identity=paper.version,
                event_ids=[paper.event_id, paper_update.event_id],
                title=paper.title,
                url=str(paper.url),
            ),
        ],
        evidence=[
            attachment,
            EvidenceAttachment(
                event_id=paper.event_id,
                record_id="synthetic-paper-record",
                material_id=paper_material.item_id,
                sha256=hashlib.sha256(paper.abstract.encode("utf-8")).hexdigest(),
                item=paper_material,
            ),
        ],
    ).apply_to()
    paper_analysis = {
        "relevant": True,
        "relevance_reason": "Synthetic paper about serving.",
        "category": "kv_cache",
        "problem": "Synthetic paper problem.",
        "mechanism": "Synthetic paper mechanism.",
        "evidence_level": "proposal",
        "performance_summary": None,
        "limitations": [],
        "evidence_quotes": [paper.abstract],
    }
    units = AnalyzeEvents(
        {
            # A unit card may only quote archived evidence, so the quote is the
            # attached item rather than the synthetic event body.
            unit_batch["units"][0].unit_id: {
                **annotations[event.event_id],
                "evidence_quotes": [text],
            },
            unit_batch["units"][1].unit_id: paper_analysis,
        },
        None,
        guard(),
    ).execute(unit_batch)
    assert len(units["cards"]) == 2
    assert [len(card.events) for card in units["cards"]] == [1, 2]
    assert units["cards"][0].card_id.endswith(f"@unknown:{event.event_id}")
    return {
        "cards": 3,
        "analysis_source": "fixture",
        "budget_entries": 0,
        "handed_off_evidence_items": len(with_evidence["cards"][0].evidence_items),
        "missing_annotation": error,
        "unit_cards": len(units["cards"]),
        "unit_event_counts": [len(card.events) for card in units["cards"]],
        "unit_ids": [card.card_id for card in units["cards"]],
    }
```

本次离线执行的输出摘要：

```json
{
  "cards": 3,
  "analysis_source": "fixture",
  "budget_entries": 0,
  "handed_off_evidence_items": 1,
  "missing_annotation": "InitialAnalysisFailed",
  "unit_cards": 2,
  "unit_event_counts": [
    1,
    2
  ],
  "unit_ids": [
    "github:vllm-project/vllm#1@unknown:synthetic-kernel-1",
    "arxiv:2407.00001@v1"
  ]
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

单位契约测试：[tests/test_analysis_unit_contract.py](../../../tests/test_analysis_unit_contract.py)。相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
