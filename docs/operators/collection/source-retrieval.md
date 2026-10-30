# SourceRetrieval：按请求采集来源材料

分类：采集与归档。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/pipeline.py#L16)。本文说明当前实现；示例使用合成输入和离线代理。

## 执行位置

本类由 `run_collection()` 调用，入口与命令见 [Collect 兼容说明](../../compatibility/collect.md#当前入口)。

| 上游 | 下游 |
| --- | --- |
| `RetrievalRequest` | `PersistCollectionCheckpoint` |

## 职责与流程位置

run_collection请求 → SourceRetrieval → PersistCollectionCheckpoint。done在调用collector前置True，本节点仅调用一次collector；HTTP重试属于采集器。默认适配器按请求依次采集 GitHub 和 arXiv，共享预算；GitHub 不按性能相关性先筛标题。日报仅可使用有损的 GitHub snapshot-v1.json 投影，论文不会进入该投影。

## 接口与初始化

```python
def __init__(self, request, staging: Path, collector=None, run_id=None):
    ...

def execute(self):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| request | RetrievalRequest；必填 | 时间窗、来源、采集预算与重试策略 |
| staging | Path；必填 | 原始响应等临时写入目录 |
| collector | callable 或 None；默认 None | None 时绑定双来源适配器；可注入离线采集器 |
| run_id | str \| None=None | 非空时覆盖包的运行ID |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| 无execute参数 | 请求在构造时提供 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| 首次调用 | CollectionBundle，业务状态可为complete/partial/failed |
| 后续调用 | StopSignal("retrieval-complete") |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

collector抛错直接传播，不由本Source自动重试；partial/failed包仍可正常输出供持久化。返回包不代表采集成功，必须读取status。

## 状态与副作用

真实模式有HTTP与staging/raw写入；受请求/页/记录/字节/拆分/耗时预算约束，不消耗模型token。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case SourceRetrieval
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def source_retrieval():
    def broken_collector(request, staging):
        raise ValueError("Synthetic collection failure")

    bundle = example_bundle()
    with TemporaryDirectory(prefix="operator-example-") as directory:
        node = SourceRetrieval(
            bundle.request,
            Path(directory),
            collector=lambda request, staging: bundle,
            run_id="example",
        )
        result = node.execute()
        assert result.run_id == "example" and isinstance(node.execute(), StopSignal)
        broken = SourceRetrieval(bundle.request, Path(directory), collector=broken_collector)
        error = expect_error(ValueError, broken.execute)
        assert isinstance(broken.execute(), StopSignal)
        return {
            "run_id": result.run_id,
            "status": result.status,
            "second_call": "StopSignal",
            "collector_exception": error,
            "after_exception": "StopSignal, no source-level retry",
        }
```

本次离线执行的输出摘要：

```json
{
  "run_id": "example",
  "status": "failed",
  "second_call": "StopSignal",
  "collector_exception": "ValueError",
  "after_exception": "StopSignal, no source-level retry"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_retrieval_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_retrieval_pipeline.py), [tests/test_github_retrieval.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_github_retrieval.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
