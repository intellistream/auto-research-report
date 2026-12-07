# RenderDraft：组织并渲染报告草稿

当前实现：[operators/report/render.py](../../../src/sage_vllm_daily/operators/report/render.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：汇总与报告输出。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-11-02；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L93)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `RenderDraft` | 组稿 | `CollectCards` | `ReportReviewLoopOperator` |

启用 `--daily-report` 时，上游为 [WriteReportCards](write-report-cards.md)，根报告继续按审查状态组织。最终十一章日报在 SaveRun 后另行组装。2026-12-07 对照 PR #118：该独立阶段按 [Reader 回执与发布决定](../../contracts/daily-report.md#reader-回执与独立发布决定)守住实际入稿；显式启用 `isolate_reader_failures` 时只展示 ready 项并保留缺项。独立单次复审见 [validate-reader-once](../../daily-report-assembly.md#单次-pr-reader-复审)。这些不改变本算子的接口、草稿投影、接线或负责人。

## 职责与流程位置

CollectCards → RenderDraft → ReportReviewLoopOperator。compose_report按来源和状态组织五栏，render_structured_report只渲染。放行且相关的卡进入正文；升级或未获放行的相关卡列待核实；确认不相关的卡不进正文。PR subject卡无论通过或待核实，均确定性投影“当日事件”、分析base/head、版本选择、归档patch覆盖及本卡实际交付状态，避免把归档范围误写成模型已见范围，也避免把整份代码变化归因到单一事件。重点排序依据profile，不添加新证据。

2026-11-03新增：带`report_content`的Card将完整正文投影到`ReportEntry.body`，报告直接渲染该正文；旧卡仍从analysis投影。完整字段、读写示例与Schema见[Agent→报告接口](../../contracts/agent-report-handoff.md)。

## 接口与初始化

```python
def __init__(self, day: date, synthetic: bool, profile: ReportProfile | None = None):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| day | date；必填 | 报告日 |
| synthetic | bool；必填 | 合成样例标记 |
| profile | reporting.ReportProfile \| None=None | 默认五栏及排序策略 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.cards | 已收齐的Card列表；v1卡的event可为RawEvent或PullRequestSubject |
| batch.snapshot | 读取collection_complete和collection_notes |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.report_structured | StructuredReport，确定性卡片投影；PR卡facts含当日事件、分析版本、版本选择、Patch覆盖和Patch交付 |
| batch.report | Markdown字符串；其余字段透传 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

先校验ReviewedBatch，重复卡ID、身份不匹配或未终结且未关闭审查的卡片会在组稿前抛ValidationError（ValueError子类）。栏目配置缺失/重复等错误抛ValueError。零卡正常生成含范围说明的空报告；关闭卡片审查不等于卡片已获放行。输出经RenderedBatch校验。

## 状态与副作用

修改batch，默认确定性计算，无网络/模型/磁盘调用。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case RenderDraft
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def render_draft():
    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    report = batch["report_structured"]
    assert len(report.sections) == 5 and report.total_cards == 0 and report.synthetic is True
    duplicate = empty_report_batch()
    duplicate["cards"] = [analyzed_batch()["cards"][0]] * 2
    error = expect_error(ValueError, lambda: RenderDraft(DAY, True).execute(duplicate))
    return {
        "total_cards": report.total_cards,
        "sections": [s.key for s in report.sections],
        "markdown_type": type(batch["report"]).__name__,
        "duplicate_card": error,
    }
```

本次离线执行的输出摘要：

```json
{
  "total_cards": 0,
  "sections": [
    "highlights",
    "ascend",
    "upstream",
    "publications",
    "pending"
  ],
  "markdown_type": "str",
    "duplicate_card": "ValidationError",
    "pr_report_events": 2,
    "pr_report_version": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb..aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_report_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_report_loop.py), [tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py), [tests/test_relevance_review.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_relevance_review.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

## 新十一章格式的边界

本页 RenderDraft 保持旧 Card 与 StructuredReport 接口。新十一章格式使用独立 [assemble-report](../../daily-report-assembly.md) 入口，直接接收含暂定 report_content 的已交付Card，不从本算子的旧事实投影重新分类或生成三段。新入口不调用旧报告复核节点。


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；开发阶段仅接受新版分类、输入和报告，不保留旧分类读取或升级路径。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，待审核工程条目同样填入唯一位置，论文不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。
