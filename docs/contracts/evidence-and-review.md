# 证据卡与审查数据

当前日报demo/run首次分析产生schemas.EvidenceCard（v1）。schemas.EvidenceCardV2继承evidence.EvidenceCardV2并混入ReviewState；卡片循环也接受扩展v2卡，不能据此声称日报输入已整体切换为v2。

Contract使用extra="forbid"，未知字段不能静默吞掉。相关卡至少一个有效原文引用，EvidenceCard逐字校验引用是否出现在event.body或补充证据中。v2证据更完整约束见已有[evidence-contract-v2](../evidence-contract-v2.md)。

ReviewIssue的fingerprint由field、issue_type和规范化claim计算，用于无进展检测；ID改变不能隐藏同一问题。ReviewVerdict.decision是pass/revise/escalate。pass不能含blocker/major或unsupported声明，escalate需要原因。引用不可指向未知或未来证据。SearchOutcome.found与实际新增证据不是同一件事。

ReviewState.review_status=auto_passed是自动审查放行，最终报告仍needs_review等待人工审核。RevisionNote记录fixed/weakened/removed/cannot_fix，不赋予模型自行放行权限。

LoopGuardConfig限制轮数、token、工具调用和秒数；首次分析与卡片循环共享每卡Budget。报告预算独立创建。协议版本、内容轮次和源码提交分别记录。

### Analysis

定义：[Analysis(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L199)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
relevant: bool
relevance_reason: str = ""
category: Literal[
        "kv_cache", "scheduling", "quantization", "kernel", "communication", "memory", "other"
    ]
problem: str
mechanism: str
evidence_level: Literal["end_to_end", "microbenchmark", "correctness_only", "proposal", "none"]
performance_summary: str | None
limitations: list[str]
evidence_quotes: list[str]
```

### EvidenceCard

定义：[EvidenceCard(ReviewState)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L219)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
event: RawEvent
analysis: Analysis
analysis_source: Literal["fixture", "llm"]
model: str | None = None
```

### EvidenceCardV2

定义：[EvidenceCardV2(BaseEvidenceCardV2, ReviewState)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L242)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
review_status: ReviewStatus = "needs_review"
```

### ReviewState

定义：[ReviewState(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L139)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
evidence_items: list[EvidenceItem] = Field(default_factory=list)
round: int = Field(default=0, ge=0, strict=True)
review_history: list[ReviewVerdict] = Field(default_factory=list)
revision_notes: dict[NonEmptyText, RevisionNote] = Field(default_factory=dict)
final_status: Literal["pending", "passed", "escalated"] = "pending"
review_status: ReviewStatus = "needs_review"
```

### EvidenceItem

定义：[EvidenceItem(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L27)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
item_id: NonEmptyText
source_type: Literal[
        "pr_body",
        "review_comment",
        "issue_comment",
        "diff",
        "arxiv_abstract",
        "arxiv_section",
        "arxiv_table",
    ]
locator: NonEmptyText
text: NonEmptyText
retrieved_at: AwareDatetime
retrieved_round: int = Field(ge=0, strict=True)
truncated: bool = Field(default=False, strict=True)
```

`truncated` 表示 `text` 只是 `locator` 处材料的前缀。两个标识不能互换：归档项的 `item_id` 以 `{record}:{object}:sha256(全文)` 结尾，标识材料**版本**；在线补查的 `item_id` 是 `github:sha256([kind,locator,text])`，标识**这次观测**。二者永不相等，因此 `merge_same_locator` 不以 ID 相等为前提，而以版本证明为前提：只有补查文本的 sha256 等于归档 ID 末尾的摘要（与归档版本逐字节一致）时，才就地补齐文本并保留归档 `item_id`——补齐后 ID 与文本重新一致，历史引文（前缀片段）仍在全文内可核对。评论被编辑过则摘要不同，判为另一版本并拒绝，绝不覆盖已观测证据；没有归档摘要的观测项无法证明版本，同样不得覆盖。

### ReviewIssue

`reason: NonEmptyText | None = None` 保留评审对具体错误的解释，旧记录缺省为 null。`claim` 仍是原句；fingerprint 仍只依赖 field、issue_type、claim，不因理由改写而重置无进展检测。Research 读取 reason 定位问题，但必须以原始证据核验，不能把 reason 当作证据。

定义：[ReviewIssue(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L44)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
issue_id: NonEmptyText
card_id: NonEmptyText
field: ReviewField
claim: NonEmptyText
issue_type: IssueType
target: Literal["search", "research", "human"]
search_hint: NonEmptyText | None = None
severity: Literal["blocker", "major", "minor"]
source: Literal["rule", "llm"]
fingerprint: str = Field(default="", pattern=r"^[0-9a-f]{64}$")
```

### ClaimCheck

定义：[ClaimCheck(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L76)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
claim: NonEmptyText
field: ReviewField
verdict: Literal["supported", "partial", "unsupported"]
evidence_item_ids: list[NonEmptyText]
```

### ReviewVerdict

定义：[ReviewVerdict(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L89)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
card_id: NonEmptyText
round: int = Field(ge=0, strict=True)
decision: Literal["pass", "revise", "escalate"]
issues: list[ReviewIssue]
claim_checks: list[ClaimCheck]
escalate_reason: NonEmptyText | None = None
```

### SearchOutcome

定义：[SearchOutcome(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L112)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
issue_id: NonEmptyText
found: bool = Field(strict=True)
new_item_ids: list[NonEmptyText]
```

### RevisionNote

定义：[RevisionNote(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L134)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
status: Literal["fixed", "weakened", "removed", "cannot_fix"]
explanation: NonEmptyText
```

### LoopGuardConfig

定义：[LoopGuardConfig(Contract)](https://github.com/intellistream/auto-research-report/blob/fb12e5ddce272e6b3901e0952e857b44ce5071c7/src/sage_vllm_daily/schemas.py#L126)。以下保留源码字段、默认值和Field约束；继承字段参照基类。

```python
max_rounds: int = Field(default=8, gt=0, strict=True)
max_tokens_per_card: int = Field(gt=0, strict=True)
max_tool_calls_per_card: int = Field(gt=0, strict=True)
max_seconds_per_card: float = Field(gt=0, allow_inf_nan=False)
no_progress_rounds: int = Field(default=2, gt=0, strict=True)
```
