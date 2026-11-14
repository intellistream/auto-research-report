# Agent Card → 报告生成：给 caozhe 的接口

接口核对日期：2026-11-07。报告生成负责人：caozhe。本文对应当前主链的 `EvidenceCard` 和 `ReviewedBatch`，不是独立的EvidenceCardV2协议。

## 固定一级栏目（已实现）

Card新增`report_section`，包含`taxonomy_version="inference-v2"`、唯一`section_id`、`reason`、`evidence_item_ids`、`status`及可空`verification`。AnalyzeEvents 先用独立短输入生成栏目候选，再分析正文；两个调用共用原有 Card 总预算，分类 Schema 不进入正文写作。正文分析失败时，`AnalysisCheckpoint.failures[].report_section`保留已产生的候选，不能将它当成完整 Card。

Review 对空类先提案再批准；对已有候选只批准或拒绝，拒绝后最多再提案一次。总计最多两次调用，最后一次新提案不能直接确认，分类确认后仍需审查正文。新确认记录`verification`包含`policy_revision="stage-role-v5"`、`model`、`input_digest`，由程序生成。`valid_section_verification(card)`核对来源、正文、分类依据及规则版本是否仍匹配。`confirmed`字样本身不能跳过在线分类复核；该记录是审计凭据，不是数字签名。正文审查失败可保留仍有效的栏目确认，但不会让整卡放行。

分类修订只修改`report_section`，不重写`analysis`或`report_content`。来源或正文变化后需要重新确认。报告端拒绝过期的新确认记录；旧卡没有`verification`时仍保持历史兼容，但经过新在线环路时必须补做独立复核。

报告端读取`card.report_section.section_id`，标题及顺序来自`contracts.report_sections.SECTION_DEFINITIONS`，不能用旧analysis.category决定一级栏目。旧category仍是技术标签。

```python
from sage_vllm_daily.reporting import ReportProfile, compose_report

profile = ReportProfile.inference()
report = compose_report(day, cards, synthetic=False, profile=profile)
```

完整生产命令可在原有`sage-daily run ...`后添加`--report-layout inference-v2`。该选项同时传递单卡审查策略和报告策略。默认legacy保留原五栏兼容行为；旧卡的null分类在新布局中不会被猜测归类。

当前 StructuredReport 布局固定十一章：一二保留总览/流程图接口，三至十一来自注册表。使用下文 `--daily-report` 时，新增组稿单元会生成总览和流程图。`StructuredReport.pending_entries`保留未放行或未确认分类条目，不额外新增待处理章；待处理项存在时报告审查不能通过。`event_chains`保留同一PR的事件ID链；分类一致且全部可用时选occurred_at、observed_at、card_id排序最新的Card展示，分类冲突则整组留待处理，不覆盖冲突。摘要引用不等于重复放置PR正文。

当前Schema：[report-section-v2](../../schemas/report-section-v2.schema.json)；[历史v1](../../schemas/report-section-v1.schema.json)仅为原实验资料，运行时不再读取。下列实测均为历史v1结果，不代表v2模型质量。最新[主要职责与空候选实验](../report-section-primary-role-20261104.md)：同初稿类别正确17/28→20/28，错确认3→0，但仍有正确候选误改、格式失败和预算限制；9条生产输入本轮无整卡放行。以下保留上一轮记录。最新[独立分类复核结果](../report-section-validation-20261104.md)：同初稿新裁定口径14/28→17/28，但仍有3个错误确认，功能尚未通过效果验收。以下保留上一轮基线。已完成[43个真实PR的在线初判与环路对照](../report-section-validation-20261103.md)：默认预算下仅1个案例完成正确分类确认并放行，当前功能尚未通过效果验收。Schema/离线测试通过不代表栏目语义准确率。36条用户日报开发标签见[分类评测标签](../../examples/eval/report-sections-20261102.json)；其中33个工程条目涉及34个PR，3条为论文。不应把章标题或人工“环节定位”文本当作评测输入。

## 直接读取什么

Agent在Card顶层新增可空字段 `report_content`，其中 `schema_version="1.0"`。新写作路径应使用 `assemble_report_card` 输出Card；已有装配结果用 `attach_report_content` 写入。报告生成可直接读取 `card.report_content.text`，不必再从analysis重新组织一遍正文。

生产日报要求有效的 `report_content` 与绑定当前输入及正文的 `writing-audit.json` 凭据。缺失或过期时停止交接，不能自动投影 analysis。旧卡只有显式使用 `assemble-report --allow-legacy-analysis` 才允许兼容投影；该模式在覆盖说明与 manifest 标记为 legacy。字段存在不修改上游审查状态。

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

# 推荐直接使用严格适配器；先依据栏目与上游状态选卡，再核验全部凭据。
import json
from datetime import date
from sage_vllm_daily.daily_report.production import production_input

receipts = json.loads(Path("writing-audit.json").read_text(encoding="utf-8"))
batch, selection = production_input(cards, date(2026, 11, 4), writing_audit=receipts)
for delivered in batch.cards:
    body = delivered["display_content"]["body"]
    # 排版只能保留原正文，不重新推导结果。

# 生产命令会将 selection 与完整审计记录保存到 diagnostics.json / diagnostics.md。
# 写作失败项见 selection.pending_entries；不得从 analysis 补回正文。
```

当前实际路径已接通：`CollectCards → WriteReportCards（daily-report）→ ReviewedBatch.cards → RenderDraft → ReportEntry.body → ReportReviewLoopOperator → SaveRun`。

- `cards.jsonl`：每行完整Card，包括正文、packet、spans与全部原有字段。
- `report.json`：`sections[].entries[].body`保留已放行卡片正文。正文已有时不再把旧analysis的问题/机制/性能/限制重复投影为另一套正文；来源、日期等元数据仍保留。
- `report.md`：渲染body并进行必要的Markdown/HTML转义。
- `review_log.jsonl` / `trace.jsonl`：运行过程与调用追踪，供排查问题，不作为业务正文。

报告审查检查body与Card是否一致；正文被改写时会像其他字段一样触发修复。生产日报没有有效 report_content 与写作凭据时停止。独立日报组稿的旧分析兼容必须显式传 `--allow-legacy-analysis`（Python 为 `allow_legacy_analysis=True`）；不启用 `--daily-report` 的旧根报告属于独立历史路径，不作为生产日报交接。`CardMessage`是进程内对象，不作为JSON接口传给报告环节。

## 可下载的契约与联调样例

- [完整Card JSON Schema](../../schemas/evidence-card-v1.schema.json)
- [report_content JSON Schema](../../schemas/card-report-content-v1.schema.json)
- [ReviewedBatch JSON Schema](../../schemas/reviewed-batch-v1.schema.json)
- [离线联调程序与说明](../../examples/card-report/README.md)
- [上一轮三个PR正文已写入的Card](../../examples/card-report/live/cards.jsonl)及[来源说明](../../examples/card-report/live/provenance.json)

三个真实正文逐字沿用上一轮的实际输出，没有再次调用模型。其原Card状态未伪造为自动通过；GC原初始分析未成功，因此该Card明确由归档事件与已核对提纲导入。带通过状态、可直接执行报告全链的样例由离线程序使用合成材料生成，两者不能混作真实模型放行记录。

## 2026-11-04 生产链集成

PR25 的真实 `EvidenceCard` / `ReviewedBatch` 已通过显式适配器接入日报组装（当前十一章）。完整运行：

```bash
sage-daily run --input snapshot.json --date 2026-11-01 --output outputs --daily-report
sage-daily demo --date 2026-10-24 --output outputs --daily-report
sage-daily assemble-report --input outputs/2026-11-01/live-ID/cards.jsonl --date 2026-11-01 --output reports/new-run --model
```

安装需包含 `pip install -e '.[report]'`。`run/demo --daily-report` 强制采用 inference-v2 审查/选卡策略，图与 Word 可传 `--font-file`；未指定该选项时旧运行行为保持兼容。demo 的 Card 分析可使用 fixture，但日报导语/分组/归纳默认仍调用配置模型，需要模型凭据；没有确认栏目或没有放行 Card 时只输出明确的 `no_cards`，不推测分类。Python `run_pipeline(..., daily_report=True, daily_report_generator=...)` 可注入离线测试生成器。

复用 `compose_report(..., profile=ReportProfile.inference())`（当前默认 inference-v2） 决定入选、同 PR 事件去重、栏目冲突及待核实。映射为 startup_model_prep→startup、request_scheduling→scheduling、prefill→prefill、pd_cache_handoff→pd_transfer、decode→decode、speculative_decoding→speculative、output_return→output_return、resource_reclaim→resource_reclaim、papers→papers。不修改 Card 审查状态；过期/未确认栏目、未放行事件链保留待处理。当前默认 inference-v2：响应/流式交付及状态更新与结束/取消后的清理和缓存保留按主要职责单选。当前运行只接受 inference-v2 分类，不读取或迁移旧分类；正常条目沿用上游已确认的一级类；待核查条目优先沿用已交付类，缺失时的临时位置显式标记。全部展示工程条目按章节填唯一图位置（包含待审核、合入清单及独立入口），论文不填图。中文标题复用已有生成和检查，缺项只补标题；原题及失败状态独立保存。协议细节见 [日报契约](daily-report.md)。

生产图在 CollectCards 后执行 [WriteReportCards](../operators/report/write-report-cards.md)。写作分为主来源结果提取、中文引言、语义检查及反向来源覆盖审查。局部事实被拒绝时至多修复一次，受每卡 40000 tokens、300 秒、32000 来源字符和 10 次模型调用的默认预算约束。重复测量保留基线、候选、单位和各次读数。Python 可注入 `writing_client` 和 `writing_limits`。

`writing-audit.json` 每张卡一条：`card_id`、`input_digest`、`status`（written/reused/failed/skipped）、`body_digest`、`semantic_review`、`limits`、`usage`、`model`、`calls`、`attempts`、`error_code` 与 `policy`；新版本还包含 `mechanisms`、`candidates`、`repairs`、`source_coverage` 和 `recovery`。`valid_writing_receipt` 核对输入、正文摘要、主来源与语义审查覆盖。凭据是审计记录，不是数字签名，也不证明模型语义判断必然正确。来源或正文改变后旧凭据失效；重复、未知身份和过期凭据均拒绝。

适配后的 `display_content` 与原 Card 的 `report_content` 分开。严格模式逐字读取 `report_content.text`，`body_source=assembled_report_content`，禁止自动回退。有效 failed 凭据对应的卡保留原身份与审查状态，移入 pending，旧正文也不得复用。根报告审查升级，报告修复器不能将它恢复为正文。尚未放行或栏目未确认的卡不会因写作成功而晋升。

主链先保存上游结果，再在运行目录的 `daily-report/` 生成日报。独立入口要求 `.jsonl` 与 `--date`，默认发现输入旁的 `writing-audit.json`，也可用 `--writing-audit PATH` 指定。`run --daily-report` 始终严格；`--allow-legacy-analysis` 仅属于独立组稿命令。旧 `DailyReportInput` JSON envelope 保留独立 typed legacy 路径，不代表经过新 Card 生产写作阶段。

日报目录保存原始字节不变的 `cards.jsonl`、写作凭据、`analysis-failures.json`、`selection.json`、`pending.json`、`event-chains.json` 和完整 `diagnostics.json` / `diagnostics.md`。Word 开篇仅显示中文数量及有限输入范围说明；完整采集备注、事件 ID、待核实原因、初始失败及写作诊断保留在独立文件。已知 synthetic 来源会自动保留合成警示，不能通过省略参数隐藏。

待核查条目在最终 Word 中仍按一级栏目和二级分组排入正文，条目末尾附「需要人工核查。」。正文有待核查条目或生成降级时可输出 `partial_draft`，没有可展示条目时输出 `no_cards`。无效交接在模型组稿前终止，CLI 返回非零并保留失败 manifest。完整 Card、证据与审查历史保留。导语、分组、总览仍由模型产生，整报语义状态为 `not_assessed`，审核状态为 `needs_review`。


## 机制保真与局部修复（relation-protected-v3）

Card.report_content / UnitPacket 的业务接口保持不变，机制账本在写作凭据中保存：对象 subject、触发 triggers、原行为 before、修改后 after、结果 outcome、边界 boundaries。每个字段独立带逐字引用；程序生成结果句并绑定到同 unit_id 的 packet 单元。读者会检查账本与实际正文一致，模型仍需判断引用是否真的支持该对象及其行为。

语义审查既检查完整结果单元，也独立检查机制对象、原行为、修改后行为和结果。一次局部修复只可替换被拒绝的引言/单元/机制字段；已通过单元与机制字段、上下文、现有条件及限制必须保留。不能通过删句、换 context_id、改 kind 或新增单元绕过检查。上下文错误、遗漏、引用不实、协议失败继续待核实，不扩大为全卡重写。每个候选与前后审查均留档，失败正文不写入 Card。

最终增加独立的反向来源审查：逐段原材料映射到正文单元，同时程序核查来源引用绑定。表格继续使用编译后的结构而非扁平 Markdown。英文自然语言的明显遗漏翻译会被拒绝，但这项规则不等于中文文风验收。新写作者不会直接复用旧策略回执；严格读者仍兼容此前 primary-protected-v1 历史回执；本轮发现误放行的实验策略 relation-protected-v2 明确拒绝消费，新策略 v3 必须带完整来源覆盖结果。

`recovery.search_issues` 仅为原始材料缺失/截断生成当前 Card 的 evidence_gap 请求，可交给 SearchAgent；补齐材料后必须返回上游分析审查。正文生产器不绕过审查自行补搜。SearchAgent 入口拒绝非 evidence_gap 和格式问题。`research`、`protocol`、`parser`、`budget`、`human` 分别指向对应处理责任，不能把重复搜索当作恢复策略。

同材料对照与验收边界见 [写作保真验证](../writing-fidelity.md)。

## 来源片段协议（span-scoped-v4）

`span-scoped-v4` 为上一版策略，当前 v5 继续沿用其来源绑定原则。模型协议的 `source_refs` 只接受 `{ "span_id": "材料提供的ID" }`；程序回填精确的 `source_id` 和 `quote`。来源变更使片段 ID 和回执中的 `span_catalog_digest` 失效。审计 `attempts[].response` 保留模型的片段选择，`resolved_response` 保留回填后的结构，便于区分选择错误与原文复制错误。

提取协议不再允许共享 `contexts` 或 `context_id`。每个结果独立返回条件和 `version_boundary`，机制条件使用 `triggers`；程序生成 `unit:<unit_id>` 上下文，条件留在结果本身。读者核验一对一归属、片段目录和引用。模型仍可能把某项条件错误分配给对象，所以最终语义审查与反向覆盖仍必需。

`Card.report_content`、`UnitPacket` 与报告端读正文的业务接口不变，报告端继续只读取已核验的 `report_content.text`，无需消费内部 span_id 或重写正文。v4 回执新增目录摘要；生产器不直接复用 v1/v3 旧凭据，读者仍按各自版本规则验证历史 v1/v3，v2 仍拒绝。

未知片段、手抄引文、共享上下文属于 protocol，片段目录超预算属于 budget；这些故障不向 SearchAgent 伪造 evidence_gap。线上候选只有最终审查与来源覆盖全部通过才写入 Card，不能把未发布候选接入报告组稿。

## 对象与行为角色（object-relations-v5）

当前生产策略为 `object-relations-v5`，继续保持 Card.report_content / UnitPacket 的业务接口。内部机制账本新增 `behavior_role`：`prior_behavior`（修改前）、`pr_change`（本次修改）、`unchanged`（保持不变）、`workaround`（绕过方法）、`existing_behavior`（既有行为）、`validation`（验证行为）、`proposal`（拟议修改）。程序按角色生成正文标签，不能把关闭开关的绕过办法统一呈现为“修改后”。`legacy_change` 仅用于读取旧账本，v5 生产提取与交接不接受此值。

生产提取采用 `AtomicBehavior`：一个对象、一个阶段、一个 action，携带本动作的 triggers、boundaries 和各字段来源。修改前故障与修复行为必须分开，避免共享故障触发条件。纯定性材料不再提供自由拼接的 qualitative_findings 槽位；数值记录仍走原结构化数值协议。程序将 action 放入兼容账本的 after 槽位，before/outcome 固定为空；实际显示“修改前/本次修改/保持不变”等由 role 决定，after 的存储位置不代表所有行为都发生在修改后。报告端不应自行解释这个内部字段。

提取中出现英文自然语言时，用定向中文转换替代原引言调用，不额外添加全卡改写调用。模型只返回每个固定文字槽的中文值，程序锁定对象、条件、角色、数值及引用所在位置；已有中文保持不变，标识符/版本/数字/反引号代码的变化会被拒绝。部分常见动作使用精确短语映射，记录于 `literal_translations`。转换路径的引言由主要修改对象生成，避免输出翻译任务说明。该保护只保证结构与受保护标记，转换是否等义仍由后续来源审查核对。审计保留原提取与翻译结果，不能把翻译成功当成事实正确。

每次语义请求最多四个对象组，保留完整原始来源，检查当前组的完整结果、对象、条件、动作、边界与角色。单动作在审查协议中使用 action 和中文阶段标签，避免模型误解兼容存储槽 after。复合结果的分句定位同时携带完整句子、所属对象和引用；时间前提仍在完整句中，不把逗号前的状语当成独立事实。模型返回各组 `unsupported_fields`，程序展开为逐字段凭据；同一字段任一分句不支持，则整字段不通过。后续独立来源覆盖审查继续检查全卡遗漏。

`writing-audit.json` 新增 `object_review`；读者重建对象组、展开判断，并核对它与 `semantic_review` 完全一致。每组只能返回该组的字段名枚举。每个审查调用的 `attempts[].targets` 记录当前批次。局部修复继续冻结已通过的对象/条件/角色等字段，以及失败字段中已通过的分句，最多一次。修复后重审变化或被拒绝的组；已通过且内容、引用完全不变的组可在本事务中复用，`review_reuse` 保存组摘要和来源目录摘要。不会因为前一批通过就提前写入 Card。

模型只选择本次目录的短别名 `p1`、`p2`；内部仍保留与完整来源绑定的内容 ID，`span_catalog_digest` 同时绑定原文目录和别名映射。短 ID 不能脱离目录、输入摘要及策略版本复用，不做拼写纠错或模糊引用匹配。v4 仍按旧长 ID 目录校验，v5 生产器不直接复用旧策略凭据。

默认上限为单卡 40000 tokens、300 秒、10 次调用及一次局部修复；单请求默认 90 秒，并受剩余总时限约束。`WritingLimits.request_timeout_seconds` 可配置；调用数可配置为 3～12。注入自有 `writing_client` 时沿用该客户端的请求配置，单卡总预算仍生效。分批增加请求数但不增加默认总 token/时间预算，超预算保留待核实。

被明确拒绝的 `mechanism:<ID>:triggers/boundaries` 允许逐槽纠正条件文本及依据，不能减少条目；否则无法修正已有的错误条件。只拒绝整个 unit 不构成任意修改条件的许可，已通过字段仍冻结。程序检查条目保留不等于条件语义保留，修正结果必须重新接受来源审查。非机制条件继续使用原有包含检查。

## 2026-11-07 组稿事实核对

首次分类仍在 AnalyzeEvents 的正文分析前按 inference-v2 提议，第九、第十章分别为输出返回与状态更新、资源回收与缓存保留。独立组稿按原文编号核对有证据的待核查 Card。独立提取的事实仅作提示，未通过的展示字段可局部重写或简写。原 Card、审查结果和写作凭据保持原交接语义。章首导语与本日归纳生成后独立核对，归纳的测量数值与量级留在正文。冻结响应可选 pending_prose 保存最终字段替换，详见[日报契约](daily-report.md)。

### 2026-11-14 章节问题总结交付

生产卡片写作与审查接口不变。`run --daily-report` / `assemble-report` 在实际交付正文之后按章新增一句问题总结，结构化字段、Word/Markdown 标记与失败/兼容规则见[日报契约](daily-report.md#每章一句问题总结)。稳定 Card/PR 身份、正文、分组、编号及原始写作凭据保留；网站消费生产结果，不再生成或改写总结。
