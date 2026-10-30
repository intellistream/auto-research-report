# SearchEvents：从已验证采集包生成首次分析输入

当前实现：[operators/search/events.py](../../../src/sage_vllm_daily/operators/search/events.py)；接线见 [orchestration/search.py](../../../src/sage_vllm_daily/orchestration/search.py) 与 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-10-30。本文说明当前实现；示例使用已提交的合成采集包，不发真实 HTTP 请求。

## 图中位置

默认链是 `SnapshotSource → SelectDailyEvents → AnalyzeEvents`，该链路保持不变。使用 `run --collection` 时，`SearchEvents` 取代前两个节点，直接产出 `PreparedInput` 批次；它尚未进入默认快照链，因此未画入[README 当前算子图](../../../README.md#当前算子图)。

| 接入方式 | 输入 | 下游 |
| --- | --- | --- |
| `run --collection <archive>` | 已验证的 1.1 `CollectionBundle` | `AnalyzeEvents` |
| `run --input <snapshot>`（默认） | 快照 JSON | `SnapshotSource → SelectDailyEvents` |

## 职责与流程位置

本节点只做三件事：按日筛事件、按共享资格判定选材料、组装 `PreparedInput`。它不发现候选、不做相关性筛选、不取网络数据——采集仍由 `collect` 与 `SourceRetrieval` 负责。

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
| max_chars_per_event | int，8000 | 单个事件的证据字符上限 |
| max_total_chars | int，60000 | 整批证据字符上限 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| 无 execute 参数 | 采集包在构造时提供 |
| 事件资格 | 属于报告日窗口；`occurred_at <= 窗口结束` |
| 材料资格 | 仅 `pr_body`/`issue_comment`/`review_comment`；内容非空；`created_at`/`updated_at` 不晚于窗口结束；`captured_at` 不早于截止时间 |
| 去重 | 同一事件内按 locator 去重（同一评论可能同时映射为 issue_comment 与 review_comment） |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| `snapshot` | 由 `snapshot_v1(collection)` 导出的兼容快照 |
| `events` | 当日事件，按发生时间排序 |
| `evidence` | `EvidenceAttachment` 列表：携带 event/record/material/response 身份与 `sha256` |
| `search` | 运行期计数（`events`/`evidence`/`events_without_evidence`），不属于版本化交接 |
| 后续调用 | `StopSignal("search-events-complete")` |

## 异常与限制

- 采集包不完整、或快照导出的 `collection_complete` 为假：直接失败，不生成草稿。
- 事件数超过 `max_events`、证据超字符预算：失败，不静默截断。
- 没有合格材料的事件仍保留，`evidence` 为空，由 `AnalyzeEvents` 走兼容路径；目前**不**结构化记录缺失原因（见[交接设计](../../issue8-evidence-handoff-design.md)第 5 节）。
- 只投影 GitHub 事件；arXiv 论文未进入首次分析。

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
    "failed_collection_guard": "ValueError"
  }
}
```

已提交的 1.1 示例没有事件，因此计数为 0；第二项演示不完整采集会被拒绝。带真实事件的路径见 `tests/test_search_events.py`。

## 验证依据与维护

测试：`tests/test_search_events.py`（选择、去重、空材料、预算、partial 拒绝、SAGE 图联调）与 `tests/test_issue8_evidence_handoff.py`（交接契约与 Review 边界）。

每次修改都必须在同一 PR 同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响项也须列明核对依据。维护流程见[文档规范](../maintenance.md)。
