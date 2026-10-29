# CollectionReceipt：校验检查点中的manifest哈希

分类：采集与归档。SAGE类型：SinkFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/pipeline.py#L45)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

本类位于 [README 当前算子图](../../../README.md#当前算子图)下方的采集图；图中使用短ID，标签保留实际类名。

| 图中ID | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `Receipt` | CollectionReceipt / 校验检查点 | `Checkpoint` | 采集流程结束 |

## 职责与流程位置

PersistCollectionCheckpoint → CollectionReceipt → collect结束。读取artifact_directory/manifest.json，比较SHA-256与checkpoint.manifest_sha256。

## 接口与初始化

```python
def execute(self, checkpoint):
    # This sink ends collect-only mode. A future daily graph continues from the same checkpoint.
    ...
```

无自定义构造参数，使用SAGE基类初始化。

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| checkpoint | CollectionCheckpoint；manifest路径必须实际存在 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| Python返回值 | 哈希匹配时None，结束collect流程 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

哈希改变抛RuntimeError；文件缺失/权限错误直接传播。只校验manifest本身，不等同于完整离线回放或内容审核。

## 状态与副作用

读取文件，不写入，不调用模型；不检查collection是否complete。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case CollectionReceipt
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def collection_receipt():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        node = CollectionReceipt()
        assert node.execute(checkpoint) is None
        with (root / "saved/manifest.json").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        error = expect_error(RuntimeError, lambda: node.execute(checkpoint))
        return {"unchanged_manifest": None, "changed_manifest": error}
```

本次离线执行的输出摘要：

```json
{
  "unchanged_manifest": null,
  "changed_manifest": "RuntimeError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_retrieval_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_retrieval_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
