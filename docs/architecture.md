# 架构与数据契约

本文描述现有 v1 运行链。新增的 [v2 证据契约](evidence-contract-v2.md) 与 [日报验收规范](report-acceptance.md) 已提供原型及真实开发样本，通过 `validate-evidence` 独立验证；尚未替换下述 v1 输入与分析接口。

2026-10-28：新增 `collect` 执行前缀及 [统一研究工作流协议](operator-contracts.md)。`SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt` 已通过真实 SAGE 运行；`CollectionBundle` 是跨来源采集契约，v2 EvidenceCard 是后续分析契约。下一阶段从持久化检查点接入完整性检查与任务级研究闭环。两条当前可执行链见 README；完整目标图不等于已实现能力。

```mermaid
flowchart LR
    A[标准化快照] --> B[SAGE SnapshotSource]
    B --> C[时间窗与去重]
    C --> D[逐条分析与引用校验]
    D --> E[草稿渲染]
    E --> F[保存报告和运行清单]
```

当前是单机、有限输入批处理。各阶段均为真实 SAGE 算子；分析算子暂时串行处理整个批次。后续在不改变契约的情况下调整为每事件数据流和有界并发。暂不使用分布式环境。

## 输入：Snapshot / RawEvent

唯一契约定义位于 `src/sage_vllm_daily/schemas.py`。`examples/events.json` 是可回放示例。采集器必须生成包含 `collection_complete`、`collection_notes` 和 `events` 的 JSON 对象。

- `event_id`：稳定事件标识；相同事件重抓必须相同。当前去重粒度是事件，尚未将同 PR 多个进展合并为一条。
- `occurred_at`：本次报道事件实际发生时间，不是随意使用当前 `updated_at`。
- `observed_at`：采集时间。状态是该时点观察值，不能冒充日报截止时的状态。
- `status`：`open` / `merged` / `closed`；关闭不等于合并。
- `body`：本次分析所依据的完整文本；后续评论、评审和 diff 应带稳定来源定位。
- `provenance`：真实数据为 `github`，合成数据为 `synthetic`。真实 URL 必须匹配仓库和 PR 编号。

统计窗口为北京时间 `[当日00:00, 次日00:00)`；当前实现采用现代北京时间 UTC+8。先过滤，再以 `event_id` 去重。冲突重复、无时区时间和错误 URL 会失败。

`collection_complete=false` 会阻止正常草稿生成。未来采集器必须检查分页、限流、搜索截断和失败范围；不能把请求失败等同于没有更新。主采集建议区分新建、合并和已跟踪条目的实质进展，并保存原始 API 响应。GitHub 搜索单查询最多 1000 条，需要检测并拆分时间窗。

## 分析：Analysis / EvidenceCard

模型只生成 `Analysis`：相关性、分类、问题、机制、证据等级、性能摘要、限制和逐字引用。程序复制原始事件，模型不能替换 PR 状态或链接。

证据等级：`end_to_end`、`microbenchmark`、`correctness_only`、`proposal`、`none`。没有测试数据时 `performance_summary=null`。所有 `evidence_quotes` 必须原样出现在 `body`。此校验只能防止引用伪造，不能证明摘要完全被引用支持；人工审核和标注集仍必需。

源文本是不可信数据，分析器没有执行命令或调用工具的能力。只把待分析 PR 文本发送到显式配置的模型 endpoint，不发送密钥表、Slack 历史或本地研究文件。

## 输出与失败语义

每次运行产生独立目录：`outputs/<date>/<mode>-<run_id>/`。

- `events.jsonl`：窗口内去重后的事件。
- `cards.jsonl`：包括未入选条目的全部分析，便于检查漏选。
- `report.md`：待审核草稿，保留来源、状态观测时间和原文证据。
- `manifest.json`：输入摘要、SAGE 版本、模型、时间窗、条目计数和审核状态，不含密钥。

只有所有步骤完成后，`.pending` 目录才改名为最终目录。失败返回非零退出码，不生成完整报告清单；可能保留 `.pending` 目录用于检查。重跑生成新 run，保留审计轨迹。

v1 分析链没有自动发布、模型自动重试、失败恢复、跨后端自动切换或质量评分。新采集前缀提供 HTTP 有限重试与归档重放，尚未提供完整任务恢复。不要把“生成 JSON”当作“通过事实审核”。
