# SearchEvents：从已验证采集包生成首次分析输入

当前实现：[operators/search/events.py](../../../src/sage_vllm_daily/operators/search/events.py)；接线见 [orchestration/search.py](../../../src/sage_vllm_daily/orchestration/search.py) 与 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近源码核对：2026-11-09（Issue #38/#48 组合树；此处不代表组合测试或真实 API 运行已通过）。示例使用已提交的合成采集包，不发真实 HTTP 请求。

## 图中位置

默认链是 `SnapshotSource → SelectDailyEvents → AnalyzeEvents`，该链路保持不变。使用 `run --collection` 时，`SearchEvents` 取代前两个节点，直接产出 `PreparedInput` 批次；它尚未进入默认快照链，因此未画入[README 当前算子图](../../../README.md#当前算子图)。

| 接入方式 | 输入 | 下游 |
| --- | --- | --- |
| `run --collect` | 现场采集得到的 `CollectionBundle`（先跑 `collect` 链） | `AnalyzeEvents` |
| `run --collection <archive>` | 已验证的 1.1 `CollectionBundle` | `AnalyzeEvents` |
| `run --input <snapshot>`（默认） | 快照 JSON | `SnapshotSource → SelectDailyEvents` |

## 职责与流程位置

`SearchEvents.execute()` 对已验证的采集包按日筛事件，并以 `repository + pr_number` 聚合为 PR subject、选择代码版本、筛选证据、组装 `PreparedInput`；本节点执行时不调用 GitHub API。另一方面，`run --collect --search-scope daily-performance` 会先调用 `SearchEvents.prepare_collection()`，在采集前通过 GitHub Search 发现合并 PR、执行语义初筛及按需复核，生成 `selected-v1` 回执和采集计划，然后才调用原有 `SourceRetrieval`。这两个阶段不能混为一谈。

## 接口与初始化

```python
def __init__(self, collection, day, max_events=20, *,
             max_chars_per_event=8000, max_total_chars=60000):
    ...

def execute(self):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| collection | `CollectionBundle`；必填 | 必须 `status=complete`，且已通过 `replay_collection` 校验 |
| day | `date`；必填 | 报告日，用于事件筛选与截止时间 |
| max_events | int，20 | 事件数量上限，超限直接失败 |
| max_chars_per_event | int，8000 | 兼容参数名；采集包入口实际是单个 PR subject 的证据字符上限 |
| max_total_chars | int，60000 | 整批证据字符上限 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| 无 execute 参数 | 采集包在构造时提供 |
| 事件资格 | 属于报告日窗口；`occurred_at <= 窗口结束` |
| 聚合与版本 | 同一 PR 的入选事件生成一个 `PullRequestSubject`；从可归因的归档 diff 中选择最新 head，不同版本不合并证据；没有 patch 时明确标记 `observed_record_without_patch` |
| 材料资格 | `pr_body`/`issue_comment`/`review_comment` 及选定版本的 `code_diff`；文本非空，时间不晚于截止点；其他版本 diff 进入 `omitted` |
| 预算顺序 | PR 正文、行内评审、版本匹配的 patch、普通讨论。相同来源位置去重后按顺序分配预算 |
| 缺口判定 | 与材料资格共用同一判定函数，因此不会选出随后被校验拒绝的材料 |
| diff 资格 | `code_diff` 只在归档内存在同 head 的 `commit` 且其时间不晚于截止时才算证据；内容包括文件路径、patch_status 与实际 hunk。API patch 可能截断，缺失时不猜测 |
| 去重 | 同一 PR subject 内按 locator 去重（同一评论可能同时映射为 issue_comment 与 review_comment） |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| `snapshot` | 由 `snapshot_v1(collection)` 导出的兼容快照 |
| `events` | 当日事件，按发生时间排序 |
| `subjects` | PR 分析单元；`activity_events` 完整保留当天事件，`version` 给出 base/head、选择原因及 patch 覆盖 |
| `evidence` | `EvidenceAttachment` 列表：`event_id` 在此入口承载 subject_id，并携带 record/material/response 身份与 `sha256`；`truncated` 标记预算前缀 |
| `evidence_gaps` | `EvidenceGap` 列表：**零可用首轮证据**的 PR subject 一条，说明原因与被排除材料 |
| `omitted` | 已有证据的 PR 里，因预算、截止时间、类型或版本隔离没有交付的材料；与 `evidence_gaps` 互斥 |
| `screening` | Collection request 中随 `selected-v1` 归档的保留项回执；每个 subject 恰好一条 relevant/uncertain，含输入与策略摘要。旧归档可以为空 |
| `body_semantics` | 固定为 `flattened_summary`：`event.body` 是多材料拼接摘要，不是原始 PR 正文 |
| `search` | 运行期计数（`events`/`pull_requests`/`evidence`/`events_without_evidence`/`gap_reasons`/`truncated_materials`），不属于版本化交接；历史键名 `events_without_evidence` 的值现在是缺证据 subject ID |
| 后续调用 | `StopSignal("search-events-complete")` |

## 采集前筛选与复核（Issue #38）

`prepare_collection()` 先从完整的 Search 发现结果构建每个 PR 的记录；对不完整的 Search 正文，`irrelevant + likely` 只表示初步阅读，不是排除。按需复核取回 PR Detail 与完整 Changed Files 后，只有 `judged + irrelevant` 且 Citation 可定位、文件范围可证明完整时才允许排除。`failed`、`uncertain`、缺失/截断和预算停止均保留候选，出现在归档回执/诊断中，不冒充正常分析结果。筛选回执只供 AnalyzeEvents 路由，不能代替分析原始证据。

复核 HTTP 使用共享 `BudgetLedger` 的阶段级请求作用域：**每个真实网络 Attempt（含文件分页和 Retry）在发出前检查阶段预算与截止时间**；缓存复用不占网络请求数。超限时当前候选保持可追踪的未排除状态，后续候选停止复核。仍须由组合树测试证明这些边界；此前“请求结束后再统计”不属于硬预算。

标准离线回归（不需要密钥）：

```bash
python -m pytest tests/test_bounded_review.py tests/test_analysis_reuse.py tests/test_cross_team_handoff.py
python examples/operators/run_examples.py --case SearchEvents
python examples/operators/run_examples.py --all
```

真实 GitHub + LongCat 验收使用**已实现的正式 CLI** `sage-daily run --collect --search-scope daily-performance --date YYYY-MM-DD --repository vllm-project/vllm --repository vllm-project/vllm-ascend --backend longcat`，通过进程环境临时提供 `LONGCAT_API_KEY` 和 `GITHUB_TOKEN`；该命令会继续首次分析，不是仅消耗筛选 Tokens 的廉价测试。真实运行不得进入默认 CI、不得提交凭据；固定窗口、输入、代码 SHA、成本和错误应在本地记录并审核。已有的 `scripts/evaluate_screening_abc.py` 是独立研究对照工具，不代表生产入口。

## 异常与限制

- 采集包不完整、或快照导出的 `collection_complete` 为假：直接失败，不生成草稿。
- 事件数超过 `max_events`：失败，不静默截断。
- 材料缺失或超字符预算**不再失败**：先按整份材料取舍，放不下的那一份保留前缀并置 `truncated`；连 200 字符前缀都放不下时整份丢弃。丢弃后该事件若仍有证据则记入 `omitted`，只有完全没有证据才生成 `evidence_gaps`（`char_budget`）。原先一处空 PR 正文拖垮整批的问题已修正。
- 缺口事件进入分析时不再把拼接正文当 `pr_body`：`body_semantics=flattened_summary` 使 `ResearchAgent.analyze` 收到 `body_fallback=False`，`ExplodeCards` 也不再补 `#body` 条目。
- 同一批次同一 PR 只生成一张卡；跨批次/跨日不在本节点合并。只投影 GitHub 事件；arXiv 论文未进入首次分析。

## 状态与副作用

仅修改实例 `done`；无网络、无模型、无写盘。

## 输入输出示例

```bash
python examples/operators/run_examples.py --case SearchEvents
```

```json
{
  "SearchEvents": {
    "events_in_1_1_example": 0,
    "evidence_in_1_1_example": 0,
    "events_with_evidence": 2,
    "pr_cards": 1,
    "evidence_items": 3,
    "evidence_kinds": ["diff", "issue_comment", "pr_body"],
    "omitted_non_evidence_materials": 1,
    "analyzed_head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "failed_collection_guard": "ValueError"
  }
}
```

已提交的 1.1 文件示例没有事件，因此前两项为 0；同一案例另造两条当日事件、一份真实 hunk，验证它们聚合为一张 PR 卡并绑定 head。最后一项演示不完整采集会被拒绝。多版本选择、patch 缺失及跨算子路径见 `tests/test_search_events.py`。

## 验证依据与维护

测试：`tests/test_search_events.py`（选择、去重、空材料、四类缺口、字符预算不中断、partial 拒绝、SAGE 图联调）与 `tests/test_issue8_evidence_handoff.py`（交接契约、缺口校验、缺口事件的正文压制与 Review 边界）。

每次修改都必须在同一 PR 同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响项也须列明核对依据。维护流程见[文档规范](../maintenance.md)。

## 2026-11-02 真实交接补充

`SearchEvents(..., as_of=None)` 默认保持全天结算。日内开发实验可传当日范围内、带时区的 `as_of`，同时筛去该时间之后的事件，并序列化为 `PreparedInput.evidence_as_of`。材料仍必须满足原有创建/更新时间及捕获时间判定，不能将提前捕获伪装为覆盖全天。

真实 GitHub/Qwen 联调及接收边界见[逐项评测与真实交接](../../agent-loop-assisted-review-20261102.md)。`run --collect` 的全天入口和默认算子图未改；日内实验由手工脚本显式调用，不能当作完整日报。

### 2026-11-02 A7 取材优先级

同一事件内通过资格校验的材料现在按正文、行内评审、一般讨论、文件摘要的顺序分配字符预算，再按时间排序。这样早期长讨论不再先挤掉后来的实现异议。历史归档中指向 `#issuecomment-` 的重复 `review_comment` 仍按一般讨论处理，不通过改类型抬高优先级。该顺序不判断评审结论真假，也不区分评论者是否机器人。

同一 PR 的多个事件仍各自占用批次预算，跨事件共享材料尚未实现。真实样本、剩余缺口和验证结果见 [A7 自动来源实验](../../agent-loop-auto-research-20261102.md)。公共 `PreparedInput`、`EvidenceAttachment` 和离线示例接口未变；回归场景为 `test_inline_review_survives_long_earlier_discussion`。
