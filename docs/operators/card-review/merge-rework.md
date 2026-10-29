# MergeRework：接收初始与返工消息并检查异常轮次

当前实现：[operators/review/routing.py](../../../src/sage_vllm_daily/operators/review/routing.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：卡片审查与修订。SAGE类型：MapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L199)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `MergeRework` | 汇合新卡与返工卡 | `ReworkCards`、`ResearchAgentNode` | `ReviewAgentNode` |

## 职责与流程位置

ReworkCards和ResearchAgentNode的反馈先通过connect(future)合流，再进入本Map，之后到ReviewAgentNode。非终态且message.round > max_rounds+1时建立并结束异常轮次。合流由SAGE连接完成，本节点不分类卡片。

## 接口与初始化

```python
def __init__(self, guard):
    ...

def execute(self, message):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| guard | LoopGuardConfig；必填 | 绝对轮数兜底 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| message | CardMessage；来自首次审查流或反馈流 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| 正常消息 | 同一CardMessage对象，原样返回 |
| 异常超轮消息 | 转为escalated，附guard_bug日志和trace |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

绝对上限是逻辑错误兜底；正常守卫由ReviewAgentNode处理。缺少上下文/trace等契约错误可能传播。

## 状态与副作用

正常透传；异常时修改卡状态、日志和共享trace。无网络或写盘。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case MergeRework
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def merge_rework():
    config = guard()
    message = fresh_message()
    assert MergeRework(config).execute(message) is message
    message.round = config.max_rounds + 2
    result = MergeRework(config).execute(message)
    assert result.status == "escalated" and result.review_log[-1]["guard"] == "guard_bug"
    return {"ordinary_message": "same object", "excess_rounds": "escalated", "guard": "guard_bug"}
```

本次离线执行的输出摘要：

```json
{
  "ordinary_message": "same object",
  "excess_rounds": "escalated",
  "guard": "guard_bug"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_sage_feedback.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_sage_feedback.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
