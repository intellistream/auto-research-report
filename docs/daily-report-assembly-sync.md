# 日报组装接口与示例同步清单

核对日期 2026-11-03。范围为独立 assemble-report 入口，不添加SAGE算子、不修改旧Card事实模型，不把尚未合并的上游开发当生产接口。

| 必查项 | 实际文件 | 结论与依据 |
| --- | --- | --- |
| 算子说明与字段 | docs/operators/report/render-draft.md、report-review-loop.md；docs/daily-report-assembly.md | 已更新新旧入口边界；新入口非算子。CollectCards/SaveRun仍仅用于旧报告链 |
| CASES、示例与实际运行 | examples/operators/run_examples.py、README.md；examples/daily-report/input.json、responses.json、*.schema.json、report.expected.md、numbers.expected.json、flow.example.png | 18个旧节点案例已执行且无实现变化；新增完整目标批次与离线整链，模型传输用MockTransport回归，真实模型另行验证 |
| 公共结构与全部受影响页 | contracts/daily_report.py；docs/contracts/daily-report.md、README.md、report-and-artifacts.md；旧schemas.py、contracts/stages.py和examples/workflow | 新交付/报告模型与Schema已更新并测试同步；旧Card与阶段接口、fixture、Schema已核对无变化。实际旧上游没有report_content，不改写其接口状态 |
| 总索引、计数和图 | README.md、docs/README.md、docs/operators/README.md、docs/architecture.md；docs/images/current-operator-graph.svg | 已更新独立入口说明，18类算子及主链连接未改变，已有Mermaid与SVG已核对无变化，不把尚未接通生产者画成已接入节点 |
| 模板与图母版 | docs/templates/daily-report/{README,fields-and-assembly,report-template}.md；flow/{README,fill_numbers,master.svg}；daily_report/{diagram.py,master.svg} | 模板已改三段和动态组；编号工具委托同一运行实现；两个母版字节一致，原始固定结构和编号位置检查通过，原PNG预览不改 |
| 主责与接收评审 | docs/contributing/ownership.md、project-layout.md | 已登记报告领域入口、上游交付职责和评审方；用户接口审核/全局协作继续，未认领harness |
| 安装和CI | pyproject.toml、.github/workflows/ci.yml | report可选依赖和包内提示词/母版已登记；CI启用report依赖和Linux CJK字体。本次实际执行为本地WSL，未声称远端CI已跑 |

当前本地验证包括51个报告针对性测试、1290个全量pytest通过（2条既有warnings）、ruff check/format、18个旧算子示例、旧fixture demo、编译与diff检查。真实调用只用8项合成输入，5次请求5969 token；程序不证明语义质量。Word逐页查看是开发QA，运行清单仍如实记录运行时未做页面视觉检查。

## 完整归纳增量核对

- 已更新contracts/daily_report.py、DailyReport.schema.json、responses.json及报告契约说明；删除已废弃的SummaryReply.schema.json，归纳由完整字符串交付。
- 已更新daily_report/{generation,assembly,render}.py及提示词，orchestration/daily_report.py保存0.2响应；Markdown整体插入，Word仅按空行格式化，正文不改写。
- agents/harness.py仅增加complete(require_json=True)参数；默认JSON路径保持，归纳显式False，截断、凭据和预算保护继续执行。tests/test_daily_report.py覆盖纯文本交付、默认JSON行为、安全守卫和实际HTTP替身；原有harness测试实际运行。
- 已核对RenderDraft、旧报告复核节点、18个算子CASES、所有旧阶段公共契约无变化；新入口的报告说明、模板及示例已同步。本次不新增SAGE节点或修改主链连接，原图及主责表无需改动。

归纳因果关系修订：assembly.py改为逐项传原始章节/标题/三段，不发送生成的组标题；generation.py及summary.md同步，仍返回完整正文。调用输入测试核对无组标题污染；报告与响应0.2不变，已保存的旧运行不覆盖。

草稿提交前核对：取消固定两段/字数限制并同步运行说明；上游尚未接通、语义生成问题和旧内嵌编号引用列入Draft限制。当前源码、Schema、合成fixture和示例纳入Git，个人key与实跑outputs不纳入。

PR #26 合并整理：固定模板、图母版与本阶段实现统一保留在同一个Draft PR，未另建实现PR。实跑日志、个人配置、26项日报反构材料留本地，不纳入提交。上游字段交付、语义生成质量与内嵌旧编号引用继续明确标为待完成。


## Word 字体导出修订

修复默认模板标题同时保留显式字体与主题字体的冲突。render.py 对文档默认值、正文/标题/图题、关联字符样式及所有文字（含超链接）指定微软雅黑并清除主题字体覆盖；verify_exports 拒绝主题字体残留或字体声明错配，运行清单增加 word_font_settings 检查。阅读端需安装字体，程序不内嵌系统字体。

- 已更新 docs/daily-report-assembly.md、examples/daily-report/README.md 和字体回归测试，合成输入/响应及 Markdown、编号、图示例无内容变化。
- 已核对 docs/contracts/daily-report.md、report-and-artifacts.md、examples/daily-report/*.schema.json、旧阶段契约与 docs/operators/report/{render-draft,report-review-loop}.md：不变更输入、报告、模型响应字段或旧算子行为；manifest.checks 原为开放检查字典，新增字体检查条目。
- 已核对 examples/operators/run_examples.py 的 CASES、docs/operators/README.md、README.md、docs/architecture.md、docs/contributing/{ownership,project-layout}.md：节点、接口、主链图、计数与负责人均无变化。本次仅修复独立 Word 导出及对应机械检查。

字体修订实际验证：55 项报告测试、1294 项全量 pytest 通过（2 条既有 warnings），18 个旧算子案例、ruff check/format 与 diff 检查通过；同一冻结响应重放的全部内容和图产物不变，Word 另行渲染逐页查看。


## Windows CI 编码修订

Windows/Python 3.13 的默认 cp1252 解码导致中文样例读取失败。tests/test_daily_report.py 的样例、Schema、冻结响应及临时中文输入等文本读写全部显式指定 UTF-8；新增回归测试以模拟 cp1252 默认编码，先复现旧读取失败，再验证中文输入到 Markdown/Word 的离线整链。业务实现既有读写已显式使用 UTF-8，无需修改；不通过开启全局 UTF-8 模式或跳过 Windows 测试掩盖问题。

已核对 docs/daily-report-assembly.md、docs/contracts/daily-report.md、examples/daily-report/README.md、样例JSON/Schema、旧算子CASES、主链图与主责说明：只修正测试自身的文本编码，不改变任何业务接口、输入输出、字体规则、模型调用或运行方式，无额外同步内容。

编码修订本地验证：56 项报告测试、1295 项全量 pytest 通过（2 条既有 warnings），18 个旧算子案例、旧 fixture demo、ruff check/format 与 diff 检查通过。


## 动态章首导语与正文引用修订

- 已更新 contracts/daily_report.py、daily_report/{assembly,generation,render,grouping.md}、orchestration/daily_report.py：非空章有当天动态 intro，工程章与分组同次生成，论文仅请求导语并保持直接P条目；空章无调用。删除 DailyChapter.references 及正文跨章列表，多图位置编号保留。归纳仍是独立纯文本，不读取生成导语。
- 报告和响应升为0.3，目标输入仍0.1；同步 DailyReport/GroupReply Schema、合成 responses.json、report.expected.md、接口说明、运行说明及模板。旧0.2响应保留且不静默升级，真实测试材料不纳入Git。
- 新增和更新针对性测试：动态导语随本章批次变化、单段格式、论文无二级组、空章不调用、多图位置不复制正文、PR引用在显示编号变化后仍指向原工作，以及Schema/导出一致性。
- 已核对 docs/operators/report/{render-draft,report-review-loop}.md、examples/operators/run_examples.py、旧公共契约、docs/contracts/report-and-artifacts.md、README.md、docs/{architecture,operators/README,contributing/ownership,contributing/project-layout}.md：独立报告入口的这些局部变化不影响旧算子接口、CASES、主链图、计数和负责人，原文无需更新。
- 26项反构测试输入仅把已确认的一处旧“V9”引用改为“vLLM PR #64980”，保留历史输入和其他全部内容；不重做上游字段适配，不推断真实Card不存在的日报编号。


## 初版交接整理

已更新README、docs/README、docs/architecture、docs/contracts/report-and-artifacts及日报运行说明，明确独立入口初版、输入0.1与报告/响应0.3、当天动态导语、正文唯一归属、稳定PR引用及旧版本不自动重放。接口、模板、合成示例与Schema同步，旧主链/算子CASES/负责人不变。

保留Draft：二级组共同点不清、显存写回误称落盘、导语偏长及因果概括不准、归纳跨条目作用/条件/验证层级混用均列入已知质量问题，后续继续改提示词。本次整理不宣称这些问题已修复，不追加模型实测；真实运行材料仍仅留本地。


## 三项优先改进

修复render.py中图片和图题的水平居中，并在verify_exports和运行清单增加word_figure_alignment检查，覆盖两种对齐被破坏的回归。仅调整grouping.md的导语任务说明及summary.md的开篇提要范围，不改变分组规则、协议、模型调用次数或正文内容。

已同步运行说明、日报契约、模板规则和合成示例README。输入/报告/响应版本、Schema、冻结响应及Markdown预期文本无需变化；旧算子CASES、公共阶段契约、原SAGE算子图、索引计数和负责人均无变化。其他质量问题按用户要求归入模型能力问题暂缓，提示词效果不通过离线替身冒充实测结果。


## 当前输出初版确认同步

2026-11-03，用户确认三项优先改进后的单轮实测输出作为初版基准。更新README、文档索引、架构、日报契约、运行说明、模板README及离线案例README；将过期的18组/62项/提示词待实测状态改为当前17组/64项/已完成单轮实测且用户确认的状态，旧阶段记录保留为历史。

当前基准为26项、17组、6条导语、第一章315字符，Word12页且图片/图题居中。模型能力问题继续暂缓；语义质量不因用户接受而声明全量核验通过。输入0.1、结果/响应0.3、Schema、冻结fixture、示例产物、旧算子接口/CASES、主链图及负责人均无需变更。本次只同步文档与本地状态，没有修改业务代码或提示词，也没有重新测试或调用模型。

用户授权提交当前确认初版后，统一执行提交前检查：1303项pytest通过（含64项报告测试、2条既有warnings），ruff check/format、diff、18个旧算子示例和fixture demo通过。没有再次调用模型或改写确认产物；真实样本和个人运行日志不提交。
