# 算子离线输入输出示例

2026-11-23：AnalyzeEvents 案例增加论文来源直接归栏和确认的断言，验证有效栏目回执及零模型 token；原 JSON 输出摘要保持兼容。

安装项目开发依赖后，从仓库根目录执行：

```bash
python examples/operators/run_examples.py --all
python examples/operators/run_examples.py --case SearchAgentNode
```

脚本为 20 个公共算子类各提供一个命名案例，输出 JSON 摘要。完整输入来自现有 events.json、annotations.json、review/correct.json、workflow/CollectionBundle.example.json。各案例、导入和公用构造函数均位于 run_examples.py。日报节点使用 `operators/` 的规范导入，运行消息使用 `runtime/`，采集节点继续使用 `retrieval/`。每份[算子文档](../../docs/operators/README.md)展示对应函数及其输入输出断言。CI 运行全部案例。

例子调用真实算子方法，但模型/搜索使用固定代理和合成材料，不发HTTP请求、不读密钥。`SearchEvents` 案例构造同一PR的两条事件、明确base/head及带hunk的真实patch片段，并加入一篇带 `v1` 和归档摘要的 arXiv 论文，验证分别生成一个 PR subject 与一个 PaperSubject；`AnalyzeEvents` 既验证旧事件附件原样保留，也验证 PR 只生成一张卡、论文问题为陈述句且机制采用 `Key idea + Design` 结构。`ExplodeCards` 案例对比 `body_semantics` 的正文回退限制，并展示同地址下的版本补齐/冲突；`ReviewAgentNode` 案例展示缺口阻止放行、截断只记录、同PR补查后解除。文件示例使用TemporaryDirectory，退出后清理；输出不记录真实临时路径。此脚本说明单节点接口，整图执行仍使用已有demo和测试。

重点边界包括：数据源结束、北京时间筛选与事件上限、零卡和重复ID、过滤路由、异常轮数兜底、补查新增证据、修订后下一轮、收齐前None与重复终态、保存冲突、检查点哈希改变和不完整采集门控。更多异常场景参考各页链接的已有tests。

CollectionBundle.example是failed合成空包：可正常展示审计保存，但不是成功采集。RequireComplete例子手工构造的complete状态只说明该节点的字段门控；没有真实采集和完整性证明。RequestRevision制造人工脚本反馈，source="llm"仅沿用合法枚举，不代表真实模型调用。

CardMessage、Budget、GraphTrace和批次上下文是运行时Python对象，JSON输出仅为经过挑选的可读摘要，不是整个对象的序列化。报告auto_passed仍需人工审核，SaveRun的manifest保持needs_review。

接口或案例相关修改必须同 PR 同步页面输入输出、案例函数、CASES 登记和受影响的 fixture。提交前运行相应案例，具体清单见[维护规范](../../docs/operators/maintenance.md)。

独立 `assemble-report` 的批次、响应及完整导出示例见 [examples/daily-report](../daily-report/README.md)。生产图的 `WriteReportCards` 案例演示空批次、跳过未放行卡及缺少写作配置时的失败凭据。
