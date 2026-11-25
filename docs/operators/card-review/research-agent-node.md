# ResearchAgentNode：根据反馈修订卡片并返回复审

论文在本轮补到新的正文或实验表、且仍有内容问题时，会使用全部实际材料重新生成完整分析，同步更新研究问题、优化方法、效果与边界；不继续保留已被新证据填补的“只有摘要”等旧限制。新分析仍需独立复审，不直接标记通过。只有旧证据或仅栏目问题时保留原定向处理，避免重复调用模型。回归见 `tests/test_paper_evidence_refresh.py`。

2026-11-24：论文 Design 的行首编号同时接受 `1. 内容`、`1.内容`、`1、内容`，首次分析与返工共用同一清理规则；小数和正文性能数字仍须有来源。

2026-11-24 数字术语边界：共用的数字识别不再把“二次/三次复杂度”当作执行次数；“二次测量”和无来源99%仍会拒绝，首次分析与返工均有回归。输入输出、审查反馈及最大轮次不变，见 `tests/test_paper_complexity_numbers.py`。

2026-11-23 审查修复：论文机制返工与首次分析共用行首 Design 步骤编号处理；只忽略行首编号，正文中的性能数字、条件数字仍必须来自引用证据。支持的编号改写和无来源数字拒绝例见 `tests/test_arxiv_analysis_chain.py`。

2026-11-02 联调修复：旧版 Analysis 没有独立 conditions 单元，condition_missing 问题定向到 performance_summary；补条件时不允许删除已有数值结果。ReviewIssue.reason 传入具体评审理由，claim 保持原句。表格首轮引文保留所在 Markdown 小节，避免表前单位与表后限制被空行拆开。

当前实现：[operators/review/research.py](../../../src/sage_vllm_daily/operators/review/research.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：卡片审查与修订。SAGE类型：_AgentNode（继承MapFunction）。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L387)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

局部修订只使用 research_revise.md，不再拼接首次分析 Prompt；明确保留已支持信息、条件与反例，无法安全修改时 cannot_fix。现有字段白名单和引用校验不变。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归不代表已验证真实模型质量提升。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `ResearchAgentNode` | 重写 / 重新分析 | `SearchAgentNode` | `MergeRework` |

## 职责与流程位置

SearchAgentNode → ResearchAgentNode → card_rework反馈 → MergeRework。调用ResearchAgent.revise，记录修订结果，再回到审查；修订本身不自动放行。v1事件身份不可改；循环回填历史、证据和状态。相关性误判可触发重新分析；生产v2完整重新分析仍保守返回cannot_fix。提示词为agents/prompts/research_revise.md，首次分析提示词与此不同。

v1 相关性重新分析复用 [AnalyzeEvents 的数字识别](../analysis/analyze-events.md#职责与流程位置)，沿用该卡累计预算。若新分析仍有无依据的数字，反馈环路保留原卡并处理此次修订失败。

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
| message.card / verdict / record | 当前卡、当前审查结果、未结束的轮次记录 |
| message.budget | 与首次分析及审查共享的累计预算 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| message.card | 修订卡；维持同类型同card_id，保留审计与证据 |
| message.review_log | 结束本轮并追加记录 |
| message.round | 正常修订后加1；card.round仍为刚完成轮次 |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

修订类型/身份/引用不符、代理错误或预算超限经共同外壳尽量升级；终态消息不再修订或加轮。

## 状态与副作用

真实模式调用模型、消耗共享预算；修改卡片、轮次、日志与trace。示例注入ScriptedResearcher，无网络。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case ResearchAgentNode
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def research_agent_node():
    class BrokenResearcher:
        def revise(self, *args):
            raise ValueError("Synthetic revision failure")

    message = rework_message()
    revised = message.card.limitations + ["Synthetic example revision"]
    node = ResearchAgentNode(guard(), agent=ScriptedResearcher([{"limitations": revised}]))
    try:
        result = node.execute(message)
        assert result.card.limitations == revised
        assert result.round == 2 and result.card.round == 1 and result.status == "in_loop"
        broken = ResearchAgentNode(guard(), agent=BrokenResearcher())
        try:
            failed = broken.execute(rework_message())
            assert failed.status == "escalated"
        finally:
            broken.close()
        return {
            "next_message_round": result.round,
            "completed_card_round": result.card.round,
            "status": result.status,
            "review_log_entries": len(result.review_log),
            "revision_exception": failed.status,
        }
    finally:
        node.close()
```

本次离线执行的输出摘要：

```json
{
  "next_message_round": 2,
  "completed_card_round": 1,
  "status": "in_loop",
  "review_log_entries": 1,
  "revision_exception": "escalated"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_research_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_research_agent.py), [tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_relevance_review.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_relevance_review.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

## 2026-11-02 有界修订

每次模型请求最多包含两个 issue；每组失败项最多一次补问，共享原始单元定位、写入/删除记录与累计 Budget，后一组不能覆盖前组已接受的冲突修改。传入模型的卡片上下文去除 event.body、旧引用和证据全文副本，原始 EvidenceItem 单独提供一次。

record_undisclosed 仅接受原始材料明确的未披露声明。完整正文里的正则未命中和历史搜索请求都不能证明未披露；模型不认识的品牌不能被写成“来源未说明 model”。小整数拼写、Unicode 负号与范围符号只作词面规范化，语义仍须复审。详见[真实联调](../../agent-loop-assisted-review-20261102.md)。


## 2026-11-06 一级分类协议核对

当前日报策略为 inference-v2 / stage-role-v5，输出返回与状态更新、结束后回收与缓存保留按主要改动职责单选。分类接口只接受 inference-v2，凭据按 stage-role-v5 核对；初判与核验均直接使用新类别，不保留旧分类读取、升级或历史字段。单卡共享预算、正文审查及节点状态不变；标题补全发生在独立展示投影，不改本节点的 Card 审查结果。公共字段和关键边界见[日报契约](../../contracts/daily-report.md)，离线示例及本轮验证见[维护清单](../../daily-display-v2-maintenance.md)。
