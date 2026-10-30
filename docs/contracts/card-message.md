# 单卡消息、反馈与收齐

CardBatch、CardMessage和EmptyBatch是dataclass，不是Pydantic JSON协议。CardBatch.batch指向同一个运行批次，CardMessage.budget和trace是共享进程资源。当前图并行度为1，不支持凭这些对象直接做分布式传输或重启恢复。

当前实现已移至 [runtime/card.py](../../src/sage_vllm_daily/runtime/card.py)，review/graph.py 保留兼容导出；下方带提交号的字段引用是此前基线，字段解释继续适用。跨子流程的业务JSON使用[阶段契约](stages.md)，不直接序列化CardMessage。图中的Budget采用活动计时，跨节点保留计数，暂停期间不消耗单卡时间。

| 对象/字段 | 作用 |
| --- | --- |
| CardBatch.run_id / expected_ids | 批次身份与预期全部卡ID及顺序 |
| CardBatch.batch | 原批次引用，最终由CollectCards恢复 |
| CardMessage.card / budget / context | 当前卡、累计预算、同批上下文 |
| CardMessage.round | 下一次审查将使用的轮次，初始1 |
| fingerprint_history / unchanged / seen_content | 相同问题和内容振荡检测 |
| empty_searches | 按问题fingerprint记录无新证据次数 |
| verdict / record / review_log | 当前结果、未结束轮次及已完成轮次 |
| status | in_loop / passed / escalated |
| review_disabled | 允许绕过审查进入汇总，不等于自动放行 |
| EmptyBatch.context | 预期ID为空时也能完成一次汇总 |

开始审查时card.round与budget.round同步message.round。修订结束后先结束本轮，再让message.round加1；此时card.round仍为刚完成轮次。终态是EmptyBatch、review_disabled或status为passed/escalated。卡的final_status为pending/passed/escalated，不能直接拿它替代message的in_loop状态。

ReworkCards和TerminalCards是互补过滤器。两个实例的位置见[算子总表](../operators/README.md)。CollectCards要求同run复用同一context，按expected_ids收齐恢复顺序；没收齐返回None，重复/未知ID失败。资源由run_pipeline的finally显式关闭。

### CardBatch

定义：[CardBatch()](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L49)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
run_id: str
batch: dict
expected_ids: tuple[str, ...]
```

### EmptyBatch

定义：[EmptyBatch()](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L56)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
context: CardBatch
```

### CardMessage

定义：[CardMessage()](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/review/graph.py#L61)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
run_id: str
card: Card
budget: Budget
context: CardBatch
round: int = 1
fingerprint_history: list[frozenset[str]] = field(default_factory=list)
unchanged: int = 0
seen_content: set[str] = field(default_factory=set)
empty_searches: dict[str, int] = field(default_factory=dict)
verdict: ReviewVerdict | None = None
status: Literal["in_loop", "passed", "escalated"] = "in_loop"
record: dict | None = None
review_log: list[dict] = field(default_factory=list)
review_disabled: bool = False
```
