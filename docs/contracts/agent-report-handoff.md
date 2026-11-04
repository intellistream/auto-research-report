# Agent Card → 报告生成：给 caozhe 的接口

接口核对日期：2026-11-04。报告生成负责人：caozhe。本文对应当前主链的 `EvidenceCard` 和 `ReviewedBatch`，不是独立的EvidenceCardV2协议。

## 固定一级栏目（已实现）

Card新增`report_section`，包含`taxonomy_version="inference-v1"`、唯一`section_id`、`reason`、`evidence_item_ids`、`status`及可空`verification`。AnalyzeEvents 先用独立短输入生成栏目候选，再分析正文；两个调用共用原有 Card 总预算，分类 Schema 不进入正文写作。正文分析失败时，`AnalysisCheckpoint.failures[].report_section`保留已产生的候选，不能将它当成完整 Card。

Review 对空类先提案再批准；对已有候选只批准或拒绝，拒绝后最多再提案一次。总计最多两次调用，最后一次新提案不能直接确认，分类确认后仍需审查正文。新确认记录`verification`包含`policy_revision="stage-role-v4"`、`model`、`input_digest`，由程序生成。`valid_section_verification(card)`核对来源、正文、分类依据及规则版本是否仍匹配。`confirmed`字样本身不能跳过在线分类复核；该记录是审计凭据，不是数字签名。正文审查失败可保留仍有效的栏目确认，但不会让整卡放行。

分类修订只修改`report_section`，不重写`analysis`或`report_content`。来源或正文变化后需要重新确认。报告端拒绝过期的新确认记录；旧卡没有`verification`时仍保持历史兼容，但经过新在线环路时必须补做独立复核。

报告端读取`card.report_section.section_id`，标题及顺序来自`contracts.report_sections.SECTION_DEFINITIONS`，不能用旧analysis.category决定一级栏目。旧category仍是技术标签。

```python
from sage_vllm_daily.reporting import ReportProfile, compose_report

profile = ReportProfile.inference()
report = compose_report(day, cards, synthetic=False, profile=profile)
```

完整生产命令可在原有`sage-daily run ...`后添加`--report-layout inference-v1`。该选项同时传递单卡审查策略和报告策略。默认legacy保留原五栏兼容行为；旧卡的null分类在新布局中不会被猜测归类。

原有 StructuredReport 布局固定十章：一二保留总览/流程图接口，三至十来自注册表。使用下文 `--daily-report` 时，新增组稿单元会生成总览和流程图。`StructuredReport.pending_entries`保留未放行或未确认分类条目，不新增正文第十一章；待处理项存在时报告审查不能通过。`event_chains`保留同一PR的事件ID链；分类一致且全部可用时选occurred_at、observed_at、card_id排序最新的Card展示，分类冲突则整组留待处理，不覆盖冲突。摘要引用不等于重复放置PR正文。

Schema：[report-section-v1](../../schemas/report-section-v1.schema.json)。最新[主要职责与空候选实验](../report-section-primary-role-20261104.md)：同初稿类别正确17/28→20/28，错确认3→0，但仍有正确候选误改、格式失败和预算限制；9条生产输入本轮无整卡放行。以下保留上一轮记录。最新[独立分类复核结果](../report-section-validation-20261104.md)：同初稿新裁定口径14/28→17/28，但仍有3个错误确认，功能尚未通过效果验收。以下保留上一轮基线。已完成[43个真实PR的在线初判与环路对照](../report-section-validation-20261103.md)：默认预算下仅1个案例完成正确分类确认并放行，当前功能尚未通过效果验收。Schema/离线测试通过不代表栏目语义准确率。36条用户日报开发标签见[分类评测标签](../../examples/eval/report-sections-20261102.json)；其中33个工程条目涉及34个PR，3条为论文。不应把章标题或人工“环节定位”文本当作评测输入。

## 直接读取什么

Agent在Card顶层新增可空字段 `report_content`，其中 `schema_version="1.0"`。新写作路径应使用 `assemble_report_card` 输出Card；已有装配结果用 `attach_report_content` 写入。报告生成可直接读取 `card.report_content.text`，不必再从analysis重新组织一遍正文。

旧Card不含该字段时按null读取，报告仍兼容原有analysis投影。旧分析入口不会凭空生成结构化packet；调用新写作出口才会填充report_content。字段存在不修改审查状态，报告现有的相关性和放行规则继续使用。

| 要做的事 | 接口字段 |
|---|---|
| 获取最终条目正文 | `card.report_content.text` |
| 获取问题/机制介绍 | `card.report_content.intro` |
| 获取实验或正确性结果 | `card.report_content.packet.units` |
| 获取硬件、负载、实验条件、版本边界 | `card.report_content.packet.contexts`，通过unit.context_id连接 |
| 追溯某一句的证据 | `card.report_content.spans[].source_refs` → `packet.sources[source_id]`；同一ID对应card.evidence_items的locator、时间等 |
| 相关工作匹配 | `card.analysis.problem`、`mechanism`、`category`、`event`及证据；analysis保留作检索/分类辅助，展示正文以report_content.text为准 |
| PR身份与链接 | `card.event.repository`、`pr_number`、`url`、`title` |
| 事件唯一身份 | Python `card.card_id`；JSON `card.event.event_id`；report_content.card_id也明确写入同一值 |
| 是否进入报告正文 | `analysis.relevant`且`review_status="auto_passed"`；其余按现有待核实逻辑处理 |
| 查看单卡审查结论 | `final_status`、`review_status`、`review_history`、`revision_notes` |

当前 `analysis.category` 仍是一层技术枚举。一级报告栏目已经由report_section提供；PR—论文join结果及二级细分仍由后续环节生成，以card_id关联。

## report_content结构

```text
report_content
├── schema_version: "1.0"
├── card_id: str
├── text: str                    完整装配正文，含段落换行
├── intro: str                   模型生成的问题与机制介绍
├── input_digest: sha256         绑定原事件、analysis、evidence_items
├── packet_digest / intro_digest
├── spans[]
│   ├── unit_id / context_id
│   ├── start / end              正文中的Python Unicode字符位置，[start, end)
│   ├── text_digest / unit_digest
│   └── source_refs[]            source_id + 原文quote
└── packet
    ├── sources                  source_id -> 保留原文
    ├── contexts[]               context_id、conditions[]、version_boundary
    └── units[]                  见下面的类型分支
```

每个unit共有unit_id、context_id、subject、metric、conditions、source_refs、caveats。`kind`决定其余字段：

| kind | 数据 |
|---|---|
| comparison | baseline、candidate，各含label及value |
| observation | value |
| statement | predicate |

value含数值value、单位unit、身份origin（observed/calculated/author_estimate）；calculated还保存同单位加法operands。Decimal在JSON中序列化为字符串，避免用浮点数重新计算后改写展示值。

单个span只覆盖结果句，共享条件在context中。报告若抽取单句，必须同时带上对应context和caveats。Python位置不是JavaScript UTF-16索引，含非BMP字符时不能直接用JS的slice套用start/end。正文中的段落结构可排版，结果对象、限定词和引用关系不要拆散。

## Agent端写入

```python
from sage_vllm_daily.editorial.card_output import assemble_report_card, attach_report_content

# 新写作出口：intro是本次模型输出，packet是已核对结果关系。
card = assemble_report_card(card, intro=intro, packet=packet)

# 已有ResultAssembly的出口：不再调用模型，不重写正文。
card = attach_report_content(card, packet=packet, assembly=assembly)

line = card.model_dump_json()    # report_content随Card完整持久化
```

两个函数均返回校验后的副本，不改原Card，不改passed/escalated等状态。packet的source_id及完整原文必须与card.evidence_items匹配，不能给另一张卡塞入正文。分析/证据变更会使input_digest失效；Search加入或升级材料、Research修改analysis时，环路会清空旧report_content，后续写作重新生成。只改审查轮次和状态不会使正文失效。

校验覆盖引用、关系结构、装配完整性和与Card的绑定，不等于重新完成语义审稿。已经完成的内容审核仍由Agent流程负责。

## 报告端读取

```python
from pathlib import Path
from sage_vllm_daily.schemas import EvidenceCard

cards = [EvidenceCard.model_validate_json(line)
         for line in Path("cards.jsonl").read_text(encoding="utf-8").splitlines()
         if line.strip()]

for card in cards:
    if not card.analysis.relevant or card.review_status != "auto_passed":
        continue
    if card.report_content is not None:
        body = card.report_content.text
        units = card.report_content.packet.units
        contexts = {c.context_id: c for c in card.report_content.packet.contexts}
        # caozhe在此决定关联、栏目、排序和版式。
    else:
        # 旧Card按现有analysis字段组稿；不要假定packet已经存在。
        body = card.analysis.performance_summary
```

当前实际路径已接通：`CollectCards → ReviewedBatch.cards → RenderDraft → ReportEntry.body → ReportReviewLoopOperator → SaveRun`。

- `cards.jsonl`：每行完整Card，包括正文、packet、spans与全部原有字段。
- `report.json`：`sections[].entries[].body`保留已放行卡片正文。正文已有时不再把旧analysis的问题/机制/性能/限制重复投影为另一套正文；来源、日期等元数据仍保留。
- `report.md`：渲染body并进行必要的Markdown/HTML转义。
- `review_log.jsonl` / `trace.jsonl`：运行过程与调用追踪，供排查问题，不作为业务正文。

报告审查检查body与Card是否一致；正文被改写时会像其他字段一样触发修复。没有report_content的旧卡保持原路径。`CardMessage`是进程内对象，不作为JSON接口传给报告环节。

## 可下载的契约与联调样例

- [完整Card JSON Schema](../../schemas/evidence-card-v1.schema.json)
- [report_content JSON Schema](../../schemas/card-report-content-v1.schema.json)
- [ReviewedBatch JSON Schema](../../schemas/reviewed-batch-v1.schema.json)
- [离线联调程序与说明](../../examples/card-report/README.md)
- [上一轮三个PR正文已写入的Card](../../examples/card-report/live/cards.jsonl)及[来源说明](../../examples/card-report/live/provenance.json)

三个真实正文逐字沿用上一轮的实际输出，没有再次调用模型。其原Card状态未伪造为自动通过；GC原初始分析未成功，因此该Card明确由归档事件与已核对提纲导入。带通过状态、可直接执行报告全链的样例由离线程序使用合成材料生成，两者不能混作真实模型放行记录。

## 2026-11-04 生产链集成

PR25 的真实 `EvidenceCard` / `ReviewedBatch` 已通过显式适配器接入十章组装。完整运行：

```bash
sage-daily run --input snapshot.json --date 2026-11-01 --output outputs --daily-report
sage-daily demo --date 2026-10-24 --output outputs --daily-report
sage-daily assemble-report --input outputs/2026-11-01/live-ID/cards.jsonl --date 2026-11-01 --output reports/new-run --model
```

安装需包含 `pip install -e '.[report]'`。`run/demo --daily-report` 强制采用 inference-v1 审查/选卡策略，图与 Word 可传 `--font-file`；未指定该选项时旧运行行为保持兼容。demo 的 Card 分析可使用 fixture，但日报导语/分组/归纳默认仍调用配置模型，需要模型凭据；没有确认栏目或没有放行 Card 时只输出明确的 `no_cards`，不推测分类。Python `run_pipeline(..., daily_report=True, daily_report_generator=...)` 可注入离线测试生成器。

复用 `compose_report(..., profile=ReportProfile.inference())` 决定入选、同 PR 事件去重、栏目冲突及待核实。映射为 startup_model_prep→startup、request_scheduling→scheduling、prefill→prefill、pd_cache_handoff→pd_transfer、decode→decode、speculative_decoding→speculative、output_reclamation→output、papers→papers。不修改 Card 审查状态；过期/未确认栏目、未放行事件链保留待处理。输出回收栏目不推测返回/回收子位置，论文不进入执行流程图。

适配后的 `display_content` 与原 Card 的 `report_content` 分开。优先逐字读取 `report_content.text`，`body_source=assembled_report_content`；缺失时仅投影已有问题、机制、性能证据、完整限制/条件/未知项，标记 `analysis_projection`，不声称运行过新写作 Agent。模型分组与摘要读取同一 body。JSON 保留正文原文；Markdown 对特殊符号转义并保留段落，Word 保留对应可见文字。完整 Card、证据和审查历史保存在 `cards.jsonl`；不向展示正文混入审计元数据。

主链先保存上游结果，再在运行目录的 `daily-report/` 生成日报。独立入口要求 `.jsonl` 文件与 `--date`，合成材料可加 `--synthetic`；v1 输入中任意 Card 已标记 synthetic 时，程序会自动将整份报告标为合成，包含混合或全部待处理批次，不能通过省略参数隐藏该来源。旧 JSON 输入及冻结响应继续兼容。日报目录保存 `input.json`、`normalized-cards.json`、`selection.json`、`pending.json`、`event-chains.json`、生成响应、图、MD、Word 和清单。完整 pending 原因同时出现在开篇覆盖说明。运行完成只代表程序结构检查，不代表语义审核通过；无入选 Card 的状态为 `no_cards`。生成失败保留上游 cards 与失败 manifest，CLI 返回非零；主链根清单记录日报路径/状态或 `daily_report_failed`。
