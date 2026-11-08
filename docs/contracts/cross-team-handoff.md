# 三组交接约定 v1.0

核对基线为 [main@0accdd0](https://github.com/intellistream/auto-research-report/tree/0accdd01601ffd2eb9d032f661ccf740d01a099b)。分组和职责依据 [#41](https://github.com/intellistream/auto-research-report/issues/41) 与 [#40 草案 d0c6a14](https://github.com/intellistream/auto-research-report/blob/d0c6a14d91bfe717c5c6ba8240a58a3addfb6835/docs/project-baseline.md)。v1.0 是 #48 交接说明的版本，各产物沿用自己的 Schema。以下分别标记基线行为、#48 的组稿绑定增量和 #58/#60 的待合入回执。三组可用同一离线样例联调，真实数据接入按各段门槛验收。

## 三段交接

| 提供方 → 接收方 | 主干产物和版本 | 接收条件与用途 |
| --- | --- | --- |
| 采集组 → 首次分析（采集组）→ Agent 组 | 已验证的 [CollectionBundle 1.0/1.1](collection.md) 归档。线上初筛另存 `selection-plan.json`（无独立 Schema）。[PreparedInput → AnalyzedBatch 1.0](stages.md) 交付活动、PR subject、首轮证据、缺口、遗漏、初始 Card 与分析失败。 | 回放校验归档的版本、哈希与原始响应，核对日报窗口。分析输入以 `subjects` 为准，历史快照回退到 `events`。每个分析单元必须有一张初始 Card 或一条 `AnalysisFailure`。发现不全时停止生产路径，完整发现但部分详情失败可走合并日报的部分交付。 |
| Agent 组 → 报告生产 | [ReviewedBatch 1.0](stages.md) → `cards.jsonl`、`analysis-failures.json`、`writing-audit.json`。Card 携带审查终态、`report_section`（`inference-v2` / `stage-role-v5`）、`report_content`（1.0）及原始证据。合并日报另有 `pr-inventory.json`，#48 由父运行登记其预期 SHA-256。 | 以 Card ID 绑定写作回执、当前输入及正文。清单绑定日期、采集 manifest 摘要、Card 文件摘要和分析失败。分类未确认、有效的正文失败回执进入待核查。已选正文缺凭据、摘要不符或身份冲突时终止组稿。详见 [正文与证据契约](agent-report-handoff.md)。 |
| 报告生产和采集组 → 网站组 | `daily-report/input.json`（`daily-report-input/0.2`）为组稿审计输入。网站阅读消费 `daily-report/report.json`（`daily-report/0.4`）、`manifest.json`（`daily-report-run/0.1`）的白名单投影及同版本图与下载文件。覆盖详情关联 `candidate-outcomes.json` 与归档发现台账或日期诊断，证据详情关联已验 Card 来源。 | 服务器侧按清单核对产物，再以 `work_id` / `card_id` 关联。正文以最终 `DisplayCard.content` 为准，按既有顺序、条件和段落渲染。`report.pending_prs` 仅含待核查 PR，`candidate-outcomes.json` 统计本次报告清单内的结果。旧五栏 `StructuredReport` 与十一章 `DailyReport` 同名文件需按版本分流。详见 [日报展示契约](daily-report.md)。 |

SearchEvents 负责日窗口发现、初筛、按需取材和首次分析准备。SearchAgent 接收审查环路发出的定向证据缺口，补查结果带来源回到 ResearchAgent 修订、再审；候选发现和相关性筛选留在上游。写作组装形成可展示的正文及其凭据，组稿再生成展示字段、分组和归纳。网站直接渲染最终结果，分类、组稿和引用校验在生产端完成。

### 字段与稳定身份

| 粒度 | 必须交给消费方的身份和连接字段 |
| --- | --- |
| 运行与日期 | 上游 `CollectionBundle.run_id` / manifest SHA-256，父运行 manifest 的 `run_id`、`report_date`、`collection_run_id`、`source_sha256`。子日报 manifest 有输入与产物 SHA-256，使用父运行或可信导入记录关联。日报窗口为 Asia/Shanghai 的 `[day 00:00, day+1 00:00)`，使用合并时间；`activity` 和旧 snapshot 仅按各自声明范围消费。 |
| 候选 PR | 最小主键 `(repository, pr_number)`，归档 `record_id = github:pull:<repository>:<number>`。携带原题、链接（可由主键构造）、日期观测及其查询/响应 ID、筛选决定与原因（无回执保留未知）、取材状态。主干 plan 行另有 `number`、`labels`、`body`（最多 1800 字符）、`body_truncated`、`body_sha256`、`date_scope`。plan 无独立哈希绑定，归档回放本身无法还原筛选理由。 |
| 分析输入与 Card | `PullRequestSubject.subject_id = record_id`，含活动列表和各自 `event_id`、选定版本 `base_sha/head_sha` 与可缺失的 patch 覆盖。`PreparedInput.evidence[].event_id`、`AnalysisFailure.event_id`、`PRCandidate.event_id` 在此路径承载 subject ID；历史快照仍用源事件 ID。v1 Card 的 `card_id` 来自上述分析单元，v2 用显式 `card_id`。 |
| 证据定位 | `EvidenceAttachment` 提供 `record_id`、`material_id`、可用的 `response_id`、文本 SHA-256、`item.item_id/locator/text/retrieved_at/truncated`，以及可选的原文片段位置。`Material` 和 `RawResponse` 保留原归档定位及时间。`report_content.spans[].source_refs` 用 `source_id + quote` 连到 `packet.sources` 与 `evidence_items[].item_id`。取结果句同时保留关联条件和边界。筛选理由和筛选引用用于路由审计，证据进入 Card 前仍经过独立取材校验。 |
| 网站展示与论文 | PR 的 `work_id = github:<repository>#<number>`，论文用独立 `origin.kind=paper` 的 `identifier` 与 `version`。展示 `work_id=paper:<identifier>`，跨版本追溯另保留 `origin.version`。待核查展示可以没有原 Card，例如详情失败，按 `work_id` 关联回执。A/V/P 编号仅用于当前报告展示。 |

## 状态矩阵

| 维度 | 主干可读取 | #58 / #60 收敛后的约定 |
| --- | --- | --- |
| 日期准入 | 合并搜索索引与详情是不同观察。只有快照中当天的 `merged` 事件进入首次分析。主干 `merged_pr_inventory` 仍可包含未核实的索引行，有冲突时可能直接拒绝组稿。 | #60 以详情时间为准。`confirmed_in` 进入当日合并清单，`confirmed_out`、`index_only_in`、`index_only_out`、`unresolved` 分开落诊断。已观测未证实的行保留在候选台账。 |
| 发现与取材完整性 | 读 `CollectionBundle.status`、`source_outcomes`、查询状态、`failures`、`discoveries[].resolution`，并单独读 `complete_merge_discovery`。分析取材再看 `evidence_gaps`、`omitted` 与截断标记。 | #60 台账提供候选、日期和覆盖账。发现完整、详情或证据完整、筛选输入完整度各自记录；每个状态轴单独计数。 |
| 相关性与筛选执行 | `verdict` 为 `relevant / irrelevant / uncertain`；主干模型异常可回退为 `uncertain` 并留下失败检查点，但 verdict 无独立执行状态。旧归档可只提供策略选择结果。 | `verdict` 与 `outcome` 正交，详见下表。没有回执时保持未知。 |
| 首次分析 | `cards` / `analysis_failures` 互斥且覆盖所有分析输入。允许部分交付的运行携带成功卡和失败行，硬失败留下 `.failed/analysis.json`。 | #58 每个已进入分析的单元有 `succeeded / failed / reused` 回执。未进入分析的候选继续由采集/筛选状态解释。 |
| 环路终态与分类 | Card 的 `final_status` 为 `pending / passed / escalated`，`review_status` 单独记录；`report_section.status` 为 `proposed / confirmed / needs_review`，也可缺失。已确认分类须核对 `verification` 的输入绑定；旧记录按历史规则读取。 | 沿用。待核查条目临时填图时以 `location_basis` 记录由来，保留 `needs_review`。图位置与分类确认独立。 |
| 正文与凭据 | `writing-audit[].status` 为 `written / reused / failed / skipped`。前两项要求正文和凭据绑定，`failed` 需有错误码并降为待核查；上游已选正文的凭据缺失或无效时停止组稿。 | 沿用，正文写作失败不回填为筛选或取材失败。 |
| 报告、审核与发布 | 父运行 `draft_ready / partial_draft / daily_report_failed`，子日报 `completed_program_checks / complete_with_pending / partial_draft / no_cards / failed`。另读 `semantic_quality=not_assessed` 和审核状态；自动审查与人工发布独立。 | 只读预览保留程序状态、覆盖和待核查信息。人工发布状态待授权来源提供。 |

各阶段分别对账，按运行和 `record_id` 关联：

| 分母 | 互斥分项 |
| --- | --- |
| 发现台账 | 已确认在窗、已确认窗外、日期未核实（含仅索引观察）。只有所有配置仓库完成发现且台账为零，才显示真实空结果。零确认但有台账行时，展示日期诊断。 |
| 首次分析输入 | 成功、复用、失败。未进入分析的候选通过日期、筛选或取材状态解释。 |
| 报告清单 | 收录、待核查、排除。基线投影可含日期未核实项。#60 的当日清单仅包含已确认合并，其他候选由日期诊断和台账提供。 |

无产物、未运行、部分结果和空结果分别呈现。网页以日报条目和最终分组渲染阅读视图。现有 `input.json` 的 `display_provenance.unit_ids` 提供组稿字段到来源单元的映射，`report.json` 自身提供整卡来源链接。#53 在服务侧校验能落到最终字段的引用；组稿后的文案或待核查项缺少对应映射时，只显示已核实的整卡来源及其边界。原 Card 的字符偏移仅用于原正文。

## 筛选回执收敛约定

采用 [#58@fbcd5c1](https://github.com/intellistream/auto-research-report/commit/fbcd5c10cf4767a4aade7cf9830c8301dda1d7ab) 的单一 `ScreeningReceipt`。归档全量回执存 `request.sources[].screening_receipts`，首次分析只接收与 `analysis_inputs()` 一一匹配的保留项 `PreparedInput.screening`。核心必填字段为 `record_id / verdict / reason / input_sha256 / policy_version`，`stage` 默认为 `initial`，保留 `bounded_review` 供后续接入。模型路径携带 `prompt_sha256 / model / inference_sha256`。选择清单是结果索引，独立重放以归档为准，传入外部 plan 必须核对同一候选及决定。

[#60@a5a1980](https://github.com/intellistream/auto-research-report/commit/a5a1980298e1948aa92088bbeccd673259380e49) 在同一回执上增加可选 `outcome / citations / object / action / gap / material_state / input_rule_version / attempt`。新生产回执显式写 `outcome`、输入规则版本及 `material_state`。引用由程序从归档输入解析为 `segment_id / quote / start / end / sha256`。无完整来源依据时保留 `source_unknown` 或实际观察到的缺失、截断等状态。生产排除还要求回执引用可定位，并支持该次排除。无引用的 `custom-*` 测试或替代筛选器例外仅在其受控范围消费。

| 组合 | 下一步 |
| --- | --- |
| `judged + relevant` | 日期已核实则按需取材并送分析。 |
| `judged + irrelevant` 且排除依据有效 | 可自动排除，保留回执和来源定位。需要确认改动范围的结论（如仅文档）须有足够材料；截断、仅模板或来源未知无法支撑排除时保留候选。 |
| `judged + uncertain` | 保留；记 `gap`，供有界复核或待核查。当前分支的有界复核尚未接线。 |
| `failed` 或 `budget_stopped` | 保留；独立报告执行失败或预算停止。输出校验失败可写 `uncertain + failed`。 |
| `legacy_unknown` 或缺回执 | 保留未知。历史归档的选择结果按原策略重放，新的生产覆盖和诊断不得据此显示已验证排除。 |

日期未核实的保留项先进入日期诊断；确认合并日期后才进入当日 PR 分析。#60 的 `candidate-ledger-v1` 是从归档重算的覆盖视图，台账文件、manifest 摘要和文件哈希一起验收。锁定回执消费语义前，需让台账的 `disposition_of` 和 `report_diagnostics` 与 `receipt.excludes` 同步。固定提交中两处仍可按裸 `irrelevant` 显示排除，台账还把策略跳过归为 `screened_out`。验收要覆盖 `legacy_unknown + irrelevant`、`failed + irrelevant`、历史 `selected_records` 与无回执策略跳过，分别保留原选择动作和相关性验证状态。

#58 的 `analysis-receipts.json` 随运行归档。回执以 `event_id`（本路径为 subject ID）绑定 `input_sha256 / analysis_fingerprint`，附用量，失败才附 `error_type / retryable`。复用前须按当前材料和路由上下文重算每项输入摘要，与历史回执及策略指纹分别匹配。缺旧回执或错配的卡片需要重新分析；自动重试依据 `retryable`，人工重跑要记录新的运行身份和原因。首次分析成功与 Agent 审查通过各自记账。

## 接收与隔离

- 采集端回放仅接受支持版本；路径越界、缺文件、哈希不符、归档与重算记录不一致时拒绝。筛选证据不足或未取到详情时保留缺口。只剩旧 plan、旧快照或旧选择结果时明确标出兼容模式。
- 合并日报由父运行从已回放归档产生清单，并传递 `expected_pr_inventory_sha256`。组稿先核对清单字节，再核对日期、Card 摘要和分析失败；清单缺失或摘要错配在输入阶段失败。独立重放通过 `--expected-pr-inventory-sha256` 传可信父运行记录中的值。子 manifest 的 `pr_inventory_status` 为 `bound / unverified / not_supplied`，分别表示已绑定、兼容清单和未提交清单。`strict_writer` 表示写作凭据模式，覆盖绑定由 `pr_inventory_status` 单独表达。
- 严格报告入口用当前 Card 校验写作回执。有效失败回执保留待核查条目；缺失、过期、重复或未知凭据终止本次组稿并落安全失败状态。旧 `--allow-legacy-analysis` 输出仅用于兼容诊断，typed input 适合离线样例与预览。
- 网站侧从可信运行记录核对日报版本、运行来源、日期及 `manifest.artifacts` 的哈希。合并日报的生产覆盖还须核对父子清单摘要一致、归档来源匹配。未知版本、哈希冲突、`.pending`、失败目录进入隔离。合成、样例、legacy 或来源未证实产物仅进入明确标记的预览。页面只接收白名单字段；原始诊断、模型响应、异常、认证信息、绝对路径和未授权的原始材料留在受控侧。展示来源链接使用无凭据的 HTTP(S) 地址，网页按安全文本或净化后的 Markdown 渲染。

### 复审反例与接入门槛

| 反例 | 负责与承接任务 | 验收预期 |
| --- | --- | --- |
| 截断或来源未知的材料带有可定位引文；旧回执或失败回执带 `irrelevant` | 采集组，#38 / #60；#49 对账 | 材料无法支持排除时保留候选和缺口；台账、报告诊断与选择规则一致。在线与归档重放给出相同结果。 |
| 旧分析回执摘要错配或标记不可重试 | 采集组首次分析提供方与 Agent 组共同验收，#8 / #58；#50 核对交付 | 错配的旧 Card 不标 `reused`；不可重试项保持失败，人工重跑可追溯。 |
| 已绑定的清单缺失、清单中的采集摘要被替换 | 报告生产接收方，#48 回归，#12 / #13 维护 | 首轮与独立重放在组稿输入阶段拒绝，保留上游产物及失败码。 |
| 发现完成、零确认但有候选；或页面缺最终字段的来源映射 | 采集组、网站组与报告生产接收方，#49 / #51 / #53 | 展示发现与日期诊断；字段级与整卡来源分别标注，运行来源和版本明确。 |

#48 的签收依据为当前契约与合成 fixture。新回执、真实模型和网站的运行验收在上表承接任务进行；各接入门槛独立记录。

## 评审与并行

| 待确认事项 | 决策者 | 影响与阻塞范围 |
| --- | --- | --- |
| `ScreeningReceipt` 增量和台账状态、旧档回放 | 采集组（明轩、世文）与 Agent 组共同评审；#58 / #60 提供方确认字段兼容 | 阻塞新回执的真实串联；主干样例可先联调。 |
| 报告生产接收责任与集成协调人 | 项目负责人会同三组 | 阻塞真实日链签收和异常归口；各段接口测试可并行。 |
| 网站使用者、访问范围、待核查条目可见性及填图策略 | 网站组（曹哲）提出，项目负责人确认 | 阻塞真实数据接入和页面定稿；只读合成原型可先行。路由和技术栈归 #45。 |
| 质量、成本与时限阈值 | 项目负责人和采集、Agent 组 | 阻塞真实语义质量和运行成本验收；保留离线验证结果。 |
| 人工审核、发布职责和授权来源 | 项目负责人确认责任人与权限 | 阻塞正式发布；程序检查、草稿交接和受控预览可继续。 |

分组认领记录沿用 #41。采集组提供归档、筛选和初始分析，Agent 组（李昶吾、王子澳、张睿诚）接收初始卡并提供审查、证据及写作回执，网站组接收已生成的展示和覆盖产物。报告生产交接签收、个人节点分工和三组验收签字待登记。各接收组按[同一套离线样例](../../examples/cross-team-handoff/README.md)核对正常项和关键失败项，以对应基线、命令、样例及结果记录签收。
