# ReviewAgentNode：逐轮审查卡片并决定下一步

2026-11-23 栏目确认：明确的论文来源直接归入论文栏目，并由程序生成绑定当前证据/分析摘要的栏目回执（`model=source-kind-rule`）；不调用栏目确认模型。论文相关性、机制与效果的事实审查仍照常执行。PR 栏目继续使用原模型复核。

当前实现：[operators/review/review.py](../../../src/sage_vllm_daily/operators/review/review.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：卡片审查与修订。SAGE类型：_AgentNode（继承MapFunction）。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-12-04；历史源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L308)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

每个审查组新增只读 read_only_limitations（unit_id、text），仅包含当前 units 之外的限制，提供完整文字而非仅 160 字摘要，避免同一单元同时出现在待审与只读区域；限制仍为待核对声明，不作独立证据。units 审查范围及输出协议不变。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。真实模型开发集实验见[实测记录](../../agent-loop-experiment-20261102.md)；不能据此宣称质量已提高。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `ReviewAgentNode` | 规则 + 模型审查 | `MergeRework` | `TerminalCards`、`ReworkCards_1` |

## 职责与流程位置

MergeRework → ReviewAgentNode → TerminalCards或ReworkCards_1。开始轮次时同步card和budget轮数。CompositeReviewer合并规则与可选LLM；调用前后检查预算。pass/escalate或守卫命中时结束本轮；否则把verdict交给补查和修订。无blocker/major是放行必要条件，引用与ClaimCheck还须满足gate。不相关卡同样审查；确认不相关后可auto_passed但不进正文。提示词：review/prompts/review_system.md。

## 接口与初始化

构造函数和 execute 继承 [_AgentNode](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L235)；以下同时列出继承接口与本类step。

```python
def __init__(self, guard, demo=False, config=None, as_of=None, resources=None, agent=None):
    ...

def execute(self, message):
    ...

def step(self, message):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| guard | LoopGuardConfig；必填 | 共享循环限制 |
| demo | bool=False | 离线演示代理 |
| config | ModelConfig \| None=None | 真实模型配置 |
| as_of | datetime \| None=None | 补查证据截止时间 |
| resources | CardGraphResources \| None=None | 资源关闭登记 |
| agent | 可注入代理；默认None | 调用方/测试提供满足接口的离线代理 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| message | in_loop CardMessage；终态消息直接透传 |
| message.card / budget / context.batch.trace | 卡片、累计预算和共享追踪 |
| context.batch.evidence / evidence_gaps / omitted | 首轮证据、缺口（零可用首轮证据）与被舍弃材料；本节点据此决定能否自动放行 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| message.verdict / record | 当前审查结果及本轮记录 |
| message.status | 返工保持in_loop；放行passed；升级escalated |
| 历史与守卫 | 更新fingerprint_history、unchanged、seen_content；终态写review_log |
| record.evidence_completeness | 本轮 `{gap, truncated, omitted, backfilled}`；缺口阻止放行时 `guard=evidence` |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

预算、连续相同问题、振荡、轮数或证据耗尽可升级。当前卡（旧入口为事件卡，采集包入口为PR卡）有缺口、且卡上没有**属于同一 PR** 的补查证据（`retrieved_round>0` 且 locator 指向该仓库与编号）时，`pass` 改判 `escalate`（`guard=evidence`，原因 `evidence:<reason>`）；满足条件才解除，仍记录在 `evidence_completeness`。别处的、其他 PR 的或无法归属的材料都不解除缺口。截断、版本隔离及被舍弃材料只记录，不阻止放行。共享_AgentNode捕获代理初始化/执行异常，必要时回退无效卡并记录脱敏node_error，尽量转为终态；不保存异常正文。

规则层另拒绝“性能结论只引用diff”的卡：代码变化可以支撑机制解释，但不能单独证明收益；这种情况生成performance/overclaim major并进入修订。正文、评论或测试材料仍需接受既有数字、方向、条件与证据范围检查。

2026-12-04 表格数值绑定核对：[规则实现](../../../src/sage_vllm_daily/review/rules.py) 按归档 HTML 明示的 rowspan/colspan 对齐表头与非数值共享标签，不将跨列数值复制为多个读数。明确写为 mean ± SD / mean ± sample SD 的表格，只有 mean 可继承自身列的单位，SD 不能当 mean。caption 明示的 `SR%` 只用于实际 SR 列或 caption 点名的结果分组，已有列单位优先，不向 latency/count 等邻列借用百分号。绝对成功率不是相对提升；错单位、错列、缺源数字仍拒绝。这里只修复原文的机械绑定，不改变 CompositeReviewer 的规则优先级、数字门、Schema 或独立事实审核，模型 supported 也不能覆盖 numeric blocker。

字面数字绑定也区分数量、模型标识和指标：英文数量词只支撑同一对象的数量，完整模型名中的数字不当作性能读数，速率区间的两个端点沿同一明确单位核对。`at/在` 引出的请求速率是工作负载条件，不因同句后面的 TPOT 标签而变成时延；移除比例与成功率分别匹配。单个读数的增减方向按其分句核对，负载减少不改变另一分句的绝对成功率。质量读数按其准确率、胜率或成功率上下文核对，未标指标的物理时间对不能决定准确率的方向；真实运行性能仍要求原有硬件条件。相关合成正反例见 `tests/test_literal_quantity_binding.py`、`tests/test_quality_metric_boundaries.py`、`tests/test_table_statistic_binding.py` 和 `tests/test_mixed_metric_numeric_binding.py`。这些检查不替代来源与相关性的原生语义审核。

## 状态与副作用

修改消息、卡片、审查记录与追踪；真实模式使用模型连接与同一卡预算。资源由CardGraphResources.close清理。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case ReviewAgentNode
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def review_agent_node():
    node = ReviewAgentNode(guard(), demo=True)
    try:
        message = node.execute(fresh_message())
        assert message.status == "passed" and message.card.review_status == "auto_passed"
        broken = ReviewAgentNode(guard())
        try:
            failed = broken.execute(fresh_message())
            assert failed.status == "escalated"
        finally:
            broken.close()
        return {
            "status": message.status,
            "review_status": message.card.review_status,
            "card_round": message.card.round,
            "relevant": message.card.analysis.relevant,
            "missing_live_config": failed.status,
        }
    finally:
        node.close()
```

本次离线执行的输出摘要：

```json
{
  "status": "passed",
  "review_status": "auto_passed",
  "card_round": 1,
  "relevant": false,
  "missing_live_config": "escalated"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

同一个 `ReviewAgentNode` CASE 还调用脚本内的完整合成 `table_literal_binding()`，包含带 rowspan 的 Decode/Latency 表、带 colspan 的 SR 结果组及全部数据行。2026-12-04 实际输出新增：

```json
{
  "table_literal_binding": {
    "supported_literals": 3,
    "rejected_wrong_statistic_unit_column_or_ratio": 5,
    "mixed_metric_supported": 2,
    "mixed_metric_rejected_wrong_endpoint_or_percentage_object": 2
  }
}
```

具体断言为：mean=150 tok/s、latency=8 ms、SR=90% 可从各自源列绑定；SD=6 当作吞吐、邻列的 8 当作 tok/s、150 当作 ms、latency 的 8 当作成功率及将 90% 写成相对增益均拒绝。调用真实 `_number_supported`，不是语义通过回执；原节点的模型/证据/循环门仍独立执行。

同一完整示例另核对四个混合指标场景：1–16 请求/秒条件和 TPOT 开销可共存，50% 移除、98.4%/92.0% 成功率及64×负载减少可共存；把区间端点改成17或把移除比例50%当成功率均拒绝。示例仅执行机械数值绑定，不生成原生审查回执。

## 验证依据与维护

相关既有测试：[tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_review_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_loop.py), [tests/test_relevance_review.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_relevance_review.py), [tests/test_llm_reviewer.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_llm_reviewer.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。


## 2026-11-06 一级分类协议核对

当前日报策略为 inference-v2 / stage-role-v5，输出返回与状态更新、结束后回收与缓存保留按主要改动职责单选。分类接口只接受 inference-v2，凭据按 stage-role-v5 核对；初判与核验均直接使用新类别，不保留旧分类读取、升级或历史字段。单卡共享预算、正文审查及节点状态不变；标题补全发生在独立展示投影，不改本节点的 Card 审查结果。公共字段和关键边界见[日报契约](../../contracts/daily-report.md)，离线示例及本轮验证见[维护清单](../../daily-display-v2-maintenance.md)。
