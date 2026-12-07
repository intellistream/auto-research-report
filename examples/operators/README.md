# 算子离线输入输出示例

2026-12-04 数字诊断：AnalyzeEvents CASE 另用完整合成 EvidenceItem 调用原数字诊断 helper，检查 `initial_numeric_gap` 有界输出且不含字段原文或来源文本。初稿与两次修复候选分别留证的真实代理路径及边界由 `tests/test_initial_numeric_gap_diagnostics.py` 验证，原通过条件和预算不变。

2026-12-04：AnalyzeEvents CASE 增加真实 fixture 验证失败的安全 trace 检查，以及 TeX 正区间、二次规划术语、负数和实际调用次数的 4 个字面边界。完整 Card 的量化 `faster than` 结果线索正反例见 `tests/test_paper_quantified_faster_evidence.py`；新增检查不产生真实模型审核或生产批准。

2026-11-23：AnalyzeEvents 案例增加论文来源直接归栏和确认的断言，验证有效栏目回执及零模型 token；原 JSON 输出摘要保持兼容。

安装项目开发依赖后，从仓库根目录执行：

```bash
python examples/operators/run_examples.py --all
python examples/operators/run_examples.py --case SearchAgentNode
python examples/operators/run_examples.py --case PaperHighValueScreen
```

2026-12-07：`PaperHighValueScreen` 增加真实 Map 协议重试案例：首回4条引用触发原校验拒绝，原第二次调用收到安全具体错误后返回1条合法引用。示例断言首回原文仍有4条、两次真实离线调用均记录、最终选择仅来自第二次回复；固定回复不代表真实价值审核通过。其余保留、排除、待核和原文漂移案例继续执行。

来源编号重试案例另外把逐字正确的原句挂到错误的已知编号，首回由原绑定器拒绝；第二回收到仅含来源编号等安全元数据的诊断后，模型替身重新提交正确编号。原错误回复仍保留，只有新回复经过原绑定才被接收；不自动改号、不改原文，亦不表示真实论文价值通过。

策略v2另演示 `support=insufficient` 的高价值排除，与来源缺失的 `partial/pending` 分开。保留三维标准不变；固定v1合法keep按原指纹、来源、日志与费用复用的边界另由专门回归测试验证。引用重试案例还核对第二次 `retry_citations` 用户材料保留同一原句，系统提示无原句，未知/无命中/敏感引用不得借该上下文返回。

脚本为 21 个公共算子类各提供一个命名案例，另登记联合恢复案例 `InitialTerminalReuse`，合计 22 个 CASES，输出 JSON 摘要。完整输入来自现有 events.json、annotations.json、review/correct.json、workflow/CollectionBundle.example.json。各案例、导入和公用构造函数均位于 run_examples.py。日报节点使用 `operators/` 的规范导入，运行消息使用 `runtime/`，采集节点继续使用 `retrieval/`。每份[算子文档](../../docs/operators/README.md)展示对应函数及其输入输出断言。CI 运行全部案例。

例子调用真实算子方法，但模型/搜索使用固定代理和合成材料，不发HTTP请求、不读密钥。`SearchEvents` 案例构造同一PR的两条事件、明确base/head及带hunk的真实patch片段，并加入一篇带 `v1` 和归档摘要的 arXiv 论文，验证分别生成一个 PR subject 与一个 PaperSubject；`AnalyzeEvents` 既验证旧事件附件原样保留，也验证 PR 只生成一张卡、论文问题为陈述句且机制采用 `Key idea + Design` 结构。`ExplodeCards` 案例对比 `body_semantics` 的正文回退限制，并展示同地址下的版本补齐/冲突；`ReviewAgentNode` 案例展示缺口阻止放行、截断只记录、同PR补查后解除。文件示例使用TemporaryDirectory，退出后清理；输出不记录真实临时路径。除下述联合恢复案例外，这些案例说明单节点接口；更广整图验证仍使用已有demo和测试。

2026-12-04：新增 `paper_high_value_screen()` / `PaperHighValueScreen`。保留与排除两例都运行真实 SAGE 正常 MapFunction，使用共享判定和校验器；仅以 MockTransport 固定版本化 arXiv HTML 和模型 HTTP 回复，真实 ArxivClient 继续检查版本、解析并封存方法/实验材料，真实 LLMClient 记录调用与用量。PR subject 及原附件透传，方法全文不会进入 INITIAL 附件。示例另证明 pending 阻止 Analyze、原 HTML 字节漂移使旧审计失效。输入沿用明确标为合成的 `synthetic_paper_collection()`，原始采集占位正文不代表真实采集完整性；三种固定判断也不是生产高价值或事实审核通过。输出只含计数与异常类型，无密钥、无真实外部网络请求、无临时绝对路径。

2026-12-04 实际执行的 `python examples/operators/run_examples.py --case InitialTerminalReuse` 使用完整合成 INITIAL、逐项回执、终态父卡、review_log、source SHA 和 inventory，调用真实 `load_terminal_reuse`、SAGE 审查图、CollectCards、SaveRun 与 `validated_initial_receipts`。只替换外部分析模型为计数 fixture、外部 reviewer 为真实规则实现，不手工构造通过 verdict。父档的 live/rule_and_llm 元数据仅用于合成合同输入，不是实际模型审核证明。输出为：2 张旧终态及行字节保留，仅 synthetic-doc-3 新分析/审查，原失败 3 tokens 保留且累计 12 tokens；错误来源摘要和父档漂移均 ValueError。临时父档也由真实规则/图/SaveRun 生成，最终篡改负例仅发生在临时目录；不读取或修改实际日报档案。

同日的 `ReviewAgentNode` 案例增加完整合成表格断言：真实数值绑定函数识别明示 rowspan/colspan、mean±SD 的 mean 和 caption 点名结果组的 SR 单位；3 个正确读数可绑定，5 个 SD/错单位/错列/相对百分率混用拒绝。输入和断言在 `table_literal_binding()`，输出摘要见[节点说明](../../docs/operators/card-review/review-agent-node.md)。它只验证机械词法绑定，不表示模型已确认结论或允许跳过原规则门。

重点边界包括：数据源结束、北京时间筛选与事件上限、零卡和重复ID、过滤路由、异常轮数兜底、补查新增证据、修订后下一轮、收齐前None与重复终态、保存冲突、检查点哈希改变和不完整采集门控。更多异常场景参考各页链接的已有tests。

CollectionBundle.example是failed合成空包：可正常展示审计保存，但不是成功采集。RequireComplete例子手工构造的complete状态只说明该节点的字段门控；没有真实采集和完整性证明。RequestRevision制造人工脚本反馈，source="llm"仅沿用合法枚举，不代表真实模型调用。

CardMessage、Budget、GraphTrace和批次上下文是运行时Python对象，JSON输出仅为经过挑选的可读摘要，不是整个对象的序列化。报告auto_passed仍需人工审核，SaveRun的manifest保持needs_review。

接口或案例相关修改必须同 PR 同步页面输入输出、案例函数、CASES 登记和受影响的 fixture。提交前运行相应案例，具体清单见[维护规范](../../docs/operators/maintenance.md)。

独立 `assemble-report` 的批次、响应及完整导出示例见 [examples/daily-report](../daily-report/README.md)。生产图的 `WriteReportCards` 案例演示空批次、跳过未放行卡及缺少写作配置时的失败凭据。
