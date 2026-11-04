# 算子离线输入输出示例

安装项目开发依赖后，从仓库根目录执行：

```bash
python examples/operators/run_examples.py --all
python examples/operators/run_examples.py --case SearchAgentNode
```

脚本为19个公共算子类各提供一个命名案例，输出JSON摘要。完整输入来自现有events.json、annotations.json、review/correct.json、workflow/CollectionBundle.example.json；公共fixture构造函数、导入和case对应都在run_examples.py中。日报节点使用 `operators/` 的规范导入，运行消息使用 `runtime/`，采集节点继续使用 `retrieval/`。每份[算子文档](../../docs/operators/README.md)展示对应函数及其输入输出断言；CI 运行全部案例。

例子调用真实算子方法，但模型/搜索使用固定代理和合成材料，不发HTTP请求、不读密钥。`AnalyzeEvents` 案例另构造一条合成 EvidenceAttachment，验证 fixture 卡原样保留交接材料；`SearchEvents` 案例用一份合成的 complete 采集包展示“有事件、有证据”的取材结果。`ExplodeCards` 案例对比 `body_semantics` 的正文回退限制，并展示同地址下的两种判定：版本可证的补齐，与版本不符时保留原前缀；`ReviewAgentNode` 案例展示缺口阻止放行、截断只记录、补查（须属于本 PR）后解除三种分支。文件示例使用TemporaryDirectory，退出后清理临时产物；输出不记录真实临时路径。此脚本说明单节点接口，整图执行仍使用已有demo和测试。

重点边界包括：数据源结束、北京时间筛选与事件上限、零卡和重复ID、过滤路由、异常轮数兜底、补查新增证据、修订后下一轮、收齐前None与重复终态、保存冲突、检查点哈希改变和不完整采集门控。更多异常场景参考各页链接的已有tests。

CollectionBundle.example是failed合成空包：可正常展示审计保存，但不是成功采集。RequireComplete例子手工构造的complete状态只说明该节点的字段门控；没有真实采集和完整性证明。RequestRevision制造人工脚本反馈，source="llm"仅沿用合法枚举，不代表真实模型调用。

CardMessage、Budget、GraphTrace和批次上下文是运行时Python对象，JSON输出仅为经过挑选的可读摘要，不是整个对象的序列化。报告auto_passed仍需人工审核，SaveRun的manifest保持needs_review。

接口或案例相关修改必须同PR同步页面输入输出、案例函数、CASES登记和受影响fixture，并执行相应案例；完整文件清单与强制核对要求见[维护规范](../../docs/operators/maintenance.md)。现有CI没有自动运行本脚本，不能以CI通过代替案例验证。

独立 `assemble-report` 的批次、响应及完整导出示例见[examples/daily-report](../daily-report/README.md)。它没有新增SAGE算子类，不计入本页CASES；本页18个节点案例已核对保持原行为。
