# ExplodeCards：将卡片批次拆成单卡消息

当前实现：[operators/analysis/explode.py](../../../src/sage_vllm_daily/operators/analysis/explode.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

包含snapshot的生产批次在拆卡前先校验AnalyzedBatch；有subjects时按PR分析单元、否则按事件校验卡片身份、数量和顺序，不一致时立即拒绝。既有无snapshot的单卡/v2算子示例继续使用运行时兼容接口。

2026-12-04 恢复合同核对：可接收内部已验证的 `terminal_reuse`，从同一 INITIAL 所属运行保留原终态，细节见[首次分析恢复契约](../../contracts/stages.md#已封存终态与首次分析检查点的联合恢复)。它不是公共业务 JSON 字段，也不改变图的节点或连接。

分类：事件分析与卡片生成。SAGE类型：FlatMapFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L138)。本文说明当前实现；示例使用合成输入和离线代理。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `ExplodeCards` | 拆成单卡 | `AnalyzeEvents` | `ReworkCards`、`TerminalCards_1` |

## 职责与流程位置

AnalyzeEvents → ExplodeCards → ReworkCards 或 TerminalCards_1。建立expected_ids并取得/创建每卡Budget。新审查要求全新pending卡，对v1卡补正文EvidenceItem，按locator去重。初始message.round=1，card.round仍为0，直到开始审查时同步。不相关新卡同样进入审查。经过完整父档校验的旧终态保留原轮次、历史、用量及 passed/escalated 状态，经既有 TerminalCards_1 汇总，不进入新一轮审查。

## 接口与初始化

```python
def __init__(self, run_id, guard, demo=False, no_review=False, terminal_reuse=None):
    ...

def execute(self, batch):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| run_id | str；必填 | 本次运行身份 |
| guard | LoopGuardConfig；必填 | 循环限制 |
| demo | bool=False | 为合成演示配置离线场景 |
| no_review | bool=False | 消息标记为直接汇总 |
| terminal_reuse | TerminalReuse \| None；None | `load_terminal_reuse` 验证生成的内部对象；禁止与 demo/no_review 同用，不接受自行拼出的终态批次 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| batch.cards | list[Card]；卡ID必须唯一 |
| batch.trace / budgets | 可缺省；使用已有追踪和每卡预算 |
| batch.body_semantics | `single_material`（默认）或 `flattened_summary`；后者不再用拼接正文补证据 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| 非空批次 | list[CardMessage]，每卡深复制；共享一个CardBatch上下文 |
| 空批次 | [EmptyBatch(context)]，仍产生一条用于收齐的消息 |
| batch.review_log | 初始化为空列表 |
| 已验证复用卡 | CardMessage 保留原终态、轮次、逐轮记录和累计预算；上下文记录内部 `_terminal_reuse` / `_terminal_reused_ids`，交给 SaveRun 保留原字节 |
| 卡内证据 | 按 locator 归并：仅当补查内容能证明与归档版本一致（sha256 相同）时才补齐前缀，否则视为冲突并保留已交付项 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

只有 `single_material` 且卡片无证据时才补 `#body`；`flattened_summary` 下零证据卡片保持零证据。重复card_id在逐卡保护之外抛ValueError。启用审查时的卡状态/预算身份异常尽量转升级消息；no_review提前透传，不执行该组新鲜卡检查。

复用要求本轮分析回执为 `reused`、INITIAL 卡与输入/策略摘要精确匹配且本轮分析用量为零；父档在加载后改变也抛 ValueError。复用 escalated 仍是 escalated，不会变成通过；其余新卡仍执行原新鲜卡检查。

## 状态与副作用

创建共享进程内上下文、深复制卡，收紧已有预算；不写盘或联网。上下文不能直接JSON持久化恢复。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case ExplodeCards
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def explode_cards():
    messages = ExplodeCards("example", guard()).execute(analyzed_batch())
    assert len(messages) == 3 and all(m.status == "in_loop" for m in messages)
    empty = ExplodeCards("empty", guard()).execute({"cards": []})
    assert len(empty) == 1 and isinstance(empty[0], EmptyBatch)
    card = analyzed_batch()["cards"][0]
    error = expect_error(
        ValueError, lambda: ExplodeCards("duplicate", guard()).execute({"cards": [card, card]})
    )
    return {"messages": 3, "zero_cards": "EmptyBatch", "duplicate_id": error}
```

本次离线执行的输出摘要：

```json
{
  "messages": 3,
  "zero_cards": "EmptyBatch",
  "duplicate_id": "ValueError"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

联合恢复的完整合成输入及真实 SAGE 旁路示例已登记为 `InitialTerminalReuse`：

```bash
python examples/operators/run_examples.py --case InitialTerminalReuse
```

2026-12-04 实际离线结果：保留 2 张原终态卡及行字节，仅 `synthetic-doc-3` 进入首次分析和审查；原失败的 3 tokens 保留，累计 12 tokens。错误来源摘要和加载后篡改父档均抛 ValueError。案例调用真实规则、守卫、路由、CollectCards 与 SaveRun，只替换外部模型，不构造通过 verdict；这些合成结果不表示生产审核通过。

## 验证依据与维护

相关既有测试：[tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_relevance_review.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_relevance_review.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。
