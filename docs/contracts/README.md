# 公共数据结构

这里是手册说明页，实际类型定义仍在src中。共享字段只在这里解释，算子页列本节点读写哪些字段。

| 文档 | 对象与源码 |
| --- | --- |
| [四段业务交接](stages.md) | PreparedInput、AnalyzedBatch、ReviewedBatch、ReportBatch、AnalysisCheckpoint；contracts/stages.py |
| [日报批次](daily-batch.md) | dict、Snapshot、RawEvent；pipeline.py、schemas.py |
| [单卡消息](card-message.md) | CardBatch、CardMessage、EmptyBatch；runtime/card.py，review/graph.py 保留兼容导出 |
| [证据与审查](evidence-and-review.md) | v1/v2卡、ReviewState、问题/结果、预算配置；schemas.py、evidence.py |
| [报告与产物](report-and-artifacts.md) | StructuredReport、栏目/条目、运行文件；reporting.py、pipeline.py |
| [采集与检查点](collection.md) | RetrievalRequest、CollectionBundle、CollectionCheckpoint；retrieval/contracts.py、workflow/contracts.py |

字段声明摘自手册所核对的源码版本，校验器仍以源码为准。不要由Python字段表推定全部对象能直接JSON序列化，也不要将内容轮次视为schema版本。修改类型时，在同一PR同步调用方、相应页面和样例。
