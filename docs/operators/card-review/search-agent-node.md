# SearchAgentNode：按审查问题补充证据

2026-11-24：补查提示中的 `Table 3` 或 `第3张表` 会作为 `table_numbers` 传入 arXiv 取表接口，先选表，再使用整轮字符预算。模型工具也接受正整数数组 `table_numbers`；省略时从所关联问题的提示解析。保留目标表的表题、表头和完整行；找不到目标表时记录 `search_unavailable`，表本身过长时记录 `search_context_limit`，不拿其他表替代。离线反例见 `tests/test_search_agent.py::test_requested_table_selected_before_context_budget`。

指定表号时，同一问题的章节读取也使用 `table_numbers`，优先返回该表所在章节的解释和条件，再交付其他方法与实验段落。这样保留原整轮长度上限，同时避免早到的无关段落挤掉目标表的正文。没有指定表号时继续使用原章节筛选；“第 2 次实验”等次数表述不当作表号。相关回归见 `test_target_table_context_survives_unrelated_earlier_method`。

当前实现：[operators/review/search.py](../../../src/sage_vllm_daily/operators/review/search.py)；顶层接线见 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。旧导入路径保留兼容导出，下方带提交号的源码链接为重构前基线。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：卡片审查与修订。SAGE类型：_AgentNode（继承MapFunction）。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-29；源码基线：[fb12e5d](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L359)。本文说明当前实现；示例使用合成输入和离线代理。

## 2026-11-02 Prompt 校准

补证 Prompt 明确单个可回答缺口、反向证据及版本范围；未找到不等于事实不存在。SearchOutcome 与工具次数预算保持兼容；新增 pr_body 与 pr_files.path_filter，并保存检索覆盖记录。 设计与待接线的编辑阶段见[Agent 文案质量方案](../../agent-loop-quality.md)。本次离线回归不代表已验证真实模型质量提升。

## 图中位置

以下位置与中文标签对应 [README 当前算子图](../../../README.md#当前算子图)。

| 图中实例 | 图中标签 | 上游 | 下游 |
| --- | --- | --- | --- |
| `SearchAgentNode` | 定向补查 | `ReworkCards_1` | `ResearchAgentNode` |

## 职责与流程位置

ReworkCards_1 → SearchAgentNode → ResearchAgentNode。没有搜索问题时不初始化SearchAgent，直接透传。每个问题需对应一个SearchOutcome；按locator去重，补查到旧材料不算新证据。evidence_gap连续无新证据达到限制时升级。真实SearchAgent使用lookup/github.py与lookup/arxiv.py，必要时由模型选择工具；提示词为agents/prompts/search_system.md。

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
| message.verdict.issues | 仅处理target=search的问题 |
| message.card / record / empty_searches | 卡片、已开始的轮次记录和无新证据计数 |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| message.card.evidence_items | 追加通过校验且locator未重复的证据 |
| message.record | 记录search_outcomes和added_evidence |
| message.status | 正常保持in_loop；证据耗尽或异常可escalated |

批次和对象的字段定义见[公共数据结构索引](../../contracts/README.md)。Python对象与JSON表达分别说明，外部完整模型字段以源码定义为准。

## 异常与限制

未知/重复outcome、证据身份冲突、代理异常或预算超限可经共同外壳升级。已升级消息进入Research时会直接透传，之后回到终态路由。

## 状态与副作用

真实模式有HTTP和可能的模型调用，累计每卡预算；示例注入FixtureSearcher，不联网。无业务文件保存。

## 输入输出示例

在仓库根目录、已安装开发依赖的环境执行：

```bash
python examples/operators/run_examples.py --case SearchAgentNode
```

下面函数来自[完整示例脚本](../../../examples/operators/run_examples.py)；导入、fixture构造和公共辅助函数都在该脚本中。输入沿用examples/events.json、annotations.json、review/correct.json或workflow/CollectionBundle.example.json，不需要密钥，不发真实HTTP请求。临时文件随示例结束清理。

```python
def search_agent_node():
    message = rework_message(search=True)
    item = EvidenceItem(
        item_id="example-supplement",
        source_type="pr_body",
        locator="fixture://supplement/body",
        text="Synthetic supporting text for this interface example.",
        retrieved_at=datetime(2026, 10, 25, tzinfo=timezone.utc),
        retrieved_round=0,
    )
    searcher = FixtureSearcher({"documentation": [item]})
    node = SearchAgentNode(guard(), agent=searcher)
    try:
        result = node.execute(message)
        assert result.status == "in_loop"
        assert result.card.evidence_items[-1].item_id == item.item_id
        assert result.record["search_outcomes"][0]["new_item_ids"] == [item.item_id]
        no_search = rework_message()
        assert node.execute(no_search) is no_search and searcher.calls == 1
        return {
            "status": result.status,
            "added_ids": [item.item_id],
            "round": result.round,
            "no_search_issue": "pass-through without another search",
        }
    finally:
        node.close()
```

本次离线执行的输出摘要：

```json
{
  "status": "in_loop",
  "added_ids": [
    "example-supplement"
  ],
  "round": 1,
  "no_search_issue": "pass-through without another search"
}
```

完整运行方式和边界见[示例说明](../../../examples/operators/README.md)。模型示例是固定fake输出，不代表真实服务质量。

## 验证依据与维护

相关既有测试：[tests/test_search_agent.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_search_agent.py), [tests/test_review_graph.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_graph.py), [tests/test_review_loop.py](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/tests/test_review_loop.py)。这些测试的精确场景可在对应文件检索；文档示例的调用和断言见上方函数。

每次修改都必须在同一PR完整核对并同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响的项目也须在PR列明具体文件与核对依据。记录实际核对日期；不因纯文字修改刷新源码版本。维护流程见[文档规范](../maintenance.md)。

## 2026-11-02 真实检索调整

先读取交接证据；正文有截断标记时先用 `pr_body` 补全，沿用归档摘要验证与原 item ID。后续模型调用只接收一次合并后的证据，不重复发送 event.body 或旧引用。非空 diff 不能直接判定缺口解决；模型可继续定向读评论或按 `pr_files.path_filter` 限制文件路径。

每轮新增材料默认最多 24000 字符，按完整 EvidenceItem 取舍，超出部分记为 `search_context_limit`，不截断表格行冒充完整数据。单次 pr_files 仍有每文件 6000 字符的原有限制，两种预算不同。上下文省略必须作为覆盖不足解释。

同一卡片运行缓存成功读取（包括空/受过滤结果）；失败继续作为异常。重复工具调用仍占工具次数预算，但缓存命中不重复 HTTP；同轮重复调用返回已读 ID，避免把全文再送一次。`search_coverage` 保留请求数、过滤、缺失 patch 与截断统计。found 仅表示实际新增/升级证据，不是支持关系，也不是缺口自动解决。

SearchAgentNode 采用 `PreparedInput.evidence_as_of` 与实例 as_of 中较早的值。无首轮证据导致的相关性问题先送 Search，再让 Research 重新分析，避免空材料循环重写。真实成绩和剩余问题见[联调记录](../../agent-loop-assisted-review-20261102.md)。

### 2026-11-02 可选正文版本观测

底层 `SearchAgent(..., github_body_observation=None)` 新增可选的 `PRBodyObservation`，由调用方提供已归档 GitHub GraphQL 响应及实际捕获时间。`PRBodyObservation.from_graphql(payload, captured_at=...)` 要求明确返回 `url/body/createdAt/lastEditedAt`；缺失编辑字段不能当作“从未编辑”。

调用 `pr_body` 时，显式提供的观测须匹配固定 PR；正文编辑时间不得晚于截止，捕获时间不得早于截止。`lastEditedAt=null` 才用创建时间。这样可使用“正文未改、PR 因其他活动更新”的历史正文，无需放宽 REST 路径的保守限制。覆盖日志记录 `route=observation`、观测摘要、正文编辑时间和捕获时间，HTTP 请求数为零，但仍计一次工具调用；缓存复用记 `cached`。

这是来源时间证明，不是内容正确性、历史 head 或实验提交证明。没有显式观测时仍走原 REST 路径；当前 `SearchAgentNode` 和 CLI **不会自行发 GraphQL 或自动提供观测**，实验通过注入底层 Agent 使用。公共卡片、`SearchOutcome`、节点构造和离线示例不变。验证见 `tests/test_body_observation.py` 与 `tests/test_search_agent.py`，真实接入边界见 [A7 自动来源实验](../../agent-loop-auto-research-20261102.md)。
