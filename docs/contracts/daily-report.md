# 已交付 Card 的日报组装接口

核对日期：2026-11-04。可执行定义：[contracts/daily_report.py](../../src/sage_vllm_daily/contracts/daily_report.py)。生产 Card 通过独立 `display_content` 适配接入，原 `report_content` 保持完整；见[生产接口](agent-report-handoff.md#2026-11-04-生产链集成)。以下旧字段格式继续兼容合成测试输入。

## 展示内容格式

旧合成输入在 Card JSON 上提供展示用 `report_content` 对象；生产输入使用独立 `display_content`，不覆盖真实 report_content。其他事实、审核记录、证据、版本和来源元数据保持原结构，完整随输入归档。这个新增对象集中提供上游承诺的展示信息，避免把旧 `mechanism`、`performance_summary`、限制列表重新改写为三段正文。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| chapter | 固定字符串枚举 | startup / scheduling / prefill / pd_transfer / decode / speculative / output / papers；直接决定第三至第十章，不由模型判断 |
| title_zh | 非空字符串 | 直接显示的条目标题 |
| body | 可选非空字符串 | 完整交付正文；存在时优先采用，不拆分或改写 |
| body_source | 可选枚举 | assembled_report_content / analysis_projection |
| problem | body 不存在时必填 | 问题原文 |
| optimization | 非空字符串 | 优化方法原文 |
| effects_and_limits | 非空字符串 | 效果与边界原文，已有条件和限制保持不变 |
| source_links | 非空对象数组 | 每项仅含非空 label 和 HTTP(S) url；不改写 URL，拒绝嵌入凭据 |
| diagram_nodes | 枚举数组，唯一；生产投影允许为空 | startup / scheduling / prefill / pd_transfer / decode / speculative / output_return / resource_reclaim；允许多位置 |

下列为 PR26 旧合成展示输入协议。生产 Card 先经过 `production_input` 选卡与去重，再交给此适配器；论文及无法确定细分位置的输出回收章不猜测图位置，允许空数组。

旧合成输入的 `chapter=output` 不能推导末尾两个图框中的具体归属，必须交付 `output_return` 和/或 `resource_reclaim`。论文正文属于 `papers`，图位置可以有多个工程环节；跨阶段引用由程序按这些明确位置生成。程序不补猜位置，不重新分析上游分类；没有可读取位置时以结构错误结束。当前模板沿用论文直接列 P 条目，不增加论文二级分组层。

完整可解析样例：[input.json](../../examples/daily-report/input.json)，含 7 个工程条目和 1 个论文身份示例，全部是合成材料。工程样例保留 v1 event/analysis；论文只演示现有 v2 `origin.kind=paper`、identifier/version/url 与 card_id 的最小身份投影，不声称是通过完整 EvidenceCardV2 验证的真实论文 Card。

## 集中适配边界

[adapter.py](../../src/sage_vllm_daily/daily_report/adapter.py) 是唯一读取上游形状的位置：

- v1：身份来自 `event.event_id`；工作身份来自 `event.repository` 与 `event.pr_number`。
- v2：身份来自 `card_id`；PR 工作身份来自 `origin.repository/pr_number`，论文来自 `origin.identifier`。版本仍在完整原 Card 中保存，不把不同版本自动合并。
- PR 工作身份为 `github:<repository>#<pr_number>`；论文为 `paper:<identifier>`。来源前缀由这两个现有 PR 仓库或论文 origin 决定，分别是 A/V/P，不由模型返回。
- 同一批 Card 身份和工作身份均须唯一。收到同一工作多版本时报告输入结构错误，不自行选版本、合并事实、筛掉 Card 或发起上游返修。
- 字段名和嵌套变化集中修改适配器。旧合成展示输入读取身份和 `report_content`；生产 `cards.jsonl` 经验证、选卡后读取独立 `display_content`，原 Card 的正文与审核字段不被覆盖。

输入信封为 `schema_version="daily-report-input/0.1"`、day（ISO 日期）、synthetic（布尔）、coverage_notice（显式字符串或 null）、cards（原 Card JSON 数组）。`coverage_notice=null` 表示交付方允许正常空章措辞；未知、不完整、节选等状态直接交付说明，程序不重新判断来源完整性。合成批次必须提供覆盖说明。输入不收人工审批状态；已交付内容直接用于本阶段。

`cards` 在信封 Schema 中保持原始对象，以完整保留既有和开发中证据结构；适配后的 `DisplayCard` 才是内部严格形状。ReportContent、输入信封、模型响应与最终报告的机器 Schema 均在 [examples/daily-report](../../examples/daily-report/README.md)，与源码有同步测试。

## 分组模型交付

程序先按稳定工作身份的 Unicode 字符串顺序排列输入，再分章。每次仅给一个非空工程章的全部 Card，提供 card_id、work_id、问题、方法和必要边界。当天章首导语、分组与标题在这一次调用内完成。空章直接由程序处理；非空论文章只请求章首导语，不生成二级分组。

工程章的响应是 `{"intro":"本章当天条目的简短总结句。","groups":[{"title":"动态二级标题","card_ids":["本次输入标识"]}]}`。intro 必须是非空单段纯文本，按当天本章条目的主要问题或做法生成，用于引入章节关注点，不改写、罗列或串接二级标题；不使用固定章节套话，不汇总指标、编号或实验结论；导语与分组在同一次调用返回。非空论文章传 intro_only=true，只返回动态导语和空 groups；程序仍直接列 P 条目。所有字段严格校验，拒绝围栏、附加字段、漏排、重复、陌生成员、空标题、Markdown/自带组序号及完全相同的规范化组标题。不设置固定类别或组名。

按当天整批关系动态判断的方法见 [grouping.md](../../src/sage_vllm_daily/daily_report/grouping.md)：具体共同点覆盖主要改变；比较全章边界；控制无意义合并与拆分；多方法唯一归属；允许单项与新类型；跨日可随同行条目更换角度。程序不判断这些语义条件是否成立。

组内按同一工作身份顺序；组间按各组最先出现的工作身份排序。模型返回数组顺序不决定展示顺序。程序按固定章节、规范化组序和成员序生成全报 A/V/P 各自连续编号，组序号按章重启。

## 本日归纳与结果

归纳单独接收每项的上游章节、条目标题和三段原文，不发送模型生成的二级组名，模型直接返回完整中文正文。归纳作为精简的开篇提要，只选当天少数主要方向及必要限定，不汇总不同工作的性能指标或实验结论；这些仍留在逐项正文。程序将这段文字整体放入第一章；Markdown直接拼接，Word只按空行排成可编辑段落。不再要求段落JSON、支持Card身份或A/V/P引用清单，也不重新拆写、概括或审核这段正文。程序只检查正文非空且没有误返回JSON、章节标题或代码围栏。空批次不调用模型，使用固定空输入说明。

当前结果版本为 `daily-report/0.3`，summary是完整正文字符串；响应文件版本为 `daily-report-responses/0.3`，summary同样是字符串。目标 Card 输入仍为 0.1；分章响应新增 intro，DailyChapter 用 intro 替代旧 references。旧 0.1/0.2 冻结结果保留，不自动转换或作为当前响应重放。

结果 `DailyReport` 保存当批编号、章节、分组、原始三段与来源、当天章首导语、完整归纳正文、八位置编号表。原 Card 全量保存在 input.json，内部投影在 normalized-cards.json。responses.json 绑定整批输入哈希，保存当天章首导语、规范化分组和完整归纳正文，支持显式离线重放；改变输入时拒绝复用。

成功状态只叫 `completed_program_checks`，始终记录 `semantic_quality=not_assessed`。模型复核、语义自评循环、人工确认、Card 返修、自动发布和周期任务均不在这条运行链。

正文按交付的 chapter 收录一次；diagram_nodes 仅决定流程图多位置填号，不再生成正文跨章“见第几章”提示。正文引用其他工作时保留仓库/PR身份，不写随日报变化的旧A/V/P编号。既有日报反构测试需按原始映射确认后修正引用，不由程序猜测，真实 Card 的其他结构不在本次更改范围内。

当前输出样式与提示词效果已于2026-11-03经用户确认为初版，接口版本仍为输入0.1、报告和响应0.3；本次确认不新增字段或上游兼容能力。初版继续保留程序检查与语义质量的区别，后续仍按同一身份、原文保留和失败语义交接。

生产 body 模式允许空 diagram_nodes；output_reclamation 未提供子位置时不填图号，论文不填执行图号。旧三字段模式仍要求非空位置以兼容原合成协议。
