# 已交付 Card 的日报组装接口

核对日期：2026-11-08。可执行定义：[daily_report.py](../../src/sage_vllm_daily/contracts/daily_report.py)、[report_sections.py](../../src/sage_vllm_daily/contracts/report_sections.py)。当前输入 `daily-report-input/0.2`，报告 `daily-report/0.4`，冻结响应 `daily-report-responses/0.3`。开发阶段统一使用当前版本，不提供旧分类、旧输入或旧报告的读取和迁移。

## 上游一级分类

当前 `ReportSectionAssignment.taxonomy_version=inference-v2`，分类策略 `stage-role-v5`。前八章顺序不变，正文栏目依次为 startup_model_prep、request_scheduling、prefill、pd_cache_handoff、decode、speculative_decoding、output_return、resource_reclaim、papers。最后三章为“九 输出返回与状态更新”“十 资源回收与缓存保留”“十一 论文”。一、二章仍由程序组装。

响应、流式交付及相应状态更新归 output_return；结束或取消后的释放、清理及缓存保留策略归 resource_reclaim。兼涉两者时由上游按主要改动职责单选，以原始来源支持主要职责；依据不足时保留 null / needs_review。报告按交付分类分章，不调用分组模型重选一级类。

当前分类仅接受 inference-v2，核查凭据仅接受 stage-role-v5。初步分类和独立核查直接使用两个新类别；不保留旧合并分类枚举、旧版十章布局、自动升级路径或 previous_assignment 历史字段。无效的旧版本和字段由接口校验直接拒绝。

Schema：[当前分类 v2](../../schemas/report-section-v2.schema.json)。Card v1/v2 指事实模型版本，与分类协议版本独立；历史分类Schema仅作为原实验资料保留，不代表运行时支持。

## 展示内容格式

生产输入独立保存 `display_content`，原 Card 的 `report_content`、证据、审核和来源保持完整。合成输入的展示对象也可从 `report_content` 读取；新增独立展示投影，不覆盖原对象。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| chapter | 固定枚举 | startup / scheduling / prefill / pd_transfer / decode / speculative / output_return / resource_reclaim / papers |
| title_zh | 非空字符串 | 最终中文展示标题；补全失败时为“中文标题暂未生成” |
| original_title | 可选非空字符串 | 当前输出必填；独立保留原始题名，不拿英文回退充当中文完成 |
| title_status | reused / generated / failed | 当前输出必填；沿用已有合格中文、已生成并核对、补全失败 |
| title_error | 可选非空字符串 | 失败安全代码，不保存模型异常正文 |
| body | 可选非空字符串 | 完整交付正文，存在时优先采用 |
| body_source | 可选枚举 | assembled_report_content / analysis_projection |
| problem / optimization / effects_and_limits | body 不存在时均必填 | 三段展示正文，保留已有数字、条件和限制；一级章节已说明环节，不追加“环节定位/定位环节”第四行 |
| source_links | 非空数组 | label 与 HTTP(S) url，禁止嵌入凭据 |
| location_basis | delivered_chapter / title_hint / default_scheduling | 默认沿用交付章节；后两者为缺少上游分类时已有的标题提示/默认调度临时位置，仅用于展示 |
| diagram_nodes | 唯一位置数组 | 全部展示工程条目恰好 `[chapter]`，含待审核条目；论文为 `[]` |

程序复用 PR35 的 reader_view 标题生成及 `validate_entry_prose` 检查。已有合格中文直接使用；正常润色已产生且通过检查的 title_zh 直接保留。生成失败、标题单独被拒、旧正文模式、独立 JSON 输入及没有 Card 的待处理条目，只补缺少的标题。标题专用生成只返回 title_zh，复用独立标题忠实性核对，不返回或重写正文，不改变 Card 审查结果。分组模型不承担翻译。待核查且被审查暂缓显示的测量结果沿用主线PR36的固定“现有结果与适用条件仍待核对。”，不接受润色将其改成来源没有实测。

仅允许符合既有中文、长度、格式和数字来源规则的标题。无法补全时保留原题与失败代码，Markdown/Word 明确说明标题未完成；report.json、归纳使用同一个最终展示字段。每批写入 `titles.json` 和 diagnostics.titles，manifest.title_failures 及 checks.chinese_titles 记录完成情况；任何标题失败使运行状态为 partial_draft，即使 PR 清单全部已收录也不计作完成。占位不代表中文标题生成成功。

## 身份、章节和图编号

[adapter.py](../../src/sage_vllm_daily/daily_report/adapter.py) 读取身份：v1 来自 event；v2 来自 card_id 与 origin。PR 工作身份 `github:<repository>#<pr_number>`；论文 `paper:<identifier>`。Card ID 与工作身份均须唯一。原生产选卡仍由 compose_report 做事件链去重，已交付批次不在组装时合并工作。

正常合入清单、独立 cards.jsonl、结构化 JSON 和未审核预览入口共用章节到图位置的一一映射。全部已展示工程条目（包括 needs_review）必须恰好提供 [chapter]，拒绝空位置、错位置或多位置；论文只生成 P 编号并进入第十一章，不填执行图。程序按章节、稳定身份及规范化组序编 A/V/P 连续编号，所有工程编号跨全图恰好一次。needs_review 继续控制效果与边界末尾的「需要人工核查。」标记及归纳排除，填图不再以它为准，不改变原 Card 审查、分类核验或写作凭据。母版不变。

待处理投影优先复用 Card 或分析失败记录已交付的可用一级类，不要求其已确认才填图；没有可用分类时，保留已有标题线索规则，未命中时暂列调度章。location_basis 分别为 delivered_chapter、title_hint、default_scheduling；临时位置在图下逐号说明，并在 report.json、normalized-cards.json 和 diagnostics.diagram_locations 中可查。manifest.provisional_locations 统计后两类。默认 delivered_chapter 可省略序列化，不表示已确认或已核验。非待审核条目不得声明临时位置。程序不调用模型猜一级类，不生成分类凭据。结构化输入缺失 chapter 直接失败并保存 manifest/diagnostics；节点与章节不符同样失败，不静默漏条目。预览缺少一级类时继续保留 unclassified 明细及覆盖说明，不把这类未展示条目说成已填图。

输入仅接受 daily-report-input/0.2，报告仅接受 daily-report/0.4，章节与图位置直接按当前十一章检查。

## 输入与模型交付

输入信封保留 day、synthetic、coverage_notice、cards、可选 pr_outcomes 和 pending_cards。synthetic 必须有覆盖说明。生产入口将 collection_notes 原样并入 coverage_notice 并在报告开头显示；collection_complete=true 仅表示交付范围内采集完成，不能丢掉节选、归档或指定PR范围。cards 是原始对象数组；display_needs_review 只标记未审核预览的投影，不能赋予审查通过身份。当前投影和信封 Schema 位于 [examples/daily-report](../../examples/daily-report/README.md)。

程序先按工作身份排序，再每章调用一次分组模型。工程章返回 `{"intro":"当天单段导语","groups":[{"title":"动态二级标题","card_ids":["当前章标识"]}]}`；空章不调用，论文只返回 intro 与空 groups。模型不返回一级类、正文、编号或图位置。程序检查覆盖、唯一性、引用合法性与输出格式；组内按身份、组间按最早成员身份排序。分组语义规则见 [grouping.md](../../src/sage_vllm_daily/daily_report/grouping.md)，结构通过不等于语义质量已验证。

归纳单独接收最终章节、最终中文标题和展示正文，排除待处理条目。归纳只概括问题和改动方向，测量读数及量级留在条目正文。模型仍返回完整中文纯文本。实时模型组稿对章首导语和归纳增加独立事实核对，须引用程序分配的交付条目编号作为依据。核对失败时只替换对应导语或归纳，保留原分组与正文。

对于待核查且已有证据的 Card，程序为原始段落分配编号。原始证据优先取 PR 正文或论文摘要，总量上限 16000 字符。单独提取的至多六项来源事实仅作阅读提示，提取失败时直接核对原文。复核逐栏对照来源关系、草稿关系及来源编号。已通过的字段继续使用，失败字段依据原文局部重写并复核。格式检查通过的候选先接受事实核对，再简化未解释的术语。简写需复核，仍未通过时可保留有依据的中文描述及至多两个来自原文的必要名称，不能保留源码路径。无法保留可读且有依据的描述时显示自动核对未通过，运行清单记录具体原因。待核查状态、原 Card 和审查凭据保留。

## 输出

关系核对里，确认或否定稿件主张都必须引用原文。若审稿模型判断证据不足，允许同时留下空的 `source_quote` 和空的 `citations`，表示该项无法核实。整稿仍进入 `needs_revision`。理由末尾明确写出的结论与判定字段冲突时，程序拒绝这份回执。

论文 `--direct-reader-writing` 的来源核对回执新增 `paper_relations`，内部策略版本为 `paper-relations/1`，不改变 Card、阶段交接或报告信封版本。回执绑定 `source_sha256`、`fields_sha256`，包含 `sequence`、`attribution`、`comparison` 三项。每项保存完整 `display_quote`、精确 `source_quote`、带原文偏移的 `citations`、理由和 `supported / contradicted / not_established` 判定；后两项均使关系回执为 `needs_revision` 并阻止成稿。已知来源规则覆盖模型结论时，`rule_overrides` 单列模型原判和规则理由，不把规则命中算成模型成功识别。

旧论文直接写作检查点缺少该回执须重新核对，显式响应重放则明确拒绝；来源、稿件或原文定位改变时拒绝旧回执。失败 manifest 标记 `needs_review`，`review_paper_relations` 指向待处理的关系核对；证据计划和引用补丁绑定失败则使用 `repair_evidence_plan`。这些是诊断产物，不增加自动发布行为。

选证或论文关系绑定失败时，另以 `reader-binding-failures.json` 保存有界的结构化候选与所引来源编号、偏移和摘要，附原模型回复的 SHA256、长度及截断标记。记录沿用现有凭据过滤，不保存完整回复、提示、HTTP 内容或整段来源；`model.trace.jsonl` 仍只保存安全调用元数据。该诊断不构成回执，不改绑定判定、自动重试次数或预算；成功路径不增加此文件。

正文审稿选择了不连续的展示片段时，原 `unverified` 回执附 `display_span_diagnostics`，只保存可信展示目录中的片段编号、字段、偏移和失配类型；Trace 对应记录为 `reader_display_span_binding`。初审与原有协议重试分别保留各自诊断。所选片段、相邻失配及跳过编号均有数量上限，不保存正文、模型解释或回复。原失败代码、连续性判定、重试次数和费用累计保持不变；诊断不能作为通过凭据。

`report.json` 保存十一章、最终中文标题、原题及完成状态、正文与来源、编号和八位置编号表。原 Card 完整保留在 cards.jsonl / input.json，展示投影在 normalized-cards.json。responses.json 可选 entry_prose、entry_titles 和 pending_prose，分别保存正文润色、独立标题及待核查字段的最终替换。分组与归纳保存复核后结果，全部绑定规范化输入哈希；输入变化时拒绝重放。冻结响应使用当前 daily-report-responses/0.3；只允许与本批输入哈希和当前章节一致的重放。

最终输出 Markdown、原生可编辑 Word、flow.svg/png；程序核对文本、链接、字体声明、图图片字节及编号。页面排版由开发验证另外渲染检查，运行时记为 not_checked_by_runtime。成功状态 completed_program_checks 仅表示程序检查完成，始终记录 semantic_quality=not_assessed；待处理、正文失败和标题失败分别记录。未包含自动发布或周期任务。
