# Issue #8：分析单位与来源无关事件的交接契约（Stage 1）

状态：**Draft，待 Review / Report 接收方确认**。本文只冻结首次分析的输入与卡片身份，
不包含 arXiv 正式提示词、不包含 PR 版本聚合策略、不包含代码 diff 取材。

## 1. 边界

Stage 1 只回答一个问题：**首次分析的身份模型能否在不伪造 GitHub 字段的前提下，
承载「论文」「同一 PR 的多个事件」「版本未知」三种情况，并被现有下游真实消费。**

不做的部分（后续阶段，且已明确不在本阶段实现）：

| 未做 | 阶段 |
| --- | --- |
| `snapshot_v1` 停止过滤 arXiv、arXiv 提示词与摘要级取证 | Stage 2 |
| SearchEvents 按 PR + 代码版本聚合事件、预算复用 | Stage 3 |
| `code_diff` 从文件清单升级为可引用 patch | Stage 4 |
| 模型模式的单位级分析（含 agent 提示词） | Stage 2/3 |

因此本阶段 `AnalyzeEvents` 在**模型模式**下拒绝单位输入（明确报错，不静默降级），
单位路径只由 fixture 标注驱动。这是刻意的边界，不是遗漏。

## 2. 现有结构盘点

### 2.1 可直接复用

| 结构 | 位置 | 复用理由 |
| --- | --- | --- |
| `SourceEvent`（含 `event_type`、`occurred_at`、`date_membership`、`time_basis`、`locator`、`material_ids`） | `retrieval/contracts.py` | 事件事实的唯一真值，已覆盖 `first_submission` / `version_update` |
| `ArxivMetadata`（`identifier`、`version`、`published`、`updated`） | `retrieval/contracts.py` | 论文身份与版本来源，`map_paper` 已产出 |
| `Material(kind="paper_abstract")` | `retrieval/contracts.py` | 摘要材料已归档、已有 `material_id` 与 sha256 |
| `EvidenceItem.source_type` 中的 `arxiv_abstract` / `arxiv_section` / `arxiv_table` | `schemas.py` | 证据层已经承认论文来源，无需扩展 |
| `PaperOrigin(kind="paper", identifier, version)` | `evidence.py` | **已存在但全仓无生产者**；说明 v2 早已预留论文身份槽位 |
| `card_pull_request()` | `schemas.py` | 已能对无 PR 身份的对象返回 `None`，Review/Search 的「同 PR 判定」不需要改 |
| `snapshot_v1` 之外的 v1 `RawEvent` | `schemas.py` | 保持不变，旧 `run --input` 链路零改动 |

### 2.2 真实结构障碍

| 障碍 | 位置 | 后果 |
| --- | --- | --- |
| `RawEvent` 硬绑定 `repository` + `pr_number`，并校验 GitHub URL | `schemas.py` | 论文只能伪造 PR 字段才能进入 |
| `Snapshot.events: list[RawEvent]` | `schemas.py` | 快照层同样无法承载论文 |
| `EvidenceCard.event: RawEvent` 且 `card_id == event.event_id` | `schemas.py` | 卡片＝事件，一个 PR 的 opened/updated/merged 必然产生三张卡 |
| `AnalyzedBatch.cards_match` 要求 `cards[i] == events[i]` | `contracts/stages.py:203` | 上述一对一被写死进位序校验 |
| `AnalysisCheckpoint` 用 `events[card.card_id]` 回查 | `contracts/stages.py:253` | 卡片 ID 必须是事件 ID |
| `snapshot_v1` 过滤 `source_type != "github"` | `retrieval/storage.py:24` | 论文在输入转换中消失（Stage 2 修复） |

## 3. 方案对比

| 维度 | A：扩展现有 `RawEvent` / `EvidenceCard`（Null 化 PR 字段） | B：新增来源无关事件 + 分析单位（本方案） |
| --- | --- | --- |
| 模型数量 | 1 个事件模型、1 个卡片模型 | 2 个事件模型（判别联合）、1 个卡片模型、1 个单位模型 |
| GitHub 类型精度 | `repository: Repository \| None`，所有 GitHub 消费点退化 | `RawEvent` 保持 `repository` 必填，GitHub 路径类型不变 |
| 旧 JSON | 可解析 | 可解析（论文为空值分支以外的独立类型） |
| 消费方改动 | 每处 `event.repository` 都要判空 | 只有真正区分来源的 6 处需要分支 |
| 论文语义 | 用空值表达「没有 PR」，读作缺陷 | 用独立类型表达「论文事件」，读作事实 |
| 新增抽象 | 0 | 1（`AnalysisUnit`），且被 4 个真实消费点使用 |

选择 B。理由不是偏好类型系统，而是**方案 A 会让 GitHub 路径永远带着「可能为空」的
不确定性**，而 GitHub 事件在当前生产链里是唯一真实来源；为了让论文进来而削弱它的类型，
是把新增来源的成本转嫁给已有的主要路径。方案 B 的额外成本集中在一次判别分支，
且判别位置恰好就是「这里确实与来源有关」的位置。

`AnalysisUnit` 不是新的卡片模型，也不复制 v2：它是**分析身份**（源 + 版本），
被 `PreparedInput`、`AnalyzedBatch`、`AnalysisCheckpoint`、`EvidenceCard` 四个交接模型共同引用，
再由 `RenderDraft` 与 Review 规则读取。

## 4. 契约

### 4.1 事件（`schemas.py`）

```python
class RawEvent(Contract):          # 保持原样，仅加显式判别字段
    source_type: Literal["github"] = "github"
    ...

class PaperEvent(Contract):        # 新增
    source_type: Literal["arxiv"] = "arxiv"
    event_id: str                  # 复用 SourceEvent.event_id
    arxiv_id: str
    version: str | None            # "v7"；None = 只观测到未定版本，绝不补猜
    title: str
    url: HttpUrl                   # 必须与 arxiv_id/version 一致
    event_type: Literal["first_submission", "version_update"]
    occurred_at: AwareDatetime
    observed_at: AwareDatetime
    abstract: str                  # 不叫 body：论文的可用材料就是摘要，不能冒充全文
    provenance: Literal["arxiv", "synthetic"]

InputEvent = RawEvent | PaperEvent
```

`InputEvent` **不用判别联合**：旧 JSON 没有 `source_type`，判别字段缺失会使 Pydantic
拒绝。两者 `extra="forbid"` 且必填字段互斥，普通联合的择一结果确定；代价是报错信息
不指出判别键，可接受。

`version` 与 `url` 强一致：URL 的 `vN` 后缀必须等于 `version`，两者同为 `None` 或同为 `vN`。
不允许「URL 无版本但声称 v7」，因为那是用未固定的地址冒充固定版本。

### 4.2 分析单位（`schemas.py`）

```python
class AnalysisUnit(Contract):
    unit_id: str                   # 由 create() 生成，模型层校验不可伪造
    source_type: Literal["github", "arxiv"]
    source_identity: str           # "vllm-project/vllm#12345" | "2407.08608"
    version_identity: str | None   # head SHA | "v7" | None
    event_ids: list[str]           # 按入选顺序，1..N
    title: str
    url: HttpUrl
```

`unit_id = f"{source_type}:{source_identity}@{version_identity or 'unknown'}"`。
同 PR 不同 head SHA 必然不同 ID；版本未知时 ID 以 `@unknown` 结尾，**不会与任何已知版本相等**。

`title` / `url` 放在单位而不是卡片，因为它们是「被分析对象」的属性；同一个 PR 的三个事件
共享标题与 URL，论文同理。这样 Report 不需要从事件里挑一个当代表。

**不设 `as_of`**：截止时间是批次级属性（`SearchEvents` 的 `cutoff`，PR #25 的
`evidence_as_of`），放到单位会与批次级字段形成第二真相源。**不设 `evidence_ids`**：
初始证据的真值仍是 `EvidenceAttachment`（按事件、带 material_id 与 sha256），
单位只需要声明事件分区，不复制证据列表。

### 4.3 卡片（`schemas.py`）

```python
class EvidenceCard(ReviewState):
    event: RawEvent | None = None        # 单事件卡（旧形态，语义不变）
    unit: AnalysisUnit | None = None     # 单位卡
    events: list[InputEvent] = []        # 单位覆盖的当天事件，顺序等于 unit.event_ids
    analysis: Analysis
    analysis_source: Literal["fixture", "llm"]
    model: str | None = None
```

- 二者互斥且必选其一：`event` 形态要求 `events == []`；单位形态要求 `event is None`
  且 `[e.event_id for e in events] == unit.event_ids`。
- `card_id`：单位卡返回 `unit.unit_id`，单事件卡返回 `event.event_id`。
- 逐字引用：单事件卡仍可从 `event.body` 取（旧行为不变）；**单位卡只能从 `evidence_items` 取**。
  这是收紧而不是放松：单位卡的结论必须落到归档材料上，不能落在「代表事件」的正文上。

### 4.4 阶段交接（`contracts/stages.py`）

```python
class PreparedInput(Handoff):
    units: list[AnalysisUnit] = []      # 默认空 = 旧的一事件一分析
```

`units` 非空时必须**恰好分区** `events`：每个入选事件属于且仅属于一个单位，
单位内事件的 `source_type` / 身份 / 版本必须一致。这条校验是聚合正确性的唯一保证，
也是「不同版本不会被错误合并」的落点。

`AnalyzedBatch.cards_match` 与 `AnalysisCheckpoint.accounted_results` 按同样规则对齐：
`units` 存在时按单位序比对，否则保持旧的事件序比对。两者都拒绝混用。

## 5. 字段产生与消费表

| 字段 | 产生位置 | 消费位置 | 校验 |
| --- | --- | --- | --- |
| `PaperEvent.*` | Stage 2 `snapshot_v1`；本阶段由测试/示例构造 | `AnalyzeEvents`、`EvidenceCard.events`、SaveRun `events.jsonl` | URL↔id↔version 一致；`observed_at ≥ occurred_at` |
| `AnalysisUnit.unit_id` | `AnalysisUnit.create` | `EvidenceCard.card_id`、`AnalyzedBatch`、`AnalysisCheckpoint`、review_log、manifest | 必须等于规范形式 |
| `AnalysisUnit.event_ids` | SearchEvents（Stage 3）；本阶段由测试构造 | `PreparedInput` 分区校验、`EvidenceCard.events` 一致性 | 无重复、覆盖全部入选事件 |
| `AnalysisUnit.version_identity` | 采集记录的 head SHA / arXiv 版本 | Report 事实栏、审查「同版本」判定 | GitHub 为 40 位十六进制或 `None` |
| `PreparedInput.units` | SearchEvents（Stage 3） | `AnalyzeEvents`、`AnalyzedBatch`、检查点 | 分区；同一 `unit_id` 唯一 |
| `EvidenceCard.unit/events` | `AnalyzeEvents` | `ExplodeCards`、Review 规则、`RenderDraft` | 互斥、事件序一致 |

## 6. 消费链证据（离线，无模型）

`tests/test_analysis_unit_contract.py` 覆盖：

1. 同 PR 同版本 opened+updated+merged → 一个单位、一张卡、三个事件全部保留。
2. 同 PR 两个 head SHA → 两个单位，互不合并。
3. 版本未知 → `unit_id` 以 `@unknown` 结尾，不与任何已知版本相等。
4. 论文单位 → 无 `repository` / `pr_number`，`Report` 落 `publications` 栏。
5. 纯论文、GitHub+论文混合批次可构造并被 `AnalyzeEvents`（fixture）接受。
6. 分析失败 → `AnalysisCheckpoint` 按单位记账，未失败单位保留卡片。
7. 序列化 → `model_dump_json` → `model_validate` 往返一致。
8. Review 最小消费：`ExplodeCards` → 规则审查 → `CollectCards`。
9. Report 最小消费：`RenderDraft` 输出含事件列表。
10. 旧 `run --input` 快照路径行为不变。

## 7. 待接收方确认（Pending Approval）

| 事项 | 影响方 | 现状 |
| --- | --- | --- |
| `card_id` 从「事件 ID」扩展为「单位 ID」 | Review（review_log / manifest 键）、Report | 旧路径不变；单位路径待签收 |
| 单位卡不再允许用 `event.body` 作逐字引用来源 | Review 规则 | 单位卡只能引用归档证据 |
| `_has_complete_sources` 对单位卡返回 False | Review 的 conditions 豁免 | 保守：论文只有摘要时不放开「未报告」判定 |
| Report 出现 `publications` 栏与事件列表事实 | Report | 复用 v2 已有栏位名，待确认字段文案 |

## 8. 未解决

1. `run` 的 provenance 校验仍是 `synthetic|github`（`orchestration/daily.py:99`），
   混合来源在 `run` 入口仍被拒绝——属 Stage 2。
2. `snapshot_v1` 仍只导出 GitHub（`retrieval/storage.py:24`）——属 Stage 2。
3. 模型模式的单位级分析未接线，`AnalyzeEvents` 明确报错——属 Stage 2/3。
4. v2 `PaperOrigin` 仍未与该契约连接；本阶段只在 v1 链路上冻结身份，
   避免同时维护两套论文表达。
