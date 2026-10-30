# RequireComplete：在继续处理前检查采集完整性

分类：采集与归档。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/pipeline.py#L53)。本文说明当前实现；示例使用合成输入和离线代理。

## 执行位置

当前 `run_collection()` 不调用本类。它是检查点持久化后可单独使用的完整性门控，详见[旧 Collect 入口说明](../../compatibility/collect.md#当前入口)。

## 职责与流程位置

类已经存在；当前run_collection只连接SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt，没有调用本节点。可在检查点持久化后作为继续研究的门控。run_pipeline对Snapshot.collection_complete的入口检查是另一段代码。

## 接口与初始化

```python
def execute(self, checkpoint):
    ...
```

无自定义构造参数，使用SAGE基类初始化。

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| checkpoint | CollectionCheckpoint；检查collection.status |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| status=complete | 原checkpoint对象 |
| status非complete | ValueError，无正常输出 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

partial/failed均抛ValueError("Collection is incomplete; checkpoint saved, research blocked")。不删除已经保存的审计包。

## 状态与副作用

只检查对象字段，无网络或写盘。示例手工切换complete仅演示门控，不证明发生了成功真实采集。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case RequireComplete
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def require_complete():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        node = RequireComplete()
        error = expect_error(ValueError, lambda: node.execute(checkpoint))
        complete = checkpoint.model_copy(
            update={"collection": checkpoint.collection.model_copy(update={"status": "complete"})}
        )
        assert node.execute(complete) is complete
        assert (root / "saved/manifest.json").is_file()
        return {
            "failed_bundle": error,
            "synthetic_complete_gate": "same object",
            "saved_manifest_preserved": True,
        }
```

本次离线执行的输出摘要：

```json
{
  "failed_bundle": "ValueError",
  "synthetic_complete_gate": "same object",
  "saved_manifest_preserved": true
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_retrieval_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_retrieval_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
