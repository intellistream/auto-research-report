# 公共数据结构

这里是手册说明页，实际类型定义仍在src中。共享字段只在这里解释，算子页列本节点读写哪些字段。

当前主链交接模型在 `contracts/stages.py`；研究协议在 `contracts/research.py`，外环改进协议在 `contracts/improvement.py`，两者的执行接入状态见[协议说明](../operator-contracts.md)。旧 `workflow/` 仅提供兼容导出，新增调用使用规范路径。

| 文档 | 对象与源码 |
| --- | --- |
| [四段业务交接](stages.md) | PullRequestSubject/Version/PatchCoverage、PreparedInput、AnalyzedBatch、ReviewedBatch、ReportBatch、AnalysisCheckpoint；schemas.py、contracts/stages.py |
| [日报批次](daily-batch.md) | dict、Snapshot、RawEvent；pipeline.py、schemas.py |
| [单卡消息](card-message.md) | CardBatch、CardMessage、EmptyBatch；runtime/card.py，review/graph.py 保留兼容导出 |
| [证据与审查](evidence-and-review.md) | v1/v2卡、ReviewState、问题/结果、预算配置；schemas.py、evidence.py |
| [报告与产物](report-and-artifacts.md) | StructuredReport、栏目/条目、运行文件及成功收尾结果索引 daily-report-result/1；reporting.py、orchestration/daily.py |
| [采集与检查点](collection.md) | RetrievalRequest、CollectionBundle、CollectionCheckpoint；retrieval/contracts.py、contracts/research.py |
| [单条写作约束](../editorial-entry.md) | SourceCatalog、ExperimentRecord、CoverageRequirement、EditorialDocument、ScopedPatch；contracts/editorial.py。仅用于 opt-in write-entry，不改变默认阶段协议 |

字段声明摘自手册所核对的源码版本，校验器仍以源码为准。不要由Python字段表推定全部对象能直接JSON序列化，也不要将内容轮次视为schema版本。修改类型时，在同一PR同步调用方、相应页面和样例。

- [日报展示交付0.2与 Reader 放行](daily-report.md)：独立 display_content、最终中文标题状态、inference-v2 分类和唯一图位置；PR #118 增加独立多 DisplayAnchor、唯一精确引文重绑、不可变 ReaderReceipt（reader-receipt/1）和 PublicationDecision（整批 publication-decision/1）、五类诊断与缺记录语义。组稿输入0.2/报告0.4/响应0.3不变；[单次 PR 复审 CLI/API、validate-reader-once/1 审计和完整样例](../daily-report-assembly.md#单次-pr-reader-复审)。

- [论文高价值选择](paper-screening.md)：同版本材料、逐篇取材判断、来源与历史绑定、费用和独立发表投影；不改原相关性或事实审核。
