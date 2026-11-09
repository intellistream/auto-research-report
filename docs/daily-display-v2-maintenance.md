# 中文展示标题与一级分类 v2 维护清单

核对日期：2026-11-07。本变更基于PR35开发并已整合主线PR36（9538f17）的按字段数字修复及待核查正文保护；不重复实现或回退该修复。当前输入daily-report-input/0.2、报告daily-report/0.4、分类inference-v2 / stage-role-v5，按用户开发期要求只接受当前输入、报告和分类，已移除本轮新增的旧分类兼容与升级逻辑。

| 检查项 | 实际文件 | 结论与依据 |
| --- | --- | --- |
| 算子说明及上下游边界 | docs/operators/analysis/analyze-events.md；docs/operators/card-review/{review-agent-node,research-agent-node}.md；docs/operators/report/{render-draft,report-review-loop,save-run,write-report-cards}.md | 已更新分类、原题及中文标题状态、待处理和正常交接边界；节点签名及接线无变化 |
| 公共契约与Schema | docs/contracts/{daily-report,agent-report-handoff,report-and-artifacts,README}.md；schemas/{report-section-v2,evidence-card-v1,reviewed-batch-v1}.schema.json；examples/daily-report/*schema.json | 已同步当前分类枚举及单版本约束，移除previous_assignment、旧分类和旧输入/报告分支；report-section-v1仅为历史资料，v2事实Schema核对无变化 |
| 模型配置及代理 | .env.example；docs/longcat.md；src/sage_vllm_daily/{config.py,agents/harness.py,daily_report/cli.py} | 已同步SAGE_DAILY_MODEL_PROXY。默认直连；显式注入客户端或离线Transport保持调用方所有权，CLI --model-proxy优先；不修改系统代理 |
| 完整示例及输出 | examples/daily-report/{input.json,responses.json,report.expected.md,numbers.expected.json,flow.example.png,README.md}；examples/card-report/{demo.py,README.md} | 已更新十一章、两个新类别、原题/标题状态、唯一图编号；card-report示例参数同步inference-v2；示例Markdown图片链接指同目录flow.example.png，运行时仍为flow.png |
| 固定模板及图示 | docs/templates/daily-report/{report-template,fields-and-assembly,README}.md；flow/{README.md,numbers.example.json,filled.example.svg,filled.example.png} | 已同步新章节和图号示例；固定master.svg原有两个独立节点，字节不变，不重画母版 |
| 案例、登记及索引 | examples/operators/{run_examples.py,README.md}；docs/operators/README.md；README.md；docs/contracts/README.md | 既有20个命名算子案例和节点计数无变化；报告章节计数及协议入口已同步。执行算子图及docs/architecture.md连接不变 |
| 主责与维护规则 | docs/contributing/ownership.md；docs/operators/maintenance.md；docs/templates/operator.md | 已核对无变化，没有新增算子或调整责任归属；不改变原维护门禁 |
| 历史资料 | docs/quality-cases/**；examples/eval/report-sections-20261102.json及旧裁定 | 保留原始数据，不将v1标签改成v2。prepare_section_evaluation作为固定日期历史评估准备器使用独立冻结标题，不再导入生产旧分类注册表；新类别评估使用匹配版本标签 |

## 验证范围

离线测试覆盖中文标题生成、局部拒绝后仅补标题、失败明确记录、已有中文保留、原正文及Card审查状态保留、无Card待处理、旧分类/历史字段拒绝和旧策略凭据失效、两种新类别、正常图入口与独立入口、全部展示工程编号（含待审核）全图恰好一次、论文无执行图号、Markdown/Word/JSON及归纳标题一致、冻结重放和显式模型代理。另覆盖采集完整但仅为样本时，来源范围同时进入JSON与两种导出开头；PR36的待核查测量保护回归保持。

PR前必须统一运行pytest、ruff check、ruff format --check、全部20个算子离线案例、fixture demo和git diff --check。最新实际结果记录在对应PR描述中，不把历史检查数量冒充合并后结果。

已完成一次LongCat-2.5真实小批测试（3条历史PR，非今日全量采集）：3个中文标题成功、导出机械检查通过；上游1条首次分析失败、2条审查升级，因此3条均待核查，没有已放行Card进入正常写作和归纳。该实测早于PR36整合，不是最终版本的完整内容验收。发现的待核查措辞问题由PR36提供保护，采样范围丢失由本变更补齐；不降低审查门槛或手改模型输出。

模型语义质量仍有明确限制：真实测试每章仅一条，不能证明同章多条聚类合理；两个新末尾类别尚无本轮真实模型样本覆盖。Word文本、来源、图片、字体声明及居中设置有程序检查；当前本机缺少打包LibreOffice，未完成逐页视觉验收。模型密钥、个人连接配置、真实运行日志及本地输出不纳入提交。

## 2026-11-07 开发期简化

按用户明确要求移除分类兼容：初判、独立核验、Card契约、审查策略、报告布局和CLI统一inference-v2；不保存previous_assignment，不支持旧分类重提议升级。日报输入0.1、报告0.3及旧output章同次移除。现有其他采集入口、事实模型和五章报告路径属于独立功能，不在本次分类拆分的清理范围。CONTRIBUTING的一般兼容约定在本变更中以用户明确的开发期要求为准。节点数量、接线、主责和母版不变；历史实验数据与标签保留原样。

本轮简化验证：全量2236 passed、3 skipped、2条既有Decimal序列化警告，95.79秒；ruff check及format检查、20个算子离线案例、fixture demo、inference-v2交接示例和git diff --check均通过。16份变更Markdown的相对链接检查通过；src中已无旧分类、previous_assignment和迁移路径。未进行新的真实模型调用、Search或发布。

## 2026-11-07 展示规则后续调整

用户要求待审核工程条目同样填图，并取消正文额外生成的环节定位行。此前待处理无图号的行为已被替代；本轮接口、边界、示例与验证另见[待审核展示维护清单](pending-display-maintenance.md)。上述历史测试数量不代表本轮结果。
