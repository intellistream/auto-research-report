# SearchEvents：从已验证采集包生成首次分析输入

当前实现：[operators/search/events.py](../../../src/sage_vllm_daily/operators/search/events.py)；接线见 [orchestration/search.py](../../../src/sage_vllm_daily/orchestration/search.py) 与 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-11-02。本文说明当前实现；示例使用已提交的合成采集包，不发真实 HTTP 请求。

## 图中位置

默认链是 `SnapshotSource → SelectDailyEvents → AnalyzeEvents`，该链路保持不变。使用 `run --collection` 时，`SearchEvents` 取代前两个节点，直接产出 `PreparedInput` 批次；它尚未进入默认快照链，因此未画入[README 当前算子图](../../../README.md#当前算子图)。

| 接入方式 | 输入 | 下游 |
| --- | --- | --- |
| `run --collect` | 现场采集得到的 `CollectionBundle`（先跑 `collect` 链） | `AnalyzeEvents` |
| `run --collection <archive>` | 已验证的 1.1 `CollectionBundle` | `AnalyzeEvents` |
| `run --input <snapshot>`（默认） | 快照 JSON | `SnapshotSource → SelectDailyEvents` |

## 职责与流程位置

本节点按日筛事件，用事件决定哪些来源对象入选；随后把 GitHub 事件按 `repository + pr_number` 聚合为 PR subject，把论文按 arXiv ID+版本聚合为 paper subject，再按共享资格判定选材料并组装 `PreparedInput`。它不发现候选、不做相关性筛选、不取网络数据——采集仍由 `collect` 与 `SourceRetrieval` 负责。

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
| 论文版本 | 同一 arXiv ID+版本生成一个 `PaperSubject`；未固定版本不伪装成 `vN`，进入分析前明确失败 |
| 材料资格 | `pr_body`/`issue_comment`/`review_comment`/`paper_abstract` 及 PR 选定版本的 `code_diff`；文本非空，时间不晚于截止点；其他版本 diff 进入 `omitted` |
| 缺口判定 | 与材料资格共用同一判定函数，因此不会选出随后被校验拒绝的材料 |
| diff 资格 | `code_diff` 只在归档内存在同 head 的 `commit` 且其时间不晚于截止时才算证据；内容包括文件路径、patch_status 与实际 hunk。API patch 可能截断，缺失时不猜测 |
| 去重 | 同一 PR subject 内按 locator 去重（同一评论可能同时映射为 issue_comment 与 review_comment） |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| `snapshot` | typed projection：GitHub 事件沿用 `snapshot_v1`，arXiv 记录转为 `PaperEvent`（`retrieval/projection.py`）|
| `events` | 当日事件，按发生时间排序；含 `RawEvent` 与 `PaperEvent` |
| `subjects` | PR 或论文分析单元；PR 保留活动事件与 base/head/patch 覆盖，论文保留 ID、版本与论文事件 |
| `evidence` | `EvidenceAttachment` 列表：`event_id` 在此入口承载 subject_id，并携带 record/material/response 身份与 `sha256`；`truncated` 标记预算前缀 |
| `evidence_gaps` | `EvidenceGap` 列表：**零可用首轮证据**的 subject 一条，说明原因与被排除材料 |
| `omitted` | 已有证据的 subject 里，因预算、截止时间、类型或版本隔离没有交付的材料；与 `evidence_gaps` 互斥 |
| `body_semantics` | 固定为 `flattened_summary`：`event.body` 是多材料拼接摘要，不是原始 PR 正文 |
| `search` | 运行期计数（`events`/`pull_requests`/`papers`/`evidence`/`events_without_evidence`/`gap_reasons`/`truncated_materials`），不属于版本化交接；历史键名 `events_without_evidence` 的值现在是缺证据 subject ID |
| 后续调用 | `StopSignal("search-events-complete")` |

## 异常与限制

- 采集包不完整、或快照导出的 `collection_complete` 为假：直接失败，不生成草稿。
- 事件数超过 `max_events`：失败，不静默截断。
- 材料缺失或超字符预算**不再失败**：先按整份材料取舍，放不下的那一份保留前缀并置 `truncated`；连 200 字符前缀都放不下时整份丢弃。丢弃后该事件若仍有证据则记入 `omitted`，只有完全没有证据才生成 `evidence_gaps`（`char_budget`）。原先一处空 PR 正文拖垮整批的问题已修正。
- 缺口事件进入分析时不再把拼接正文当 `pr_body`：`body_semantics=flattened_summary` 使 `ResearchAgent.analyze` 收到 `body_fallback=False`，`ExplodeCards` 也不再补 `#body` 条目。
- arXiv 论文以 `PaperEvent` 进入本算子：版本取自归档 Atom 条目，摘要缺失/晚于截止会转为缺口而不是静默丢弃；`PaperEvent` 不携带 repository/pr_number。
- 同一批次同一 PR 只生成一张卡；同一论文版本只生成一张卡。跨批次/跨日不在本节点合并。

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
