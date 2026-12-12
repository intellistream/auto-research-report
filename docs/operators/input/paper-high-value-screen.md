# PaperHighValueScreen：论文高价值取材与独立发表选择

## 基本信息与图中位置

| 项目 | 内容 |
| --- | --- |
| 分类与基类 | 输入与筛选；SAGE `MapFunction` |
| 生产图实例 | `PaperValue`，上游 `SearchEvents`，新日报下游 `AnalyzeEvents` |
| 恢复入口 | `assemble-report --paper-screen-only`，已有版本化 Card → 同一算子 → 独立选择记录；审核选稿后显式续跑组稿 |
| 源码 | `operators/search/paper_high_value.py`、`orchestration/paper_screening.py` |
| 契约 | [论文选择记录](../../contracts/paper-screening.md)，`contracts/paper_screening.py` |
| 核对日期 | 2026-12-12；旧来源快照按原提取协议回放，初筛开篇标题块身份检查，图连接保持 |
| 责任交接 | 搜索与取材阶段提供，首次分析和组稿阶段接收，见[负责人表](../../contributing/ownership.md) |

## 职责与判断依据

按实质影响、证据支持和独立增量判断论文是否进入发表集合。需要说明具体的推理计算、缓存、通信、调度或部署对象，改变了什么工作，以及规模和取舍。同版本方法、实现和实验材料支撑判断；相关性、宣传性摘要或单独一个加速数字不能证明价值。

微基准、理论、仿真和质量—成本权衡按自身证据成熟度记录，不机械要求端到端跑分。模型范围沿用原取材范围，不限定为 LLM，不设置保留数量配额。论文自身贡献与它复用的既有方法分开归因。

策略v2按已给材料区分两类不足：来源缺失或判断未知为 `partial`，继续待核；方法、实验及作者局限足以确认研究缺少支撑核心机制或收益归因的验证为 `insufficient`，可按高价值不足排除并说明具体缺口。保留仍须 `material/direct/independent`，不降低原门。理论、仿真、继承基础工具或未覆盖未声称范围本身不构成排除依据。

## 接口与配置

```python
PaperHighValueScreen(
    config, *, day, collection_path, output_dir,
    state_dir=None, history_path=None, evidence_packet=None,
    source_supplement_reader=None, title_normalizer=None,
)
execute(batch)
```

`day` 是固定报告日；`collection_path` 指向完整版本化归档；`output_dir` 是本轮独立筛选目录；`state_dir` 提供同日持久缓存和新增筛选用量。可选历史和补充证据都参与指纹绑定。模型配置沿用正式 Flash 角色，原 Kimi 日限额、优先条目和概览缓存继续由原机制管理。

v2只兼容固定v1策略下、当前来源/模型/历史未变且仍满足原保留标准的真实 `keep`。先查当前缓存；没有时才校验原v1指纹、final、日志和费用，审计行另记真实 `decision_policy_sha256`，不改写旧指纹或模型记录。旧待核/排除和任何来源漂移均不走该兼容，原失败费用仍累计。

旧 v1 日志缺少 `reply_context` 时，仅在固定 v1 策略重算的完整候选指纹一致后，才给其历史用量引用绑定当前封存的 inputs；新 v2 判断仍写入自己的指纹目录。不同指纹且有上下文的历史日志按自身上下文重放。旧文件原地保留，费用不清零，同指纹上下文漂移继续报 `paper_selection_journal_reply_context`。跨日期和失败边界见 `tests/test_cross_day_closeout.py`。

构图层注入原同版本补充来源读取器和标题比较函数，沿用 `orchestration → operators` 的依赖方向。缺少依赖时遇到相应取材需求显式拒绝或待核，不能跳过原来源或标题检查。

来源快照按[提取协议](../../contracts/paper-screening.md)区分旧章节回放与新正文/独立表格库存；初筛可核对摘要和首个章节之前的有限开篇标题块。错论文、错版本仍硬拒绝，无法证明 HTML 标题时才可按安全不可用回退同版 PDF。离线旧快照逐字兼容、完整标题及反冒认边界见 `tests/test_paper_screen_resilience.py`。

## 输入与输出

常规输入为完整 `PreparedInput`，论文单元是真实 `PaperSubject`。算子按保留集合同步过滤 `subjects`、`events` 和对应附件、缺口、遗漏记录；原 Snapshot 和 PR 对象及其 screening 回执保留。论文首次分析附件继续只含归档摘要，方法和实验材料走独立筛选证据。

已有日报恢复使用真实 Card 和已封存 reader 检查点；`screen_cards()` 建立真实 SAGE 筛选子阶段，使用同一算子和判定实现，跳过采集、INITIAL 和来源重审。它返回 `output_dir/selection.json` 的路径。

选择记录覆盖全部候选且互斥，逐篇包含保留、排除或待核、三维判断、中文理由、机制与边界、直接原文引用和位置、源版本及 SHA、策略和模型指纹、真实用量及复用来源。`_paper_screen_selection` 运行消息字段只携带选择文件路径与 SHA，不进入原 PR screening 字段。

保留与排除属于发表取材决定。原相关性、来源审核、Card 和旧 reader 回执保持原义。组稿只对入选集合做 active 投影，选择记录绑定完整父档；被排除论文的稿件仍可从不可变父档追溯。

## 异常、状态与副作用

未知或重复身份、版本或来源漂移、缺少决定、引用失配、策略或历史指纹不符均拒绝复用。证据不足及模型失败显式进入待核，保留真实成本和失败记录。存在待核时不进入正式组稿；变更一篇输入只失效对应缓存。

首次模型请求明确 JSON 协议：只返回 `status`、`impact`、`support`、`novelty`、`reason`、`mechanism`、`boundary`、`citations`；`support` 为 `direct/partial/insufficient`。`reason`、`mechanism`、`boundary`各不超过600字符，引用最多3条，每条使用有效 `source_ref` 与该段内8至1200字符的连续原文。不得添加说明字段、改写引文或裁剪失败回复以通过校验。

结构失败时，原第二次请求收到有界安全错误投影：只含允许的字段位置、错误类型和固定约束说明，不回显输入、异常上下文、原始错误消息或未知字段名。逐字来源错误按下述安全诊断提醒从已有段落复制连续原文。原 `error_code`、最多两次调用、1536输出token和其他预算保持；结构失败日志可另存安全 `validation_details`，原回复及真实费用继续保留。提示修正不改取材政策指纹，原合法终态缓存仍可复用；语义待核仍须解决实际证据缺口。

引文字面不属于所选来源时，重试诊断另外只列出在本次已提供材料中逐字命中的来源编号：`citation_literal_source_mismatch`、引用位置、已知 `selected_source_ref`、引文SHA、最多8个 `matched_source_refs` 及真实总数/截断标记。不输出引文或来源正文，不回显未知编号；不近似匹配、改写文字、自动更换来源或批准判断。模型须在原第二次请求中重新提交，继续通过原绑定器；没有命中时仍按原错误拒绝。原错误回复与费用保留，合法旧缓存不失效。

为使引用序号有明确所指，第二次用户材料可包含 `retry_citations`：仅结构已通过、编号已知、原句逐字命中且通过原保密检查的失败引用，提供 `citation_index`、`selected_source_ref`、原 `quote`、最多8个 `matched_source_refs`、总数和截断标记。该材料经原不可信来源包装，系统提示仍不含正文；无命中、未知编号或敏感内容不提供上下文，也不附旧理由或结论。只有模型的新回复通过原校验才有效，最多两次调用及预算保持。

需要补入已归档的同版方法或实验段落时，正式 scheduler 的显式日期重试接受 `--paper-screen-only --paper-screen-evidence PATH`。调度器绑定文件 SHA，传给 `assemble-report` 的同名参数和 `--paper-screen-evidence-sha256`；直接调用组稿入口必须同时提供路径与 SHA。仅允许独立筛选恢复，不能与来源重审或已完成选择重放混用。原补充来源解析器核验版本、HTTP记录、原文及定位，INITIAL 和原 Card 不变；packet覆盖全部候选，但只给确需补证的论文增加 `supplements`，其余候选输入保持以复用合法缓存。

筛选写独立审计、缓存及费用，必要证据读取绑定同版本材料。恢复不覆盖旧档。`--paper-screen-only` 封存选择后停在调度器的 `review_blocked`，待主会话交付逐篇清单后，显式用 `--paper-selection-checkpoint` 继续；选择完成不等于日报成稿或上线。

## 示例与验证

只补旧档 pending 的单次命令示例（`--model` 填旧 inputs 中封存的模型名，`--backend` 与旧路由一致）：

```text
sage-daily resolve-paper-screen-once --date YYYY-MM-DD
  --selection-checkpoint OLD/selection.json --selection-sha256 HEX
  --data-root DATA_ROOT --output NEW_DIRECTORY
  --model MODEL --backend opencode-go --max-seconds 300
  --refresh-sources missing --max-source-requests 6
```

可重复传 `--card-id ID` 指定原 pending 的唯一子集；省略时处理全部 pending。旧档完整校验后，每篇只允许一次真实请求；未收敛时输出完整 pending 档并返回 2，全部收敛返回 0。新 selection 的 attempt 是历史档案口径，本轮新增请求、来源 HTTP 与费用查看 `resolve-paper-screen-once.json`。中断后使用新的输出目录恢复；已有输出不覆盖。离线正向、篡改和费用反例见 `tests/test_resolve_paper_screen_once.py`。

完整合成输入与固定模型替身由 `tests/test_paper_high_value_screen.py` 及相关筛选测试提供，覆盖真实 SAGE 接线、混合 PR/论文、引用和版本绑定、保留/排除/待核、缓存与成本、模型失败。公共案例函数为 `examples/operators/run_examples.py::paper_high_value_screen`，登记为 `PaperHighValueScreen`，可执行 `python examples/operators/run_examples.py --case PaperHighValueScreen`。CLI 的独立停点见 `tests/test_paper_screening_cli.py`，发表投影和调度恢复测试另覆盖全排论文、选中未审核论文、选择篡改及入选数量一致性。

所有离线案例使用固定替身，不代表真实模型筛选质量。正式 D3 的逐篇决定必须来自实际部署算子及绑定材料，不能用 fixture、代码测试或旧来源通过回执代替。

公共案例另经真实 SAGE Map 模拟首回4条引用被拒、原第二次请求按具体错误返回1条合法引用；失败回复仍保留4条，证明没有截断原回复伪造通过。专门协议测试覆盖安全反馈及旧合法缓存；CLI和scheduler测试覆盖补充材料接线、互斥与SHA漂移拒绝。

提交前执行完整 pytest、Ruff、格式检查及全部算子案例，记录实际结果后再合并部署。维护清单见[规范](../maintenance.md)。
