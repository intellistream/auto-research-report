# CollectCards：收齐同批终态卡并恢复分析单元顺序

当前实现：[operators/report/collect.py](../../../src/sage_vllm_daily/operators/report/collect.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：汇总与报告输出。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L409)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `CollectCards` | 收齐 · 恢复顺序 | `TerminalCards`、`TerminalCards_1` | `RenderDraft` |

启用 `--daily-report` 时，收齐的批次先交给 [WriteReportCards](write-report-cards.md)，再进入 RenderDraft。输入消息及收齐规则沿用本页接口。

## 职责与流程位置

TerminalCards、TerminalCards_1 → CollectCards → RenderDraft。按run_id维护pending与completed，收到所有预期ID后一次性输出批次；EmptyBatch在预期ID为空时立即输出。它不进行推理环节分类。

2026-12-04 恢复核对：同一 context 可收齐完整父档验证后的旧终态和本次新审查终态。仍按同一 expected_ids 收齐、恢复顺序并合并原逐轮记录；旧 escalated 不会变为 passed。该节点自身没有增加磁盘恢复入口，校验与原字节保存分别由 [ExplodeCards](../analysis/explode-cards.md) 和 [SaveRun](save-run.md) 承担。真实 SAGE 联合案例：`python examples/operators/run_examples.py --case InitialTerminalReuse`（2 张旧卡 + 1 张新卡；仅新卡调用 reviewer）。

## 接口与初始化

```python
def __init__(self):
    ...

def execute(self, message):
    ...
```

无自定义构造参数，使用SAGE基类初始化。

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| message | 终态CardMessage或EmptyBatch；同run必须复用同一context对象 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| 未收齐 | None；SAGE不继续发出业务批次 |
| 收齐或零卡 | context.batch，更新cards和review_log，按expected_ids顺序恢复 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

重复终态、已完成run、未知卡ID、非终态、不同context或错误空标记抛ValueError。没有持久化恢复、缺消息超时或自动补偿；不能由此承诺所有缺卡最终报同一种调度错误。

## 状态与副作用

有状态Map：收齐后删除pending并保留completed；无模型、网络或磁盘写入。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case CollectCards
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def collect_cards():
    messages = ExplodeCards("collect-example", guard(), no_review=True).execute(analyzed_batch())
    node = CollectCards()
    assert node.execute(messages[0]) is None and node.execute(messages[1]) is None
    batch = node.execute(messages[2])
    assert len(batch["cards"]) == 3
    error = expect_error(ValueError, lambda: node.execute(messages[2]))
    return {"before_complete": None, "cards_after_complete": 3, "duplicate_terminal": error}
```

本次离线执行的输出摘要：

```json
{
  "before_complete": null,
  "cards_after_complete": 3,
  "duplicate_terminal": "ValueError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
