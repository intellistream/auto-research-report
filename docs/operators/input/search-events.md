# SearchEvents：从已验证采集包生成首次分析输入

当前实现：[operators/search/events.py](../../../src/sage_vllm_daily/operators/search/events.py)；接线见 [orchestration/search.py](../../../src/sage_vllm_daily/orchestration/search.py) 与 [orchestration/daily.py](../../../src/sage_vllm_daily/orchestration/daily.py)。跨阶段交接使用[强类型业务契约](../../contracts/stages.md)。

分类：输入与筛选。SAGE类型：BatchFunction。主责与交接评审方见[负责人表](../../contributing/ownership.md)。

最近核对：2026-11-16。本文说明当前实现；示例使用合成的 GitHub + arXiv 采集包，不发真实 HTTP 请求。

## 图中位置

[生产日报](../../../README.md#v30-生产日报算子架构)通过 `run --collect` 或 `run --collection` 进入 `SearchEvents`，由它产出 `PreparedInput` 批次。`run --input` 走[兼容快照链](../../architecture.md#兼容快照链的算子接线)，由 `SnapshotSource → SelectDailyEvents` 准备输入。

| 接入方式 | 输入 | 下游 |
| --- | --- | --- |
| `run --collect` | 现场采集得到的 `CollectionBundle`（先跑 `collect` 链） | `AnalyzeEvents` |
| `run --collection <archive>` | 已验证的 1.1 `CollectionBundle` | `AnalyzeEvents` |
| `run --input <snapshot>`（兼容入口） | 快照 JSON | `SnapshotSource → SelectDailyEvents` |

## 职责与流程位置

本节点按日筛事件，用事件决定哪些 PR 或论文入选。GitHub 事件按 `repository + pr_number` 聚合为 PR subject 并选择明确代码版本；arXiv `first_submission` 事件按 `identifier + vN` 生成一篇一个 `PaperSubject`，以归档摘要作为首轮证据。两类单元共同组装 `PreparedInput`。本节点不发现候选、不做网络采集——这些仍由 `collect` 与 `SourceRetrieval` 负责。

## 试用日报选题

`run --collect --daily-report` 可加 `--screen-input-policy editorial-v1`，在取完整 PR 材料之前进行相关性初筛、有界补材和往期对照。默认的 `segments` 可用于对照。该模式适用于按合入日期发现 PR 的日报入口。

如需往期对照，另传 `--screen-history <history.json>`。索引是从已接受日报整理的 JSON 数组。每条记录包含 `record_id`（例如 `github:pull:vllm-project/vllm:64723`）、`day`（报道日期）和 `summary`（已报道的机制、范围和结论）。可选的 `head_sha` 与 `body_sha256` 必须来自当时所用的归档；缺少这些值时，同一 PR 的疑似重复保留待核对。系统只对照早于报告日的记录。

模型用证据段 ID 返回短回执，程序从原文构造引文。无法判断时，先复用已有详情，必要时读一页改动文件并选取局部 diff；复核有候选数和请求预算。相关项再对照匹配到的往期工作，记录本日新增、增量、重复或待核对。只有证据支持的无关项或能核实的重复项退出完整取材。其他候选及其失败原因继续留在台账中。

`--search-plan-directory` 保存搜索原文、模型调用、逐项检查点和 `selection-plan.json`。复用目录可续跑缺项。重放报告时使用归档中的收录决定；`source_field` 标出正文或 patch 所在的 JSON 字段。`response_id` 属于所在归档：从计划进入采集包时，程序按候选身份、来源 URL、内容摘要和引文定位重新绑定，并带入排除项引用的补材，保留原计划。

`segments` 和 editorial 初筛都保留材料不足或来源完整性未知的候选。editorial 可在已有预算内补齐详情，或以已验证的完整文件范围判断排除。无效引文和模型失败不写成功缓存；材料不足但判断有效的 `uncertain` 可复用。旧坏缓存会原字节保存为 `*.invalid-<sha256>.json`，失败诊断另存，随后按现有调用上限重试。失败或未核验的原始 `irrelevant` 不会在账本和报告中变成已验证排除。

使用 `--screen-input-policy editorial-v2` 可试用第二版。初筛可在 5,000 字符内补齐搜索响应中被裁掉的材料，保留对上游正文完整性的标记。正文仍有截断时，复核可依据合入后取得的完整文件清单，以及运行相关文件的完整 diff，排除明确无关的改动。文件数量、分页或 diff 行数不能核实时，局部 diff 仍可作为相关证据。文件范围的排除回执保留对应路径和 diff 的原文引文。

第二版会对照同一 PR 的多期日报。每项候选增量须给出当前证据和往期结论的逐字引文，回执只写已对齐的差异。当前正文与往期取材正文相同时，只有正文之外的证据可支持增量。无法确认版本或报道覆盖时，仍留待核对。往期引文及逐项对照保存在计划目录下的 `history-call-*.json`。

相关性排除后，如果原文仍出现复用权重、减少分配或恢复引擎运行等线索，或者往期报道过同一 PR 而正文有变化，系统用已有材料复核。复核须指明具体运行变化及对应引文才能找回候选。计划中的 `runtime_recheck` 记录复核范围、回执与找回项。

## 完整取材前的高价值初选

`run --collect --daily-report --screen-input-policy editorial-v2 --shortlist-high-value` 在相关性筛选之后，先用已有 PR 正文和复核证据提出值得细读的改动，再把它们放在同一天里比较。重点项须给出可以核查的负载恢复、资源行为变化或部署取舍，以及支持它的原文。原文明确提到启动失败、挂起或 OOM 的暂缓项会另行回查。可用 `--screen-history` 提供往期索引。

终筛以全日预选名单为背景，按证据决定完整取材数量。缺少单项取舍理由的候补留在台账，重复理由引用已进入取材的代表项。同日取舍的输入、原文和决定保存在 `shortlist-focus.json`，回执失败单独记录。

初判和终筛均确认有实际故障恢复、终筛仅因缺少量化指标暂缓时，程序复核已有引文。截点前的同段证据须交代同一实机条件、回退本次改动会失败，以及恢复改动后实际请求完成。通过后参加原有同日去重，保留原回执及补入依据。

加 `--recheck-archived-evidence` 可在终筛后试用原文补证。程序从有可定位对照的暂缓项中最多复查十条，只读取本次搜索归档。性能对照和实际故障恢复分别核对，共用复查预算。故障恢复需要同一推理请求、会话、部署或设备运行路径的改动前后记录，模型核对触发条件、运行结果和版本。复现命令、旧版报错和当前结果分开记录时，可以引用同一验证小节中的连续原文。实际设备运行使用替代权重时，结论限于所测路径。原文明确说明测量来自移植或变基前的版本时，这组数据不作为本次补证依据。补证后再次核对有明确关联的主线和发布分支对应项。补证入选、回执失败、预算停下和去重结果均记入 `high-value-shortlist.json` 的 `reportability_recheck`，最终取材名单以 `selection-plan.json` 为准。

`--recheck-archived-mechanisms` 可试跑独立机制复核，需与 `--shortlist-high-value` 同用。程序从终筛候补中最多复核四条，每日只提交一批，回执校验失败时保留原决定。接口限流按原请求策略处理。取材须引用同日可定位的原文，说明现有推理路径省去的工作和生效条件。已有选题、往期工作、回移植、CI 和构建类条目保留原决定。局部对照只提供完整表格及原文范围，执行路径与验证层级见 `high-value-shortlist.json` 的 `mechanism_recheck`。

当前正文无法绑定到报告截止时间时，这批复核最多可纳入两条已有版本化差异的候补。程序从同一归档核对详情、提交和完整文件列表，确认合入时间、目标分支和最终提交后再引用运行路径。代码证据可说明动作和生效条件。实测及验证结果仍需各自的原始材料。此步复用归档，引用的响应摘要和提交写入台账。

试跑会给每项候补列出材料实际支持的验证层级和可用段号。命令或试验设置只能定位试验，功能验证须有具名检查及明确结果。局部测量仍须使用对应的对照表。校验回执时使用同一份层级及段号。

只有入选项会进入完整取材和后续分析。需要补证的候补项和已判断暂缓的项目保留在筛选账目，相关性结论照常记录。新阶段复用前面的原文，不追加 GitHub 请求。逐项理由、引文和最终取材名单可在 `high-value-shortlist.json` 和 `selection-plan.json` 核对。

`selected_later_body_citations` 标记同一归档响应的 PR 更新时间已到日报截止时刻或更晚的入选正文引文。这个时间是 PR 更新时间。取材仍可使用同日的代码及其他合规材料，正文以版本化取材的事实核验为准。

## 试用正文入选

`run --daily-report --select-report-body` 或 `assemble-report --model --select-report-body` 在已分析并通过卡片和写作审查的 PR 中再做取舍。先核对推理场景、变化、当日新增结论和对应原文，再与同日贡献一起比较。选题不设固定入稿数。可用 `--body-history <history.json>` 提供往期结论，格式同上。现场运行也可沿用 `--screen-history`。

`daily-report/body-selection.json` 记录每个送审 PR 的一句话贡献、引文范围、取舍理由和合并目标。正文仅给收录项独立编号，合并项保留为对应正文项的来源，补证和留台账项留在诊断。合入日报的 `candidate-outcomes.json` 保留完整候选账目，可分别核对取材覆盖、正文名单和漏项。重放时使用相同的卡片、往期索引和 `responses.json`。

从新采集开始试用两道取舍时，同时使用 `--screen-input-policy editorial-v2 --shortlist-high-value --select-report-body`。一份 `--screen-history <history.json>` 可供两道取舍共用。

## 接口与初始化

```python
def __init__(self, collection, day, max_events=20, *,
             max_chars_per_event=8000, max_total_chars=60000,
             as_of=None, one_event_per_work=False, overflow_path=None):
    ...

def execute(self):
    ...
```

| 参数 | 类型/默认 | 用途 |
| --- | --- | --- |
| collection | `CollectionBundle`；必填 | 必须 `status=complete`，且已通过 `replay_collection` 校验 |
| day | `date`；必填 | 报告日，用于事件筛选与截止时间 |
| max_events | int，20 | 事件数量上限，超限直接失败 |
| max_chars_per_event | int，8000 | 兼容参数名；采集包入口实际是单个 PR 或论文 subject 的证据字符上限 |
| max_total_chars | int，60000 | 整批证据字符上限 |
| overflow_path | Path \| None，None | 论文候选超量时原子保存全部候选；独立调用也可从异常或实例读取清单 |

## 运行输入

| 字段/对象 | 要求与含义 |
| --- | --- |
| 无 execute 参数 | 采集包在构造时提供 |
| 事件资格 | 属于报告日窗口；`occurred_at <= 窗口结束` |
| 聚合与版本 | 同一 PR 的入选事件生成一个 `PullRequestSubject`；从可归因的归档 diff 中选择最新 head，不同版本不合并证据；没有 patch 时明确标记 `observed_record_without_patch` |
| 论文身份 | 每个有明确 `vN` 的 arXiv 记录生成一个 `PaperSubject`；`subject_id=arxiv:<identifier>@<version>`，活动与 URL 均固定到该版本；版本缺失时失败关闭，不生成不可复现的论文卡 |
| 材料资格 | PR 使用 `pr_body`/`issue_comment`/`review_comment` 及选定版本的 `code_diff`；论文使用同一记录的 `paper_abstract` 并映射为 `arxiv_abstract`；文本非空，时间不晚于截止点；其他版本 diff 进入 `omitted` |
| 预算顺序 | PR 正文、行内评审、版本匹配的 patch、普通讨论。相同来源位置去重后按顺序分配预算 |
| 缺口判定 | 与材料资格共用同一判定函数，因此不会选出随后被校验拒绝的材料 |
| diff 资格 | `code_diff` 只在归档内存在同 head 的 `commit` 且其时间不晚于截止时才算证据；内容包括文件路径、patch_status 与实际 hunk。API patch 可能截断，缺失时不猜测 |
| 去重 | 同一 PR subject 内按 locator 去重（同一评论可能同时映射为 issue_comment 与 review_comment） |

## 运行输出

| 字段/返回值 | 类型与语义 |
| --- | --- |
| `snapshot` | 由跨来源投影生成的兼容快照；保留 GitHub 事件及版本化 arXiv 论文事件 |
| `events` | 当日 GitHub/论文事件，按发生时间排序 |
| `subjects` | 分析单元；PR 的 `activity_events` 保留当天事件且 `version` 给出 base/head/patch 覆盖，论文 subject 保留 arXiv ID、`vN`、版本 URL 与摘要 |
| `evidence` | `EvidenceAttachment` 列表：`event_id` 在此入口承载 subject_id，并携带 record/material/response 身份与 `sha256`；`truncated` 标记预算前缀 |
| `evidence_gaps` | `EvidenceGap` 列表：**零可用首轮证据**的 PR/论文 subject 一条，说明原因与被排除材料 |
| `omitted` | 已有证据的分析单元里，因预算、截止时间、类型或版本隔离没有交付的材料；与 `evidence_gaps` 互斥 |
| `screening` | Collection request 中随 `selected-v1` 归档的保留项回执；每个 subject 恰好一条 relevant/uncertain，含输入与策略摘要。旧归档可以为空 |
| `body_semantics` | 固定为 `flattened_summary`：`event.body` 是多材料拼接摘要，不是原始 PR 正文 |
| `search` | 运行期计数（`events`/`pull_requests`/`papers`/`evidence`/`events_without_evidence`/`gap_reasons`/`truncated_materials`）；没有论文时为兼容旧调用省略 `papers`；历史键名 `events_without_evidence` 的值现在是缺证据 subject ID |
| 后续调用 | `StopSignal("search-events-complete")` |

## 异常与限制

- 采集包不完整、或快照导出的 `collection_complete` 为假：直接失败，不生成草稿。
- 事件数超过 `max_events`：失败，不静默截断。
- 材料缺失或超字符预算**不再失败**：先按整份材料取舍，放不下的那一份保留前缀并置 `truncated`；连 200 字符前缀都放不下时整份丢弃。丢弃后该事件若仍有证据则记入 `omitted`，只有完全没有证据才生成 `evidence_gaps`（`char_budget`）。原先一处空 PR 正文拖垮整批的问题已修正。
- 缺口事件进入分析时不再把拼接正文当 `pr_body`：`body_semantics=flattened_summary` 使 `ResearchAgent.analyze` 收到 `body_fallback=False`，`ExplodeCards` 也不再补 `#body` 条目。
- 同一批次同一 PR 或同一版本论文只生成一张卡；跨批次/跨日不在本节点合并。arXiv 当前只交付摘要，不把摘要冒充全文；正文、章节和表格由后续定向补查按版本获取。

## 状态与副作用

不调用网络或模型。正常返回仅修改实例 `done`。论文候选超量时，`overflow_candidates` 和 `CandidateLimitExceeded.candidates` 保留全部 subject ID、标题和 URL；异常明确给出实际数量及上限。可传 `overflow_path` 原子保存清单，生产入口写入相邻 `<运行名>.failed/search-candidates.json`，状态为 `analysis_limit_exceeded`。分析上限保持不变，超量不表示当天无相关论文。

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
    "paper_cards": 1,
    "evidence_items": 3,
    "evidence_kinds": ["diff", "issue_comment", "pr_body"],
    "omitted_non_evidence_materials": 1,
    "analyzed_head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "failed_collection_guard": "ValueError"
  }
}
```

已提交的 1.1 文件示例没有事件，因此前两项为 0；同一案例另造两条 GitHub 当日事件、一份真实 hunk 和一篇版本化 arXiv 论文，验证 PR 聚合、head 绑定、论文 subject 与摘要证据。最后一项演示不完整采集会被拒绝。多版本选择、patch 缺失及跨算子路径见 `tests/test_search_events.py` 和 `tests/test_arxiv_analysis_chain.py`。

## 验证依据与维护

测试：`tests/test_search_events.py`（选择、去重、空材料、四类缺口、字符预算不中断、partial 拒绝、SAGE 图联调）与 `tests/test_issue8_evidence_handoff.py`（交接契约、缺口校验、缺口事件的正文压制与 Review 边界）。

每次修改都必须在同一 PR 同步本页、相关示例、公共结构和[总索引](../README.md)；未受影响项也须列明核对依据。维护流程见[文档规范](../maintenance.md)。

## 2026-11-02 真实交接补充

`SearchEvents(..., as_of=None)` 默认保持全天结算。日内开发实验可传当日范围内、带时区的 `as_of`，同时筛去该时间之后的事件，并序列化为 `PreparedInput.evidence_as_of`。材料仍必须满足原有创建/更新时间及捕获时间判定，不能将提前捕获伪装为覆盖全天。

真实 GitHub/Qwen 联调及接收边界见[逐项评测与真实交接](../../agent-loop-assisted-review-20261102.md)。`run --collect` 的全天入口和默认算子图未改；日内实验由手工脚本显式调用，不能当作完整日报。

### 2026-11-02 A7 取材优先级

同一事件内通过资格校验的材料现在按正文、行内评审、一般讨论、文件摘要的顺序分配字符预算，再按时间排序。这样早期长讨论不再先挤掉后来的实现异议。历史归档中指向 `#issuecomment-` 的重复 `review_comment` 仍按一般讨论处理，不通过改类型抬高优先级。该顺序不判断评审结论真假，也不区分评论者是否机器人。

同一 PR 的多个事件仍各自占用批次预算，跨事件共享材料尚未实现。真实样本、剩余缺口和验证结果见 [A7 自动来源实验](../../agent-loop-auto-research-20261102.md)。公共 `PreparedInput`、`EvidenceAttachment` 和离线示例接口未变；回归场景为 `test_inline_review_survives_long_earlier_discussion`。

## 论文高价值阶段交接

启用 --paper-high-value-screen 后，SearchEvents 的 PreparedInput 先交 PaperHighValueScreen，再进入 AnalyzeEvents。原 PR screening 和摘要附件契约保持；论文方法及实验材料使用独立版本绑定。见 [PaperHighValueScreen](paper-high-value-screen.md)。
