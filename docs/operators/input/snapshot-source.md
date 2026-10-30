# SnapshotSource：发送已解析的快照批次

当前实现：[operators/search/input.py](../../../src/sage_vllm_daily/operators/search/input.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/pipeline.py#L38)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `SnapshotSource` | 读入快照 | 图外已解析的快照 | `SelectDailyEvents` |

## 职责与流程位置

run_pipeline 先调用 read_snapshot；本节点第一次 execute 返回批次，将 done 置为 True。SnapshotSource → SelectDailyEvents；快照中的事件尚未筛日。

## 接口与初始化

```python
def __init__(self, snapshot):
    ...

def execute(self):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| snapshot | Snapshot 对象；必填 | 由 run_pipeline 读文件和校验后传入 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| 无 execute 参数 | 不自行读取文件；快照在构造时提供 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| 首次调用 | dict：仅包含 snapshot，引用原 Snapshot 对象 |
| 后续调用 | StopSignal("snapshot-complete")，结束数据发送 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

本节点不做 Snapshot 类型校验；错误对象可能在下游访问属性时失败。再次调用返回停止信号，不再次发送。

## 状态与副作用

仅修改实例 done，无网络、模型或写盘。实例不能用来发送第二个快照。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case SnapshotSource
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def snapshot_source():
    snapshot = read_snapshot(EXAMPLES / "events.json")
    source = SnapshotSource(snapshot)
    batch = source.execute()
    assert batch["snapshot"] is snapshot
    assert isinstance(source.execute(), StopSignal)
    return {"events_in_snapshot": len(snapshot.events), "second_call": "StopSignal"}
```

本次离线执行的输出摘要：

```json
{
  "events_in_snapshot": 5,
  "second_call": "StopSignal"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
