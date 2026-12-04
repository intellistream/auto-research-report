# TerminalCards：筛出可以进入汇总的消息

当前实现：[operators/review/routing.py](../../../src/sage_vllm_daily/operators/review/routing.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：卡片审查与修订。SAGE类型：FilterFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L86)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下实例与标签按 [README 当前算子图](../../../README.md#当前算子图)核对；过滤节点的 `_1` 是图中实例后缀，不是另一种算子类。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `TerminalCards` | 放行 / 升级 | `ReviewAgentNode` | `CollectCards` |
| `TerminalCards_1` | 审查关闭 / 空批次 | `ExplodeCards` | `CollectCards` |

## 职责与流程位置

TerminalCards为ReviewAgentNode → CollectCards，放行passed或升级escalated消息；TerminalCards_1为ExplodeCards → CollectCards，直接传递EmptyBatch、关闭审查的消息或已终结消息。2026-12-04 核对：也包括 ExplodeCards 从完整验证父档恢复的原 passed/escalated 消息；过滤谓词、节点和连线均未变。复用 escalated 保持原未决状态。它与ReworkCards的判定互补。_1是图中实例后缀，源码没有TerminalCards_1类。

## 接口与初始化

```python
def execute(self, message):
    ...
```

无自定义构造参数，使用SAGE基类初始化。

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| message | CardMessage 或 EmptyBatch |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| execute返回值 | bool：is_terminal(message)；SAGE保留True对应的原消息 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

本节点只选择，不决定业务放行；关闭审查的pending卡也可以被路由到汇总。错误类型可能产生属性错误。

## 状态与副作用

无业务状态或外部副作用。终态路由不代表人工审核通过。

联合恢复的真实 SAGE 路由验证见 `python examples/operators/run_examples.py --case InitialTerminalReuse`：2 张已验证旧终态不再调用 reviewer，缺失的合成卡仍经原审查节点；完整父档与原字节验证由[恢复契约](../../contracts/stages.md#已封存终态与首次分析检查点的联合恢复)负责，本过滤器不能单独证明来源或审核完成。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case TerminalCards
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def terminal_cards():
    node = TerminalCards()
    initial = node.execute(fresh_message())
    empty = ExplodeCards("empty", guard()).execute({"cards": []})[0]
    assert initial is False and node.execute(empty) is True
    return {"in_loop_kept": False, "empty_batch_kept": True}
```

本次离线执行的输出摘要：

```json
{
  "in_loop_kept": false,
  "empty_batch_kept": true
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_relevance_review.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_relevance_review.py), [tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_pipeline.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_pipeline.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
