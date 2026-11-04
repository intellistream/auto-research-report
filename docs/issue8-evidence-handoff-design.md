# Issue #8：首次分析材料交接设计（草案，待共同负责人确认）

状态：实现已纳入 Issue #8 统一 Draft PR，但**公共契约仍需两位共同负责人确认**。Review 已消费缺口与截断信息，相关接收方也需评审；Report 模型未改。

## 1. 问题

以下是改造前快照链暴露的四处问题；当前 `run --collection` 和 `run --collect` 已接入 `SearchEvents → AnalyzeEvents → ExplodeCards → Review`，默认快照链仍保留：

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
    truncated: bool      # 只保留了材料前缀；与 item.truncated 校验一致（序列化需要两处都有）

class PreparedInput(Handoff):
    snapshot: Snapshot
    events: list[RawEvent]                    # 当天发生了什么，兼容投影
    subjects: list[PullRequestSubject] = []  # 采集包入口真正的分析单元
    evidence: list[EvidenceAttachment] = []    # 默认空
    evidence_gaps: list[EvidenceGap] = []      # 默认空：没收到什么、为什么
    body_semantics: Literal["single_material", "flattened_summary"] = "single_material"

class EvidenceGap(Handoff):
    event_id: str
    record_id: str | None
    reason: Literal["record_missing", "no_materials", "material_excluded", "char_budget"]
    cause: str                                   # 选择判定的原文
    excluded: list[ExcludedMaterial] = []        # 仅 material_excluded 使用
```

约束（由 Pydantic 校验，序列化后仍成立）：

| 校验 | 规则 |
| --- | --- |
| 身份 | `item.item_id == material_id`，`item_id` 直接等于采集材料 ID |
| 完整性 | `sha256 == sha256(item.text)`；同一 `material_id` 出现多次时必须完全相同 |
| 轮次 | 首次证据只允许 `retrieved_round == 0` |
| 归属 | 有subjects时附件的历史字段`event_id`承载subject_id；否则承载被选事件ID |
| 去重 | 同一分析单元内`locator`唯一；不同单元复用材料时身份必须一致 |
| 缺口 | 每个分析单元至多一条；`material_excluded` 必须列出被排除材料；`record_missing`/`no_materials`/`char_budget` 不得与被排除列表混用 |
| 一致 | 声明"没有证据"的事件不得同时存在附件 |
| 正文语义 | `flattened_summary` 时无证据事件不回退到 `event.body` |
| 截断 | 只保留前缀时置 `truncated`；同一 `material_id` 的前缀长度全局唯一，避免同一材料两种文本 |
| 补齐 | 只有补查文本的 sha256 等于归档 `item_id` 末尾摘要（同版本）才补齐并保留归档 ID；被编辑过的评论是另一版本，拒绝覆盖 |
| 解除缺口 | 补查项必须 `retrieved_round>0` 且 locator 指向本事件的仓库与 PR 编号，否则缺口继续阻止 |

内部索引：`PreparedInput.evidence_index() -> dict[analysis_id, list[EvidenceItem]]`，只在算子内构造，不进入传输格式。`analysis_id` 是subject_id或旧event_id。

向后兼容：字段有默认值，旧的 batch/checkpoint/`PreparedInput` 调用不受影响；`AnalyzedBatch`、`AnalysisCheckpoint` 继承 `PreparedInput`，因此**失败检查点自动带上证据**。

## 3. 接线

- `AnalyzeEvents`：subjects 非空时逐 analysis subject 调用，否则逐旧 event 调用；证据按当前分析 ID 索引。同一 PR 多事件只消耗一次首次分析预算；固定版本论文同理。
- `ResearchAgent.analyze`：**有显式证据时只用证据**，不再合成 `pr_body`；无证据且 `body_fallback=True` 时才用 `event.body`（旧 Snapshot demo 依赖它）。`body_semantics=flattened_summary` 的交接传 `False`，缺口事件因此以零证据进入分析。这同时消除正文重复与"把展平文本标成原始 PR 正文"。
- `ExplodeCards`：只在卡片没有证据**且** `body_semantics=single_material` 时补 `#body`；`flattened_summary` 下不再凭空造出一条"原始 PR 正文"。有证据的卡片原样进入 Review。
- `_initial_evidence.evidence_attachments()`：从完整 `CollectionBundle` 的显式选择生成 attachments，带上 `record_id`/`response_id`/`sha256`。

## 4. 对下游的影响

- **Review**：不新增字段。卡片 `evidence_items` 仍是 `EvidenceItem`，`item_id` 现在等于 material ID，可回指归档；`ExplodeCards` 的按 locator 归并继续生效。缺口已被消费：`ReviewAgentNode` 在判定为 `pass` 时检查本事件的缺口，若有缺口则改为 `escalate`（`guard=evidence`，原因形如 `evidence:no_materials`），卡片进入人工核实；截断不拦通过，但会写入该轮 review_log 的 `evidence_completeness`。这属于 Review 行为变更，**需接收方确认**后才应视为定稿。
- **Report**：无字段变化。报告只消费卡片与分析结论。
- 因此本轮不需要 Review/Report 接收方改代码，但**交接字段的语义仍需他们确认**（尤其 `item_id` 从 `event_id:body` 变为 material ID）。

## 5. 尚未解决

1. **diff 版本绑定与patch交接：已实现**。`run --collect` 默认开启 `archive_pull_files`；`code_diff` 内容包含base/head、文件路径、patch_status和GitHub实际返回的hunk片段。API片段可能截断，缺失patch只记录`binary_or_unavailable`/`empty_patch`，不推断代码。同一记录存在多个合格diff时选择截止点前最新head，卡片仍只有一张；其他版本进入omitted。commit即使早于日报窗口也保留为版本证明，但窗口外commit不生成当天事件。
2. **缺失与截断都已进契约并被审查使用**：`EvidenceGap` 覆盖记录缺失、无材料、材料不合格、字符预算四类；截断不新增 `EvidenceItem` 字段，而是在 `EvidenceAttachment.truncated` 上标记。缺口阻止自动通过，截断只记录——两者的取舍都写在 `review/evidence_completeness.py` 里。
3. **同一 locator 多版本**：同一PR卡只交付选定head的diff；评论仍按locator执行前缀补齐/冲突规则。若未来需同时引用多个历史diff版本，需要在locator中加入版本键后再放开。
4. **论文身份**：arXiv 材料的 `record_id` 已随 bundle 带入，但首次分析仍只接受 GitHub 事件。
5. **共享预算**：证据字符预算在 `_initial_evidence` 内，token 预算在 `Budget`，两者尚未统一。

## 6. SearchEvents（最小实现已落地）

已实现 `operators/search/events.py::SearchEvents`，接入 `run --collection`：

1. 按事件筛选PR → 同批次按PR聚合 → 选择一个base/head版本 → 生成subject attachments → 组装 `PreparedInput`；不在此节点新增网络采集。
2. 材料选择规则显式且与校验共用同一判定（`_material_problem`）：`pr_body`/`issue_comment`/`review_comment`、内容非空、`created_at`/`updated_at` 不晚于窗口结束、`captured_at` 不早于截止；同一事件内按 locator 去重。
3. 默认快照链（`SnapshotSource → SelectDailyEvents`）保持不变；`build_search_stage` 未改，新增 `build_collection_search_stage`。
4. 事件发现仍来自 `CollectionBundle.events`，不做候选发现与相关性筛选；`collect` 仍需先执行。
5. 未取到材料的 subject 保留，并写入 `evidence_gaps`（版本化）；逐条事件只保存在 `subject.activity_events`，不再复制到卡片平行字段。

已补：`run --collect` 把采集与分析串成一条命令（窗口取 `--date`，复用 `collect` 链与回放校验，缺模型配置时先失败）；截断以 `EvidenceAttachment.truncated` 记录；`archive_pull_files` 让 diff 可按 head 提交归档与回放。

仍待推进：Review侧改动的接收方确认、真实网络下一次完整检索→分析运行；arXiv事件进入首次分析属于另一开发线，不计入本次PR聚合与patch交付的完成范围。
