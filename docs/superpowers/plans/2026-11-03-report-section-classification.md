# 固定一级栏目分类 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** AnalyzeEvents为每个PR产生唯一的报告一级栏目，Agent环路核对并纠正，报告负责人caozhe读取确认后的栏目组稿。

**Architecture:** 固定栏目由单一版本化注册表定义。Card顶层新增report_section；初始分析输出候选，审查环路确认，报告仅消费确认结果。原技术标签analysis.category保留；栏目调整不应重写已验收正文。

**Tech Stack:** Python、Pydantic、现有SAGE AnalyzeEvents/Review/Search/Research节点、JSON Schema、pytest。

状态（2026-11-04验证更新）：生产代码、接口Schema及回归测试已实现；已完成34个11-02诊断PR和9个11-01迁移PR的真实Qwen初判与环路对照。按明确的HTTP429恢复规则汇总，13/43栏目ID匹配冻结标签，只有1/43正确且确认放行，当前未通过效果验收；详见[实测与失败归因](../../report-section-validation-20261103.md)。36条原始开发标签包含33个工程条目（实际34个PR）和3篇论文。下文复选框保留原实施步骤作为设计记录；运行时不解析Word。

## 1. 分类全集与唯一来源

以下名称按最新报告原文固定，包括空格、Prefill/Decode/P/D写法。编号由渲染程序生成，模型只输出稳定ID。

| ID | 固定一级标题 | 收录范围 |
|---|---|---|
| startup_model_prep | 三 服务启动与模型准备 | 服务初始化、编译/预热、启动缓存定容、权重加载及恢复推理前的在线权重更新 |
| request_scheduling | 四 请求接入与调度 | API输入校验、多模态输入准备（包括视觉编码）、前缀查找、组批、运行前元数据/地址准备、调度线程运行时开销 |
| prefill | 五 Prefill 输入上下文处理 | 输入上下文的模型计算、分块Prefill、预写KV、主要面向Prefill的计算通信重叠 |
| pd_cache_handoff | 六 P/D 分离部署的缓存交接 | 分离部署的Prefill端与Decode端之间缓存发送、接收、复用及衔接 |
| decode | 七 Decode 常规生成 | 常规逐token模型计算、注意力/专家/投影/词表计算、服务于该路径的缓存布局和并行方式 |
| speculative_decoding | 八 推测解码 | 草稿生成与重排、候选验证、接受/拒绝、验证采样及其专用状态管理 |
| output_reclamation | 九 输出返回与资源回收 | detokenize、流式协议/文本返回、请求结束后的资源释放 |
| papers | 十 论文 | 论文实体；按来源类型区分，不因PR引用论文而归入论文栏目 |

一“本日归纳”和二“推理流程与优化位置”不在可选枚举中，由报告阶段汇总产生。第三至第九章接PR，第十章接论文。没有“其他”栏目，也不返回类别数组。

新增`src/sage_vllm_daily/contracts/report_sections.py`作为唯一来源，包含SectionId、SECTION_DEFINITIONS、规则版本`inference-v1`。模型Schema、Prompt、Review和报告标题读取同一份定义，禁止分别手写三套列表。配置变更必须显式升级版本；标题序号不写进模型生成的事实或证据。

## 2. Card字段契约

建议新增一个对象字段，不再增加散落的category_reason、category_confidence等字段：

```json
{
  "report_section": {
    "taxonomy_version": "inference-v1",
    "section_id": "request_scheduling",
    "reason": "修改的是调度执行前的多组索引准备；推测路径也受益，但并未改变草稿生成或验证算法。",
    "evidence_item_ids": ["source-item-id"],
    "status": "proposed"
  }
}
```

Python核心契约建议如下（SectionId为上表八个字符串的Literal）：

```python
class ReportSectionAssignment(Contract):
    taxonomy_version: Literal["inference-v1"] = "inference-v1"
    section_id: SectionId | None
    reason: NonEmptyText
    evidence_item_ids: list[NonEmptyText] = Field(default_factory=list)
    status: Literal["proposed", "confirmed", "needs_review"] = "proposed"

    @model_validator(mode="after")
    def consistent(self):
        if self.status in {"proposed", "confirmed"}:
            if self.section_id is None or not self.evidence_item_ids:
                raise ValueError("proposed/confirmed classification requires section and evidence")
        if len(set(self.evidence_item_ids)) != len(self.evidence_item_ids):
            raise ValueError("duplicate classification evidence IDs")
        return self
```

在EvidenceCard中增加`report_section: ReportSectionAssignment | None = None`，保证旧JSON可读。Card级校验必须进一步检查：证据ID存在于本卡、PR不能为papers、分类版本受支持。论文支持需以真实来源kind=paper为准，不凭URL子串或标题中的“paper”推断。当前主链RawEvent只支持PR，不能为了这个字段假装论文已接入；EvidenceCardV2/论文入口后续使用同一契约和来源适配。

**唯一性含义：** 每张可进入最终正文的PR必须恰有一个confirmed栏目。材料不足的中间卡可为needs_review，section_id允许为空；这是待处理状态，不是第九个业务大类。已被排除为不相关的卡仍保留诊断信息，不因没有可刊用栏目而强行塞进报告。旧卡缺字段不能静默当作第七章。

不保存模型自评confidence：它不能替代验证。reason限定一条简短“改动对象+所在环节”的说明；引用是分类依据，不要求原文出现我们定义的中文标题。

兼容开关放在审查策略中：`required_report_taxonomy: Literal["inference-v1"] | None = None`。旧流程可用None读取未分类卡；启用本功能的新流程和inference-v1报告布局必须显式设置inference-v1，在该模式下缺字段/未确认分类阻止正式放行。不要对所有历史卡一刀切改成校验失败，也不要允许新布局忘记打开要求；布局构建器应校验二者一致。

## 3. 分类决策规则

按**主要改动对象及其在推理流程中的职责**分类。收益指标、硬件、仓库、文件名及技术标签只作辅助，不能单独决定栏目。

1. 先识别实体：论文归十；PR继续在三至九中单选。论文对应的工程实现PR仍按改动位置归类。
2. 先识别明确专用流程：启动/权重准备、P/D交接、草稿/验证、输出返回；但“间接受益”不能覆盖实际主要改动。
3. 接入/输入准备/调度元数据与真正模型计算分开。每轮执行前的主机信息准备归四；不是看到Decode字样就归七。
4. 模型计算再判Prefill/常规Decode/推测专用。共用内核优先按PR主要解决的负载与有依据的代表性场景判定；不能仅比较哪项百分比更大。
5. 共用常规模型计算且没有明确Prefill主目标时，可按本报告惯例归七，但必须有“常规模型计算”的证据，不能把未知对象兜底放七。
6. 同时跨多个环节仍只返回一个主栏目，reason解释选择；关联章节可在后续说明文字提及，不复制完整条目到多个章。仍无充分主次依据则needs_review，不用多标签规避判断。

### 以报告现有条目约束边界

| 条目 | 正确栏目 | 排除的误判 |
|---|---|---|
| V1 预热后缓存定容 | 三 | 不是看到KV就归运行时缓存或P/D |
| A1 稀疏在线权重更新 | 三 | HCCL通信不等于P/D缓存交接 |
| A2 稳定批次GDN信息复用 | 四 | 虽改善Decode，改的是主机执行信息准备 |
| V15 Mamba图输入索引 | 四 | 同时帮助常规/推测，不能因接受数量输入归八 |
| V8 多图合批视觉编码 | 四 | 此报告把多模态输入准备放四，不随所有GPU计算归五 |
| V7 视觉图共享缓冲区 | 四 | 影响捕获内存和时间，但主要为视觉输入执行复用 |
| V21 运行时缓存事件GC | 四 | GC发生在调度运行过程中，不是请求结束回收，不能仅凭“回收”归九 |
| A4 无RoPE注意力宽度 | 五 | 共用两阶段，但报告主要有效场景是Prefill |
| V14 专家通信重叠 | 五 | 不是P/D缓存传输，Decode反而退化 |
| V9 Decode端前缀复用 | 六 | 主要解决P/D远端KV重复传输，不按Decode关键词归七 |
| A8 INT8索引键页管理 | 七 | 虽涉及缩放传输，主要改动是计算路径缓存表示，不仅是P/D交接 |
| V20 固定验证轮次融合 | 八 | 内核融合专用于验证，不能按kernel标签归七 |
| V17/V18 流式事件输出 | 九 | CPU工作也可能在输出端，不能统一归调度 |
| P1/P2/P3 | 十 | 即使分别涉及缓存、Prefill、索引，也保持论文独立栏目 |

最新文档的开发基准共36条：33个PR、3篇论文，各章数量为3、9、4、1、9、5、2、3。它提供归属标签和边界实例；若测试输入直接含“环节定位”或原章标题，会泄漏答案，不可当在线分类能力证明。

## 4. AnalyzeEvents如何初判

放在AnalyzeEvents负责的初始分析中，而不是报告生成端再猜一次。首选复用现有ResearchAgent._analyze的一次结构化调用，不额外调用Search，也不对整份报告执行分类。

私有`_Extraction`增加`report_section`提案；提案只让模型填section_id、reason、evidence_span_ids。版本、status和实际EvidenceItem ID由程序设置。提案字段不直接增加到Analysis中，`Analysis.model_validate`前必须剥离；沿用现有span→item映射解析依据，禁止模型伪造证据ID。

初始模型输入增加registry生成的栏目规则及单选示例。Prompt草案：

```text
另输出一个报告一级栏目候选。根据主要改动对象和推理位置选择一个section_id。
先说明“修改哪个动作、发生在哪个环节”，再选择栏目。
source_kind由程序提供，不得更改。PR只能选三至九；论文使用papers。
不要按出现的KV、通信、Decode、GC或论文引用关键词直接分类。
接入和视觉输入准备、运行前主机元数据属于request_scheduling。
跨Prefill/Decode时按主要解决的负载判断；专用草稿和主模型验证属于speculative_decoding。
理由一条短句，引用支持改动位置的evidence_span_ids。
不能定位时返回section_id=null并说明缺少什么，不创建other或类别数组。
```

程序把null提案设置为needs_review，合法单选设proposed。缺引用不能设confirmed。仅发生分类格式错误时保留已完成的Analysis并形成needs_review分类，不让单个栏目问题抹掉全部卡片；整次LLM失败仍沿用原分析失败检查点规则。

分类字段和taxonomy版本不进入现有性能数字扫描器；否则`inference-v1`、标题编号及reason里的流程编号可能被误判成新增实验数字。reason应禁止自行补性能论断。

## 5. 环路验证与修改

### ReviewAgent

增加独立review unit `report_section`；ReviewField增加同名值。它接收当前栏目、problem/mechanism、相关原文及边界规则，检查“主要对象→流程环节→单一栏目”是否一致。不要让所有性能测量组重复审同一个分类单元。

规则层验证枚举/来源类型/证据ID/版本/唯一性；语义层验证归属。仅字段合法不够。现有`review/rules.py`、`llm_reviewer._input`、`review.loop._claims/_gate`等所有claim枚举与检查链必须同步，避免新增字段在payload里出现但根本没有被审。

分类通过后由控制器标confirmed；模型不得自己给confirmed。现有卡片pass还需要分类通过；只通过正文审查不能顺带批准栏目。重新审查时检查已有confirmed分类的依据是否仍有效。

### ResearchAgent

新增独立的分类修订模型，只允许改section_id、reason、evidence_span_ids。`target=research`时做局部改分类，不调用通用new_text重写整卡。修订设proposed，下轮复核后才能confirmed，revision_notes与review_history保留改类前后及依据。

IssueType沿用unsupported/format/evidence_gap即可，关键是独立field和路由。把新字段接入内容哈希：反复在两个栏目之间改动应被现有振荡/无进展保护识别。单纯改分类不得改problem、mechanism或report_content.text。

### SearchAgent

只有原材料确实缺少定位主要路径的依据时才搜索。例如只剩模糊PR标题，没有正文/diff证明改的是Prefill还是Decode。检索问题应定向到使用阶段/调用路径，不问“这个PR属于第几章”。

已有材料足够但分错、JSON失败、分类规则理解错误，交Research修正，不发起搜索。分类争议在预算内仍不能收敛则needs_review/escalated，不硬归入兜底栏目。

### 与现有正文的失效关系

report_section放在Card顶层，不加入`report_content.input_digest`目前绑定的event/analysis/evidence范围。因此仅栏目修订不会让已核对正文失效，也不会重复生成正文。正文的分析/证据变化仍按现有规则使report_content失效；同时分类应退回proposed重新确认。若证据增补改变定位，必须复审分类。

不要在数据反序列化时自动把旧分类改成confirmed。审查状态更新应在单卡参考执行器和SAGE节点共用的finalize逻辑中一致实现。

## 6. 报告端给caozhe的接口

```python
assignment = card.report_section
if (card.analysis.relevant
        and card.review_status == "auto_passed"
        and assignment is not None
        and assignment.status == "confirmed"):
    section_id = assignment.section_id
    body = card.report_content.text if card.report_content else None
    # 根据注册表的顺序与标题放置条目；无新正文时保留旧卡兼容路径。
```

报告按section_id归组，按注册表固定顺序三→十，不再按vLLM/Ascend仓库当作一级栏目。来源信息仍在event中，可用于条目标注。最终渲染时显示注册表标题，不显示模型生成的标题变体。

一、二是汇总视图，可以引用同一PR，但不重复产生完整PR业务条目。分类冲突/待审卡留在审核产物，不能为了容纳它们新增“十一 其他”，也不悄悄丢弃。最终正文生成前需有明确的待处理数量。

**当前代码迁移点：** reporting.SectionKey与ReportProfile硬编码highlights/ascend/upstream/publications/pending五栏；compose_report有五栏集合检查，card_section按来源分组，report_loop又校验栏目顺序与位置。仅新增Card枚举不会自动变成最新十章结构。

建议先提供`inference-v1`布局适配与注册表给caozhe；保留legacy布局用于旧数据兼容，切换到新布局时同时更新上述构建和报告审查规则。一、二的摘要/图生成仍由报告负责人实现，不在分类任务里重写。

**一个PR多个事件：** 现有card_id是event_id，不保证一个PR只有一张Card。报告归组还需按(repository, pr_number)检查唯一展示；同PR不同事件不能落两个章。分类一致可按报告既有事件归并策略只展示一条、保留事件链；分类冲突必须退回归并/重新判断，不以字典覆盖或抓取顺序静默决定。这个检查与“字段不能是数组”都要做。

## 7. 分步实施与文件范围

### Task 1：固定栏目契约与Card兼容

Files: 新建`src/sage_vllm_daily/contracts/report_sections.py`、`tests/test_report_sections.py`；修改`schemas.py`、公共Schema导出及`docs/contracts/agent-report-handoff.md`。

- [ ] 先测试八个ID、固定标题/顺序、单值非数组、旧卡null兼容、PR不能papers、确认态不能缺引用、未知引用拒绝。
- [ ] 实现注册表及上面的ReportSectionAssignment，并接Card级引用校验。
- [ ] 导出Card/ReviewedBatch Schema，确保正文report_content的Schema和现有样例仍可读取。
- [ ] 运行`python -m pytest tests/test_report_sections.py tests/test_card_report_content.py tests/test_contracts.py`，全部通过后单独提交契约变更。

### Task 2：初始分析生成候选

Files: 修改`agents/research.py`、`agents/prompts/research_system.md`、`operators/analysis/analyze.py`；新建`tests/test_analysis_report_section.py`。

- [ ] 测试一次模型响应能同时生成Analysis和分类；模型只能返回提案字段；span解析到真实item；格式失败只降级分类，不丢Analysis。
- [ ] 在_Extraction增加独立提案，模型输入注入注册表规则；验证时剥离提案后复用既有Analysis和数字检查。
- [ ] fixture模式显式从注释扩展或测试构造读取候选；旧fixture保持null且在新布局严格模式中不能被误当已分类。
- [ ] `python -m pytest tests/test_analysis_report_section.py tests/test_workflow_stages.py`通过后提交。

### Task 3：分类复核、局部修订与路由

Files: 修改`review/rules.py`、`review/llm_reviewer.py`、`review/loop.py`、`schemas.py`、`agents/research.py`、相关Review/Research prompts；必要时调整共用runtime/card.py状态提交。新建`tests/test_report_section_loop.py`。

- [ ] 对分类定义独立review unit及局部patch，检查引用、主次及来源类型。
- [ ] 漏审分类不得通过；错误类别→只修分类→下一轮确认；原文缺失才允许Search。规则和LLM审查区分格式错误与证据不足。
- [ ] 把分类内容加入振荡哈希，状态确认不作为“内容变化”；正文/证据改变时撤回confirmed。
- [ ] 同时用run_review_loop与生产图构建器验证行为一致；纯分类修订前后report_content.text和packet必须相等。
- [ ] `python -m pytest tests/test_report_section_loop.py tests/test_review_loop.py tests/test_card_report_content.py`通过后提交。

### Task 4：报告对接与布局迁移

Files: 修改`reporting.py`、`review/report_loop.py`及对应测试；更新`docs/contracts/agent-report-handoff.md`、`examples/card-report/`。与caozhe交接固定registry与输入样例。

- [ ] 新布局按确认栏目归组、固定三至十顺序，正文取report_content.text；一二仍是汇总接口。
- [ ] 测试每PR只展示一次、同PR跨事件类别冲突被拒绝、未确认卡不能混入正式章、空章行为固定、来源仓库不改变章归属。
- [ ] 全链执行AnalyzeEvents→Review图→CollectCards→报告，确认序列化不丢字段，报告审查能检出放错章。
- [ ] legacy布局兼容原卡；新布局不能把null字段静默映射。默认布局切换与caozhe的报告实现一起交付。

### Task 5：分类质量评测与上线验收

Files: 新建`examples/eval/report-sections-20261102.json`、`tests/test_report_section_eval.py`及开发评测记录；不得把测试期望栏目放进模型材料。

- [ ] 从本报告建立36个开发标签，保留原条目编号与栏目；运行PR模型分类时输入可追溯的原始PR材料，移除人工标题中的栏目提示。
- [ ] 用上述14组边界测试补充变体：隐藏收益数字、调换材料顺序、突出次要阶段，验证不因表面词改变主归属。
- [ ] 冻结规则后另选未用于提示的不同日报/新PR作为迁移集；测试日期与样本数量在运行前记录，不能从当前36条推断泛化率。
- [ ] 同材料比较初判与环路后分类：各章准确率/混淆矩阵、正确初判被改错次数、原错被纠正次数、未定比例、格式失败、模型token/耗时、Search触发理由。
- [ ] 硬性验收：结构/唯一性/来源类型约束100%通过；开发集33个PR及3论文全部人工复核归属；迁移集以评阅的实际归属为准，不仅看Schema。正确初判被环路改错需逐项解释修复；不得以减少未定率掩盖强行误分。
- [ ] 确认本文规则覆盖后运行全量`python -m pytest`和`python -m ruff check src tests`；更新接口示例与维护规范再提交。

## 8. 预期完成标准

交付的是可追溯、可修订的单值栏目：AnalyzeEvents知道它选的是什么，Review明确审过它，Research只能定向改它，caozhe无需二次猜测分类。固定一级标题不是技术标签的重命名，分类通过也不代表正文的事实审查已经通过。所有正式输出PR只有一个主栏目，跨环节信息保留在正文或分类理由中。
