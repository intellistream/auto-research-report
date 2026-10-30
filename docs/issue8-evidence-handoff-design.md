# Issue #8：首次分析材料交接设计（草案，待共同负责人确认）

状态：实现已落地在 `feat/issue8-evidence-handoff`，但**公共契约仍需两位共同负责人确认**；Review/Report 接收方目前不受影响（未改它们的模型）。

## 1. 问题

现网首次分析链是 `SnapshotSource → SelectDailyEvents → AnalyzeEvents → ExplodeCards → Review`。四处真实问题：

1. `snapshot_v1` 把一条记录的多份材料拼成 `<Source>/<Captured>/<Temporality>/正文` 的大字符串写入 `RawEvent.body`，多材料被压平成不可区分文本。
2. `ResearchAgent.analyze` 无条件把 `event.body` 再包成 `pr_body` 证据项；`ExplodeCards` 在卡片无证据时又补一条 `#body` 项，两条 locator 不同，**正文重复**。
3. 展平文本没有 material/response 身份，`item_id` 是 `event_id:body`，**证据身份丢失**，无法回指采集归档。
4. 同一 PR 的多个事件各自取同一份材料，**重复取材**且无从判断是否同一材料。

## 2. 契约（新增，向后兼容）

新增于 `contracts/stages.py`，不新建第二套重复模型：

```python
class EvidenceAttachment(Handoff):
    event_id: str
    record_id: str
    material_id: str
    response_id: str | None
    sha256: str          # sha256(item.text)
    item: EvidenceItem   # 复用现有证据模型，item_id == material_id

class PreparedInput(Handoff):
    snapshot: Snapshot
    events: list[RawEvent]
    evidence: list[EvidenceAttachment] = []   # 新增，默认空
```

约束（由 Pydantic 校验，序列化后仍成立）：

| 校验 | 规则 |
| --- | --- |
| 身份 | `item.item_id == material_id`，`item_id` 直接等于采集材料 ID |
| 完整性 | `sha256 == sha256(item.text)`；同一 `material_id` 出现多次时必须完全相同 |
| 轮次 | 首次证据只允许 `retrieved_round == 0` |
| 归属 | `event_id` 必须是被选事件之一 |
| 去重 | 同一事件内 `locator` 唯一；不同事件可复用同一材料（身份一致时） |

内部索引：`PreparedInput.evidence_index() -> dict[event_id, list[EvidenceItem]]`，只在算子内构造，不进入传输格式。

向后兼容：字段有默认值，旧的 batch/checkpoint/`PreparedInput` 调用不受影响；`AnalyzedBatch`、`AnalysisCheckpoint` 继承 `PreparedInput`，因此**失败检查点自动带上证据**。

## 3. 接线

- `AnalyzeEvents`：`agent.analyze(event, evidence_index.get(event.event_id, ()))`；证据在算子内建索引，不改变 batch 形状。
- `ResearchAgent.analyze`：**有显式证据时只用证据**，不再合成 `pr_body`；无证据时保留原兜底路径（旧 Snapshot demo 依赖它）。这同时消除正文重复与"把展平文本标成原始 PR 正文"。
- `ExplodeCards`：未改。它只在卡片没有证据时补 `#body`，有证据的卡片原样进入 Review。
- `_initial_evidence.evidence_attachments()`：从完整 `CollectionBundle` 的显式选择生成 attachments，带上 `record_id`/`response_id`/`sha256`。

## 4. 对下游的影响

- **Review**：不新增字段。卡片 `evidence_items` 仍是 `EvidenceItem`，`item_id` 现在等于 material ID，可回指归档；`ExplodeCards` 的按 locator 归并继续生效。
- **Report**：无字段变化。报告只消费卡片与分析结论。
- 因此本轮不需要 Review/Report 接收方改代码，但**交接字段的语义仍需他们确认**（尤其 `item_id` 从 `event_id:body` 变为 material ID）。

## 5. 尚未解决

1. **diff 版本绑定**：统一采集与严格回放仍未归档 `/files` patch；`lookup.github.pr_files` 不绑定可回放的 base/head SHA。单靠 `Material.temporality` 或 record 的 SHA 不能证明某个 patch 版本。因此本轮不映射 `source_type="diff"`。
2. **缺失/截断如何到 Review**：当前 `EvidenceAttachment` 只描述"有什么"，没有结构化的"缺什么、为什么缺"。采集侧已有 `Failure`/`coverage_limitations`，但未进入阶段契约。
3. **同一 locator 多版本**：现规则是同一事件内 locator 唯一；若需要保留同一 URL 的多个历史版本，需要增加版本键（例如 `retrieved_at` 或 response_id）后再放开。
4. **论文身份**：arXiv 材料的 `record_id` 已随 bundle 带入，但首次分析仍只接受 GitHub 事件。
5. **共享预算**：证据字符预算在 `_initial_evidence` 内，token 预算在 `Budget`，两者尚未统一。

## 6. 下一步：SearchEvents 最小实现

1. 复用 `initial_evidence_attachments`：按事件选择材料 → 生成 attachments → 组装 `PreparedInput`，不新增采集逻辑。
2. 新增 `SearchEvents` 替换 `SnapshotSource + SelectDailyEvents` 中的"选事件 + 取材料"两步，保留旧入口作为兼容分支。
3. 事件发现沿用 `CollectionBundle` 的 `events`；材料选择先用显式规则（PR 正文 + 窗口内评论），不做相关性筛选。
4. 未取到任何材料的事件仍进入分析，但 `evidence` 为空 → 走兼容兜底，并在批次上记录缺失原因（待契约第 2 项确认后接入）。
5. 测试沿用本轮 SAGE 算子级图，加"无材料事件"与"多事件共享材料"两类。
