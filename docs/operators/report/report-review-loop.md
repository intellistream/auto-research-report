# ReportReviewLoopOperator：审查整篇报告并修订

2026-11-24：论文直接写作在原有审查后额外请求独立关系核对，检查步骤、结果归属和比较双方；回执绑定完整稿件栏位与精确原文，旧检查点缺失时重新核对。引用缺口只补选引文，保留事实和原有引文再完整校验，最多一次。失败保留待审核原因，下一动作为 review_paper_relations 或 repair_evidence_plan，不生成成稿。此处属于 `orchestration/daily_report.py` 和 `daily_report/` 的独立组稿实现，不由本算子执行；本算子接口、示例和接线已核对无变化。详见[组稿说明](../../daily-report-assembly.md)、[回执契约](../../contracts/daily-report.md)和[后续核对](../../pr68-followup-20261124.md)。

当前实现：[operators/report/review.py](../../../src/sage_vllm_daily/operators/report/review.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：汇总与报告输出。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L113)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `ReportReviewLoopOperator` | 报告审查 | `RenderDraft` | `SaveRun` |

## 职责与流程位置

RenderDraft → 本节点内部run_report_review_loop → SaveRun。重新从卡片构造reference，规则核对跨条目数字、来源、栏目、状态和限制。报告级循环在一个算子内部，不经过卡片反馈边。默认不调用模型，CLI未接报告LLM参数。报告使用独立report:<day>预算，不继续消耗某一卡预算。

## 接口与初始化

```python
def __init__(
    self,
    guard: LoopGuardConfig,
    reviewer: ReportReviewer | None = None,
    composer: ReportComposer | None = None,
    profile: ReportProfile | None = None,
):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| guard | LoopGuardConfig；必填 | 报告独立Budget复用限制值 |
| reviewer | ReportReviewer \| None=None | 默认规则审查；可通过Python接口注入 |
| composer | ReportComposer \| None=None | 默认ExtractiveComposer |
| profile | reporting.ReportProfile \| None=None | 报告配置 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.report_structured | RenderDraft生成的StructuredReport |
| batch.cards / snapshot | 重建可信reference的输入 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.report_structured / report | 替换为审查后的结构报告与Markdown |
| batch.report_review | auto_passed或escalated |
| batch.report_review_issues / report_review_reason / report_review_log | 问题JSON列表、升级原因和逐轮日志 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

无进展、振荡、轮数和预算限制可升级；失败候选留日志，对外回退安全reference。内部捕获BudgetExceeded、HarnessError、ValueError和TypeError，其他异常及前置错误可传播。

## 状态与副作用

修改报告和报告审查字段；注入真实reviewer可能调用模型。auto_passed仍需人工审核；不保存文件。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case ReportReviewLoopOperator
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def report_review_loop():
    class BrokenReviewer:
        def review(self, *args, **kwargs):
            raise ValueError("Synthetic report review failure")

    batch = RenderDraft(DAY, synthetic=True).execute(empty_report_batch())
    result = ReportReviewLoopOperator(guard()).execute(batch)
    assert result["report_review"] == "auto_passed" and result["report_review_issues"] == []
    broken_batch = RenderDraft(DAY, True).execute(empty_report_batch())
    failed = ReportReviewLoopOperator(guard(), reviewer=BrokenReviewer()).execute(broken_batch)
    assert failed["report_review"] == "escalated"
    return {
        "report_review": result["report_review"],
        "issues": [],
        "rounds": len(result["report_review_log"]),
        "review_exception": failed["report_review"],
    }
```

本次离线执行的输出摘要：

```json
{
  "report_review": "auto_passed",
  "issues": [],
  "rounds": 1,
  "review_exception": "escalated"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_report_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_report_loop.py), [tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

新 [assemble-report](../../daily-report-assembly.md) 是模型生成加程序验证的独立运行链，不调用本算子。独立入口现对导语和归纳做事实核对，待核查字段另与原始证据核对，详见组稿契约；本页描述的旧主链行为保持。


## 2026-11-06 分类与展示交接核对

当前日报使用 inference-v2 一级分类、输入0.2与报告0.4。输出返回/状态更新与结束后回收/缓存保留由上游按主要职责单选，证据不足保留待确认；开发阶段仅接受新版分类、输入和报告，不保留旧分类读取或升级路径。原 Card 正文、证据与审查结果保持原交接语义。最终展示标题在独立投影中统一补齐，标题专用生成不重写正文；失败保留原题并显式记录。SaveRun 后的正常组稿与独立入口共用唯一图位置规则，待审核工程条目同样填入唯一位置，论文不填执行图。详见[当前日报契约](../../contracts/daily-report.md)及[本轮维护清单](../../daily-display-v2-maintenance.md)。
