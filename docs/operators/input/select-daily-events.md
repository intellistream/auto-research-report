# SelectDailyEvents：筛选目标日事件并检查数量

当前实现：[operators/search/input.py](../../../src/sage_vllm_daily/operators/search/input.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L51)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `SelectDailyEvents` | 筛选 · 去重 | `SnapshotSource` | `AnalyzeEvents` |

## 职责与流程位置

SnapshotSource → SelectDailyEvents → AnalyzeEvents。委托 collectors/snapshot.py::select_events，窗口为北京时间 [D 00:00,D+1 00:00)。相同 event_id 的相同内容去重，冲突失败；再检查数量。

## 接口与初始化

```python
def __init__(self, day: date, max_events: int):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| day | date；必填 | 北京时间报告日 |
| max_events | int；必填 | 去重后的事件上限；run_pipeline 默认20并检查正数 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.snapshot | Snapshot；使用 events 列表中的 occurred_at 与 event_id |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| batch.events | 新增/覆盖 list[RawEvent]，按 (occurred_at,event_id) 排序 |
| 返回值 | 原 batch 对象；保留其他字段 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

窗口内同ID内容冲突或数量超限抛 ValueError；不会静默截断。零事件正常返回空列表。先赋值 events 再检查上限，超限不会回滚对 dict 的修改；直接构造时不检查 max_events 正数。

## 状态与副作用

原地修改 batch；不修改 Snapshot 的原始事件列表，无网络和文件写入。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case SelectDailyEvents
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def select_daily_events():
    snapshot = read_snapshot(EXAMPLES / "events.json")
    batch = {"snapshot": snapshot}
    result = SelectDailyEvents(DAY, 20).execute(batch)
    ids = [event.event_id for event in result["events"]]
    assert result is batch and ids == [
        "synthetic-kernel-1",
        "synthetic-ascend-2",
        "synthetic-doc-3",
    ]
    error = expect_error(
        ValueError, lambda: SelectDailyEvents(DAY, 2).execute({"snapshot": snapshot})
    )
    return {"selected_ids": ids, "max_events_2": error}
```

本次离线执行的输出摘要：

```json
{
  "selected_ids": [
    "synthetic-kernel-1",
    "synthetic-ascend-2",
    "synthetic-doc-3"
  ],
  "max_events_2": "ValueError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_contracts.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_contracts.py), [tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
