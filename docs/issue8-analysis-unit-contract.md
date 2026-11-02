# Issue #8：分析单位与来源无关事件的交接契约（Stage 1 / 1.1）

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
| GitHub 事件的版本归属证明（归档 head commit 作为见证） | Stage 3 |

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
| `RawEvent` 完全没有版本字段 | `schemas.py` | 任何 GitHub 单位声称版本都无法由事件验证 |
| `code_revision` 事件的 `date_membership` 恒为 `uncertain` | `retrieval/github_normalize.py:265` | 唯一带 commit SHA 的事件被 `snapshot_v1` 过滤，进不到交接层 |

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
    version_identity: str | None   # "v7" | None（GitHub 当前只允许 None）
    event_ids: list[str]           # 按入选顺序，1..N
    title: str
    url: HttpUrl
```

`unit_id` 有两种规范形式：

| 情况 | 形式 | 例子 |
| --- | --- | --- |
| 版本已证明 | `{源}:{标识}@{版本}` | `arxiv:2407.08608@v2` |
| 版本未证明 | `{源}:{标识}@unknown:{event_id}` | `github:vllm-project/vllm#1@unknown:github:pull:…:opened` |

**版本未证明时必须恰好只有一个事件**，且 ID 带该事件。原因有两个：多个未证明版本若共享
`@unknown` 会产生相同 ID，第二个分析无法表示；而把它们合并成一个单位，等于断言"这些事件
看到的是同一份代码"，这恰恰是没有证据的那句话。

`title` / `url` 放在单位而不是卡片，因为它们是「被分析对象」的属性；同一个 PR 的多个事件
共享标题与 URL，论文同理。这样 Report 不需要从事件里挑一个当代表。

**不设 `as_of`**：截止时间是批次级属性（`SearchEvents` 的 `cutoff`，PR #25 的
`evidence_as_of`），放到单位会与批次级字段形成第二真相源。**不设 `evidence_ids`**：
初始证据的真值仍是 `EvidenceAttachment`（按事件、带 material_id 与 sha256），
单位只需要声明事件分区，不复制证据列表。

### 4.2.1 版本证明的三个层次（Stage 1.1）

必须区分，代码与测试据此分档：

| 层次 | 含义 | Stage 1 可证明吗 | 依据 |
| --- | --- | --- | --- |
| 合法版本 ID | 字符串形状合法（40 位小写 SHA / `vN`） | 能，但**只是形状** | 格式校验 |
| 事件与版本存在已验证归属 | 该事件确实发生在该版本上 | **仅 arXiv 能** | `PaperEvent.version` 来自 Atom 条目，且 `url` 的 `vN` 必须与之一致 |
| 仅推测可能属于该版本 | 由时间、标题或直觉推断 | 不能当作归属 | 不采纳 |

GitHub 之所以不能：`RawEvent` 没有版本字段；`GitHubMetadata.head_sha` 是**抓取时**的 head，
`snapshot_v1` 并不把它投影给事件；唯一带 commit SHA 的 `code_revision` 事件因
`date_membership="uncertain"` 被 `snapshot_v1` 过滤。因此任何"这条 opened 事件属于 head X"
的说法都无法从当前交接字段证实。

**因此 `AnalysisUnit` 拒绝 GitHub 版本**：`source_type="github"` 且 `version_identity` 非空会直接
报错，提示需要 Stage 3 的见证。这是刻意的接口约束——Stage 3 必须显式补上"归档 head commit
且其时间不晚于截止"的见证（复用 `_initial_evidence._diff_problem` 已有的判定），而不是把一个
SHA 字符串透传进来。

这也意味着 Stage 1 **不能**声称已证明"同一 PR 同一版本多事件聚合"。该能力由规则允许，
但需要 Stage 3 的见证才能行使；测试里不再用手工构造的不同 head SHA 冒充这条证明。

### 4.2.2 代码 diff 的版本标识

`code_diff` 材料的 `object_id` 目前是 `files:{head_sha}`，内容里含 `base_sha` 与 `head_sha`。
patch 是 `base...head` 的差分，同一个 head 配不同 base 会得到不同 patch（例如 rebase 后），
所以**引用 patch 时必须同时给出 base 与 head**。Stage 4 的接口约束：

- 材料身份保持 `files:{head_sha}`（改动会让既有归档的 `material_id` 失效，破坏回放）；
- 证据定位写成 `path:line@base..head`，让被引用的 hunk 自带两个 SHA；
- 分析结论只能引用与 diff 材料同 `record_id`、且 head commit 已归档不晚于截止的片段。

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

`units` 非空时必须**恰好分区** `events`，且每条都要成立：

| 校验 | 拒绝的情形 |
| --- | --- |
| 分区 | 有入选事件没被任何单位覆盖，或一个事件被两个单位认领 |
| 身份 | 单位声称的 `source_identity` 与其事件的仓库/编号或 arXiv ID 不一致 |
| 版本 | 事件版本与单位版本不一致（arXiv） |
| URL | 单位 URL 不是其事件上报的 URL |
| 唯一 | 两个单位 `unit_id` 相同 |

`AnalyzedBatch.cards_match` 与 `AnalysisCheckpoint.accounted_results` 在 `units` 存在时按单位序
对齐，并复用同一个 `_cards_track_events`：**卡片可以重述事件，但不能改写它**。同 ID 事件被改了
时间、标题、正文或状态，在交接处即被拒绝。放在这里而不是 Review/Report 的理由是：只有交接对象
同时持有 `events` 与 `cards` 两侧，下游再判一次就是重复防御。

### 4.5 escalated 单位卡的信息保留

结论：**卡片本身不丢信息**（`unit`、`events`、`evidence_items` 原样保留，`review_log` 的
`before`/`after` 也在）。丢信息的是报告投影：`entry_from_card` 对未放行条目只输出
`审查轮数`，不列来源与版本。

该投影属 Report 的业务决定，本阶段不擅自改。兼容提案：未放行条目沿用与放行条目相同的
`来源/标识/版本/事件` 四个事实键，只是 `status` 保持 `needs_review`/`escalated`
——这只是补字段，不改既有键，也不影响任何已放行条目的输出。测试
`test_an_escalated_unit_card_keeps_its_source_version_and_events` 固定当前保留事实（`card_id`
即单位 ID、`source_url` 为论文 URL、`card_section=publications`），供 Report 组决定是否补齐。

## 5. 字段产生与消费表

| 字段 | 产生位置 | 消费位置 | 校验 |
| --- | --- | --- | --- |
| `PaperEvent.*` | Stage 2 `snapshot_v1`；本阶段由测试/示例构造 | `AnalyzeEvents`、`EvidenceCard.events`、SaveRun `events.jsonl` | URL↔id↔version 一致；`observed_at ≥ occurred_at` |
| `AnalysisUnit.unit_id` | `AnalysisUnit.create` | `EvidenceCard.card_id`、`AnalyzedBatch`、`AnalysisCheckpoint`、review_log、manifest | 必须等于规范形式（未知版本带事件 ID） |
| `AnalysisUnit.event_ids` | SearchEvents（Stage 3）；本阶段由测试构造 | `PreparedInput` 分区校验、`EvidenceCard.events` 一致性 | 无重复、覆盖全部入选事件 |
| `AnalysisUnit.version_identity` | arXiv Atom 版本（`PaperEvent.version`）；GitHub 待 Stage 3 见证 | Report 事实栏、审查「同版本」判定 | arXiv 必须为 `vN`；GitHub 当前必须为 `None` |
| `PreparedInput.units` | SearchEvents（Stage 3） | `AnalyzeEvents`、`AnalyzedBatch`、检查点 | 分区；同一 `unit_id` 唯一 |
| `EvidenceCard.unit/events` | `AnalyzeEvents` | `ExplodeCards`、Review 规则、`RenderDraft` | 互斥、事件序一致、与交接事件逐字段相等 |

## 6. 消费链证据（离线，无模型）

`tests/test_analysis_unit_contract.py` 共 25 项，覆盖：

1. GitHub 单位不能声称版本（Stage 1 的接口约束）。
2. 未证明版本的同一 PR 两个事件各成一个单位，`@unknown:{event_id}` 不会撞号，两张卡都能表示。
3. 未证明版本的多个事件不能共享单位。
4. arXiv 单位版本必须与每个事件的版本一致；两个版本互不合并。
5. 单位 URL 必须是其事件上报的 URL。
6. 卡片不能改写交接事件的 `occurred_at` / 标题 / 正文 / 状态（`AnalyzedBatch`）。
7. 失败检查点里的成功卡片同样不能改写事件（`AnalysisCheckpoint`）。
8. 论文单位无 PR 字段；纯论文与混合批次合法；论文 URL 版本与 `version` 必须一致。
9. 单位分区、跨来源认领、`unit_id` 唯一。
10. 分析失败按单位记账并落盘 manifest；单位卡 JSON 往返一致；卡片作用域互斥。
11. 模型模式的单位输入明确报错；旧快照路径 `card_id == event_id` 且 `unit is None`。
12. Review 规则、`ExplodeCards`、`RenderDraft` 最小消费；escalated 单位卡仍保留来源/版本/事件。

## 7. 待接收方确认（Pending Approval）

| 事项 | 影响方 | 现状 |
| --- | --- | --- |
| `card_id` 从「事件 ID」扩展为「单位 ID」 | Review（review_log / manifest 键）、Report | 旧路径不变；单位路径待签收 |
| 未放行条目的报告事实是否补 `来源/标识/版本/事件` | Report | 只提兼容提案，未改格式 |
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
5. **GitHub 版本归属尚不可证明**：`AnalysisUnit` 现在直接拒绝 GitHub 版本。Stage 3 必须
   补"归档 head commit 且不晚于截止"的见证并放开这条校验，否则 PR 级聚合无法启用。
6. `code_diff` 的 base/head 联合标识尚未落地（当前材料身份只含 head），Stage 4 需按
   §4.2.2 的约束在 locator 上带 `@base..head`。

## 9. Stage 2：论文进入主链（已实现）

### 9.1 接入方式

`snapshot_v1` 仍是 GitHub-only 的兼容导出，旧 `run --input` 与既有归档不受影响。新增
`retrieval/projection.py::project_events`：GitHub 事件复用 `snapshot_v1` 的结果，arXiv 记录
逐条转成 `PaperEvent`。`SearchEvents` 与 `run --collection` 都改用该投影，避免"用于 provenance
检查的快照"和"交给分析的快照"各说一套。

`PaperEvent` 的每个字段都来自归档：`event_id` 取 `SourceEvent.event_id`，`version` 取归档
Atom 条目版本，`url` 优先取 archive 的 `atom_id`（所以 v2 不会被无版本后缀的 `abs` 地址冒充），
时间为 published 与记录观察时间，正文为归档摘要。`map_paper` 目前只产出 `first_submission`，
因此**观测到 v2 仍记为 first_submission**，不编造 `version_update`。

### 9.2 证据

`_initial_evidence` 去掉两处来源限制而不是分叉：允许 `paper_abstract` 材料，事件资格不再要求
`source_type=="github"`。一个小映射表把材料 kind 变成证据类型（`paper_abstract → arxiv_abstract`，
`code_diff → diff`），证据身份、response ID、locator、sha256、截断与时间语义全部沿用。

论文的损失都是显式的：摘要晚于截止 → `EvidenceGap(material_excluded)` 并列出材料与原因；
摘要超预算 → 置 `truncated` 的前缀；连最小前缀都放不下 → `char_budget`；归档没有正文 →
投影直接报错（采集器已拒绝空 Atom summary，这条只在损坏归档上触发）。

### 9.3 分析

`research_paper.md` 只对论文单位生效，规则包括：摘要未写实验不等于论文没有实验；设计目标
不等于实测结果；摘要级结论不得写成已验证的硬件性能。`ResearchAgent.analyze_unit` 复用同一个
`Analysis` schema、同一套数字校验与逐字引用规则，只切换主题提示词与元数据；运行身份用
`unit.unit_id`，所以预算与 trace 仍与循环使用的卡片 ID 一致。

`AnalyzeEvents` 不再拒绝单位输入：有 annotations 走 fixture，否则逐单位调用 `analyze_unit`。
GitHub-only 批次仍然不产生单位（`units_for` 只在批次含论文时生效），因此旧链路逐位不变。

### 9.4 下游

- `completeness()` 原本按 `card_id` 找缺口，单位卡的 `card_id` 是单位 ID，会把缺口全部漏掉；
  现在先解析卡片覆盖的事件集合。
- reviewer 上下文与相关性重分析改用单位主题，不再读 `card.event`。
- 报告已把单位卡路由到 `publications`；端到端测试从归档链路证明论文标题、事件与 arXiv 身份
  出现在报告里。

### 9.5 有界真实样本

2026-10-30、查询 `all:"KV cache"`、分类 `cs.LG`、单次请求、`max_records=5`：

| 项 | 值 |
| --- | --- |
| 采集状态 | `complete`，`useful_records=3`，`requests=1` |
| 回放 | `complete`，事件 3、材料 3 |
| 投影出的单位 | `arxiv:2610.40943@v1`、`arxiv:2610.41291@v1`、`arxiv:2610.41480@v1` |
| 首轮证据 | 3 条 `arxiv_abstract`，0 缺口 |
| 报告 | `publications` 栏 3 条 |

结论仅限"链路可运行且证据可追溯"，不构成模型质量验收（本阶段未调用真实模型）。

## 10. Stage 3 继承项（吸收 2026-11-02 PR #22 评论）

该评论补充了原第 2 点的预期，**改变的是 Stage 3 的目标，不改本阶段实现**：

1. **单位是 PR，不是 (PR, 版本)**。同一批次内一个 PR 一张卡；当天的更新、评论、合并都汇总到
   这张卡。`unit_id` 里的版本因此要从身份中移出，改成卡片上"声明的被分析版本"。
2. **必须有"采用哪个版本"的显式声明**，结论对应该版本；版本更新时更新该 PR 的分析，而不是
   按版本拆卡。
3. **本文档 §4.2 的"未证明版本只允许一个事件"必须被替换**。它的动机是防止两个未证明单位撞号；
   在"一个 PR 一张卡"下，正确约束是**每个 `源+标识` 每批次至多一个单位**，撞号问题由这条消除，
   未知版本就可以合法覆盖当天多个事件，并把版本声明为未知。
4. 待确认：评论说"版本更新后更新该 PR 的分析"。若指同批次内选最新版本、一张卡，与本设计一致；
   若指跨批次增量更新同一张卡，则与"每次运行产出独立卡片、审查历史不回溯修改"冲突，需要
   Report/Review 明确后再定，不在 Stage 3 擅自实现。

Stage 3 落地时，`units_for` 是唯一需要改分组逻辑的地方；`AnalyzeEvents`、报告与审查已经按
单位工作。
