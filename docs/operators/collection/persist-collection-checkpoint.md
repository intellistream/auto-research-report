# PersistCollectionCheckpoint：保存采集包并生成检查点

分类：采集与归档。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/retrieval/pipeline.py#L31)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

本类位于 [README 当前算子图](../../../README.md#当前算子图)下方的采集图；图中使用短ID，标签保留实际类名。

| 图中ID | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `Checkpoint` | PersistCollectionCheckpoint / 保存采集包 | `Retrieval` | `Receipt`；另保存采集文件 |

## 职责与流程位置

SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt。save_collection生成审计文件、snapshot-v1兼容投影、文件清单及哈希，再将staging改名为最终目录；读取manifest计算检查点哈希。

## 接口与初始化

```python
def __init__(self, staging: Path, destination: Path):
    ...

def execute(self, bundle):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| staging | Path；必填 | 临时采集目录 |
| destination | Path；必填 | 不存在的最终目录 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| bundle | CollectionBundle；包括业务partial或failed包 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| checkpoint | CollectionCheckpoint：collection、artifact_directory、manifest_sha256 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

目标已存在为FileExistsError；投影、写盘或改名错误传播，可能残留.pending。保存完成不等于collection.status=complete，本节点不调用RequireComplete。

## 状态与副作用

文件写入、哈希与rename；不调用模型或开始分析。snapshot-v1会丢失部分类型信息，完整材料保留于采集包。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case PersistCollectionCheckpoint
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def persist_collection_checkpoint():
    with TemporaryDirectory(prefix="operator-example-") as directory:
        root = Path(directory)
        checkpoint = PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
            example_bundle()
        )
        assert (root / "saved/manifest.json").is_file() and len(checkpoint.manifest_sha256) == 64
        assert not (root / "staging").exists()
        error = expect_error(
            FileExistsError,
            lambda: PersistCollectionCheckpoint(root / "staging", root / "saved").execute(
                example_bundle()
            ),
        )
        return {
            "collection_status": checkpoint.collection.status,
            "manifest_exists": True,
            "manifest_hash_length": len(checkpoint.manifest_sha256),
            "staging_exists": False,
            "existing_destination": error,
        }
```

本次离线执行的输出摘要：

```json
{
  "collection_status": "failed",
  "manifest_exists": true,
  "manifest_hash_length": 64,
  "staging_exists": false,
  "existing_destination": "FileExistsError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_retrieval_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_retrieval_pipeline.py), [tests/test_github_retrieval.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_github_retrieval.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
