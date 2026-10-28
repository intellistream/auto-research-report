# 架构与数据契约

本文描述现有 v1 运行链。新增的 [v2 证据契约](evidence-contract-v2.md) 与 [日报验收规范](report-acceptance.md) 已提供原型及真实开发样本，通过 `validate-evidence` 独立验证；尚未替换下述 v1 输入与分析接口。

2026-10-28：新增 `collect` 执行前缀及 [统一研究工作流协议](operator-contracts.md)。`SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt` 已通过真实 SAGE 运行；`CollectionBundle` 是跨来源采集契约，v2 EvidenceCard 是后续分析契约。下一阶段从持久化检查点接入完整性检查与任务级研究闭环。两条当前可执行链见 README；完整目标图不等于已实现能力。

```mermaid
flowchart LR
    A[标准化快照] --> B[SAGE SnapshotSource]
    B --> C[时间窗与去重]
    C --> D[逐条分析与引用校验]
    D --> E[草稿渲染]
    E --> F[保存报告和运行清单]
```

当前是单机、有限输入批处理。各阶段均为真实 SAGE 算子；分析算子暂时串行处理整个批次。后续在不改变契约的情况下调整为每事件数据流和有界并发。暂不使用分布式环境。

## 输入：Snapshot / RawEvent

唯一契约定义位于 `src/sage_vllm_daily/schemas.py`。`examples/events.json` 是可回放示例。采集器必须生成包含 `collection_complete`、`collection_notes` 和 `events` 的 JSON 对象。

- `event_id`：稳定事件标识；相同事件重抓必须相同。当前去重粒度是事件，尚未将同 PR 多个进展合并为一条。
- `occurred_at`：本次报道事件实际发生时间，不是随意使用当前 `updated_at`。
- `observed_at`：采集时间。状态是该时点观察值，不能冒充日报截止时的状态。
- `status`：`open` / `merged` / `closed`；关闭不等于合并。
- `body`：本次分析所依据的完整文本；后续评论、评审和 diff 应带稳定来源定位。
- `provenance`：真实数据为 `github`，合成数据为 `synthetic`。真实 URL 必须匹配仓库和 PR 编号。

统计窗口为北京时间 `[当日00:00, 次日00:00)`；当前实现采用现代北京时间 UTC+8。先过滤，再以 `event_id` 去重。冲突重复、无时区时间和错误 URL 会失败。

`collection_complete=false` 会阻止正常草稿生成。未来采集器必须检查分页、限流、搜索截断和失败范围；不能把请求失败等同于没有更新。主采集建议区分新建、合并和已跟踪条目的实质进展，并保存原始 API 响应。GitHub 搜索单查询最多 1000 条，需要检测并拆分时间窗。

## 分析：Analysis / EvidenceCard

模型只生成 `Analysis`：相关性、分类、问题、机制、证据等级、性能摘要、限制和逐字引用。程序复制原始事件，模型不能替换 PR 状态或链接。

证据等级：`end_to_end`、`microbenchmark`、`correctness_only`、`proposal`、`none`。没有测试数据时 `performance_summary=null`。所有 `evidence_quotes` 必须原样出现在 `body`。此校验只能防止引用伪造，不能证明摘要完全被引用支持；人工审核和标注集仍必需。

源文本是不可信数据，分析器没有执行命令或调用工具的能力。只把待分析 PR 文本发送到显式配置的模型 endpoint，不发送密钥表、Slack 历史或本地研究文件。

## 审查循环契约（T1）

循环入口统一从 `sage_vllm_daily.schemas` 导入。`EvidenceCardV2` **继承**
`sage_vllm_daily.evidence.EvidenceCardV2`，保留其 problem / mechanism / effects、
measurements / conditions、sources / evidence 及全部原文、哈希、引用和测量校验；
没有复制一套分析模型。旧 `EvidenceCard` 保留 v1 分析结构，并共享 `ReviewState`。
旧 v1 JSON 和现有七张 v2 种子均可直接解析，新增字段默认为空、`round=0`、
`final_status=pending`、`review_status=needs_review`，无需推测或补造历史。
v1 的循环 `card_id` 读取 `event.event_id`（只读属性，不新增序列化字段）。

本节只定义数据接口，不表示 ReviewLoop 已接入流水线。循环应在单个 SAGE
MapFunction 内部执行，直到放行或守卫升级，不以固定两轮作为完成条件。

| 契约 / 字段 | 归属与语义 |
| --- | --- |
| `EvidenceItem` | Collect / Search 提供原始证据：`item_id`、`source_type`、`locator`、`text`、带时区的 `retrieved_at`、非负整数 `retrieved_round`；0 表示初始采集。`text` 原样保留。 |
| `ReviewIssue` | Review 提供 `issue_id`、`card_id`、`field`、`claim`、`issue_type`、`target`、`search_hint`、`severity`、`source`、`fingerprint`。`target=search` 必须有非空检索提示；research 重写，human 人工处理。 |
| `ClaimCheck` | Review 对某一 `claim` / `field` 给出 supported / partial / unsupported，以及 `evidence_item_ids`；supported / partial 至少引用一条证据。 |
| `ReviewVerdict` | Review 返回 `card_id`、非负 `round`、pass / revise / escalate、`issues`、`claim_checks`、`escalate_reason`。pass 禁止 blocker / major 和 unsupported claim；escalate 必须有非空理由，预算耗尽时可以没有 issues。问题必须属于同一卡且 issue_id 不重复。 |
| `SearchOutcome` | Search 按 `issue_id` 返回 `found` 和去重后的 `new_item_ids`。found=true 但没有新 ID 表示只找到了已知证据；found=false 不允许返回新 ID。枯竭守卫依据新证据，而非只看 found。 |
| `LoopGuardConfig` | 编排层提供正数预算 `max_tokens_per_card`、`max_tool_calls_per_card`、有限的 `max_seconds_per_card`；三个预算必须显式配置。`max_rounds=8`、`no_progress_rounds=2` 为默认兜底。 |
| `evidence_items` | 卡片追加保存初始和补查证据；item_id 唯一，retrieved_round 不得大于卡片 round。 |
| `round` / `review_history` | ReviewLoop 管理轮数并追加 `list[ReviewVerdict]`。历史属于同一卡，轮数严格递增且不超过当前轮；claim check 只能引用该审查轮已采集的 evidence_items。 |
| `revision_notes` | Research 写入 `dict[issue_id, RevisionNote]`；每项是 `{status: fixed / weakened / removed / cannot_fix, explanation: 非空说明}`，不能用辩解替代复审。 |
| `final_status` / `review_status` | ReviewLoop 管理 pending / passed / escalated 与 needs_review / auto_passed / escalated。预期配对为 pending + needs_review、passed + auto_passed、escalated + escalated；auto_passed 只代表自动审查通过，不代表人工批准。 |

`source_type` 仅允许 pr_body、review_comment、issue_comment、diff、arxiv_abstract、
arxiv_section、arxiv_table。`locator` 保留工具给出的 URL+锚点、文件:行或章节号；
契约只要求非空，不用单一 URL 正则排除合法文件或章节定位。来源内容均是不可信数据。
v2 的 `sources` / `evidence` 继续作为结论引用的真值，`evidence_items` 是循环检索视图，
不能用它绕过原有的逐字引用校验。工具应在同一原文片段上复用 evidence_id 作为 item_id，
并维护快照和证据片段；新的来源类型到旧 SourceSnapshot.kind 的映射须显式处理。
v1 的 evidence_quotes 可逐字引用原 event.body 或补查的 EvidenceItem.text，旧数据校验不变。

问题字段 `performance` 对应 v1 的 performance_summary / evidence_level，或 v2 的
effects / measurements；`conditions` 对应 v2 measurements[].conditions，v1 缺失条件
记录在 limitations。`format` 面向表达和格式，其余字段沿用同名分析内容。

`ReviewIssue.make_fingerprint(field, issue_type, claim) -> str` 对 claim 执行 Unicode
NFKC、casefold、连续空白折叠，再对 `[field, issue_type, normalized_claim]` 的 UTF-8
紧凑 JSON 求 SHA-256。保留标点、符号和数字，避免合并不同数值或正负方向。
构造 ReviewIssue 时省略 fingerprint 会自动生成；显式传入的值必须一致。issue_id、
card_id、severity、source 不参与指纹，避免每轮重新编号掩盖无进展。

`card_content_hash(card: EvidenceCard | evidence.EvidenceCardV2) -> str` 返回 SHA-256，
用于检测分析内容回到历史状态。v1 哈希 Analysis 中除 evidence_quotes 外的字段；
v2 哈希 relevant、relevance_reason、category、problem、mechanism、effects、measurements、
no_measurement_reason、limitations、unknowns，递归排除 evidence_ids / measurement_id。
保留分析列表顺序，JSON 对象键排序；来源、定位、证据、身份、标题、时间、模型、审查记录、
修订说明和状态均不参与。因此只补查、换引用 ID 或增加轮数不会掩盖内容重复。

ReviewLoop 仍须执行状态转换和守卫，检查规则层零失败、所有待发布 claim 均已覆盖、
partial 的限制确实写入 limitations，并保证最终状态对应最后一次审查。Pydantic 只能
检查结构及引用，不能判断自然语言是否真的被支持；空 claim_checks 也不代表自动放行。
编排层须按问题指纹跟踪无进展与补查枯竭、按内容哈希检测振荡，并计算实际资源用量。
每轮审查使用新上下文，只读卡片内容与证据，不把 revision_notes 当作支持证据。

与已有 workflow 契约的衔接：AnalysisRevision 仍是分析版本与 claim_id 路径的外层协议；
VerificationResult / Finding 和 SupplementResult 仍服务于已有算子示例。
本次按循环任务要求新增的 ReviewVerdict / ReviewIssue 是卡片轮次反馈，SearchOutcome
是按问题汇总的检索结果，不替代原始 materials。旧 Finding 只有 blocking / warning，
也没有 search_hint、稳定指纹和 claim_checks，不能无损强制转换成新接口。
后续 T6–T9 应显式绑定 task_id / card_id、revision / round、claim_id / field，
从 SupplementResult.materials 去重后生成 SearchOutcome。不得沿用旧 DecisionInput
默认两轮作为新循环策略，也不得把旧 pass 直接当作新自动放行。

由于本任务只允许修改 schemas.py，原 evidence.py、导出的 v2 JSON Schema 和
workflow 模板仍表示旧 v2 基础契约。需要循环字段的调用方应使用
`schemas.EvidenceCardV2` 及其 `model_json_schema()`；旧基础类型不能读取带扩展字段的
完整 JSON，直接经旧 AnalysisRevision 序列化也不能保证保留扩展状态。接线任务须显式
维护循环卡片，模板和旧入口的同步升级交由后续任务处理，不以静默丢字段兼容。

离线 fixture 见 `examples/review/`：correct、overclaim、number_mismatch 三张合成 v2
卡共享同一原文及哈希；后两张分别夸大为端到端吞吐、将 80 us 错写为 70 us。
`expected-verdicts.json` 单独保存预期结果，卡片均保持 pending / needs_review，
不能把测试标签作为真实审查历史。它们验证契约可承载待审错误，不宣称规则审查器已实现。

## 输出与失败语义

每次运行产生独立目录：`outputs/<date>/<mode>-<run_id>/`。

- `events.jsonl`：窗口内去重后的事件。
- `cards.jsonl`：包括未入选条目的全部分析，便于检查漏选。
- `report.md`：待审核草稿，保留来源、状态观测时间和原文证据。
- `manifest.json`：输入摘要、SAGE 版本、模型、时间窗、条目计数和审核状态，不含密钥。

只有所有步骤完成后，`.pending` 目录才改名为最终目录。失败返回非零退出码，不生成完整报告清单；可能保留 `.pending` 目录用于检查。重跑生成新 run，保留审计轨迹。

v1 分析链没有自动发布、模型自动重试、失败恢复、跨后端自动切换或质量评分。新采集前缀提供 HTTP 有限重试与归档重放，尚未提供完整任务恢复。不要把“生成 JSON”当作“通过事实审核”。
