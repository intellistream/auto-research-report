# 已交付 Card 的日报组装接口

核对日期：2026-11-06。可执行定义：[daily_report.py](../../src/sage_vllm_daily/contracts/daily_report.py)、[report_sections.py](../../src/sage_vllm_daily/contracts/report_sections.py)。当前输入 `daily-report-input/0.2`，报告 `daily-report/0.4`，冻结响应 `daily-report-responses/0.3`。历史输入 0.1、报告 0.3 继续读取，不把历史合并分类自动映射成新版分类。

## 上游一级分类

当前 `ReportSectionAssignment.taxonomy_version=inference-v2`，分类策略 `stage-role-v5`。前八章顺序不变，正文栏目依次为 startup_model_prep、request_scheduling、prefill、pd_cache_handoff、decode、speculative_decoding、output_return、resource_reclaim、papers。最后三章为“九 输出返回与状态更新”“十 资源回收与缓存保留”“十一 论文”。一、二章仍由程序组装。

响应、流式交付及相应状态更新归 output_return；结束或取消后的释放、清理及缓存保留策略归 resource_reclaim。兼涉两者时由上游按主要改动职责单选，以原始来源支持主要职责；依据不足时保留 null / needs_review。报告按交付分类分章，不调用分组模型重选一级类。

旧 inference-v1 的 output_reclamation 仍可读，不能直接改成任何一个新版 ID。`SectionClassifier.verify(card)` 检测旧协议，丢弃旧候选的确认效力，重新从原始证据提议并独立核查；仅核查通过时由程序签发当前摘要绑定的凭据。原 assignment 连同旧凭据保留在 `previous_assignment`，原始正文、来源及 Card 审查结果不变。提议失败、证据不足或核查失败仍为待确认；在原 Card 上仅替换 ID 或版本会使原凭据失效。报告不自动调用此升级步骤；需要新格式的历史卡先在上游执行该明确升级路径。`ReportProfile.inference(taxonomy_version="inference-v1")` 可用于历史结构报告，新生产入口默认 inference-v2。

Schema：[历史 v1](../../schemas/report-section-v1.schema.json)、[当前兼容模型 v2](../../schemas/report-section-v2.schema.json)。Card v1/v2 指事实模型版本，与分类协议版本独立。

## 展示内容格式

生产输入独立保存 `display_content`，原 Card 的 `report_content`、证据、审核和来源保持完整。旧合成输入的展示对象仍可从 `report_content` 读取。转换历史输入时新增独立展示投影，不覆盖原对象。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| chapter | 固定枚举 | startup / scheduling / prefill / pd_transfer / decode / speculative / output_return / resource_reclaim / papers；旧 output 仅用于读取历史 |
| title_zh | 非空字符串 | 最终中文展示标题；补全失败时为“中文标题暂未生成” |
| original_title | 可选非空字符串 | 当前输出必填；独立保留原始题名，不拿英文回退充当中文完成 |
| title_status | reused / generated / failed | 当前输出必填；沿用已有合格中文、已生成并核对、补全失败 |
| title_error | 可选非空字符串 | 失败安全代码，不保存模型异常正文 |
| body | 可选非空字符串 | 完整交付正文，存在时优先采用 |
| body_source | 可选枚举 | assembled_report_content / analysis_projection |
| problem / optimization / effects_and_limits | body 不存在时均必填 | 三段展示正文，保留已有数字、条件和限制 |
| source_links | 非空数组 | label 与 HTTP(S) url，禁止嵌入凭据 |
| diagram_nodes | 唯一位置数组 | 已确认工程条目恰好 `[chapter]`；论文及待处理条目为 `[]` |

程序复用 PR35 的 reader_view 标题生成及 `validate_entry_prose` 检查。已有合格中文直接使用；正常润色已产生且通过检查的 title_zh 直接保留。生成失败、标题单独被拒、旧正文模式、独立 JSON 输入及没有 Card 的待处理条目，只补缺少的标题。标题专用生成只返回 title_zh，复用独立标题忠实性核对，不返回或重写正文，不改变 Card 审查结果。分组模型不承担翻译。待核查且被审查暂缓显示的测量结果沿用主线PR36的固定“现有结果与适用条件仍待核对。”，不接受润色将其改成来源没有实测。

仅允许符合既有中文、长度、格式和数字来源规则的标题。无法补全时保留原题与失败代码，Markdown/Word 明确说明标题未完成；report.json、归纳使用同一个最终展示字段。每批写入 `titles.json` 和 diagnostics.titles，manifest.title_failures 及 checks.chinese_titles 记录完成情况；任何标题失败使运行状态为 partial_draft，即使 PR 清单全部已收录也不计作完成。占位不代表中文标题生成成功。

## 身份、章节和图编号

[adapter.py](../../src/sage_vllm_daily/daily_report/adapter.py) 读取身份：v1 来自 event；v2 来自 card_id 与 origin。PR 工作身份 `github:<repository>#<pr_number>`；论文 `paper:<identifier>`。Card ID 与工作身份均须唯一。原生产选卡仍由 compose_report 做事件链去重，已交付批次不在组装时合并工作。

正常合入清单入口和独立 cards.jsonl 入口共用章节到图位置的一一映射。新版输入拒绝空位置、跨位置或多位置的已确认工程条目；待处理和未审核预览明确标记 needs_review，不填执行图；论文只生成 P 编号并进入第十一章，不填执行图。程序按章节、稳定身份及规范化组序编 A/V/P 连续编号，已确认工程编号跨全图恰好一次。母版已有两个独立末尾节点，无需重画。

历史输入0.1允许读取旧图声明；生成新版时，未变动的一级类别可确定性投影成唯一图位置并保留原声明。旧 chapter=output 无论旧图声明为何，均以 `legacy_section_upgrade_required` 明确结束，必须提供经上游升级后的新分类，不能用旧图位置伪造分类核查。历史 report/0.3 保持原章名、图声明及渲染读取。

## 输入与模型交付

输入信封保留 day、synthetic、coverage_notice、cards、可选 pr_outcomes 和 pending_cards。synthetic 必须有覆盖说明。生产入口将 collection_notes 原样并入 coverage_notice 并在报告开头显示；collection_complete=true 仅表示交付范围内采集完成，不能丢掉节选、归档或指定PR范围。cards 是原始对象数组；display_needs_review 只标记未审核预览的投影，不能赋予审查通过身份。当前投影和信封 Schema 位于 [examples/daily-report](../../examples/daily-report/README.md)。

程序先按工作身份排序，再每章调用一次分组模型。工程章返回 `{"intro":"当天单段导语","groups":[{"title":"动态二级标题","card_ids":["当前章标识"]}]}`；空章不调用，论文只返回 intro 与空 groups。模型不返回一级类、正文、编号或图位置。程序检查覆盖、唯一性、引用合法性与输出格式；组内按身份、组间按最早成员身份排序。分组语义规则见 [grouping.md](../../src/sage_vllm_daily/daily_report/grouping.md)，结构通过不等于语义质量已验证。

归纳单独接收最终章节、最终中文标题和展示正文，排除待处理条目，不接收模型二级组名。模型返回完整中文纯文本，Markdown 整体插入，Word 按空行成段；程序只检查基本格式，不增加归纳模型复核。分组、归纳与标题补全均自动运行，没有日常人工审批节点。

## 输出与兼容

`report.json` 保存十一章、最终中文标题、原题及完成状态、正文与来源、编号和八位置编号表。原 Card 完整保留在 cards.jsonl / input.json，展示投影在 normalized-cards.json。responses.json 可选 entry_prose 和独立 entry_titles，保存已生成的标题、分组与归纳并绑定规范化输入哈希；输入变化时拒绝重放。旧响应0.3的形状仍能读取，但旧输入哈希及旧合并章分组不能冒充当前输入的响应。

最终输出 Markdown、原生可编辑 Word、flow.svg/png；程序核对文本、链接、字体声明、图图片字节及编号。页面排版由开发验证另外渲染检查，运行时记为 not_checked_by_runtime。成功状态 completed_program_checks 仅表示程序检查完成，始终记录 semantic_quality=not_assessed；待处理、正文失败和标题失败分别记录。未包含自动发布或周期任务。
